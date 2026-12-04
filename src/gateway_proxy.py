#!/usr/bin/env python3
"""Loopback reverse proxy for a Codex custom Responses provider.

Codex sends its ChatGPT credential to this proxy (requires_openai_auth = true).
The proxy drops it, forwards an allowlisted subset of the request to the
upstream gateway, and injects the gateway credential returned by a helper.
Standard library only; see README.md for the environment variables.
"""
from dataclasses import dataclass
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit


ALLOWED_ROUTES = {
    ("POST", "/v1/responses"),
    ("POST", "/v1/responses/compact"),
    ("GET", "/v1/models"),
}
REWRITE_ROUTES = {"/v1/responses", "/v1/responses/compact"}
FORBIDDEN_PATH_PARTS = ("..", "//", "%2e", "%2f", "%5c", "\\")

# Request headers that reach the upstream, by lower-case name. Content-Encoding
# must travel with the body it describes, which is forwarded byte for byte.
FORWARDED_REQUEST_HEADERS = {
    "content-type": "Content-Type",
    "content-encoding": "Content-Encoding",
    "accept": "Accept",
    "openai-beta": "OpenAI-Beta",
    "user-agent": "User-Agent",
    "x-request-id": "X-Request-Id",
}
BROWSER_HEADERS = ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest")
CLIENT_KEY_HEADER = "X-Gateway-Client-Key"
DROPPED_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "set-cookie",
    "set-cookie2",
    "location",
    "content-location",
    "server",
    "date",
}

DEFAULT_AUTH_CONFIG = "~/.codex/gateway-upstream-auth.json"
DEFAULT_MAX_BODY_BYTES = 268435456
CONNECT_TIMEOUT = 30
MAX_TIMEOUT = 86400
MAX_LINE = 4096
MAX_TRAILERS = 64
STREAM_CHUNK = 65536


class RequestError(Exception):
    """A client request that is answered with a JSON error and never forwarded."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class CredentialError(RuntimeError):
    """Credential helper failure. Messages never contain helper output."""


def log(line):
    print(line, file=sys.stderr, flush=True)


# --- Upstream credential -------------------------------------------------------


def helper_timeout(settings):
    timeout_ms = settings.get("timeout_ms", 30000)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)):
        raise CredentialError("Credential config timeout_ms must be a number of milliseconds")
    if not 0 < timeout_ms <= 600000:
        raise CredentialError("Credential config timeout_ms must be between 1 and 600000")
    return timeout_ms / 1000


def helper_cwd(settings):
    cwd = settings.get("cwd")
    if cwd is None:
        return None
    if not isinstance(cwd, str) or not cwd:
        raise CredentialError("Credential config cwd must be an absolute directory path")
    path = Path(cwd).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise CredentialError("Credential config cwd must be an absolute directory path")
    return path


def run_helper(settings):
    """Run the helper described by the Codex-style keys command, args, timeout_ms and cwd.

    refresh_interval_ms (also accepted by Codex) is ignored: GATEWAY_AUTH_TTL_SECONDS
    and the re-run after an upstream 401 replace it.
    """
    command = settings["command"]
    arguments = settings.get("args", [])
    if not isinstance(command, str) or not command or not isinstance(arguments, list):
        raise CredentialError("Credential command must be a string and args must be a list")
    if not all(isinstance(argument, str) for argument in arguments):
        raise CredentialError("Credential command args must contain only strings")
    timeout = helper_timeout(settings)
    cwd = helper_cwd(settings)
    try:
        result = subprocess.run(
            [command, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise CredentialError(f"Credential helper timed out after {timeout:g} s") from None
    except OSError as error:
        raise CredentialError(
            f"Credential helper could not be started ({type(error).__name__})"
        ) from None
    if result.returncode != 0:
        raise CredentialError(f"Credential helper failed with exit code {result.returncode}")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise CredentialError("Credential helper output is not UTF-8") from None


def load_upstream_authorization(path):
    """Return an Authorization header value from the helper configuration at path."""
    try:
        settings = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError as error:
        raise CredentialError(f"Cannot read credential config ({type(error).__name__})") from None
    except ValueError:
        raise CredentialError("Credential config is not valid JSON") from None
    if not isinstance(settings, dict) or ("env" in settings) == ("command" in settings):
        raise CredentialError("Credential config must contain exactly one of env or command")
    if "env" in settings:
        if not isinstance(settings["env"], str) or not settings["env"]:
            raise CredentialError("Credential config env must be a variable name")
        credential = os.environ.get(settings["env"], "")
    else:
        credential = run_helper(settings)
    credential = credential.strip()
    if len(credential.splitlines()) > 1:
        raise CredentialError("Credential must be a single line")
    if credential.lower() == "bearer" or credential.lower().startswith("bearer "):
        credential = credential[len("bearer"):].strip()
    if not credential:
        raise CredentialError("Credential helper returned an empty credential")
    if any(ord(character) < 32 or ord(character) == 127 for character in credential):
        raise CredentialError("Credential contains control characters")
    if not re.fullmatch(r"[\x21-\x7e]+", credential):
        # HTTP header values are sent as Latin-1; a bearer token is printable ASCII.
        raise CredentialError("Credential must be printable ASCII without spaces")
    return f"Bearer {credential}"


class Credentials:
    """Caches the helper's credential for ttl seconds; thread-safe."""

    def __init__(self, path, ttl, clock=time.monotonic):
        self.path = path
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Lock()
        self.value = None
        self.loaded_at = 0.0

    def load(self):
        self.value = load_upstream_authorization(self.path)
        self.loaded_at = self.clock()

    def get(self):
        with self.lock:
            if self.value is None or self.clock() - self.loaded_at >= self.ttl:
                self.value = None
                self.load()
            return self.value

    def refresh(self, rejected):
        """Re-run the helper unless another request already replaced the rejected value."""
        with self.lock:
            if self.value is None or self.value == rejected:
                self.value = None
                self.load()
            return self.value


