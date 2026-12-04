# Codex Dual-Auth Gateway

Use self-hosted/custom models in Codex while keeping the signed-in ChatGPT UI.

The desktop UI, projects, onboarding state, and plugins keep using the ChatGPT identity. A small loopback proxy supplies a separate credential to the custom Responses gateway. The ChatGPT credential that Codex attaches to provider requests is dropped by the proxy and never forwarded to that gateway.

## What the full setup requires

| Layer | Why it is needed |
| --- | --- |
| Codex model catalog | Custom slugs must declare their real capabilities (`text`/`image`, context window, reasoning levels) and carry the full Codex agent prompt. `src/build_catalog.py` generates it from a short spec. |
| Responses proxy | Forwards only the Responses and Models routes, replaces authentication, and optionally rewrites top-level `developer` input roles to `system` for chat-template models while preserving streaming. |
| Dual authentication | `requires_openai_auth = true` keeps the ChatGPT account used by desktop projects and onboarding state. |
| Gateway-owned upstream credential | The proxy, not the client, authenticates to the private inference router, using a helper that reads a Keychain item or a mode-`0600` file. |
| Persistent proxy | A launchd agent or systemd user service restarts the proxy when it exits. |
| Remote Codex environment | A packaged Codex installation and managed app-server daemon on an always-on CPU host keep SSH projects and long-running work alive without the laptop in the compute loop. |

The proxy does **not** patch the desktop application or its binaries.

## Give it to an AI agent

Point an agent at [AGENT_SETUP.md](AGENT_SETUP.md). It contains the complete desktop and remote-SSH procedure, including host preparation, backups, dual-auth, daemon bootstrap, service setup, and validation. The user only needs to provide the inference origin, the SSH destination, and the credential through a secure store.

Use [gateway-settings.env.example](gateway-settings.env.example) to collect those values without putting a token in the repository.

## One-command Linux dev host (`devhost`)

[devhost/](devhost/README.md) turns a fresh Linux host into a full agent box from the laptop:

```bash
devhost/devhost setup user@devhost   # agents, gateway proxy, catalog, Codex/OpenCode/T3 config
devhost/devhost login user@devhost   # Claude, Codex and Antigravity sign-ins (browser on the laptop)
```

It installs Claude Code, Codex, OpenCode, Antigravity and the T3 runtime, and runs this repository's proxy as a systemd user service. The router key is pushed over ssh stdin. Each login is fresh or a dedicated token: copying a login would let the laptop and the host log each other out. [devhost/README.md](devhost/README.md) explains which logins can be shared and why.

## Architecture

```text
Codex desktop / CLI ── ChatGPT sign-in ──> OpenAI (account, projects, built-in models)
        │
        │  POST /v1/responses   (Codex attaches the ChatGPT token: requires_openai_auth = true)
        v
127.0.0.1:18100 gateway_proxy.py
        │  drops Authorization, ChatGPT-Account-ID, cookies, telemetry headers
        │  sets Authorization: Bearer <gateway credential from helper>
        v
custom Responses gateway ──> your model

Laptop ── SSH ──> managed Codex daemon on an always-on CPU host ──> its own loopback proxy ──> gateway
```

Account authentication and inference authentication are deliberately separate.

### What the proxy forwards

