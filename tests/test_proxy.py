import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from src import gateway_proxy


def parse_headers(text):
    return http.client.parse_headers(io.BytesIO(text.encode("latin-1") + b"\r\n"))


class CredentialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "auth.json"

    def write(self, settings):
        self.path.write_text(json.dumps(settings) if not isinstance(settings, str) else settings)
        return self.path

    def helper(self, code, **extra):
        return self.write({"command": sys.executable, "args": ["-c", code], **extra})

    def assert_credential_error(self, message_part, secret="dummy-upstream-secret"):
        with self.assertRaises(RuntimeError) as raised:
            gateway_proxy.load_upstream_authorization(self.path)
        self.assertIsInstance(raised.exception, gateway_proxy.CredentialError)
        self.assertIn(message_part, str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        return raised.exception

    def test_command_credential(self):
        self.helper("print('dummy-upstream-secret')")
        self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-upstream-secret")

    def test_existing_bearer_prefix_is_normalised(self):
        for output in ("Bearer dummy-token", "bearer   dummy-token", "  BEARER dummy-token  "):
            with self.subTest(output=output):
                self.helper(f"print({output!r})")
                self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-token")

    def test_environment_credential(self):
        self.write({"env": "DUMMY_GATEWAY_TOKEN"})
        with patch.dict(os.environ, {"DUMMY_GATEWAY_TOKEN": "dummy-secret"}):
            self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-secret")
        with patch.dict(os.environ, {}, clear=True):
            self.assert_credential_error("empty credential")

    def test_invalid_configuration(self):
        for settings, message in [
            ({"env": "A", "command": "/bin/echo"}, "exactly one of env or command"),
            ({}, "exactly one of env or command"),
            ([], "exactly one of env or command"),
            ({"env": 5}, "variable name"),
            ({"command": ["/bin/echo"]}, "must be a string"),
            ({"command": "/bin/echo", "args": "x"}, "must be a list"),
            ({"command": "/bin/echo", "args": [1]}, "only strings"),
            ("{not json", "not valid JSON"),
        ]:
            with self.subTest(settings=settings):
                self.write(settings)
                self.assert_credential_error(message)

    def test_missing_config_file(self):
        self.assert_credential_error("Cannot read credential config")

    def test_helper_timeout(self):
        self.helper("import time; print('dummy-upstream-secret', flush=True); time.sleep(10)", timeout_ms=300)
        self.assert_credential_error("timed out")

    def test_missing_helper_binary(self):
        self.write({"command": str(self.directory / "missing-helper"), "args": ["dummy-upstream-secret"]})
        error = self.assert_credential_error("could not be started")
        self.assertNotIn(str(self.directory), str(error))

    def test_helper_non_zero_exit_hides_output(self):
        self.helper(
            "import sys; print('dummy-upstream-secret'); "
            "print('dummy-upstream-secret', file=sys.stderr); sys.exit(3)"
        )
        self.assert_credential_error("exit code 3")

    def test_bad_timeout_values(self):
        for timeout in ("5000", True, None, -1, 0, 10**9, [5]):
            with self.subTest(timeout=timeout):
                self.helper("print('dummy-upstream-secret')", timeout_ms=timeout)
                self.assert_credential_error("timeout_ms")

    def test_float_timeout_is_accepted(self):
        self.helper("print('dummy-token')", timeout_ms=5000.5)
        self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-token")

    def test_unusable_helper_output(self):
        for code, message in [
            ("print('')", "empty credential"),
            ("print('   ')", "empty credential"),
            ("print('Bearer')", "empty credential"),
            ("print('Bearer   ')", "empty credential"),
            ("print('dummy-upstream-secret'); print('second-line')", "single line"),
            ("print('dummy-upstream-secret\\r\\nx')", "single line"),
            ("print('dummy-upstream\\x00secret')", "control characters"),
            ("print('dummy-tok\\u2603en-abc')", "printable ASCII"),
            ("print('dummy-tok\\u2019en')", "printable ASCII"),
            ("print('dummy-caf\\xe9')", "printable ASCII"),
            ("print('dummy token')", "printable ASCII"),
            ("import sys; sys.stdout.buffer.write(b'\\xff\\xfe')", "not UTF-8"),
        ]:
            with self.subTest(code=code):
                self.helper(code)
                self.assert_credential_error(message)

    def test_helper_cwd_is_honoured(self):
        working = self.directory / "secrets"
        working.mkdir()
        (working / "token").write_text("dummy-cwd-token\n")
        self.write({"command": "/bin/cat", "args": ["token"], "cwd": str(working), "refresh_interval_ms": 60000})
        self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-cwd-token")

    def test_bad_helper_cwd(self):
        for cwd in ("relative/dir", str(self.directory / "missing"), "", 5, ["/"]):
            with self.subTest(cwd=cwd):
                self.helper("print('dummy-upstream-secret')", cwd=cwd)
                self.assert_credential_error("cwd must be an absolute directory")

    def test_helper_does_not_inherit_stdin(self):
        self.helper("import sys; print('dummy-token' if sys.stdin.read() == '' else 'stdin-open')")
        self.assertEqual(gateway_proxy.load_upstream_authorization(self.path), "Bearer dummy-token")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class CredentialCacheTests(unittest.TestCase):
    def make(self, ttl, values):
        clock = FakeClock()
        credentials = gateway_proxy.Credentials(Path("unused.json"), ttl, clock)
        loader = patch.object(gateway_proxy, "load_upstream_authorization", side_effect=values)
        mock = loader.start()
        self.addCleanup(loader.stop)
        return credentials, clock, mock

    def test_credential_is_cached_for_ttl(self):
        credentials, clock, loader = self.make(300, ["Bearer one", "Bearer two"])
        self.assertEqual(credentials.get(), "Bearer one")
        clock.now += 299
        self.assertEqual(credentials.get(), "Bearer one")
        self.assertEqual(loader.call_count, 1)
        clock.now += 1
        self.assertEqual(credentials.get(), "Bearer two")
        self.assertEqual(loader.call_count, 2)

    def test_zero_ttl_reloads_every_time(self):
        credentials, _, loader = self.make(0, ["Bearer one", "Bearer two"])
        self.assertEqual(credentials.get(), "Bearer one")
        self.assertEqual(credentials.get(), "Bearer two")

    def test_refresh_reloads_only_the_rejected_value(self):
        credentials, _, loader = self.make(300, ["Bearer one", "Bearer two"])
        credentials.get()
        self.assertEqual(credentials.refresh("Bearer one"), "Bearer two")
        # A second request that was rejected with the old value reuses the new one.
        self.assertEqual(credentials.refresh("Bearer one"), "Bearer two")
        self.assertEqual(loader.call_count, 2)

    def test_failed_reload_is_not_cached(self):
        credentials, clock, loader = self.make(
            300, ["Bearer one", gateway_proxy.CredentialError("Credential helper failed"), "Bearer two"]
        )
        credentials.get()
        clock.now += 300
        with self.assertRaises(gateway_proxy.CredentialError):
            credentials.get()
        self.assertEqual(credentials.get(), "Bearer two")


class RouteTests(unittest.TestCase):
    def test_allowed_routes(self):
        self.assertEqual(gateway_proxy.client_route("POST", "/v1/responses"), "/v1/responses")
        self.assertEqual(gateway_proxy.client_route("POST", "/v1/responses/compact"), "/v1/responses/compact")
        self.assertEqual(gateway_proxy.client_route("GET", "/v1/models"), "/v1/models")
        self.assertEqual(gateway_proxy.client_route("GET", "/v1/models?client_version=0.173.0"), "/v1/models")

    def test_unknown_routes_are_404(self):
        for method, target in [
            ("GET", "/v1/responses"),
            ("POST", "/v1/models"),
            ("POST", "/v1/chat/completions"),
            ("POST", "/responses"),
            ("POST", "/v1/responses/"),
            ("POST", "/V1/responses"),
            ("GET", "/v1/models/extra"),
            ("POST", "/v1/responses%00"),
        ]:
            with self.subTest(target=target):
                with self.assertRaises(gateway_proxy.RequestError) as raised:
                    gateway_proxy.client_route(method, target)
                self.assertEqual(raised.exception.status, 404)

    def test_suspicious_targets_are_400(self):
        for target in [
            "/v1/responses/../models",
            "/v1/../v1/responses",
            "//v1/responses",
            "/v1//responses",
            "/v1/%2e%2e/responses",
            "/v1/%2E%2E/responses",
            "/v1%2fresponses",
            "/v1%2Fresponses",
            "/v1\\responses",
            "/v1%5cresponses",
            "http://127.0.0.1:18100/v1/responses",
            "127.0.0.1:18100",
            "*",
            "",
        ]:
            with self.subTest(target=target):
                with self.assertRaises(gateway_proxy.RequestError) as raised:
                    gateway_proxy.client_route("POST", target)
                self.assertEqual(raised.exception.status, 400)

    def test_host_header_check(self):
        for value in ("127.0.0.1:18100", "localhost:18100", "LOCALHOST:18100", "[::1]:18100"):
            self.assertTrue(gateway_proxy.host_allowed(value, 18100), value)
        for value in (None, "", "127.0.0.1", "127.0.0.1:18101", "evil.example:18100", "[::1]", "127.0.0.2:18100", "localhost.:18100"):
            self.assertFalse(gateway_proxy.host_allowed(value, 18100), value)
        self.assertTrue(gateway_proxy.host_allowed("localhost", 80))


class HeaderTests(unittest.TestCase):
    def test_request_headers_are_allowlisted(self):
        headers = gateway_proxy.upstream_headers(
            {
                "Authorization": "Bearer dummy-chatgpt-credential",
                "ChatGPT-Account-ID": "dummy-account",
                "content-type": "application/json",
                "Cookie": "a=b",
                "Proxy-Authorization": "Basic x",
                "X-Forwarded-For": "203.0.113.1",
                "Forwarded": "for=203.0.113.1",
                "session_id": "dummy",
                "originator": "codex",
                "X-Gateway-Client-Key": "dummy-client-key",
                "Accept-Encoding": "gzip",
                "Accept": "text/event-stream",
                "openai-beta": "responses=experimental",
                "User-Agent": "codex/1",
                "x-request-id": "req-1",
                "Connection": "keep-alive",
                "Host": "127.0.0.1:18100",
            },
            "Bearer dummy-gateway-credential",
        )
        self.assertEqual(
            headers,
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "OpenAI-Beta": "responses=experimental",
                "User-Agent": "codex/1",
                "X-Request-Id": "req-1",
                "Accept-Encoding": "identity",
                "Authorization": "Bearer dummy-gateway-credential",
            },
        )

    def test_repeated_and_folded_headers_are_joined(self):
        message = parse_headers("Accept: a\r\nAccept: b\r\nUser-Agent: one\r\n two\r\n")
        headers = gateway_proxy.upstream_headers(message, "Bearer x")
        self.assertEqual(headers["Accept"], "a, b")
        self.assertEqual(headers["User-Agent"], "one two")

    def test_response_headers_are_filtered(self):
        kept = gateway_proxy.response_headers(
            [
                ("Content-Type", "text/event-stream"),
                ("Content-Length", "10"),
                ("Transfer-Encoding", "chunked"),
                ("Connection", "keep-alive, X-Hop"),
                ("X-Hop", "1"),
                ("Keep-Alive", "timeout=5"),
                ("Proxy-Authenticate", "Basic"),
                ("Trailer", "X-Checksum"),
                ("Upgrade", "h2c"),
                ("Set-Cookie", "a=b"),
                ("Access-Control-Allow-Origin", "*"),
                ("access-control-expose-headers", "x"),
                ("Server", "upstream"),
                ("Date", "Thu, 01 Jan 1970 00:00:00 GMT"),
                ("Content-Encoding", "gzip"),
                ("X-Request-Id", "req-1"),
                ("OpenAI-Processing-Ms", "12"),
            ]
        )
        self.assertEqual(
            kept,
            [
                ("Content-Type", "text/event-stream"),
                ("Content-Encoding", "gzip"),
                ("X-Request-Id", "req-1"),
                ("OpenAI-Processing-Ms", "12"),
            ],
        )