# --- Settings ------------------------------------------------------------------


def upstream_settings(raw_origin=None):
    if raw_origin is None:
        raw_origin = os.environ.get("GATEWAY_UPSTREAM_ORIGIN", "")
    if not raw_origin:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN is required")
    origin = urlsplit(raw_origin)
    if origin.scheme not in {"http", "https"} or not origin.hostname:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN must be an HTTP(S) origin")
    if origin.username or origin.password or origin.query or origin.fragment:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN cannot contain credentials, a query, or a fragment")
    if origin.scheme == "http" and origin.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Plain HTTP upstreams are allowed only for local testing")
    try:
        origin.port
    except ValueError:
        raise ValueError("GATEWAY_UPSTREAM_ORIGIN has an invalid port") from None
    connection_class = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    return origin, connection_class


def upstream_prefix(origin):
    """Origin path without a trailing "/" or "/v1"; client paths already start with /v1."""
    prefix = origin.path.rstrip("/")
    if prefix.endswith("/v1"):
        prefix = prefix[: -len("/v1")]
    return prefix


def env_number(environ, name, default, kind=float, minimum=0, maximum=None, exclusive=False):
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None
    if (
        not math.isfinite(value)
        or value < minimum
        or (exclusive and value == minimum)
        or (maximum is not None and value > maximum)
    ):
        raise ValueError(f"{name} is out of range")
    return value


def env_flag(environ, name, default):
    raw = environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be 1 or 0")


def load_client_key(path):
    path = Path(path).expanduser()
    try:
        info = path.stat()
    except OSError:
        raise ValueError("GATEWAY_CLIENT_KEY_FILE cannot be read") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("GATEWAY_CLIENT_KEY_FILE must be a regular file")
    if info.st_mode & 0o077:
        raise ValueError("GATEWAY_CLIENT_KEY_FILE must not be accessible by group or others (chmod 600)")
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError):
        raise ValueError("GATEWAY_CLIENT_KEY_FILE cannot be read") from None
    if len(lines) != 1:
        raise ValueError("GATEWAY_CLIENT_KEY_FILE must contain exactly one line")
    key = lines[0]
    if len(key) < 16 or not re.fullmatch(r"[\x21-\x7e]+", key):
        raise ValueError("GATEWAY_CLIENT_KEY_FILE must hold at least 16 printable ASCII characters without spaces")
    return key


