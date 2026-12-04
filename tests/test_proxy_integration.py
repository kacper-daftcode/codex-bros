import contextlib
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

from src import gateway_proxy


UPSTREAM_TOKEN = "expected-upstream-token"


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def ipv6_loopback_available():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False


def send_json(handler, status=200, payload=None, headers=()):
    body = json.dumps({"status": "ok"} if payload is None else payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in headers:
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        pass


class Upstream:
    """Fake upstream gateway on 127.0.0.1. behaviour(handler) writes the response."""

    def __init__(self, behaviour=send_json):
        self.behaviour = behaviour
        self.requests = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                upstream.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "header_names": [key.lower() for key in self.headers.keys()],
                        "body": body,
                    }
                )
                upstream.behaviour(self)

            do_GET = do_POST = handle_request

            def log_message(self, *args):
                pass

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class ProxyTestCase(unittest.TestCase):
    """Starts a fake upstream and a proxy built from an environment dict."""

    def start(self, behaviour=send_json, environment=None, origin=None, auth=None, host="127.0.0.1"):
        self.upstream = Upstream(behaviour)
        self.addCleanup(self.upstream.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.token_path = self.directory / "token"
        self.token_path.write_text(UPSTREAM_TOKEN + "\n")
        auth_path = self.directory / "auth.json"
        auth_path.write_text(json.dumps(auth or {"command": "/bin/cat", "args": [str(self.token_path)]}))
        settings_environment = {
            "GATEWAY_UPSTREAM_ORIGIN": (origin or "http://127.0.0.1:{port}").format(port=self.upstream.port),
            "GATEWAY_AUTH_CONFIG": str(auth_path),
            "GATEWAY_PROXY_HOST": host,
            "GATEWAY_PROXY_PORT": "0",
            "GATEWAY_ACCESS_LOG": "0",
        }
        settings_environment.update(environment or {})
        self.settings = gateway_proxy.load_settings(settings_environment)
        self.settings.credentials.get()
        self.proxy = gateway_proxy.make_server(self.settings)
        self.port = self.proxy.server_address[1]
        thread = threading.Thread(target=self.proxy.serve_forever, args=(0.05,), daemon=True)
        thread.start()

        def stop_proxy(proxy=self.proxy):
            proxy.shutdown()
            proxy.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop_proxy)

    def connection(self, timeout=5):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        self.addCleanup(connection.close)
        return connection

    def request(self, method="POST", path="/v1/responses", body=None, headers=None):
        headers = dict(headers or {})
        if method == "POST":
            headers.setdefault("Content-Type", "application/json")
            if body is None:
                body = json.dumps({"model": "test-model", "input": []})
        connection = self.connection()
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response, response.read()

    def raw(self, data, timeout=5):
        """Send raw bytes; return the parsed response (body read) and the socket."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        self.addCleanup(sock.close)
        sock.sendall(data)
        response = http.client.HTTPResponse(sock, method="POST")
        response.begin()
        return response, response.read()

    def assert_proxy_error(self, response, body, status):
        self.assertEqual(response.status, status, body)
        self.assertEqual(response.getheader("Content-Type"), "application/json")
        self.assertEqual(json.loads(body)["error"]["type"], "proxy_error")


class MainStartupTests(unittest.TestCase):
    def test_main_replaces_credentials_and_preserves_multimodal_input(self):
        upstream = Upstream()
        self.addCleanup(upstream.stop)
        proxy_port = free_port()
        failure = []

        def start_proxy():
            try:
                gateway_proxy.main()
            except BaseException as error:
                failure.append(error)

        with tempfile.TemporaryDirectory() as directory:
            auth_path = Path(directory) / "auth.json"
            auth_path.write_text(json.dumps({"env": "DUMMY_PROXY_TEST_TOKEN"}))
            environment = {
                "GATEWAY_UPSTREAM_ORIGIN": f"http://127.0.0.1:{upstream.port}/v1",
                "GATEWAY_AUTH_CONFIG": str(auth_path),
                "GATEWAY_PROXY_PORT": str(proxy_port),
                "GATEWAY_PROXY_HOST": "127.0.0.1",
                "GATEWAY_ACCESS_LOG": "0",
                "DUMMY_PROXY_TEST_TOKEN": UPSTREAM_TOKEN,
            }
            with patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(io.StringIO()):
                threading.Thread(target=start_proxy, daemon=True).start()

                def listening():
                    if failure:
                        raise failure[0]
                    try:
                        with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.1):
                            return True
                    except OSError:
                        return False

                self.assertTrue(wait_for(listening), "Proxy did not start listening")
                connection = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
                payload = {
                    "model": "test-model",
                    "input": [
                        {"role": "developer", "content": [{"type": "input_text", "text": "test"}]},
                        {"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,TEST"}]},
                    ],
                }
                connection.request(
                    "POST",
                    "/v1/responses",
                    body=json.dumps(payload),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer dummy-client-token",
                        "ChatGPT-Account-ID": "dummy-account-id",
                    },
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"status": "ok"})
                connection.close()

        captured = upstream.requests[0]
        self.assertEqual(captured["path"], "/v1/responses")
        self.assertEqual(captured["headers"]["authorization"], f"Bearer {UPSTREAM_TOKEN}")
        self.assertNotIn("chatgpt-account-id", captured["headers"])
        parsed_body = json.loads(captured["body"])
        self.assertEqual(parsed_body["input"][0]["role"], "system")
        self.assertEqual(parsed_body["input"][1], payload["input"][1])

    def test_main_fails_fast_when_credential_helper_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            auth_path = Path(directory) / "auth.json"
            auth_path.write_text(json.dumps({"command": "/nonexistent/credential-helper"}))
            environment = {
                "GATEWAY_UPSTREAM_ORIGIN": "https://gateway.invalid",
                "GATEWAY_AUTH_CONFIG": str(auth_path),
                "GATEWAY_PROXY_PORT": "0",
            }
            with patch.dict(os.environ, environment, clear=True):
                with self.assertRaises(SystemExit) as raised:
                    gateway_proxy.main()
        self.assertIn("Credential helper could not be started", str(raised.exception.code))


class ForwardingTests(ProxyTestCase):
    def test_upstream_path_with_or_without_v1(self):
        for origin_path, expected in [
            ("", "/v1/responses"),
            ("/v1", "/v1/responses"),
            ("/v1/", "/v1/responses"),
            ("/base", "/base/v1/responses"),
            ("/base/v1", "/base/v1/responses"),
        ]:
            with self.subTest(origin_path=origin_path):
                self.start(origin="http://127.0.0.1:{port}" + origin_path)
                self.request()
                self.assertEqual(self.upstream.requests[-1]["path"], expected)

    def test_models_route_drops_query_string(self):
        self.start()
        response, _ = self.request("GET", "/v1/models?client_version=0.173.0")
        self.assertEqual(response.status, 200)
        self.assertEqual(self.upstream.requests[0]["method"], "GET")
        self.assertEqual(self.upstream.requests[0]["path"], "/v1/models")
        self.assertEqual(self.upstream.requests[0]["body"], b"")
        self.assertNotIn("content-length", self.upstream.requests[0]["headers"])

    def test_compact_route_is_forwarded_and_rewritten(self):
        self.start()
        body = json.dumps({"input": [{"role": "developer", "content": "x"}]})
        response, _ = self.request(path="/v1/responses/compact", body=body)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.upstream.requests[0]["path"], "/v1/responses/compact")
        self.assertEqual(json.loads(self.upstream.requests[0]["body"])["input"][0]["role"], "system")

    def test_request_headers_are_allowlisted(self):
        self.start()
        self.request(
            headers={
                "Authorization": "Bearer dummy-chatgpt-token",
                "ChatGPT-Account-ID": "dummy-account",
                "Cookie": "session=dummy",
                "Proxy-Authorization": "Basic dummy",
                "X-Forwarded-For": "203.0.113.7",
                "session_id": "dummy-session",
                "originator": "codex_cli_rs",
                "Accept-Encoding": "gzip, br",
                "Accept": "text/event-stream",
                "OpenAI-Beta": "responses=experimental",
                "User-Agent": "codex-test/1.0",
                "X-Request-Id": "req-123",
            }
        )
        headers = self.upstream.requests[0]["headers"]
        self.assertEqual(
            set(headers),
            {
                "host",
                "content-length",
                "content-type",
                "accept",
                "accept-encoding",
                "openai-beta",
                "user-agent",
                "x-request-id",
                "authorization",
            },
        )
        self.assertEqual(headers["authorization"], f"Bearer {UPSTREAM_TOKEN}")
        self.assertEqual(headers["accept-encoding"], "identity")
        self.assertEqual(headers["host"], f"127.0.0.1:{self.upstream.port}")
        self.assertEqual(self.upstream.requests[0]["header_names"].count("authorization"), 1)

    def test_chunked_request_body_is_forwarded_with_length(self):
        self.start()
        payload = b'{"input":[]}'
        request = (
            b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n5\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n"
            % (self.port, payload[:5], len(payload) - 5, payload[5:])
        )
        response, _ = self.raw(request)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"], payload)
        self.assertEqual(self.upstream.requests[0]["headers"]["content-length"], str(len(payload)))

    def test_compressed_body_is_forwarded_unchanged(self):
        self.start()
        body = gzip.compress(json.dumps({"input": [{"role": "developer", "content": "x"}]}).encode())
        response, _ = self.request(body=body, headers={"Content-Encoding": "gzip"})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.upstream.requests[0]["body"], body)
        self.assertEqual(self.upstream.requests[0]["headers"]["content-encoding"], "gzip")

    def test_rewrite_can_be_disabled(self):
        self.start(environment={"GATEWAY_DEVELOPER_TO_SYSTEM": "0"})
        body = json.dumps({"input": [{"role": "developer", "content": "x"}]})
        self.request(body=body)
        self.assertEqual(self.upstream.requests[0]["body"], body.encode())

    def test_unchanged_body_is_forwarded_byte_for_byte(self):
        self.start()
        body = '{ "input" : [ {"role": "user", "content": "caf\\u00e9"} ],  "x": 1.50 }'
        self.request(body=body)
        self.assertEqual(self.upstream.requests[0]["body"], body.encode())


class ResponseFramingTests(ProxyTestCase):
    def test_response_headers_are_stripped(self):
        def behaviour(handler):
            body = b"{}"
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Set-Cookie", "session=dummy")
            handler.send_header("Location", "http://elsewhere.invalid/x")
            handler.send_header("Access-Control-Allow-Origin", "*")
            handler.send_header("Access-Control-Allow-Credentials", "true")
            handler.send_header("Connection", "X-Hop")
            handler.send_header("X-Hop", "drop me")
            handler.send_header("Keep-Alive", "timeout=5")
            handler.send_header("X-Upstream-Request-Id", "keep me")
            handler.end_headers()
            handler.wfile.write(body)

        self.start(behaviour)
        response, body = self.request()
        names = [key.lower() for key, _ in response.getheaders()]
        self.assertEqual(body, b"{}")
        for dropped in ("set-cookie", "location", "access-control-allow-origin", "access-control-allow-credentials", "x-hop", "keep-alive", "transfer-encoding"):
            self.assertNotIn(dropped, names)
        self.assertEqual(response.getheader("X-Upstream-Request-Id"), "keep me")
        self.assertEqual(names.count("server"), 1)
        self.assertEqual(names.count("date"), 1)
        self.assertEqual(response.getheader("Server"), "codex-gateway-proxy")
        self.assertEqual(response.getheader("Content-Length"), "2")

    def test_content_length_is_passed_through(self):
        self.start()
        response, body = self.request()
        self.assertEqual(response.getheader("Content-Length"), str(len(body)))
        self.assertIsNone(response.getheader("Transfer-Encoding"))
        self.assertEqual(json.loads(body), {"status": "ok"})

    def test_no_body_statuses_have_no_framing_and_keep_alive_works(self):
        for status in (204, 304):
            with self.subTest(status=status):
                def behaviour(handler, status=status):
                    if handler.path == "/v1/models":
                        handler.send_response(status)
                        handler.send_header("ETag", '"abc"')
                        handler.end_headers()
                    else:
                        send_json(handler)

                self.start(behaviour)
                connection = self.connection()
                connection.request("GET", "/v1/models")
                response = connection.getresponse()
                self.assertEqual(response.status, status)
                self.assertEqual(response.read(), b"")
                self.assertIsNone(response.getheader("Transfer-Encoding"))
                self.assertIsNone(response.getheader("Content-Length"))
                self.assertEqual(response.getheader("ETag"), '"abc"')
                connection.request("POST", "/v1/responses", body="{}", headers={"Content-Type": "application/json"})
                second = connection.getresponse()
                self.assertEqual(second.status, 200)
                self.assertEqual(json.loads(second.read()), {"status": "ok"})

    def test_upstream_error_status_and_body_are_forwarded(self):
        self.start(lambda handler: send_json(handler, 429, {"error": {"message": "slow down"}}))
        response, body = self.request()
        self.assertEqual(response.status, 429)
        self.assertEqual(json.loads(body)["error"]["message"], "slow down")

    def test_sse_events_are_flushed_one_by_one(self):
        first_seen = threading.Event()

        def behaviour(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for index, event in enumerate((b"data: one\n\n", b"data: two\n\n")):
                handler.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
                handler.wfile.flush()
                if index == 0 and not first_seen.wait(5):
                    return
            handler.wfile.write(b"0\r\n\r\n")

        self.start(behaviour)
        connection = self.connection()
        connection.request("POST", "/v1/responses", body="{}", headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
        # The second event is only sent after the first arrived through the proxy.
        self.assertEqual(response.read1(), b"data: one\n\n")
        first_seen.set()
        self.assertEqual(response.read(), b"data: two\n\n")

    def test_sse_with_content_length_is_still_streamed_chunked(self):
        def behaviour(handler):
            body = b"data: one\n\n"
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        self.start(behaviour)
        response, body = self.request()
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(body, b"data: one\n\n")

    def test_body_until_close_is_streamed_chunked(self):
        def behaviour(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(b'{"streamed": true}')
            handler.close_connection = True

        self.start(behaviour)
        response, body = self.request()
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        self.assertEqual(json.loads(body), {"streamed": True})

    def test_mid_stream_failure_closes_without_final_chunk(self):
        def behaviour(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            event = b"data: partial\n\n"
            handler.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
            handler.wfile.flush()
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)

        self.start(behaviour)
        lines = []
        with patch.object(gateway_proxy, "log", lines.append):
            connection = self.connection()
            connection.request("POST", "/v1/responses", body="{}", headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            with self.assertRaises(http.client.IncompleteRead) as raised:
                response.read()
            self.assertEqual(raised.exception.partial, b"data: partial\n\n")
            self.assertTrue(wait_for(lambda: any("failed after" in line for line in lines)))
        failure_lines = [line for line in lines if "failed after" in line]
        self.assertEqual(len(failure_lines), 1)
        self.assertIn("/v1/responses", failure_lines[0])
        self.assertNotIn(UPSTREAM_TOKEN, failure_lines[0])

    def test_short_content_length_body_closes_client_connection(self):
        def behaviour(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b'{"short"')
            handler.wfile.flush()
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)

        self.start(behaviour)
        with patch.object(gateway_proxy, "log", lambda line: None):
            connection = self.connection()
            connection.request("POST", "/v1/responses", body="{}", headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.getheader("Content-Length"), "100")
            with self.assertRaises(http.client.IncompleteRead):
                response.read()


class UpstreamFailureTests(ProxyTestCase):
    def assert_bad_gateway(self):
        response, body = self.request()
        self.assert_proxy_error(response, body, 502)
        self.assertIn("upstream request failed", json.loads(body)["error"]["message"])
        self.assertNotIn(UPSTREAM_TOKEN, body.decode())

    def test_connection_refused(self):
        self.start(origin=f"http://127.0.0.1:{free_port()}")
        with patch.object(gateway_proxy, "log", lambda line: None):
            self.assert_bad_gateway()

    def test_upstream_closes_without_response(self):
        def behaviour(handler):
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)

        self.start(behaviour)
        with patch.object(gateway_proxy, "log", lambda line: None):
            self.assert_bad_gateway()

    def test_upstream_sends_garbage_status_line(self):
        def behaviour(handler):
            handler.wfile.write(b"NOT-HTTP garbage\r\n\r\n")
            handler.close_connection = True

        self.start(behaviour)
        with patch.object(gateway_proxy, "log", lambda line: None):
            self.assert_bad_gateway()

    def test_tls_handshake_failure(self):
        self.start(origin="https://127.0.0.1:{port}")
        with patch.object(gateway_proxy, "log", lambda line: None):
            self.assert_bad_gateway()

    def test_upstream_read_timeout(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def behaviour(handler):
            release.wait(5)
            handler.close_connection = True

        self.start(behaviour, environment={"GATEWAY_READ_TIMEOUT": "0.3"})
        with patch.object(gateway_proxy, "log", lambda line: None):
            self.assert_bad_gateway()


class CredentialRefreshTests(ProxyTestCase):
    @staticmethod
    def accept_only(token):
        def behaviour(handler):
            if handler.headers.get("Authorization") == f"Bearer {token}":
                send_json(handler)
            else:
                send_json(handler, 401, {"error": {"message": "bad token"}})

        return behaviour

    def test_401_reloads_credential_and_retries_once(self):
        self.start(self.accept_only("rotated-token"))
        self.token_path.write_text("rotated-token\n")
        response, body = self.request()
        self.assertEqual(response.status, 200, body)
        authorizations = [request["headers"]["authorization"] for request in self.upstream.requests]
        self.assertEqual(authorizations, [f"Bearer {UPSTREAM_TOKEN}", "Bearer rotated-token"])
        self.assertEqual(self.upstream.requests[0]["body"], self.upstream.requests[1]["body"])
        # The refreshed credential is cached for the next request.
        self.request()
        self.assertEqual(self.upstream.requests[-1]["headers"]["authorization"], "Bearer rotated-token")
        self.assertEqual(len(self.upstream.requests), 3)

    def assert_rejected_credential(self, response, body):
        # Never 401 to Codex: it would refresh the user's ChatGPT token and hide the cause.
        self.assert_proxy_error(response, body, 502)
        self.assertIn("rejected the gateway credential", json.loads(body)["error"]["message"])

    def test_401_with_unchanged_credential_becomes_502(self):
        self.start(self.accept_only("other-token"))
        with patch.object(gateway_proxy, "log", lambda line: None):
            response, body = self.request()
        self.assert_rejected_credential(response, body)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_401_retry_happens_only_once(self):
        self.start(self.accept_only("never"))
        self.token_path.write_text("rotated-token\n")
        with patch.object(gateway_proxy, "log", lambda line: None):
            response, body = self.request()
        self.assert_rejected_credential(response, body)
        self.assertEqual(len(self.upstream.requests), 2)

    def test_401_on_models_route_becomes_502(self):
        self.start(self.accept_only("other-token"))
        with patch.object(gateway_proxy, "log", lambda line: None):
            response, body = self.request("GET", "/v1/models")
        self.assert_rejected_credential(response, body)

    def test_unencodable_credential_is_502_without_leaking_it(self):
        self.start()
        self.settings.credentials.value = "Bearer dummy-tok\u2603en-abc"
        lines = []
        with patch.object(gateway_proxy, "log", lines.append):
            response, body = self.request()
        self.assert_proxy_error(response, body, 502)
        self.assertNotIn("\u2603".encode(), body)
        self.assertNotIn(b"position", body)
        self.assertNotIn("\u2603", "".join(lines))

    def test_unexpected_exception_is_json_500(self):
        self.start()
        lines = []
        with patch.object(gateway_proxy.Proxy, "forward", side_effect=OverflowError("dummy-secret")), patch.object(
            gateway_proxy, "log", lines.append
        ):
            response, body = self.request()
        self.assert_proxy_error(response, body, 500)
        self.assertNotIn(b"dummy-secret", body)
        self.assertTrue(any("OverflowError" in line for line in lines))
        self.assertNotIn("dummy-secret", "".join(lines))

    def test_expired_credential_failure_returns_502_without_secrets(self):
        self.start(environment={"GATEWAY_AUTH_TTL_SECONDS": "0"})
        self.token_path.unlink()
        lines = []
        with patch.object(gateway_proxy, "log", lines.append):
            response, body = self.request()
        self.assert_proxy_error(response, body, 502)
        self.assertEqual(self.upstream.requests, [])
        self.assertTrue(any("credential helper failed" in line for line in lines))


class AccessLogTests(ProxyTestCase):
    def test_access_log_has_method_path_status_only(self):
        self.start(environment={"GATEWAY_ACCESS_LOG": "1"})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.request(headers={"Authorization": "Bearer client-secret", "X-Request-Id": "req-secret"})
            self.request("GET", "/v1/../models")
            self.assertTrue(wait_for(lambda: stderr.getvalue().count("\n") >= 2))
        lines = stderr.getvalue().splitlines()
        self.assertRegex(lines[0], r"^gateway proxy: POST /v1/responses 200 \d+ms$")
        self.assertRegex(lines[1], r"^gateway proxy: GET - 400 \d+ms$")
        for secret in ("client-secret", "req-secret", UPSTREAM_TOKEN, "test-model"):
            self.assertNotIn(secret, stderr.getvalue())

    def test_access_log_can_be_disabled(self):
        self.start(environment={"GATEWAY_ACCESS_LOG": "0"})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.request()
            time.sleep(0.1)
        self.assertEqual(stderr.getvalue(), "")


@unittest.skipUnless(ipv6_loopback_available(), "IPv6 loopback is not available")
class IPv6Tests(ProxyTestCase):
    def test_binds_ipv6_loopback(self):
        self.start(host="::1")
        self.assertEqual(self.proxy.address_family, socket.AF_INET6)
        self.assertEqual(gateway_proxy.listen_url(self.proxy), f"http://[::1]:{self.port}")
        connection = http.client.HTTPConnection("::1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/responses", body="{}", headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200, response.read())
        self.assertEqual(self.upstream.requests[0]["headers"]["authorization"], f"Bearer {UPSTREAM_TOKEN}")


if __name__ == "__main__":
    unittest.main()
