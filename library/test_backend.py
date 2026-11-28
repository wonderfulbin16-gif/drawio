import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from backend import create_server


PASSWORD = "local test password - 项目"
HOST = "drawio.local"
ORIGIN = "https://" + HOST
SMALL_DIAGRAM = "<mxGraphModel><root/></mxGraphModel>"
MULTIPAGE_DIAGRAM = (
    '<mxfile><diagram name="Summary">' + SMALL_DIAGRAM + '</diagram>'
    '<diagram name="第二页">' + SMALL_DIAGRAM + '</diagram></mxfile>'
)


@contextmanager
def running_server(environment):
    with create_server(environment, port=0) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def request(port, method, path, payload=None, cookie=None, origin=ORIGIN):
    body = None if payload is None else json.dumps(payload).encode()
    headers = {"Host": HOST}
    if origin is not None:
        headers["Origin"] = origin
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read()), response.headers
    finally:
        conn.close()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = {
            "DRAWIO_LIBRARY_PASSWORD": PASSWORD,
            "DRAWIO_DB_PATH": str(Path(directory.name, "library.sqlite3")),
        }

    def login(self, port, origin=ORIGIN):
        status, data, headers = request(port, "POST", "/api/login",
                                        {"password": PASSWORD}, origin=origin)
        self.assertEqual(status, 200, data)
        self.assertEqual(data, {"authenticated": True, "configured": True})
        return headers["Set-Cookie"]

    def test_no_private_data_before_login_and_cookie_authentication(self):
        with running_server(self.env) as port:
            status, data, _ = request(port, "GET", "/api/session")
            self.assertEqual((status, data), (200, {"authenticated": False, "configured": True}))
            status, data, _ = request(port, "GET", "/api/diagrams")
            self.assertEqual((status, data), (401, {"error": "unauthorized"}))
            status, data, _ = request(port, "POST", "/api/diagrams",
                                       {"name": "Secret", "xml": SMALL_DIAGRAM})
            self.assertEqual((status, data), (401, {"error": "unauthorized"}))
            status, data, _ = request(port, "POST", "/api/login", {"password": "wrong"})
            self.assertEqual((status, data), (401, {"error": "invalid_credentials"}))

            set_cookie = self.login(port)
            for attribute in ("HttpOnly", "Secure", "SameSite=Strict", "Max-Age="):
                self.assertIn(attribute, set_cookie)
            session = set_cookie.split(";", 1)[0]
            status, data, headers = request(port, "GET", "/api/session", cookie=session)
            self.assertEqual((status, data), (200, {"authenticated": True, "configured": True}))
            self.assertEqual(headers["Cache-Control"], "no-store")
            status, data, _ = request(port, "GET", "/api/diagrams", cookie=session + "x")
            self.assertEqual((status, data), (401, {"error": "unauthorized"}))

            status, data, headers = request(port, "POST", "/api/logout", cookie=session)
            self.assertEqual((status, data), (200, {"authenticated": False}))
            self.assertIn("Max-Age=0", headers["Set-Cookie"])
            status, _, _ = request(port, "GET", "/api/diagrams", cookie=session)
            self.assertEqual(status, 401)

    def test_diagram_persists_and_list_omits_private_xml(self):
        with running_server(self.env) as port:
            session = self.login(port).split(";", 1)[0]
            status, created, _ = request(port, "POST", "/api/diagrams",
                                         {"name": " 项目流程 ", "xml": MULTIPAGE_DIAGRAM}, session)
            self.assertEqual(status, 201, created)
            self.assertEqual(created["name"], "项目流程")
            self.assertEqual(created["version"], 1)
            self.assertEqual(created["xml"], MULTIPAGE_DIAGRAM)
            item_path = "/api/diagrams/" + created["id"]
            status, updated, _ = request(port, "PUT", item_path,
                                         {"xml": SMALL_DIAGRAM, "version": 1}, session)
            self.assertEqual(status, 200, updated)
            self.assertEqual(updated["version"], 2)

        with running_server(self.env) as port:
            session = self.login(port).split(";", 1)[0]
            status, reopened, _ = request(port, "GET", item_path, cookie=session)
            self.assertEqual((status, reopened), (200, updated))
            status, listing, _ = request(port, "GET", "/api/diagrams", cookie=session)
            metadata = {key: updated[key] for key in ("id", "name", "updatedAt", "version")}
            self.assertEqual((status, listing), (200, [metadata]))

    def test_concurrent_writes_allow_only_one_update_at_the_same_version(self):
        with running_server(self.env) as port:
            session = self.login(port).split(";", 1)[0]
            _, created, _ = request(port, "POST", "/api/diagrams",
                                    {"name": "Diagram", "xml": SMALL_DIAGRAM}, session)
            item_path = "/api/diagrams/" + created["id"]
            xmls = [MULTIPAGE_DIAGRAM, '<mxGraphModel grid="1"/>']
            with ThreadPoolExecutor(2) as workers:
                def save(xml):
                    return request(port, "PUT", item_path, {"xml": xml, "version": 1}, session)
                results = list(workers.map(save, xmls))
            self.assertEqual(sorted(status for status, _, _ in results), [200, 409])
            winner, = [data for status, data, _ in results if status == 200]
            loser, = [data for status, data, _ in results if status == 409]
            self.assertEqual(loser, {"error": "version_conflict"})
            self.assertEqual(winner["version"], 2)
            status, reopened, _ = request(port, "GET", item_path, cookie=session)
            self.assertEqual((status, reopened), (200, winner))

    def test_xml_is_validated_before_store_write(self):
        invalid_documents = [
            "",
            "<mxfile>",
            "<svg/>",
            '<!DOCTYPE mxfile [<!ENTITY test "example">]><mxfile>&test;</mxfile>',
            "<mxfile/>trailing invalid XML",
        ]
        with running_server(self.env) as port:
            session = self.login(port).split(";", 1)[0]
            for xml in invalid_documents:
                with self.subTest(xml=xml):
                    status, error, _ = request(port, "POST", "/api/diagrams",
                                               {"name": "Diagram", "xml": xml}, session)
                    self.assertEqual((status, error), (400, {"error": "invalid_xml"}))
            status, data, _ = request(port, "GET", "/api/diagrams", cookie=session)
            self.assertEqual((status, data), (200, []))

    def test_cross_origin_writes_are_rejected(self):
        with running_server(self.env) as port:
            for origin in (None, "null", "https://other.local", "http://" + HOST):
                with self.subTest(origin=origin):
                    status, result, _ = request(port, "POST", "/api/login",
                                                {"password": PASSWORD}, origin=origin)
                    self.assertEqual((status, result), (403, {"error": "invalid_origin"}))

            session = self.login(port).split(";", 1)[0]
            status, result, _ = request(port, "POST", "/api/diagrams",
                                        {"name": "Diagram", "xml": SMALL_DIAGRAM}, session,
                                        origin="https://drawio.local.attacker.test")
            self.assertEqual((status, result), (403, {"error": "invalid_origin"}))

    def test_missing_or_unavailable_configuration_does_not_disable_health(self):
        environments = [
            {"DRAWIO_DB_PATH": self.env["DRAWIO_DB_PATH"]},
            {"DRAWIO_LIBRARY_PASSWORD": PASSWORD},
            {**self.env, "DRAWIO_DB_PATH": str(Path(self.env["DRAWIO_DB_PATH"], "missing", "db"))},
        ]
        for env in environments:
            with self.subTest(configured_keys=sorted(env)), running_server(env) as port:
                status, data, _ = request(port, "GET", "/healthz", origin=None)
                self.assertEqual((status, data), (200, {"ok": True}))
                status, data, _ = request(port, "GET", "/api/session")
                self.assertEqual((status, data), (200, {"authenticated": False, "configured": False}))
                status, _, headers = request(port, "POST", "/api/login", {"password": PASSWORD})
                self.assertEqual(status, 503)
                self.assertIsNone(headers.get("Set-Cookie"))
        self.assertFalse(Path(self.env["DRAWIO_DB_PATH"]).exists())

    def test_storage_probe_runs_without_a_password(self):
        env = {"DRAWIO_DB_PATH": self.env["DRAWIO_DB_PATH"]}
        with running_server(env) as port:
            status, data, _ = request(port, "GET", "/healthz", origin=None)
            self.assertEqual((status, data), (200, {"ok": True}))
            self.assertFalse(Path(env["DRAWIO_DB_PATH"]).exists())
            status, data, _ = request(port, "GET", "/healthz?storage=1", origin=None)
            self.assertEqual((status, data), (200, {"ok": True, "storageReady": True}))
            status, data, _ = request(port, "GET", "/api/session")
            self.assertEqual((status, data), (200, {"authenticated": False, "configured": False}))

    def test_login_rate_limit(self):
        with running_server(self.env) as port:
            for _ in range(50):
                status, data, headers = request(port, "POST", "/api/login", {"password": "wrong"})
                if status == 429:
                    break
                self.assertEqual(status, 401)
            self.assertEqual((status, data), (429, {"error": "rate_limited"}))
            self.assertGreater(int(headers["Retry-After"]), 0)

    def test_cookie_can_be_used_on_explicit_local_http(self):
        with running_server({**self.env, "DRAWIO_ALLOW_INSECURE_COOKIES": "1"}) as port:
            origin = "http://" + HOST
            set_cookie = self.login(port, origin)
            self.assertNotIn("Secure", set_cookie)
            self.assertIn("HttpOnly", set_cookie)


if __name__ == "__main__":
    unittest.main()