class RewriteTests(unittest.TestCase):
    def test_developer_role_conversion_preserves_image_input(self):
        payload = {
            "model": "test-model",
            "input": [
                {"role": "developer", "content": [{"type": "input_text", "text": "instructions"}]},
                {"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,TEST"}]},
            ],
        }
        converted = json.loads(gateway_proxy.role_compatible_body(json.dumps(payload).encode()))
        self.assertEqual(converted["input"][0]["role"], "system")
        self.assertEqual(converted["input"][1], payload["input"][1])

    def test_unchanged_bodies_are_returned_as_is(self):
        for body in [
            b"plain text",
            b"",
            b"[1, 2]",
            b'"developer"',
            b"42",
            b"null",
            b'{"input": "developer"}',
            b'{"input": {"role": "developer"}}',
            b'{"input": null}',
            b'{"messages": [{"role": "developer"}]}',
            b'{"input": [1, "x", null, [{"role": "developer"}]]}',
            b'{ "input" : [ {"role": "user"} ] ,"x": 1.50 }',
            b'{"input": [{"role": "developer"}',
            b"\xff\xfe\x00",
            b"[" * 100000,
        ]:
            with self.subTest(body=body[:40]):
                self.assertIs(gateway_proxy.role_compatible_body(body), body)

    def test_only_top_level_items_are_rewritten(self):
        body = json.dumps({"input": [{"role": "user", "content": [{"role": "developer"}]}]}).encode()
        self.assertIs(gateway_proxy.role_compatible_body(body), body)

    def test_non_ascii_is_kept_as_utf8_and_compact(self):
        body = json.dumps({"input": [{"role": "developer", "content": "zażółć 🙂"}]}).encode()
        converted = gateway_proxy.role_compatible_body(body)
        self.assertEqual(converted, '{"input":[{"role":"system","content":"zażółć 🙂"}]}'.encode())

    def test_lone_surrogate_does_not_raise(self):
        body = b'{"input": [{"role": "developer", "content": "\\ud800"}]}'
        converted = gateway_proxy.role_compatible_body(body)
        self.assertEqual(json.loads(converted)["input"][0], {"role": "system", "content": "\ud800"})

    def test_hosted_tools_are_stripped_and_function_tools_kept(self):
        payload = {
            "input": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "function", "name": "shell", "parameters": {}},
                {"type": "web_search", "external_web_access": False},
                {"type": "web_search_preview"},
                {"type": "custom", "name": "apply_patch"},
                {"type": "namespace", "name": "ns"},
                {"type": "image_generation"},
                {"type": "mcp", "server_label": "x"},
            ],
            "tool_choice": {"type": "web_search"},
        }
        converted = json.loads(gateway_proxy.role_compatible_body(json.dumps(payload).encode(), True, True))
        self.assertEqual([tool["type"] for tool in converted["tools"]], ["function", "custom", "namespace"])
        self.assertEqual(converted["tool_choice"], "auto")
        self.assertEqual(converted["input"], payload["input"])

    def test_hosted_tool_stripping_is_opt_in_per_call_and_unchanged_bodies_are_identical(self):
        with_hosted = json.dumps({"tools": [{"type": "web_search"}]}).encode()
        self.assertIs(gateway_proxy.role_compatible_body(with_hosted), with_hosted)
        only_functions = json.dumps({"tools": [{"type": "function", "name": "f"}], "tool_choice": "auto"}).encode()
        self.assertIs(gateway_proxy.role_compatible_body(only_functions, True, True), only_functions)
        for body in (b'{"tools": "web_search"}', b'{"tools": [1, null, "web_search"]}', b"[1]"):
            with self.subTest(body=body):
                self.assertIs(gateway_proxy.role_compatible_body(body, False, True), body)

    def test_strip_hosted_tools_setting_defaults_on_and_can_be_disabled(self):
        base = {"GATEWAY_UPSTREAM_ORIGIN": "https://router.example.com", "GATEWAY_AUTH_CONFIG": "/nonexistent"}
        self.assertTrue(gateway_proxy.load_settings(dict(base)).strip_hosted_tools)
        self.assertFalse(gateway_proxy.load_settings({**base, "GATEWAY_STRIP_HOSTED_TOOLS": "0"}).strip_hosted_tools)


