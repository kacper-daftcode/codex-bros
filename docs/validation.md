# Validation checklist

Run these in order. Each section states what a pass looks like.

## Repository

```bash
make check
```

## Catalog

```bash
codex debug models | python3 -c '
import json, sys
for m in json.load(sys.stdin)["models"]:
    if m["slug"] == sys.argv[1]:
        print(m["slug"], m["input_modalities"], m["context_window"], len(m["base_instructions"]))
' my-model
```

Expect the selected slug, its real modalities (`image` is required for screenshot attachments), and a `base_instructions` length in the thousands of characters. A short length means the catalog was not generated with `src/build_catalog.py` and the model is missing the Codex agent prompt.

## Configuration preview

```bash
python3 src/configure_gateway.py custom --provider gpuheater --model my-model \
  --catalog ~/.codex/model-catalogs/custom.json
```

The dry run prints a unified diff of `config.toml` and writes nothing. Running the same command again after `--apply` prints an empty diff.

## Credential boundary

This check proves what the proxy sends upstream, without contacting the real gateway. It points a second proxy instance on port `18101` at a local echo server that returns the headers it received, using a dummy credential.

```bash
CHECK_DIR=$(mktemp -d)
cat > "$CHECK_DIR/echo.py" <<'EOF'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"path": self.path, "headers": dict(self.headers)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

HTTPServer(("127.0.0.1", 18199), Echo).serve_forever()
EOF
(umask 077
 printf '%s\n' gateway-test-key > "$CHECK_DIR/token"
 printf '{"command": "/bin/cat", "args": ["%s"], "timeout_ms": 5000}\n' "$CHECK_DIR/token" > "$CHECK_DIR/auth.json")

python3 "$CHECK_DIR/echo.py" & ECHO_PID=$!
GATEWAY_UPSTREAM_ORIGIN=http://127.0.0.1:18199/v1 \
GATEWAY_AUTH_CONFIG="$CHECK_DIR/auth.json" \
GATEWAY_PROXY_PORT=18101 \
  python3 src/gateway_proxy.py & PROXY_PID=$!
sleep 1

curl -sS \
  -H 'Authorization: Bearer dummy-client-token' \
  -H 'ChatGPT-Account-ID: dummy-account' \
  -H 'Cookie: session=dummy' \
  -H 'X-Forwarded-For: 203.0.113.7' \
  'http://127.0.0.1:18101/v1/models?leak=1' | python3 -c '
import json, sys
seen = json.load(sys.stdin)
headers = {k.lower(): v for k, v in seen["headers"].items()}
assert seen["path"] == "/v1/models", seen["path"]
assert headers["authorization"] == "Bearer gateway-test-key", "wrong Authorization"
for name in ("chatgpt-account-id", "cookie", "x-forwarded-for"):
    assert name not in headers, name + " was forwarded"
print("credential boundary OK")
'

curl -s -o /dev/null -w '%{http_code} (expect 404)\n' http://127.0.0.1:18101/admin
curl -s -o /dev/null -w '%{http_code} (expect 400)\n' --path-as-is http://127.0.0.1:18101/v1/../v1/models
curl -s -o /dev/null -w '%{http_code} (expect 403)\n' -H 'Origin: https://example.com' http://127.0.0.1:18101/v1/models
curl -s -o /dev/null -w '%{http_code} (expect 421 or 403)\n' -H 'Host: attacker.example' http://127.0.0.1:18101/v1/models

kill "$PROXY_PID" "$ECHO_PID"; rm -rf "$CHECK_DIR"
```

Pass: `credential boundary OK`, the expected status codes, and proxy stderr lines that show only method, path, status, and duration (no `dummy-client-token`, no `gateway-test-key`).

Then confirm the real gateway accepts the real credential through the running proxy:

```bash
curl -sS --fail http://127.0.0.1:18100/v1/models -o /dev/null && echo upstream OK
```

If `GATEWAY_CLIENT_KEY_FILE` is set, add `-H "X-Gateway-Client-Key: $(cat <key file>)"`; without it the proxy must answer `401`.

## Proxy logs

- macOS launchd: the file in the plist's `StandardErrorPath`, conventionally `~/Library/Logs/codex-gateway-proxy.log`.
- Linux systemd: `journalctl --user -u codex-gateway-proxy.service`.

Expect a startup line and one access line per request (method, path, status, duration). Header values, request bodies, and credentials must never appear. `GATEWAY_ACCESS_LOG=0` silences the access lines.

## Full turn

```bash
printf '%s\n' 'Reply with exactly GATEWAY_OK.' | \
  codex exec --skip-git-repo-check --cd "$(mktemp -d)" --sandbox read-only
```

Expect `GATEWAY_OK` and one `POST /v1/responses 200` line in the proxy log. Use an isolated working directory for any tool-loop test, and test attachment input separately with a harmless screenshot.

## Desktop restart matrix

For each of two complete app restarts:

- The custom model remains selected.
- No repeat first-time onboarding appears.
- Account-linked projects and chat history remain available.
- The automatic SSH connection restores after initialization.
- A screenshot attachment works in a fresh remote chat (multimodal deployments only).

`hasAccount=true` in the current startup log should accompany project persistence. An automatic SSH connection and resuming a specific conversation are separate behaviors.

## Provider switching

```bash
python3 src/configure_gateway.py openai --apply
python3 src/configure_gateway.py status
python3 src/configure_gateway.py custom --provider gpuheater --model my-model \
  --catalog ~/.codex/model-catalogs/custom.json --apply
```

Expect the previous OpenAI model back after `openai`, the `[model_providers.gpuheater]` table and catalog file untouched, and the custom model selected again afterwards.

## Remote environment

```bash
codex app-server daemon version
systemctl --user is-active codex-gateway-proxy.service
loginctl show-user "$USER" -p Linger
journalctl --user -u codex-gateway-proxy.service -n 20
```

Verify that a running managed daemon, not merely an SSH child process, survives reconnection, and that the remote provider has no `auth` block. Keep a rollback copy of configuration files, and note that restarting the current app-server can interrupt active work.
