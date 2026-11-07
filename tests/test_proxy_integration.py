import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

from src import gateway_proxy


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_until_listening(port, failure):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if failure:
            raise failure[0]
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.02)
    raise AssertionError("Proxy did not start listening")


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        self.server.captured = (dict(self.headers), body)
        response = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


class ProxyIntegrationTests(unittest.TestCase):
    def test_full_request_replaces_credentials_and_preserves_multimodal_input(self):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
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
                "GATEWAY_UPSTREAM_ORIGIN": f"http://127.0.0.1:{upstream.server_port}",
                "GATEWAY_AUTH_CONFIG": str(auth_path),
                "GATEWAY_PROXY_PORT": str(proxy_port),
                "GATEWAY_PROXY_HOST": "127.0.0.1",
                "DUMMY_PROXY_TEST_TOKEN": "expected-upstream-token",
            }
            with patch.dict(os.environ, environment, clear=True):
                threading.Thread(target=start_proxy, daemon=True).start()
                wait_until_listening(proxy_port, failure)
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
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=5)

        headers, body = upstream.captured
        self.assertEqual(headers.get("Authorization"), "Bearer expected-upstream-token")
        self.assertNotIn("ChatGPT-Account-ID", headers)
        parsed_body = json.loads(body)
        self.assertEqual(parsed_body["input"][0]["role"], "system")
        self.assertEqual(parsed_body["input"][1], payload["input"][1])


if __name__ == "__main__":
    unittest.main()