- Routes (exact path match): `POST /v1/responses`, `POST /v1/responses/compact`, `GET /v1/models`. Anything else gets a JSON `404` and the upstream is never contacted. Query strings are dropped; targets containing `..`, `//`, encoded dots or slashes, backslashes, or absolute URLs are rejected with `400`.
- The upstream path is the origin's path prefix (a trailing `/v1` is removed) plus the client path, so `GATEWAY_UPSTREAM_ORIGIN` may be given with or without `/v1`.
- Request headers are forwarded by allowlist only: `Content-Type`, `Content-Encoding`, `Accept`, `OpenAI-Beta`, `User-Agent`, `X-Request-Id`. `Content-Encoding` travels with the body exactly as the client sent it; the developer-to-system rewrite (`GATEWAY_DEVELOPER_TO_SYSTEM`) only touches bodies without a `Content-Encoding` (or with `identity`), so compressed bodies are forwarded byte for byte. `Authorization` is always replaced by the gateway credential and `Accept-Encoding` is set to `identity`. Everything else, including `Cookie`, `ChatGPT-Account-ID`, `Proxy-Authorization`, session/originator/telemetry headers, and `X-Forwarded-*`, is dropped.
- Response headers lose hop-by-hop headers, `Access-Control-*`, `Set-Cookie`, `Server`, and `Date`. Responses with a `Content-Length` are forwarded as-is; everything else, including server-sent events, is streamed chunk by chunk.
- Requests are refused when the `Host` header is not `127.0.0.1:<port>`, `localhost:<port>`, or `[::1]:<port>`, when they carry `Origin` or `Sec-Fetch-*` headers (browsers), when a `POST` is not `application/json`, or when they ask for a protocol `Upgrade` (`501`, so Codex falls back from WebSockets to HTTP streaming).
- Connection, TLS, and timeout failures before the response starts become a `502` JSON error of type `proxy_error`. A failure mid-stream closes the client connection without the final chunk so Codex sees a truncated stream rather than a silently complete one.

## Quick start (macOS desktop)

Requirements: Python 3.11+ (standard library only), Codex installed, and an already working custom Responses endpoint.

1. Create the directories and install the proxy and its credential configuration:

   ```bash
   mkdir -p -m 700 ~/.codex/model-catalogs
   install -m 755 src/gateway_proxy.py ~/.codex/gateway_proxy.py
   install -m 600 templates/upstream-auth.example.json ~/.codex/gateway-upstream-auth.json
   ```

   Edit `~/.codex/gateway-upstream-auth.json` so the Keychain service name matches yours. Never put the credential itself into this file or the repository.

