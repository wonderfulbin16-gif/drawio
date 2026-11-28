import hashlib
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


def request(port, method, path, payload=None, cookie=None, origin=ORIGIN, extra_headers=()):
    body = None if payload is None else json.dumps(payload).encode()
    headers = {"Host": HOST}
    if origin is not None:
        headers["Origin"] = origin
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        for name, value in (*headers.items(), *extra_headers):
            conn.putheader(name, value)
        conn.endheaders(body)
        response = conn.getresponse()
        raw = response.read()
        data = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw
        return response.status, data, response.headers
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

    def create_diagram(self, port):
        cookie = self.login(port).split(";", 1)[0]
        status, item, _ = request(
            port, "POST", "/api/diagrams", {"name": "Diagram", "xml": SMALL_DIAGRAM}, cookie
        )
        self.assertEqual(status, 201)
        return cookie, item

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

    def test_delete_removes_the_diagram_from_the_list_and_detail(self):
        with running_server(self.env) as port:
            cookie, item = self.create_diagram(port)
            path = "/api/diagrams/" + item["id"]
            status, _, headers = request(port, "GET", path, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("ETag"), '"1"')
            condition = (("If-Match", '"1"'),)
            status, result, _ = request(port, "DELETE", path, cookie=cookie, extra_headers=condition)
            self.assertEqual((status, result), (200, {"deleted": True}))
            status, items, _ = request(port, "GET", "/api/diagrams", cookie=cookie)
            self.assertEqual((status, items), (200, []))
            for method in ("GET", "DELETE"):
                status, result, _ = request(port, method, path, cookie=cookie, extra_headers=condition)
                self.assertEqual((status, result), (404, {"error": "not_found"}))

    def test_delete_with_a_stale_version_preserves_newer_changes(self):
        with running_server(self.env) as port:
            cookie, item = self.create_diagram(port)
            path = "/api/diagrams/" + item["id"]
            status, updated, _ = request(
                port, "PUT", path, {"xml": MULTIPAGE_DIAGRAM, "version": 1}, cookie
            )
            self.assertEqual(status, 200)
            status, result, _ = request(
                port, "DELETE", path, cookie=cookie, extra_headers=(("If-Match", '"1"'),)
            )
            self.assertEqual((status, result), (412, {"error": "version_conflict"}))
            status, current, _ = request(port, "GET", path, cookie=cookie)
            self.assertEqual((status, current), (200, updated))

    def test_delete_requires_one_strong_positive_version(self):
        with running_server(self.env) as port:
            cookie, item = self.create_diagram(port)
            path = "/api/diagrams/" + item["id"]
            status, result, _ = request(port, "DELETE", path, cookie=cookie)
            self.assertEqual((status, result), (428, {"error": "version_required"}))
            invalid = [
                (("If-Match", value),)
                for value in ('*', 'W/"1"', '1', '"0"', '"01"', '"-1"', '"1", "1"', '"9007199254740992"')
            ]
            invalid.append((("If-Match", '"1"'), ("If-Match", '"1"')))
            for headers in invalid:
                with self.subTest(headers=headers):
                    status, result, _ = request(port, "DELETE", path, cookie=cookie, extra_headers=headers)
                    self.assertEqual((status, result), (400, {"error": "invalid_version"}))
            status, current, _ = request(port, "GET", path, cookie=cookie)
            self.assertEqual((status, current), (200, item))

    def test_delete_requires_login_and_same_origin(self):
        with running_server(self.env) as port:
            cookie, item = self.create_diagram(port)
            path = "/api/diagrams/" + item["id"]
            condition = (("If-Match", '"1"'),)
            status, result, _ = request(port, "DELETE", path, extra_headers=condition)
            self.assertEqual((status, result), (401, {"error": "unauthorized"}))
            for origin in (None, "https://other.local"):
                status, result, _ = request(
                    port, "DELETE", path, cookie=cookie, origin=origin, extra_headers=condition
                )
                self.assertEqual((status, result), (403, {"error": "invalid_origin"}))
            status, current, _ = request(port, "GET", path, cookie=cookie)
            self.assertEqual((status, current), (200, item))

    def test_read_only_integration_token_cannot_modify_its_granted_diagram(self):
        with running_server(self.env) as port:
            _, item = self.create_diagram(port)
        token = "Z" * 42 + "Q"
        config = {
            "portal": {
                "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
                "diagram_ids": [item["id"]],
            }
        }
        env = {**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(config)}
        auth = (("Authorization", "Bearer portal." + token),)
        condition = (*auth, ("If-Match", '"1"'))
        integration_path = "/api/integrations/v1/diagrams/" + item["id"]
        library_path = "/api/diagrams/" + item["id"]
        with running_server(env) as port:
            status, result, headers = request(
                port, "DELETE", integration_path, origin=None, extra_headers=condition
            )
            self.assertEqual((status, result), (405, {"error": "method_not_allowed"}))
            self.assertEqual(headers.get("Allow"), "GET")
            status, result, headers = request(
                port, "PUT", integration_path, {"xml": MULTIPAGE_DIAGRAM, "version": 1},
                origin=None, extra_headers=auth,
            )
            self.assertEqual((status, result), (405, {"error": "method_not_allowed"}))
            self.assertEqual(headers.get("Allow"), "GET")
            status, result, _ = request(port, "DELETE", library_path, extra_headers=condition)
            self.assertEqual((status, result), (401, {"error": "unauthorized"}))
            status, current, _ = request(port, "GET", integration_path, origin=None, extra_headers=auth)
            self.assertEqual((status, current), (200, item))

    def test_integration_save_requires_a_write_grant_and_current_version(self):
        with running_server(self.env) as port:
            _, writable = self.create_diagram(port)
            _, readable = self.create_diagram(port)
            _, ungranted = self.create_diagram(port)
        token = "W" * 43
        config = {"portal": {
            "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "diagram_ids": [writable["id"], readable["id"]],
            "write_diagram_ids": [writable["id"]],
        }}
        env = {**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(config)}
        auth = (("Authorization", "Bearer portal." + token),)
        prefix = "/api/integrations/v1/diagrams/"
        path = prefix + writable["id"]
        with running_server(env) as port:
            payload = {"xml": MULTIPAGE_DIAGRAM, "version": 1}
            for target, expected in ((path, 401), (prefix + readable["id"], 405), (prefix + ungranted["id"], 404)):
                with self.subTest(target=target, status=expected):
                    credentials = () if expected == 401 else auth
                    status, _, _ = request(port, "PUT", target, payload, origin=None, extra_headers=credentials)
                    self.assertEqual(status, expected)

            status, result, _ = request(
                port, "PUT", path, {"xml": "<svg/>", "version": 1}, origin=None, extra_headers=auth,
            )
            self.assertEqual((status, result), (400, {"error": "invalid_xml"}))
            status, result, _ = request(
                port, "PUT", path, {"xml": MULTIPAGE_DIAGRAM, "version": True}, origin=None, extra_headers=auth,
            )
            self.assertEqual((status, result), (400, {"error": "invalid_version"}))
            status, updated, _ = request(port, "PUT", path, payload, origin=None, extra_headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(updated["id"], writable["id"])
            self.assertEqual(updated["version"], 2)
            self.assertEqual(updated["xml"], MULTIPAGE_DIAGRAM)

            status, result, _ = request(
                port, "PUT", path, {"xml": SMALL_DIAGRAM, "version": 1}, origin=None, extra_headers=auth,
            )
            self.assertEqual((status, result), (409, {"error": "version_conflict"}))
            status, _, _ = request(port, "DELETE", path, origin=None, extra_headers=auth)
            self.assertEqual(status, 405)
            status, _, _ = request(port, "POST", prefix.rstrip("/"), payload, origin=None, extra_headers=auth)
            self.assertEqual(status, 404)
            status, current, _ = request(port, "GET", path, origin=None, extra_headers=auth)
            self.assertEqual((status, current), (200, updated))

        config["portal"]["write_diagram_ids"] = [ungranted["id"]]
        with running_server({**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(config)}) as port:
            status, _, _ = request(port, "PUT", prefix + ungranted["id"], payload, origin=None, extra_headers=auth)
            self.assertEqual(status, 401)

    def test_integration_list_only_returns_granted_diagram_metadata(self):
        with running_server(self.env) as port:
            _, editable = self.create_diagram(port)
            _, readable = self.create_diagram(port)
            _, hidden = self.create_diagram(port)
        token = "T" * 43
        grants = {"portal": {
            "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "diagram_ids": [editable["id"], readable["id"]],
            "write_diagram_ids": [editable["id"]],
        }}
        library_path = "/api/integrations/v1/diagrams"
        auth = (("Authorization", "Bearer portal." + token),)
        with running_server({**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(grants)}) as port:
            status, result, headers = request(port, "GET", library_path, origin=None)
            self.assertEqual((status, result), (401, {"error": "unauthorized"}))
            self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")

            status, result, headers = request(port, "GET", library_path, origin=None, extra_headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertFalse(result["canCreate"])
            items = {item["id"]: item for item in result["items"]}
            self.assertNotIn(hidden["id"], items)
            self.assertEqual(set(items), {editable["id"], readable["id"]})
            for item in (editable, readable):
                expected = {key: value for key, value in item.items() if key != "xml"}
                expected.update(canWrite=item == editable, canDelete=False)
                self.assertEqual(items[item["id"]], expected)

    def test_integration_library_editor_can_open_and_update_new_diagrams(self):
        token = "E" * 43
        grants = {"portal": {
            "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "diagram_ids": [],
            "library_role": "editor",
        }}
        library_path = "/api/integrations/v1/diagrams"
        auth = (("Authorization", "Bearer portal." + token),)
        with running_server({**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(grants)}) as port:
            _, item = self.create_diagram(port)
            path = library_path + "/" + item["id"]
            status, result, _ = request(port, "GET", library_path, origin=None, extra_headers=auth)
            self.assertEqual(status, 200)
            self.assertFalse(result["canCreate"])
            self.assertEqual([entry["id"] for entry in result["items"]], [item["id"]])
            self.assertTrue(result["items"][0]["canWrite"])
            self.assertFalse(result["items"][0]["canDelete"])

            status, opened, _ = request(port, "GET", path, origin=None, extra_headers=auth)
            self.assertEqual((status, opened), (200, item))
            status, saved, _ = request(
                port, "PUT", path, {"xml": MULTIPAGE_DIAGRAM, "version": item["version"]},
                origin=None, extra_headers=auth,
            )
            self.assertEqual(status, 200)
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["xml"], MULTIPAGE_DIAGRAM)
            for method, target, payload in (
                ("POST", library_path, {"name": "Import", "xml": SMALL_DIAGRAM}),
                ("DELETE", path, {"version": saved["version"]}),
            ):
                with self.subTest(method=method):
                    status, result, _ = request(port, method, target, payload, origin=None, extra_headers=auth)
                    self.assertEqual((status, result), (405, {"error": "method_not_allowed"}))

    def test_integration_library_manager_can_add_diagrams_and_delete_the_current_version(self):
        token = "M" * 43
        grants = {"portal": {
            "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "diagram_ids": [],
            "library_role": "manager",
        }}
        library_path = "/api/integrations/v1/diagrams"
        auth = (("Authorization", "Bearer portal." + token),)
        env = {**self.env, "DRAWIO_INTEGRATION_CLIENTS": json.dumps(grants)}
        with running_server(env) as port:
            payload = {"name": " Imported diagram ", "xml": MULTIPAGE_DIAGRAM}
            status, result, _ = request(port, "POST", library_path, payload, origin=None)
            self.assertEqual((status, result), (401, {"error": "unauthorized"}))
            status, item, _ = request(port, "POST", library_path, payload, origin=None, extra_headers=auth)
            self.assertEqual(status, 201)
            self.assertEqual(item["name"], "Imported diagram")
            self.assertEqual(item["xml"], MULTIPAGE_DIAGRAM)
            path = library_path + "/" + item["id"]

            status, listing, _ = request(port, "GET", library_path, origin=None, extra_headers=auth)
            self.assertEqual(status, 200)
            self.assertTrue(listing["canCreate"])
            self.assertTrue(listing["items"][0]["canDelete"])
            self.assertEqual(listing["items"][0]["id"], item["id"])

            status, updated, _ = request(
                port, "PUT", path, {"xml": SMALL_DIAGRAM, "version": item["version"]},
                origin=None, extra_headers=auth,
            )
            self.assertEqual(status, 200)
            status, error, _ = request(
                port, "DELETE", path, {"version": item["version"]}, origin=None, extra_headers=auth,
            )
            self.assertEqual((status, error), (409, {"error": "version_conflict"}))
            status, current, _ = request(port, "GET", path, origin=None, extra_headers=auth)
            self.assertEqual((status, current), (200, updated))

            status, outcome, _ = request(
                port, "DELETE", path, {"version": updated["version"]}, origin=None, extra_headers=auth,
            )
            self.assertEqual((status, outcome), (200, {"deleted": True}))
            status, listing, _ = request(port, "GET", library_path, origin=None, extra_headers=auth)
            self.assertEqual((status, listing), (200, {"items": [], "canCreate": True}))


if __name__ == "__main__":
    unittest.main()