class BodyTests(unittest.TestCase):
    def read(self, headers, data, limit=1000):
        return gateway_proxy.read_body(io.BytesIO(data), parse_headers(headers), limit)

    def assert_status(self, status, headers, data, limit=1000):
        with self.assertRaises(gateway_proxy.RequestError) as raised:
            self.read(headers, data, limit)
        self.assertEqual(raised.exception.status, status)

    def test_content_length(self):
        self.assertEqual(self.read("Content-Length: 5\r\n", b"hello extra"), b"hello")
        self.assertEqual(self.read("", b"ignored"), b"")
        self.assertEqual(self.read("Content-Length: 0\r\n", b""), b"")

    def test_chunked_with_extensions_and_trailers(self):
        data = b"5;ext=1\r\nhello\r\n6\r\n world\r\n0\r\nX-Trailer: 1\r\n\r\n"
        self.assertEqual(self.read("Transfer-Encoding: chunked\r\n", data), b"hello world")
        self.assertEqual(self.read("Transfer-Encoding: Chunked\r\n", b"0\r\n\r\n"), b"")

    def test_malformed_framing_is_400(self):
        for headers, data in [
            ("Content-Length: 5\r\n", b"abc"),
            ("Content-Length: +5\r\n", b"hello"),
            ("Content-Length: 5\r\nContent-Length: 5\r\n", b"hello"),
            ("Content-Length: five\r\n", b"hello"),
            ("Content-Length: \u00b2\r\n", b"hello"),
            ("Transfer-Encoding: chunked\r\nContent-Length: 5\r\n", b"5\r\nhello\r\n0\r\n\r\n"),
            ("Transfer-Encoding: gzip\r\n", b""),
            ("Transfer-Encoding: gzip, chunked\r\n", b""),
            ("Transfer-Encoding: chunked\r\n", b"zz\r\nhello\r\n0\r\n\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"\r\nhello\r\n0\r\n\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"-5\r\nhello\r\n0\r\n\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"5\r\nhelloXX0\r\n\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"5\r\nhel"),
            ("Transfer-Encoding: chunked\r\n", b"5\r\nhello\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"0\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"5" * 5000 + b"\r\n"),
            ("Transfer-Encoding: chunked\r\n", b"0\r\n" + b"X: 1\r\n" * 100 + b"\r\n"),
        ]:
            with self.subTest(headers=headers, data=data[:30]):
                self.assert_status(400, headers, data)

    def test_size_limit_is_413(self):
        self.assert_status(413, "Content-Length: 11\r\n", b"hello world", limit=10)
        self.assert_status(413, "Transfer-Encoding: chunked\r\n", b"6\r\nhello \r\n5\r\nworld\r\n0\r\n\r\n", limit=10)
        self.assert_status(413, "Transfer-Encoding: chunked\r\n", b"f" * 40 + b"\r\n", limit=10)
        self.assertEqual(self.read("Content-Length: 10\r\n", b"0123456789", limit=10), b"0123456789")