2. Store the gateway credential without it touching shell history or process arguments. Keep `-w` as the **last** argument so `security` prompts for the value:

   ```bash
   security add-generic-password -U -s codex-example-router -a "$USER" -w
   ```

   For a file-based credential (Linux, or macOS without Keychain), see [Credential helpers](#credential-helpers).

3. Run the proxy in a separate terminal. The origin may end in `/v1` or not:

   ```bash
   GATEWAY_UPSTREAM_ORIGIN=https://router.example.com \
     python3 ~/.codex/gateway_proxy.py
   ```

   The proxy loads the credential once at startup and exits with an error if the helper fails. Each request then produces one access-log line on stderr (method, path, status, duration; never headers or bodies).

4. Generate the model catalog. Copy the spec, describe what your backend really supports, then build a full Codex catalog from it:

   ```bash
   cp templates/models.spec.example.json ~/.codex/model-catalogs/custom.spec.json
   # edit slug, display_name, context_window, reasoning levels, input_modalities
   python3 src/build_catalog.py \
     --spec ~/.codex/model-catalogs/custom.spec.json \
     --out ~/.codex/model-catalogs/custom.json
   ```

   `build_catalog.py` copies `base_instructions` and the other required fields from a bundled OpenAI model (from `codex debug models --bundled`; choose one with `--base-model`, or, on a machine without Codex, pass a saved dump with `--bundled-json` together with `--skip-codex-check`), so the custom model receives the full Codex agent prompt. The output is written with mode `0600`, an existing file is only replaced with `--force`, and the result is parsed by `codex` in a temporary `CODEX_HOME` before it is written (`--skip-codex-check` skips this). `templates/models.example.json` only illustrates the shape; its `base_instructions` is a placeholder and must not be used as-is.

5. Preview, then apply, the provider configuration. The preview prints a unified diff of `~/.codex/config.toml` and writes nothing:

   ```bash
   python3 src/configure_gateway.py custom \
     --provider gpuheater --model my-model \
     --catalog ~/.codex/model-catalogs/custom.json

   python3 src/configure_gateway.py custom \
     --provider gpuheater --model my-model \
     --catalog ~/.codex/model-catalogs/custom.json --apply
   ```

   See [Configuration tool](#configuration-tool) for what it changes and refuses.

   The tool does not write `stream_idle_timeout_ms`. Add `stream_idle_timeout_ms = 600000` to `[model_providers.<id>]` by hand so long reasoning turns are not cut off by Codex's shorter default idle timeout (see `templates/config.toml.example`).

6. Switch back to the built-in OpenAI provider, keeping the custom provider table and catalog file for later:

   ```bash
   python3 src/configure_gateway.py openai            # preview
   python3 src/configure_gateway.py openai --apply
   ```

7. Inspect the non-secret active settings:

   ```bash
   python3 src/configure_gateway.py status
   codex debug models
   ```

After changing the proxy, catalog, or provider configuration, restart the proxy and the desktop app. A running app-server may otherwise keep older metadata. Then work through the [validation checklist](docs/validation.md).

## Credential helpers

`GATEWAY_AUTH_CONFIG` (default `~/.codex/gateway-upstream-auth.json`) names a JSON file with a helper command that prints the credential on stdout. The helper runs without a shell. A bare token gets a `Bearer ` prefix; output that is empty, only `Bearer`, or more than one line is rejected. Errors never include the helper's output.

- macOS Keychain: [templates/upstream-auth.example.json](templates/upstream-auth.example.json) runs `/usr/bin/security find-generic-password -s <service> -w`. The first run from launchd may show a Keychain access prompt.
- Token file: [templates/upstream-auth.file.example.json](templates/upstream-auth.file.example.json) runs `/bin/cat` on an absolute path. Create the file without echoing the token:

  ```bash
  umask 077
  IFS= read -rs GATEWAY_TOKEN && printf '%s\n' "$GATEWAY_TOKEN" > ~/.codex/gateway-upstream.token
  unset GATEWAY_TOKEN
  ```

  Paste the token at the silent prompt and press Enter. Alternatively create the file with an editor after `umask 077`. Never write `echo <token>` on a command line.

The credential is cached for `GATEWAY_AUTH_TTL_SECONDS`. When the upstream answers `401`, the proxy re-runs the helper once and retries the request once, so a rotated token is picked up without a restart.

## Services

- **macOS:** copy [templates/com.example.codex-gateway-proxy.plist](templates/com.example.codex-gateway-proxy.plist) to `~/Library/LaunchAgents/`, replace every `/absolute/path` placeholder (launchd does not expand `~`), then:

  ```bash
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.codex-gateway-proxy.plist
  launchctl kickstart -k gui/$(id -u)/com.example.codex-gateway-proxy   # restart after changes
  ```

  Logs go to the file named in `StandardErrorPath`, conventionally `~/Library/Logs/codex-gateway-proxy.log`.

- **Linux:** copy [templates/codex-gateway-proxy.service](templates/codex-gateway-proxy.service) to `~/.config/systemd/user/`, set the origin, then:

  ```bash
  systemctl --user daemon-reload
  systemctl --user enable --now codex-gateway-proxy.service
  sudo loginctl enable-linger "$USER"   # keep user services running without a login session
  journalctl --user -u codex-gateway-proxy.service
  ```

  The unit uses `ProtectSystem=strict` and `ProtectHome=read-only`, so the credential helper may read files under your home directory but not write them.

For an always-on CPU host and SSH projects, follow [docs/remote-cpu-pod.md](docs/remote-cpu-pod.md). There, start from [templates/remote-config.toml.example](templates/remote-config.toml.example) and merge it conservatively into the existing host configuration rather than replacing it.

## Proxy environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_UPSTREAM_ORIGIN` | required | `https://` origin of the Responses gateway, with or without a trailing `/v1`. Plain `http://` is accepted only for a loopback test upstream. |
| `GATEWAY_AUTH_CONFIG` | `~/.codex/gateway-upstream-auth.json` | Credential helper configuration. |
| `GATEWAY_PROXY_HOST` | `127.0.0.1` | Listen address: `127.0.0.1`, `localhost`, or `::1` only. |
| `GATEWAY_PROXY_PORT` | `18100` | Listen port. |
| `GATEWAY_READ_TIMEOUT` | `900` | Seconds to wait for upstream data, including between streamed events. |
| `GATEWAY_CLIENT_TIMEOUT` | `120` | Seconds to wait while reading a client request. |
| `GATEWAY_MAX_BODY_BYTES` | `268435456` | Largest accepted request body (256 MiB); larger bodies get `413`. |
| `GATEWAY_AUTH_TTL_SECONDS` | `300` | How long the helper's credential is cached. |
| `GATEWAY_CLIENT_KEY_FILE` | unset | Regular file, not readable by group or others (mode `0600`), holding exactly one line of at least 16 printable ASCII characters without spaces; otherwise the proxy exits at startup. When set, every request must send it as `X-Gateway-Client-Key` or gets `401`. |
| `GATEWAY_DEVELOPER_TO_SYSTEM` | `1` | Rewrite top-level `developer` input roles to `system` on the Responses routes. `0` forwards bodies unchanged. |
| `GATEWAY_STRIP_HOSTED_TOOLS` | `1` | Drop OpenAI-hosted tools (`web_search*`, `file_search`, `code_interpreter`, `image_generation`, `computer_use*`, `mcp`) from Responses requests. A custom backend cannot run them, and some reject the whole request on an unknown tool type. `0` keeps them. |
| `GATEWAY_ACCESS_LOG` | `1` | One stderr line per request. `0` disables it. |

Create the client key without it passing through your shell history:

```bash
(umask 077; openssl rand -hex 32 > ~/.codex/gateway-client.key)
```

The optional client key reaches the proxy through the provider's `http_headers` (a static value stored in `config.toml`) or `env_http_headers` (the name of an environment variable Codex reads):

```toml
[model_providers.gpuheater]
http_headers = { "X-Gateway-Client-Key" = "<contents of the client key file>" }
# or: env_http_headers = { "X-Gateway-Client-Key" = "CODEX_GATEWAY_CLIENT_KEY" }
```

For `env_http_headers`, the variable must be set in the environment Codex starts from, for example `export CODEX_GATEWAY_CLIENT_KEY="$(cat ~/.codex/gateway-client.key)"` in the shell profile that launches it. GUI apps on macOS do not read shell profiles, so the desktop app usually needs the static `http_headers` form.

## Configuration tool

`src/configure_gateway.py` edits `~/.codex/config.toml` (or `--config <path>`) in place, keeping comments and unrelated tables. Every mode is a dry run that prints a unified diff unless `--apply` is given.

```text
configure_gateway.py custom --provider ID --model SLUG --catalog PATH [--effort LEVEL]
                            [--base-url URL] [--allow-remote-base-url]
                            [--follow-symlink] [--skip-codex-check] [--apply]
configure_gateway.py openai [--model SLUG] [--effort LEVEL] [--apply]
configure_gateway.py status

Common options: [--config PATH] [--credential-config PATH] [--previous-state PATH]
```

- `custom` sets `model`, `model_provider`, `model_catalog_json` (and `model_reasoning_effort` with `--effort`), and writes `[model_providers.<ID>]` with `base_url` (default `http://127.0.0.1:18100/v1`), `wire_api = "responses"`, and `requires_openai_auth = true`. Running the same command twice produces identical output.
- It remembers the previous non-custom `model`, `model_reasoning_effort`, and `model_provider` in `~/.codex/gateway-previous.json` (mode `0600`). `openai` restores them, or removes `model`/`model_reasoning_effort` when nothing was recorded; it removes `model_catalog_json` and sets `model_provider = "openai"` only if a provider was set. `--model` and `--effort` override the restored values.
- An existing `[model_providers.<ID>.auth]` table or inline `auth = {...}` is migrated into the proxy's credential file (`~/.codex/gateway-upstream-auth.json`); an existing credential file is backed up first. An `env_key` becomes `{"env": NAME}` with a warning: the proxy service must then export that variable itself, so a file or Keychain helper is usually the better choice.
- Before writing, the catalog is loaded and checked for the slug and for the fields Codex requires. If `codex` is on `PATH`, it is also parsed by `codex` against a temporary `CODEX_HOME`; `--skip-codex-check` skips that step.
- `--config` defaults to `$CODEX_HOME/config.toml` or `~/.codex/config.toml`; `--previous-state` defaults to `gateway-previous.json` next to the config file. `--credential-config` defaults to `gateway-upstream-auth.json` next to the config file. The proxy itself reads `~/.codex/gateway-upstream-auth.json` unless its service sets `GATEWAY_AUTH_CONFIG`, so the tool warns when the two differ.
- Each write creates a mode-`0600` backup `config.toml.bak-<YYYYmmdd-HHMMSS>-<random>` next to the file. Roll back by copying it over `config.toml`.

It refuses, with a message and without writing:

- reserved or malformed provider IDs (`openai`, `ollama`, `lmstudio`, `oss`, case-insensitive, or anything outside `[A-Za-z0-9_-]`);
- a `--base-url` that is not loopback `http(s)` (`127.0.0.1`, `localhost`, `[::1]`). With `requires_openai_auth = true`, Codex sends the ChatGPT token to that URL. `--allow-remote-base-url` overrides this and prints a warning;
- a provider defined with dotted keys, a quoted header, or an inline table instead of a literal `[model_providers.<ID>]` header;
- a symlinked `config.toml`, unless `--follow-symlink` is given, in which case the link target is written atomically and the link is kept.

## Security boundaries

- **Loopback is not authentication.** Any local process that can reach `127.0.0.1:18100` can use the gateway credential through the proxy. Run it only on machines whose local users you trust, or set `GATEWAY_CLIENT_KEY_FILE` so callers must also present a shared key.
- The `Host`, `Origin`, and `Sec-Fetch-*` checks stop web pages (including DNS-rebinding attacks) from driving the proxy through a browser. They are not a defence against local processes.
- With `requires_openai_auth = true`, Codex attaches the ChatGPT access token to every request it sends to the proxy. The proxy drops it; this is why the configurator refuses a non-loopback `base_url` by default.
- Credentials come from a helper invoked without a shell. Neither the credential nor request headers or bodies are logged.
- Only three routes are forwarded, with an allowlist of request headers. The proxy is not a general-purpose API converter.
- Plain HTTP upstreams are rejected except on loopback for testing.
- Catalog metadata must match the backend. Declaring image support cannot make a text-only backend multimodal.
- Do not expose the proxy or a remote app-server on a public network. The remote daemon is reached over SSH only.
- No hostnames, credentials, or real account metadata are included in this repository.

Test the configuration tool on a copy first when working with managed or organisation-controlled settings. Point every file option at the copy, because the credential file does not follow `--config` and a migrated `auth`/`env_key` would otherwise replace the real `~/.codex/gateway-upstream-auth.json`:

```bash
mkdir -p -m 700 /tmp/codex-copy && cp ~/.codex/config.toml /tmp/codex-copy/
python3 src/configure_gateway.py custom --provider <PROVIDER_ID> --model <MODEL_SLUG> \
  --catalog ~/.codex/model-catalogs/custom.json \
  --config /tmp/codex-copy/config.toml \
  --credential-config /tmp/codex-copy/gateway-upstream-auth.json \
  --previous-state /tmp/codex-copy/gateway-previous.json
```

## Related projects checked

- [Better Codex App Custom Provider Support](https://github.com/Keksuccino/Better-Codex-App-Custom-Provider-Support): selects providers per task but modifies the desktop application. This repository uses the documented provider configuration and a separate local proxy instead.
- [nonoroazoro/codex-dual-auth](https://github.com/nonoroazoro/codex-dual-auth): switches API/OAuth usage in Codex CLI, rather than the full persistent UI plus custom gateway setup.
- [codex-dual-auth-launcher](https://github.com/Rana-Faraz/codex-dual-auth-launcher): separates the account used for built-in connectors, a different dual-account problem.

## OpenAI documentation

- [Custom gateway and ChatGPT sign-in](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway)
- [Model catalogs](https://learn.chatgpt.com/docs/enterprise/roll-out-a-gateway)
- [Remote SSH connections](https://learn.chatgpt.com/docs/remote-connections)

## Development

```bash
make check   # unit and integration tests (127.0.0.1 only) plus py_compile
```

Choose a license before publishing a public fork.
