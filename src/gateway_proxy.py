#!/usr/bin/env python3
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


DROP_HEADERS = {
    "accept-encoding",
    "authorization",
    "chatgpt-account-id",
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "te",
    "transfer-encoding",
    "upgrade",
}


def load_upstream_authorization(path):
    settings = json.loads(Path(path).expanduser().read_text())
    has_environment = "env" in settings
    has_command = "command" in settings
    if has_environment == has_command:
        raise ValueError("Credential config must contain exactly one of env or command")
    if has_environment:
        credential = os.environ.get(settings["env"], "")
    else:
        command = settings["command"]
        arguments = settings.get("args", [])
        if not isinstance(command, str) or not isinstance(arguments, list):
            raise ValueError("Credential command must be a string and args must be a list")
        if not all(isinstance(argument, str) for argument in arguments):
            raise ValueError("Credential command args must contain only strings")
        result = subprocess.run(
            [command, *arguments],
            capture_output=True,
            text=True,
            timeout=settings.get("timeout_ms", 30000) / 1000,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Credential helper failed with exit code {result.returncode}")
        credential = result.stdout.strip()
    if not isinstance(credential, str) or not credential.strip():
        raise RuntimeError("Credential helper returned an empty credential")
    credential = credential.strip()
    if len(credential.splitlines()) != 1:
        raise RuntimeError("Credential must be a single line")
    return credential if credential.lower().startswith("bearer ") else f"Bearer {credential}"


def upstream_settings():
    origin = urlsplit(os.environ["GATEWAY_UPSTREAM_ORIGIN"])
    if origin.scheme not in {"http", "https"} or not origin.hostname:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN must be an HTTP(S) origin")
    if origin.username or origin.password or origin.query or origin.fragment:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN cannot contain credentials, a query, or a fragment")
    if origin.scheme == "http" and origin.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Plain HTTP upstreams are allowed only for local testing")
    connection_class = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    return origin, connection_class


def upstream_headers(client_headers, upstream_authorization):
    headers = {
        key: value
        for key, value in client_headers.items()
        if key.lower() not in DROP_HEADERS
    }
    headers["Authorization"] = upstream_authorization
    return headers


def role_compatible_body(body):
    if os.environ.get("GATEWAY_DEVELOPER_TO_SYSTEM", "1") != "1":
        return body
    try:
        request = json.loads(body)
    except ValueError:
        return body
    for item in request.get("input") or []:
        if isinstance(item, dict) and item.get("role") == "developer":
            item["role"] = "system"
    return json.dumps(request).encode()


def read_body(handler):
    if handler.headers.get("transfer-encoding", "").lower() == "chunked":
        body = b""
        while True:
            size = int(handler.rfile.readline().split(b";")[0], 16)
            if size == 0:
                handler.rfile.readline()
                return body
            body += handler.rfile.read(size)
            handler.rfile.readline()
    return handler.rfile.read(int(handler.headers.get("content-length") or 0))


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream_authorization = ""

    def log_message(self, format, *args):
        pass

    def forward(self):
        body = read_body(self)
        if self.command == "POST" and self.path.split("?")[0].endswith("/responses"):
            body = role_compatible_body(body)
        origin, connection_class = upstream_settings()
        headers = upstream_headers(self.headers, self.upstream_authorization)
        upstream = connection_class(origin.hostname, origin.port, timeout=30)
        try:
            try:
                upstream.connect()
                upstream.sock.settimeout(int(os.environ.get("GATEWAY_READ_TIMEOUT", "900")))
                upstream.request(
                    self.command,
                    origin.path.rstrip("/") + self.path,
                    body=body or None,
                    headers=headers,
                )
                response = upstream.getresponse()
            except OSError as error:
                message = json.dumps(
                    {"error": {"message": f"gateway proxy: {error}", "type": "proxy_error"}}
                ).encode()
                self.send_response(502)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(message)))
                self.end_headers()
                self.wfile.write(message)
                return
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                if key.lower() not in DROP_HEADERS:
                    self.send_header(key, value)
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        finally:
            upstream.close()

    do_GET = do_POST = forward


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


def main():
    auth_path = os.environ.get(
        "GATEWAY_AUTH_CONFIG",
        str(Path.home() / ".codex" / "gateway-upstream-auth.json"),
    )
    Proxy.upstream_authorization = load_upstream_authorization(auth_path)
    upstream_settings()
    host = os.environ.get("GATEWAY_PROXY_HOST", "127.0.0.1")
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("The gateway proxy listens only on loopback")
    port = int(os.environ.get("GATEWAY_PROXY_PORT", "18100"))
    server = Server((host, port), Proxy)
    print(f"Gateway proxy listening on http://{host}:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