class SettingsTests(unittest.TestCase):
    base = {"GATEWAY_UPSTREAM_ORIGIN": "https://gateway.example.com/v1"}

    def test_defaults(self):
        settings = gateway_proxy.load_settings(dict(self.base))
        self.assertEqual(settings.upstream_prefix, "")
        self.assertIs(settings.connection_class, http.client.HTTPSConnection)
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 18100)
        self.assertEqual(settings.read_timeout, 900)
        self.assertEqual(settings.client_timeout, 120)
        self.assertEqual(settings.max_body_bytes, 268435456)
        self.assertEqual(settings.credentials.ttl, 300)
        self.assertEqual(settings.credentials.path, Path.home() / ".codex" / "gateway-upstream-auth.json")
        self.assertIsNone(settings.client_key)
        self.assertTrue(settings.developer_to_system)
        self.assertTrue(settings.access_log)

    def test_overrides(self):
        settings = gateway_proxy.load_settings(
            {
                **self.base,
                "GATEWAY_PROXY_HOST": "::1",
                "GATEWAY_PROXY_PORT": "18200",
                "GATEWAY_READ_TIMEOUT": "30",
                "GATEWAY_CLIENT_TIMEOUT": "5.5",
                "GATEWAY_MAX_BODY_BYTES": "1024",
                "GATEWAY_AUTH_TTL_SECONDS": "0",
                "GATEWAY_AUTH_CONFIG": "/absolute/path/auth.json",
                "GATEWAY_DEVELOPER_TO_SYSTEM": "0",
                "GATEWAY_ACCESS_LOG": "false",
            }
        )
        self.assertEqual((settings.host, settings.port), ("::1", 18200))
        self.assertEqual((settings.read_timeout, settings.client_timeout), (30, 5.5))
        self.assertEqual(settings.max_body_bytes, 1024)
        self.assertEqual(settings.credentials.ttl, 0)
        self.assertEqual(settings.credentials.path, Path("/absolute/path/auth.json"))
        self.assertFalse(settings.developer_to_system)
        self.assertFalse(settings.access_log)

    def test_invalid_values(self):
        for name, value in [
            ("GATEWAY_PROXY_HOST", "0.0.0.0"),
            ("GATEWAY_PROXY_HOST", "192.168.1.2"),
            ("GATEWAY_PROXY_PORT", "70000"),
            ("GATEWAY_PROXY_PORT", "http"),
            ("GATEWAY_READ_TIMEOUT", "0"),
            ("GATEWAY_CLIENT_TIMEOUT", "-1"),
            ("GATEWAY_MAX_BODY_BYTES", "0"),
            ("GATEWAY_MAX_BODY_BYTES", "1.5"),
            ("GATEWAY_AUTH_TTL_SECONDS", "-1"),
            ("GATEWAY_AUTH_TTL_SECONDS", "nan"),
            ("GATEWAY_AUTH_TTL_SECONDS", "inf"),
            ("GATEWAY_READ_TIMEOUT", "inf"),
            ("GATEWAY_READ_TIMEOUT", "nan"),
            ("GATEWAY_READ_TIMEOUT", "1e400"),
            ("GATEWAY_READ_TIMEOUT", "1e300"),
            ("GATEWAY_CLIENT_TIMEOUT", "inf"),
            ("GATEWAY_CLIENT_TIMEOUT", "-inf"),
            ("GATEWAY_CLIENT_TIMEOUT", "NaN"),
            ("GATEWAY_CLIENT_TIMEOUT", "86401"),
            ("GATEWAY_DEVELOPER_TO_SYSTEM", "maybe"),
            ("GATEWAY_UPSTREAM_ORIGIN", ""),
            ("GATEWAY_UPSTREAM_ORIGIN", "ftp://gateway.example.com"),
            ("GATEWAY_UPSTREAM_ORIGIN", "https://user:pass@gateway.example.com"),
            ("GATEWAY_UPSTREAM_ORIGIN", "https://gateway.example.com/v1?x=1"),
            ("GATEWAY_UPSTREAM_ORIGIN", "https://gateway.example.com:99999"),
            ("GATEWAY_UPSTREAM_ORIGIN", "http://gateway.example.com"),
        ]:
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError):
                    gateway_proxy.load_settings({**self.base, name: value})

    def test_upstream_prefix(self):
        for origin, prefix in [
            ("https://gateway.example.com", ""),
            ("https://gateway.example.com/", ""),
            ("https://gateway.example.com/v1", ""),
            ("https://gateway.example.com/v1/", ""),
            ("https://gateway.example.com/private", "/private"),
            ("https://gateway.example.com/private/v1", "/private"),
            ("https://gateway.example.com/v10", "/v10"),
        ]:
            with self.subTest(origin=origin):
                parsed, _ = gateway_proxy.upstream_settings(origin)
                self.assertEqual(gateway_proxy.upstream_prefix(parsed), prefix)

    def test_loopback_plain_http_is_allowed(self):
        for origin in ("http://127.0.0.1:8000", "http://localhost:8000/v1", "http://[::1]:8000"):
            _, connection_class = gateway_proxy.upstream_settings(origin)
            self.assertIs(connection_class, http.client.HTTPConnection)


class ClientKeyFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "client.key"

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        os.chmod(self.path, mode)

    def test_valid_key_file(self):
        self.write("0123456789abcdef0123\n")
        self.assertEqual(gateway_proxy.load_client_key(self.path), "0123456789abcdef0123")
        settings = gateway_proxy.load_settings(
            {"GATEWAY_UPSTREAM_ORIGIN": "https://gateway.example.com", "GATEWAY_CLIENT_KEY_FILE": str(self.path)}
        )
        self.assertEqual(settings.client_key, "0123456789abcdef0123")

    def test_invalid_key_files(self):
        for text, mode, message in [
            ("0123456789abcdef0123\n", 0o644, "chmod 600"),
            ("0123456789abcdef0123\n", 0o640, "chmod 600"),
            ("0123456789abcdef0123\nsecond-line-value\n", 0o600, "exactly one line"),
            ("\n", 0o600, "exactly one line"),
            ("short\n", 0o600, "at least 16"),
            ("0123456789 abcdef0123\n", 0o600, "at least 16"),
        ]:
            with self.subTest(text=text, mode=oct(mode)):
                self.write(text, mode)
                with self.assertRaises(ValueError) as raised:
                    gateway_proxy.load_client_key(self.path)
                self.assertIn(message, str(raised.exception))
                self.assertNotIn("0123456789abcdef0123", str(raised.exception))

    def test_missing_key_file(self):
        with self.assertRaises(ValueError):
            gateway_proxy.load_client_key(self.path)
        with self.assertRaises(ValueError):
            gateway_proxy.load_client_key(self.path.parent)


if __name__ == "__main__":
    unittest.main()
