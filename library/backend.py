import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.parsers import expat


MAX_BODY_BYTES = 12 * 1024 * 1024
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_NAME_LENGTH = 160
MAX_VERSION = (1 << 53) - 1
SESSION_TTL = 8 * 60 * 60
LOGIN_LIMIT = 12
LOGIN_WINDOW = 60
DATABASE_PROBE_INTERVAL = 5
DIAGRAM_ID_PATTERN = r"[0-9a-f]{32}"
DIAGRAM_ROUTE = re.compile(rf"/api/diagrams/({DIAGRAM_ID_PATTERN})")
INTEGRATION_LIBRARY_PATH = "/api/integrations/v1/diagrams"
INTEGRATION_ROUTE = re.compile(rf"{INTEGRATION_LIBRARY_PATH}/({DIAGRAM_ID_PATTERN})")
INTEGRATION_CLIENT_PATTERN = r"[a-z][a-z0-9-]{0,63}"
INTEGRATION_BEARER = re.compile(rf"(?i:Bearer) ({INTEGRATION_CLIENT_PATTERN})\.([A-Za-z0-9_-]{{43}})")
DUMMY_INTEGRATION_HASH = bytes(32)
TOKEN_FORMAT = re.compile(r"([0-9]{1,12})\.([0-9a-f]{48})\.([0-9a-f]{64})")

SCHEMA = """
    CREATE TABLE IF NOT EXISTS drawio_library_diagrams (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        xml TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version BIGINT NOT NULL CHECK (version > 0)
    )
"""
METADATA_COLUMNS = "id, name, updated_at, version"
ALL_COLUMNS = METADATA_COLUMNS + ", xml"


class ApiError(Exception):
    def __init__(self, status, code, headers=()):
        self.status = status
        self.code = code
        self.headers = headers


class StoreUnavailable(Exception):
    pass


