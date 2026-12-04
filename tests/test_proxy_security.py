import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

try:
    from tests.test_proxy_integration import UPSTREAM_TOKEN, ProxyTestCase
except ImportError:  # unittest discover -s tests puts tests/ itself on sys.path
    from test_proxy_integration import UPSTREAM_TOKEN, ProxyTestCase


CLIENT_KEY = "dummy-client-key-0123456789"


class RejectionTests(ProxyTestCase):
    """Rejected requests get a JSON error, close the connection, and never reach the upstream."""

    def setUp(self):
        self.start()

    def tearDown(self):
        self.assertEqual(self.upstream.requests, [])

    def raw_request(self, request_line, headers=None, body=b""):
        headers = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        lines = [request_line] + [f"{key}: {value}" for key, value in headers.items() if value is not None]
        response, data = self.raw(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        return response, data

    def assert_rejected(self, response, body, status):
        self.assert_proxy_error(response, body, status)
        self.assertEqual(response.getheader("Connection"), "close")

    def test_path_traversal_and_odd_targets_are_400(self):
        for target in [
            "/v1/responses/../models",
            "/v1/../v1/responses",
            "//v1/responses",
            "/v1/%2e%2e/responses",
            "/v1%2Fresponses",
            "/v1\\responses",
            f"http://127.0.0.1:{self.port}/v1/responses",
            "v1/responses",
        ]:
            with self.subTest(target=target):
                response, body = self.raw_request(
                    f"POST {target} HTTP/1.1", {"Content-Type": "application/json", "Content-Length": "2"}, b"{}"
                )
                self.assert_rejected(response, body, 400)

    def test_unknown_routes_are_404(self):
        for method, path in [
            ("POST", "/v1/chat/completions"),
            ("GET", "/v1/responses"),
            ("POST", "/v1/models"),
            ("GET", "/"),
            ("POST", "/v1/files"),
        ]:
            with self.subTest(method=method, path=path):
                response, body = self.request(method, path)
                self.assert_rejected(response, body, 404)

    def test_other_methods_are_405(self):
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            with self.subTest(method=method):
                response, body = self.request(method, "/v1/responses")
                self.assert_rejected(response, body, 405)
                self.assertEqual(response.getheader("Allow"), "GET, POST")
        connection = self.connection()
        connection.request("HEAD", "/v1/models")
        response = connection.getresponse()
        self.assertEqual(response.status, 405)
        self.assertEqual(response.read(), b"")

    def test_unknown_method_is_json_501(self):
        response, body = self.raw_request("BREW /v1/responses HTTP/1.1")
        self.assert_rejected(response, body, 501)

    def test_http_0_9_request_is_json_400(self):
        response, body = self.raw(b"GET /v1/models\r\n\r\n")
        self.assert_rejected(response, body, 400)
        self.assertIn("HTTP/0.9", json.loads(body)["error"]["message"])

    def test_malformed_request_line_is_json_400(self):
        response, body = self.raw_request("POST /v1/responses HTTP/9.x")
        self.assert_rejected(response, body, 400)

    def test_host_header_must_be_this_loopback_listener(self):
        for host, status in [
            ("evil.example", 421),
            (f"evil.example:{self.port}", 421),
            (f"127.0.0.1:{self.port + 1 if self.port < 65535 else 1}", 421),
            ("127.0.0.1", 421),
            (None, 400),
        ]:
            with self.subTest(host=host):
                response, body = self.raw_request("GET /v1/models HTTP/1.1", {"Host": host})
                self.assert_rejected(response, body, status)
        response, body = self.raw(
            b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nHost: evil.example\r\n\r\n" % self.port
        )
        self.assert_rejected(response, body, 400)

    def test_browser_headers_are_403(self):
        for name, value in [
            ("Origin", "https://evil.example"),
            ("Origin", "null"),
            ("Sec-Fetch-Site", "cross-site"),
            ("Sec-Fetch-Mode", "cors"),
            ("Sec-Fetch-Dest", "empty"),
        ]:
            with self.subTest(name=name):
                response, body = self.request(headers={name: value})
                self.assert_rejected(response, body, 403)

    def test_post_requires_json_content_type(self):
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
            with self.subTest(content_type=content_type):
                headers = {"Content-Length": "2"}
                if content_type:
                    headers["Content-Type"] = content_type
                response, body = self.raw_request("POST /v1/responses HTTP/1.1", headers, b"{}")
                self.assert_rejected(response, body, 415)

    def test_upgrade_is_501(self):
        response, body = self.request(
            "GET", "/v1/responses", headers={"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13"}
        )
        self.assert_rejected(response, body, 501)

    def test_body_over_limit_is_413(self):
        self.settings.max_body_bytes = 16
        response, body = self.request(body=json.dumps({"input": ["x" * 32]}))
        self.assert_rejected(response, body, 413)
        response, body = self.raw_request(
            "POST /v1/responses HTTP/1.1",
            {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            b"10\r\n" + b"x" * 16 + b"\r\n1\r\nx\r\n0\r\n\r\n",
        )
        self.assert_rejected(response, body, 413)

    def test_malformed_body_framing_is_400(self):
        for headers, data in [
            ({"Transfer-Encoding": "chunked"}, b"zz\r\n{}\r\n0\r\n\r\n"),
            ({"Transfer-Encoding": "chunked", "Content-Length": "2"}, b"2\r\n{}\r\n0\r\n\r\n"),
            ({"Content-Length": "-1"}, b""),
            ({"Content-Length": "2, 2"}, b"{}"),
        ]:
            with self.subTest(headers=headers):
                response, body = self.raw_request(
                    "POST /v1/responses HTTP/1.1", {"Content-Type": "application/json", **headers}, data
                )
                self.assert_rejected(response, body, 400)

    def test_slow_client_body_times_out(self):
        self.settings.client_timeout = 0.3
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(
            b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
            b"Content-Length: 100\r\n\r\n{" % self.port
        )
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
        self.assertTrue(data.startswith(b"HTTP/1.1 408 "), data[:40])


class AcceptedHostTests(ProxyTestCase):
    def test_all_loopback_host_spellings_are_accepted(self):
        self.start()
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}", f"LocalHost:{self.port}"):
            with self.subTest(host=host):
                response, body = self.request("GET", "/v1/models", headers={"Host": host})
                self.assertEqual(response.status, 200, body)

    def test_json_content_type_with_parameters_is_accepted(self):
        self.start()
        response, body = self.request(headers={"Content-Type": "Application/JSON; charset=utf-8"})
        self.assertEqual(response.status, 200, body)


class ClientKeyTests(ProxyTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key_path = Path(directory.name) / "client.key"
        key_path.write_text(CLIENT_KEY + "\n")
        os.chmod(key_path, 0o600)
        self.start(environment={"GATEWAY_CLIENT_KEY_FILE": str(key_path)})

    def test_missing_or_wrong_key_is_403(self):
        # Never 401: Codex would refresh the user's ChatGPT token instead of showing the error.
        for headers in ({}, {"X-Gateway-Client-Key": "wrong"}, {"X-Gateway-Client-Key": CLIENT_KEY + "x"}, {"X-Gateway-Client-Key": ""}):
            with self.subTest(headers=headers):
                response, body = self.request(headers=headers)
                self.assert_proxy_error(response, body, 403)
                self.assertIn("X-Gateway-Client-Key", json.loads(body)["error"]["message"])
        self.assertEqual(self.upstream.requests, [])

    def test_duplicate_key_headers_are_403(self):
        response, body = self.raw(
            b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-Gateway-Client-Key: %s\r\n"
            b"X-Gateway-Client-Key: %s\r\n\r\n" % (self.port, CLIENT_KEY.encode(), CLIENT_KEY.encode())
        )
        self.assert_proxy_error(response, body, 403)

    def test_correct_key_is_accepted_and_not_forwarded(self):
        response, body = self.request(headers={"X-Gateway-Client-Key": CLIENT_KEY})
        self.assertEqual(response.status, 200, body)
        headers = self.upstream.requests[0]["headers"]
        self.assertNotIn("x-gateway-client-key", headers)
        self.assertEqual(headers["authorization"], f"Bearer {UPSTREAM_TOKEN}")
        self.assertNotIn(CLIENT_KEY.encode(), self.upstream.requests[0]["body"])


if __name__ == "__main__":
    unittest.main()
