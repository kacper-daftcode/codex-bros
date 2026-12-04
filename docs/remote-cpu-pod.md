# Always-on CPU host

Use SSH for the connection, not for model inference. The remote Codex daemon runs shell commands and project tools; model requests go from the remote host, through its own loopback proxy, to your separate inference endpoint.

For an end-to-end agent-oriented recipe, use [../AGENT_SETUP.md](../AGENT_SETUP.md). That procedure separates desktop dual-auth from the remote proxy's own credential.

```text
Desktop app → SSH → packaged remote Codex daemon → remote files and tools
                          ↘ 127.0.0.1:18100 gateway_proxy.py → Responses gateway → model
```

## Prepare the host

1. Add the host as a concrete alias in `~/.ssh/config` and verify `ssh devbox true` works with a key. Use a least-privilege account and a private network or VPN.
2. Install a packaged Codex release compatible with the desktop app. The standalone installer is documented by OpenAI:

   ```bash
   curl -fsSL https://chatgpt.com/codex/install.sh | sh
   ```

   A manually copied standalone binary can lack the package needed by the managed daemon. Confirm a non-interactive login shell finds `codex` through `~/.local/bin`.

3. Start durable management:

   ```bash
   ~/.local/bin/codex app-server daemon bootstrap
   ~/.local/bin/codex app-server daemon version
   ```

   Expected: a running managed app-server with its own package and PID management. A process started from an SSH session is not an equivalent availability test.

## Remote proxy and credential

1. Copy the files the host needs from the laptop. The repository does not have to exist on the host. Run this from the repository root on the laptop; the catalog is the one generated with `src/build_catalog.py`:

   ```bash
   scp src/gateway_proxy.py ~/.codex/model-catalogs/custom.json \
     templates/upstream-auth.file.example.json templates/codex-gateway-proxy.service \
     <REMOTE_SSH_DESTINATION>:
   ```

   Then, on the host, install the proxy and the catalog:

   ```bash
   mkdir -p -m 700 ~/.codex/model-catalogs
   install -m 755 gateway_proxy.py ~/.codex/gateway_proxy.py
   install -m 600 custom.json ~/.codex/model-catalogs/custom.json
   ```

2. Create the proxy's credential file in your own SSH session, without echoing the token:

   ```bash
   umask 077
   IFS= read -rs GATEWAY_TOKEN && printf '%s\n' "$GATEWAY_TOKEN" > ~/.codex/gateway-upstream.token
   unset GATEWAY_TOKEN
   ```

   Then install the copied template with `install -m 600 upstream-auth.file.example.json ~/.codex/gateway-upstream-auth.json` and replace the path with the absolute path of the token file. Use `/bin/cat` or `/usr/bin/cat`, whichever exists.

3. Install the copied user service (`templates/codex-gateway-proxy.service` in the repository), set `GATEWAY_UPSTREAM_ORIGIN`, and keep it running without an open login session:

   ```bash
   mkdir -p ~/.config/systemd/user
   cp codex-gateway-proxy.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now codex-gateway-proxy.service
   sudo loginctl enable-linger "$USER"
   journalctl --user -u codex-gateway-proxy.service -n 20
   ```

   The unit restarts on failure and runs with `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`, and a read-only home directory. Keep the token file under your home so the helper can read it. `ExecStart` uses `/usr/bin/python3`, which must be Python 3.11 or newer. If the service fails with `status=218/CAPABILITIES` or `226/NAMESPACE` (no unprivileged user namespaces), follow the comment in the unit and drop the `Protect*`/`PrivateTmp` lines.

## Remote Codex configuration

Merge [../templates/remote-config.toml.example](../templates/remote-config.toml.example) into `~/.codex/config.toml` on the host. Do not replace an existing file wholesale.

- `base_url = "http://127.0.0.1:18100/v1"`, `wire_api = "responses"`, `requires_openai_auth = false`.
- **No** `auth` block, `env_key`, or bearer token on the provider: the remote proxy injects the credential, and Codex must not send a real token to it.
- `model_catalog_json` is the absolute path of the remote catalog.
- If the proxy uses `GATEWAY_CLIENT_KEY_FILE`, create the key on the host with `(umask 077; openssl rand -hex 32 > ~/.codex/gateway-client.key)` (one line of at least 16 printable characters, mode `0600`; the proxy refuses to start otherwise), uncomment `GATEWAY_CLIENT_KEY_FILE` in the unit, and add `http_headers = { "X-Gateway-Client-Key" = "<key>" }` to the provider. With `env_http_headers = { "X-Gateway-Client-Key" = "CODEX_GATEWAY_CLIENT_KEY" }` instead, the app-server daemon's environment must export `CODEX_GATEWAY_CLIENT_KEY`.

Then connect the host in desktop `Settings → Connections`, enable it, and save the remote project. Re-enable automatic connection once after account and project restoration works.

## Verify what survives

- `codex debug models` shows the intended slug, and `["text","image"]` only for a multimodal deployment.
- `systemctl --user is-active codex-gateway-proxy.service` prints `active`, and `loginctl show-user "$USER" -p Linger` prints `Linger=yes`.
- Start a short task, close the laptop UI, reconnect later, and inspect the remote result.
- Restart the app twice: account projects remain, the SSH host reconnects, and the selected project is restored.

An SSH reconnection can take several seconds while the account and remote handshake initialize. Do not race it manually during normal startup.