@dataclass
class Settings:
    origin: object
    connection_class: type
    upstream_prefix: str
    credentials: Credentials
    host: str = "127.0.0.1"
    port: int = 18100
    read_timeout: float = 900
    client_timeout: float = 120
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    client_key: str = None
    developer_to_system: bool = True
    strip_hosted_tools: bool = True
    access_log: bool = True


def load_settings(environ=None):
    environ = os.environ if environ is None else environ
    origin, connection_class = upstream_settings(environ.get("GATEWAY_UPSTREAM_ORIGIN", ""))
    host = environ.get("GATEWAY_PROXY_HOST", "").strip() or "127.0.0.1"
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("The gateway proxy listens only on loopback (127.0.0.1, localhost, or ::1)")
    key_file = environ.get("GATEWAY_CLIENT_KEY_FILE", "").strip()
    auth_path = environ.get("GATEWAY_AUTH_CONFIG", "").strip() or DEFAULT_AUTH_CONFIG
    return Settings(
        origin=origin,
        connection_class=connection_class,
        upstream_prefix=upstream_prefix(origin),
        credentials=Credentials(
            Path(auth_path).expanduser(),
            env_number(environ, "GATEWAY_AUTH_TTL_SECONDS", 300.0),
        ),
        host=host,
        port=env_number(environ, "GATEWAY_PROXY_PORT", 18100, int, 0, 65535),
        read_timeout=env_number(environ, "GATEWAY_READ_TIMEOUT", 900.0, maximum=MAX_TIMEOUT, exclusive=True),
        client_timeout=env_number(environ, "GATEWAY_CLIENT_TIMEOUT", 120.0, maximum=MAX_TIMEOUT, exclusive=True),
        max_body_bytes=env_number(environ, "GATEWAY_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES, int, 1),
        client_key=load_client_key(key_file) if key_file else None,
        developer_to_system=env_flag(environ, "GATEWAY_DEVELOPER_TO_SYSTEM", True),
        strip_hosted_tools=env_flag(environ, "GATEWAY_STRIP_HOSTED_TOOLS", True),
        access_log=env_flag(environ, "GATEWAY_ACCESS_LOG", True),
    )


# --- Request validation ----------------------------------------------------------


def client_route(method, target):
    """Return the allowlisted path for a request target or raise RequestError."""
    if not target.startswith("/"):
        raise RequestError(400, "Request target must be an origin-form path")
    path = target.split("?", 1)[0]
    lowered = path.lower()
    if any(part in lowered for part in FORBIDDEN_PATH_PARTS):
        raise RequestError(400, "Request path is not allowed")
    if (method, path) not in ALLOWED_ROUTES:
        raise RequestError(404, "Unknown gateway route")
    return path


def host_allowed(value, port):
    if value is None:
        return False
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if port == 80:
        allowed |= {"127.0.0.1", "localhost", "[::1]"}
    return value.strip().lower() in allowed


def single_line(value):
    return " ".join(part.strip() for part in str(value).splitlines())


def upstream_headers(client_headers, upstream_authorization):
    headers = {}
    for key, value in client_headers.items():
        name = FORWARDED_REQUEST_HEADERS.get(key.lower())
        if name:
            value = single_line(value)
            headers[name] = f"{headers[name]}, {value}" if name in headers else value
    headers["Accept-Encoding"] = "identity"
    headers["Authorization"] = upstream_authorization
    return headers


def response_headers(headers):
    """Filter upstream response headers (a list of (name, value) pairs)."""
    listed = {
        token.strip().lower()
        for key, value in headers
        if key.lower() == "connection"
        for token in value.split(",")
    }
    kept = []
    for key, value in headers:
        name = key.lower()
        if name in DROPPED_RESPONSE_HEADERS or name in listed or name.startswith("access-control-"):
            continue
        kept.append((key, single_line(value)))
    return kept


# OpenAI-hosted tools (executed by OpenAI, not by the client). A custom model
# behind the gateway can never run them, and some backends reject the whole
# request when they see an unknown tool type (e.g. "web_search").
HOSTED_TOOL_TYPES = {
    "file_search",
    "code_interpreter",
    "image_generation",
    "computer_use",
    "computer_use_preview",
    "mcp",
}


def is_hosted_tool(tool):
    if not isinstance(tool, dict):
        return False
    kind = tool.get("type")
    return isinstance(kind, str) and (kind.startswith("web_search") or kind in HOSTED_TOOL_TYPES)


def role_compatible_body(body, developer_to_system=True, strip_hosted_tools=False):
    """Rewrite top-level developer input items to system and/or drop OpenAI-hosted
    tools; return the original bytes when nothing changes."""
    try:
        request = json.loads(body)
        if not isinstance(request, dict):
            return body
        changed = False
        if developer_to_system and isinstance(request.get("input"), list):
            for item in request["input"]:
                if isinstance(item, dict) and item.get("role") == "developer":
                    item["role"] = "system"
                    changed = True
        if strip_hosted_tools and isinstance(request.get("tools"), list):
            kept = [tool for tool in request["tools"] if not is_hosted_tool(tool)]
            if len(kept) != len(request["tools"]):
                request["tools"] = kept
                changed = True
                if is_hosted_tool(request.get("tool_choice")):
                    request["tool_choice"] = "auto"
        if not changed:
            return body
        try:
            return json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogates from \ud800-style escapes cannot be UTF-8 encoded.
            return json.dumps(request, separators=(",", ":")).encode("ascii")
    except Exception:
        return body


def read_chunked(rfile, limit):
    parts = []
    total = 0
    while True:
        line = rfile.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            raise RequestError(400, "Malformed chunked request body")
        size_text = line.split(b";", 1)[0].strip()
        if not re.fullmatch(rb"[0-9A-Fa-f]+", size_text):
            raise RequestError(400, "Malformed chunked request body")
        size = int(size_text, 16)
        if size == 0:
            break
        total += size
        if total > limit:
            raise RequestError(413, "Request body is too large")
        chunk = rfile.read(size)
        if len(chunk) != size or rfile.readline(3) not in (b"\r\n", b"\n"):
            raise RequestError(400, "Malformed chunked request body")
        parts.append(chunk)
    for _ in range(MAX_TRAILERS):
        line = rfile.readline(MAX_LINE + 1)
        if line in (b"\r\n", b"\n"):
            return b"".join(parts)
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            break
    raise RequestError(400, "Malformed chunked request trailers")


def read_body(rfile, headers, limit):
    transfer_encoding = headers.get_all("Transfer-Encoding") or []
    content_length = headers.get_all("Content-Length") or []
    if transfer_encoding:
        if content_length:
            raise RequestError(400, "Request has both Content-Length and Transfer-Encoding")
        if len(transfer_encoding) != 1 or transfer_encoding[0].strip().lower() != "chunked":
            raise RequestError(400, "Only chunked Transfer-Encoding is supported")
        return read_chunked(rfile, limit)
    if not content_length:
        return b""
    if len(content_length) != 1 or not re.fullmatch(r"[0-9]+", content_length[0].strip()):
        raise RequestError(400, "Invalid Content-Length")
    length = int(content_length[0])
    if length > limit:
        raise RequestError(413, "Request body is too large")
    body = rfile.read(length)
    if len(body) != length:
        raise RequestError(400, "Request body ended early")
    return body


# --- Handler -------------------------------------------------------------------


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "codex-gateway-proxy"

    def version_string(self):
        return self.server_version

    def setup(self):
        self.timeout = self.server.settings.client_timeout
        super().setup()

    def log_message(self, format, *args):
        pass

    def send_response(self, code, message=None):
        self.status = code
        super().send_response(code, message)

    def send_error(self, code, message=None, explain=None):
        # Used by BaseHTTPRequestHandler for malformed requests and unknown methods.
        self.send_json_error(code, self.responses.get(code, ("Request rejected",))[0])

    def send_json_error(self, status, message, extra_headers=()):
        body = json.dumps({"error": {"message": message, "type": "proxy_error"}}).encode()
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            # Unparseable or HTTP/0.9 request lines still get a status line and headers.
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        for key, value in extra_headers:
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_request(self):
        started = time.monotonic()
        self.status = None
        route = None
        try:
            route = self.check_request()
            body = self.read_request_body()
            self.forward(route, body)
        except RequestError as error:
            headers = [("Allow", "GET, POST")] if error.status == 405 else []
            self.send_json_error(error.status, error.message, headers)
        except Exception as error:
            # Last resort: never an empty reply and never a traceback (it could quote a secret).
            log(f"gateway proxy: internal error for {route or '-'}: {type(error).__name__}")
            self.close_connection = True
            if self.status is None:
                try:
                    self.send_json_error(500, "gateway proxy: internal error")
                except OSError:
                    pass
        finally:
            if self.server.settings.access_log:
                elapsed = (time.monotonic() - started) * 1000
                log(f"gateway proxy: {self.command} {route or '-'} {self.status or '-'} {elapsed:.0f}ms")

    do_GET = do_POST = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = do_CONNECT = handle_request

    def check_request(self):
        settings = self.server.settings
        if self.request_version == "HTTP/0.9" or not hasattr(self.headers, "get_all"):
            raise RequestError(400, "HTTP/0.9 is not supported")
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            raise RequestError(400, "Request must carry exactly one Host header")
        if not host_allowed(hosts[0], self.server.server_address[1]):
            raise RequestError(421, "Host header is not a loopback address of this proxy")
        if any(self.headers.get(name) is not None for name in BROWSER_HEADERS):
            raise RequestError(403, "Browser requests are not accepted")
        if settings.client_key is not None:
            supplied = self.headers.get_all(CLIENT_KEY_HEADER) or []
            if len(supplied) != 1 or not hmac.compare_digest(
                supplied[0].strip().encode("utf-8", "replace"), settings.client_key.encode()
            ):
                # Not 401: Codex answers a 401 by refreshing the user's ChatGPT token.
                raise RequestError(403, f"Missing or wrong {CLIENT_KEY_HEADER}")
        if self.headers.get("Upgrade") is not None:
            raise RequestError(501, "Protocol upgrades are not supported")
        if self.command not in {"GET", "POST"}:
            raise RequestError(405, "Only GET and POST are supported")
        # self.path has a leading "//" collapsed by http.server; check the raw target.
        words = self.requestline.split()
        route = client_route(self.command, words[1] if len(words) == 3 else "")
        if self.command == "POST":
            content_types = self.headers.get_all("Content-Type") or []
            if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json":
                raise RequestError(415, "POST requests must be application/json")
        return route

    def read_request_body(self):
        try:
            return read_body(self.rfile, self.headers, self.server.settings.max_body_bytes)
        except TimeoutError:
            raise RequestError(408, "Timed out reading the request body") from None
        except OSError:
            raise RequestError(400, "Could not read the request body") from None

    def forward(self, route, body):
        settings = self.server.settings
        encodings = self.headers.get_all("Content-Encoding") or []
        if (
            (settings.developer_to_system or settings.strip_hosted_tools)
            and route in REWRITE_ROUTES
            and all(value.strip().lower() in {"", "identity"} for value in encodings)
        ):
            body = role_compatible_body(body, settings.developer_to_system, settings.strip_hosted_tools)
        payload = body if self.command == "POST" else None
        try:
            authorization = settings.credentials.get()
        except Exception as error:
            log(f"gateway proxy: credential helper failed: {error}")
            raise RequestError(502, "Upstream credential is unavailable") from None
        try:
            upstream, response = self.open_upstream(route, payload, authorization)
        except (OSError, http.client.HTTPException) as error:
            self.upstream_failed(route, error)
            return
        except ValueError as error:
            # For example UnicodeEncodeError from http.client; its text may quote the credential.
            self.upstream_failed(route, error, detail=False)
            return
        try:
            if response.status == 401:
                upstream, response = self.retry_unauthorized(route, payload, authorization, upstream, response)
            if response.status == 401:
                # Codex treats a 401 as an expired ChatGPT token and refreshes it, which
                # rotates the user's refresh token and hides the real cause. Never pass it on.
                log(f"gateway proxy: upstream rejected the gateway credential for {route} (401)")
                raise RequestError(502, "gateway proxy: upstream rejected the gateway credential (401)")
            self.relay(route, response)
        except (OSError, http.client.HTTPException) as error:
            self.upstream_failed(route, error)
        except ValueError as error:
            self.upstream_failed(route, error, detail=False)
        finally:
            upstream.close()

    def retry_unauthorized(self, route, payload, rejected, upstream, response):
        try:
            authorization = self.server.settings.credentials.refresh(rejected)
        except Exception as error:
            log(f"gateway proxy: credential refresh after 401 failed: {error}")
            return upstream, response
        if authorization == rejected:
            return upstream, response
        upstream.close()
        return self.open_upstream(route, payload, authorization)

    def open_upstream(self, route, payload, authorization):
        settings = self.server.settings
        upstream = settings.connection_class(
            settings.origin.hostname, settings.origin.port, timeout=CONNECT_TIMEOUT
        )
        try:
            upstream.connect()
            upstream.sock.settimeout(settings.read_timeout)
            upstream.request(
                self.command,
                settings.upstream_prefix + route,
                body=payload,
                headers=upstream_headers(self.headers, authorization),
            )
            return upstream, upstream.getresponse()
        except BaseException:
            upstream.close()
            raise

    def upstream_failed(self, route, error, detail=True):
        log(f"gateway proxy: upstream request for {route} failed: {type(error).__name__}")
        if self.status is None:
            detail = single_line(error)[:200] if detail else ""
            message = f"gateway proxy: upstream request failed: {type(error).__name__}"
            raise RequestError(502, f"{message}: {detail}" if detail else message)
        self.close_connection = True

    def relay(self, route, response):
        status = response.status
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        no_body = 100 <= status < 200 or status in (204, 304)
        length = None
        if not no_body and not response.chunked and content_type != "text/event-stream":
            length = response.length
        self.send_response(status, response.reason)
        for key, value in response_headers(response.getheaders()):
            self.send_header(key, value)
        if no_body:
            self.end_headers()
            return
        if length is not None:
            framing = "length"
            self.send_header("Content-Length", str(length))
        elif self.request_version == "HTTP/1.1":
            framing = "chunked"
            self.send_header("Transfer-Encoding", "chunked")
        else:
            framing = "close"
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.flush()
        sent = 0
        while True:
            try:
                chunk = response.read1(STREAM_CHUNK)
            except (OSError, http.client.HTTPException) as error:
                self.abort_stream(route, sent, type(error).__name__)
                return
            if not chunk:
                break
            sent += len(chunk)
            if not self.write_client(b"%x\r\n%s\r\n" % (len(chunk), chunk) if framing == "chunked" else chunk):
                return
        if length is not None and sent != length:
            self.abort_stream(route, sent, "upstream body shorter than Content-Length")
        elif framing == "chunked":
            self.write_client(b"0\r\n\r\n")

    def write_client(self, data):
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except OSError:
            # The client went away (for example, Codex cancelled the turn).
            self.close_connection = True
            return False

    def abort_stream(self, route, sent, reason):
        log(f"gateway proxy: upstream stream for {route} failed after {sent} bytes: {reason}")
        self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def server_bind(self):
        # Skip HTTPServer's reverse DNS lookup of the listen address.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)


class IPv6Server(Server):
    address_family = socket.AF_INET6


def make_server(settings):
    server_class = IPv6Server if settings.host == "::1" else Server
    server = server_class((settings.host, settings.port), Proxy)
    server.settings = settings
    return server


def listen_url(server):
    host = server.settings.host
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}:{server.server_address[1]}"


def main():
    try:
        settings = load_settings()
        settings.credentials.get()
        server = make_server(settings)
    except (ValueError, RuntimeError, OSError) as error:
        sys.exit(f"gateway proxy: {error}")
    print(f"Gateway proxy listening on {listen_url(server)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
