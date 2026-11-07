import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from src import gateway_proxy


class CredentialTests(unittest.TestCase):
    def test_command_credential_stays_out_of_returned_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.json"
            settings = {
                "command": sys.executable,
                "args": ["-c", "print('dummy-upstream-secret')"],
            }
            path.write_text(json.dumps(settings))
            self.assertEqual(
                gateway_proxy.load_upstream_authorization(path),
                "Bearer dummy-upstream-secret",
            )

    def test_environment_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.json"
            path.write_text(json.dumps({"env": "DUMMY_GATEWAY_TOKEN"}))
            with patch.dict(os.environ, {"DUMMY_GATEWAY_TOKEN": "dummy-secret"}):
                self.assertEqual(gateway_proxy.load_upstream_authorization(path), "Bearer dummy-secret")

    def test_invalid_authentication_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.json"
            path.write_text(json.dumps({"env": "A", "command": "/bin/ignore"}))
            with self.assertRaises(ValueError):
                gateway_proxy.load_upstream_authorization(path)


class HeaderAndPayloadTests(unittest.TestCase):
    def test_client_credentials_are_replaced(self):
        headers = gateway_proxy.upstream_headers(
            {
                "Authorization": "Bearer dummy-chatgpt-credential",
                "ChatGPT-Account-ID": "dummy-account",
                "Content-Type": "application/json",
            },
            "Bearer dummy-gateway-credential",
        )
        self.assertEqual(
            headers,
            {"Content-Type": "application/json", "Authorization": "Bearer dummy-gateway-credential"},
        )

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

    def test_non_json_body_is_preserved(self):
        self.assertEqual(gateway_proxy.role_compatible_body(b"plain text"), b"plain text")


class UpstreamTests(unittest.TestCase):
    def test_remote_plain_http_is_rejected(self):
        with patch.dict(os.environ, {"GATEWAY_UPSTREAM_ORIGIN": "http://example.com"}):
            with self.assertRaises(ValueError):
                gateway_proxy.upstream_settings()

    def test_https_upstream_prefix_is_retained(self):
        with patch.dict(os.environ, {"GATEWAY_UPSTREAM_ORIGIN": "https://example.com/private"}):
            origin, _ = gateway_proxy.upstream_settings()
            self.assertEqual(origin.path, "/private")


if __name__ == "__main__":
    unittest.main()