def diagram(row):
    return dict(zip(("id", "name", "updatedAt", "version", "xml"), row))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DiagramStore:
    def __init__(self, environment):
        self.uri = environment.get("POSTGRES_URI") or environment.get("NF_DRAWIO_LIBRARY_DB_POSTGRES_URI")
        self.file = environment.get("DRAWIO_DB_PATH")
        self.postgres = None
        self.driver_errors = (sqlite3.Error,)
        if self.uri:
            try:
                import psycopg
            except ImportError:
                logging.warning("The PostgreSQL adapter is unavailable")
            else:
                self.postgres = psycopg
                self.driver_errors = (psycopg.Error,)

        self.lock = threading.Lock()
        self.next_probe = 0
        self.schema_ready = False

    @property
    def configured(self):
        if self.uri:
            return self.postgres is not None
        return bool(self.file and os.path.isabs(self.file))

    @contextmanager
    def connect(self):
        try:
            if self.uri:
                with self.postgres.connect(self.uri, connect_timeout=3) as connection:
                    yield connection
            else:
                with closing(sqlite3.connect(self.file, timeout=3)) as connection, connection:
                    yield connection
        except self.driver_errors as error:
            raise StoreUnavailable from error

    def check_ready(self):
        if not self.configured:
            return False
        with self.lock:
            if time.monotonic() < self.next_probe:
                return self.schema_ready
            try:
                with self.connect() as connection:
                    if self.schema_ready:
                        connection.execute("SELECT id FROM drawio_library_diagrams LIMIT 0")
                    else:
                        connection.execute(SCHEMA)
            except StoreUnavailable:
                self.schema_ready = False
                logging.warning("The diagram database is unavailable")
            else:
                self.schema_ready = True
            self.next_probe = time.monotonic() + DATABASE_PROBE_INTERVAL
            return self.schema_ready

    def query(self, connection, statement, parameters):
        if self.uri:
            statement = statement.replace("?", "%s")
        return connection.execute(statement, parameters)

    def list(self):
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT {METADATA_COLUMNS} FROM drawio_library_diagrams "
                "ORDER BY updated_at DESC, id"
            ).fetchall()
            return [diagram(row) for row in rows]

    def select(self, connection, diagram_id):
        row = self.query(
            connection,
            f"SELECT {ALL_COLUMNS} FROM drawio_library_diagrams WHERE id = ?",
            (diagram_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "not_found")
        return diagram(row)

    def get(self, diagram_id):
        with self.connect() as connection:
            return self.select(connection, diagram_id)

    def require_diagram(self, connection, diagram_id):
        exists = self.query(
            connection, "SELECT 1 FROM drawio_library_diagrams WHERE id = ?", (diagram_id,)
        ).fetchone()
        if not exists:
            raise ApiError(404, "not_found")

    def create(self, name, xml):
        row = (uuid.uuid4().hex, name, timestamp(), 1, xml)
        with self.connect() as connection:
            self.query(
                connection,
                f"INSERT INTO drawio_library_diagrams ({ALL_COLUMNS}) VALUES (?, ?, ?, ?, ?)",
                row,
            )
        return diagram(row)

    def save(self, diagram_id, xml, version):
        with self.connect() as connection:
            updated = self.query(
                connection,
                "UPDATE drawio_library_diagrams SET xml = ?, updated_at = ?, version = version + 1 "
                "WHERE id = ? AND version = ?",
                (xml, timestamp(), diagram_id, version),
            )
            if updated.rowcount == 1:
                return self.select(connection, diagram_id)
            self.require_diagram(connection, diagram_id)
            raise ApiError(409, "version_conflict")

    def delete(self, diagram_id, version, *, conflict_status=412):
        with self.connect() as connection:
            deleted = self.query(
                connection, "DELETE FROM drawio_library_diagrams WHERE id = ? AND version = ?",
                (diagram_id, version),
            )
            if deleted.rowcount != 1:
                self.require_diagram(connection, diagram_id)
                raise ApiError(conflict_status, "version_conflict")


def validate_xml(xml):
    if not isinstance(xml, str):
        raise ApiError(400, "invalid_xml")

    def check_root(tag, attributes):
        if tag not in ("mxfile", "mxGraphModel"):
            raise ApiError(400, "invalid_xml")
        parser.StartElementHandler = None

    def reject_doctype(*_):
        raise ApiError(400, "invalid_xml")

    parser = expat.ParserCreate(encoding="UTF-8")
    parser.StartElementHandler = check_root
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        data = xml.encode("utf-8")
        if len(data) > MAX_XML_BYTES:
            raise ApiError(413, "payload_too_large")
        parser.Parse(data, True)
    except (expat.ExpatError, UnicodeError):
        raise ApiError(400, "invalid_xml") from None


def clean_name(name):
    if isinstance(name, str):
        name = name.strip()
        if 0 < len(name) <= MAX_NAME_LENGTH and "\x00" not in name:
            try:
                name.encode("utf-8")
            except UnicodeError:
                pass
            else:
                return name
    raise ApiError(400, "invalid_name")


def unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Duplicate integration configuration key")
        values[key] = value
    return values


def integration_diagram_ids(values):
    if not isinstance(values, list) or any(
        not isinstance(diagram_id, str) or not re.fullmatch(DIAGRAM_ID_PATTERN, diagram_id)
        for diagram_id in values
    ):
        raise ValueError("Invalid integration diagram IDs")
    return frozenset(values)


def integration_clients(raw):
    if not raw:
        return {}
    try:
        config = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(config, dict):
            raise ValueError("Expected an integration client object")
        clients = {}
        for client_id, grant in config.items():
            if not re.fullmatch(INTEGRATION_CLIENT_PATTERN, client_id):
                raise ValueError("Invalid integration client ID")
            if (not isinstance(grant, dict) or
                    grant.keys() - {"write_diagram_ids", "library_role"} != {"token_sha256", "diagram_ids"}):
                raise ValueError("Invalid integration grant")
            token_hash = grant["token_sha256"]
            if not isinstance(token_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", token_hash):
                raise ValueError("Invalid integration token hash")
            read_ids = integration_diagram_ids(grant["diagram_ids"])
            write_ids = integration_diagram_ids(grant.get("write_diagram_ids", []))
            if not write_ids <= read_ids:
                raise ValueError("Integration write access requires read access")
            role = grant.get("library_role")
            if "library_role" in grant and role not in ("editor", "manager"):
                raise ValueError("Invalid integration library role")
            clients[client_id] = (bytes.fromhex(token_hash), read_ids, write_ids, role)
        return clients
    except (ValueError, RecursionError):
        logging.warning("The diagram integration configuration is invalid")
        return {}


class Library:
    def __init__(self, environment):
        password = environment.get("DRAWIO_LIBRARY_PASSWORD")
        self.password_hash = hashlib.sha256(password.encode("utf-8")).digest() if password else None
        self.secure_cookies = environment.get("DRAWIO_ALLOW_INSECURE_COOKIES") != "1"
        self.cookie_name = "__Host-drawio_library" if self.secure_cookies else "drawio_library"
        self.signing_key = secrets.token_bytes(32)
        self.sessions = {}
        self.failed_logins = deque()
        self.lock = threading.Lock()
        self.store = DiagramStore(environment)
        self.integration_clients = integration_clients(environment.get("DRAWIO_INTEGRATION_CLIENTS"))

    def integration_grants(self, authorization):
        match = INTEGRATION_BEARER.fullmatch(authorization)
        if match:
            client_id, token = match.groups()
            grant = self.integration_clients.get(client_id)
            expected = grant[0] if grant else DUMMY_INTEGRATION_HASH
            actual = hashlib.sha256(token.encode("ascii")).digest()
            if hmac.compare_digest(actual, expected) and grant is not None:
                return grant[1:]
        raise ApiError(401, "unauthorized", (("WWW-Authenticate", "Bearer"),))

    def status(self, token):
        configured = self.password_hash is not None and self.store.check_ready()
        return {"authenticated": configured and self.authenticated(token), "configured": configured}

    def verify_password(self, password):
        with self.lock:
            now = time.monotonic()
            while self.failed_logins and self.failed_logins[0] <= now - LOGIN_WINDOW:
                self.failed_logins.popleft()
            if len(self.failed_logins) >= LOGIN_LIMIT:
                retry_after = int(LOGIN_WINDOW - (now - self.failed_logins[0])) + 1
                raise ApiError(429, "rate_limited", (("Retry-After", str(retry_after)),))

            try:
                supplied = password.encode("utf-8") if isinstance(password, str) else b""
            except UnicodeError:
                supplied = b""
            if not hmac.compare_digest(hashlib.sha256(supplied).digest(), self.password_hash):
                self.failed_logins.append(now)
                raise ApiError(401, "invalid_credentials")
            self.failed_logins.clear()

    def signature(self, value):
        return hmac.digest(self.signing_key, value.encode("ascii"), "sha256").hex()

    def start_session(self):
        now = int(time.time())
        expires = now + SESSION_TTL
        nonce = secrets.token_hex(24)
        value = f"{expires}.{nonce}"
        with self.lock:
            self.sessions = {key: end for key, end in self.sessions.items() if end > now}
            self.sessions[nonce] = expires
        return f"{value}.{self.signature(value)}"

    def authenticated(self, token):
        match = TOKEN_FORMAT.fullmatch(token)
        if not match:
            return False
        expiration, nonce, signature = match.groups()
        if int(expiration) <= time.time():
            return False
        if not hmac.compare_digest(self.signature(f"{expiration}.{nonce}"), signature):
            return False
        with self.lock:
            return self.sessions.get(nonce) == int(expiration)

    def end_session(self, token):
        if self.authenticated(token):
            nonce = token.split(".")[1]
            with self.lock:
                self.sessions.pop(nonce, None)

    def cookie(self, token, max_age):
        cookie = f"{self.cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return cookie + "; Secure" if self.secure_cookies else cookie


class LibraryHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, format, *args):
        return

    do_not_cache_headers = (
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
    )

    def respond(self, status, payload, headers=()):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        for name, value in self.do_not_cache_headers + headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(encoded)

    def valid_origin(self):
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        scheme = "https" if self.server.library.secure_cookies else "http"
        return len(hosts) == 1 and origins == [f"{scheme}://{hosts[0]}"]

    def read_json(self, limit=MAX_BODY_BYTES):
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "invalid_content_type")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
            raise ApiError(400, "invalid_content_length")
        if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise ApiError(400, "invalid_content_length")
        size = int(lengths[0])
        if size > limit:
            raise ApiError(413, "payload_too_large")
        raw_body = self.rfile.read(size)
        if len(raw_body) != size:
            raise ApiError(400, "invalid_json")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise ApiError(400, "invalid_json") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_json")
        return payload

    def session_token(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        session_cookie = cookies.get(self.server.library.cookie_name)
        return session_cookie.value if session_cookie else ""

    def delete_version(self):
        headers = self.headers.get_all("If-Match", [])
        if not headers:
            raise ApiError(428, "version_required")
        if len(headers) == 1:
            match = re.fullmatch(r'"([1-9][0-9]{0,15})"', headers[0].strip(" \t"))
            if match:
                version = int(match.group(1))
                if version <= MAX_VERSION:
                    return version
        raise ApiError(400, "invalid_version")

    def save_diagram(self, diagram_id):
        payload = self.read_json()
        version = payload.get("version")
        if type(version) is not int or not 0 < version < MAX_VERSION:
            raise ApiError(400, "invalid_version")
        xml = payload.get("xml")
        validate_xml(xml)
        self.respond(200, self.server.library.store.save(diagram_id, xml, version))

    def create_diagram(self):
        payload = self.read_json()
        name = clean_name(payload.get("name"))
        xml = payload.get("xml")
        validate_xml(xml)
        self.respond(201, self.server.library.store.create(name, xml))

    def serve_integration(self, path, query):
        collection = path == INTEGRATION_LIBRARY_PATH
        match = INTEGRATION_ROUTE.fullmatch(path)
        if not collection and not match:
            raise ApiError(404, "not_found")

        library = self.server.library
        auth_headers = self.headers.get_all("Authorization", [])
        read_ids, write_ids, role = library.integration_grants(auth_headers[0] if len(auth_headers) == 1 else "")
        if query:
            raise ApiError(400, "invalid_query")

        can_manage = role == "manager"
        if collection:
            if role is None and self.command == "POST":
                raise ApiError(404, "not_found")
            allowed = ("GET", "POST") if can_manage else ("GET",)
        else:
            diagram_id = match.group(1)
            if role is None and diagram_id not in read_ids:
                raise ApiError(404, "not_found")
            allowed = ("GET", "PUT") if role is not None or diagram_id in write_ids else ("GET",)
            if can_manage:
                allowed += ("DELETE",)
        if self.command not in allowed:
            raise ApiError(405, "method_not_allowed", (("Allow", ", ".join(allowed)),))
        if not library.store.check_ready():
            raise StoreUnavailable

        if self.command == "POST":
            self.create_diagram()
        elif collection:
            items = [dict(item, canWrite=role is not None or item["id"] in write_ids, canDelete=can_manage)
                     for item in library.store.list() if role is not None or item["id"] in read_ids]
            self.respond(200, {"items": items, "canCreate": can_manage})
        elif self.command == "PUT":
            self.save_diagram(diagram_id)
        elif self.command == "DELETE":
            version = self.read_json(limit=1024).get("version")
            if type(version) is not int or not 0 < version <= MAX_VERSION:
                raise ApiError(400, "invalid_version")
            library.store.delete(diagram_id, version, conflict_status=409)
            self.respond(200, {"deleted": True})
        else:
            self.respond(200, library.store.get(diagram_id))

    def route(self):
        library = self.server.library
        path, _, query = self.path.partition("?")
        method = self.command
        if method == "GET" and path == "/healthz":
            result = {"ok": True}
            if query == "storage=1":
                result["storageReady"] = library.store.check_ready()
            self.respond(200, result)
            return
        if method == "GET" and path == "/api/session":
            self.respond(200, library.status(self.session_token()))
            return
        if path.startswith("/api/integrations/"):
            self.serve_integration(path, query)
            return
        if method in ("POST", "PUT", "DELETE") and not self.valid_origin():
            raise ApiError(403, "invalid_origin")

        if library.password_hash is None or not library.store.configured:
            raise ApiError(503, "not_configured")

        if path == "/api/login" and method == "POST":
            library.verify_password(self.read_json(limit=4096).get("password"))
            if not library.store.check_ready():
                raise StoreUnavailable
            cookie = library.cookie(library.start_session(), SESSION_TTL)
            self.respond(200, {"authenticated": True, "configured": True}, (("Set-Cookie", cookie),))
            return

        token = self.session_token()
        if path == "/api/logout" and method == "POST":
            library.end_session(token)
            cookie = library.cookie("", 0)
            self.respond(200, {"authenticated": False}, (("Set-Cookie", cookie),))
            return
        if not library.authenticated(token):
            raise ApiError(401, "unauthorized")

        if path == "/api/diagrams":
            if method == "GET":
                self.respond(200, library.store.list())
                return
            if method == "POST":
                self.create_diagram()
                return
        match = DIAGRAM_ROUTE.fullmatch(path)
        if match:
            diagram_id = match.group(1)
            if method == "GET":
                item = library.store.get(diagram_id)
                self.respond(200, item, (("ETag", f'"{item["version"]}"'),))
                return
            if method == "PUT":
                self.save_diagram(diagram_id)
                return
            if method == "DELETE":
                library.store.delete(diagram_id, self.delete_version())
                self.respond(200, {"deleted": True})
                return
        raise ApiError(404, "not_found")

    def handle_api(self):
        try:
            self.route()
        except ApiError as error:
            self.respond(error.status, {"error": error.code}, error.headers)
        except StoreUnavailable:
            self.respond(503, {"error": "database_unavailable"})

    do_GET = do_POST = do_PUT = do_DELETE = handle_api


def create_server(environment=None, port=8081):
    if environment is None:
        environment = os.environ
    library = Library(environment)
    server = ThreadingHTTPServer(("127.0.0.1", port), LibraryHandler)
    server.library = library
    return server


if __name__ == "__main__":
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    with create_server() as server:
        server.serve_forever()
