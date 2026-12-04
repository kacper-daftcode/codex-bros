# Agent handoff

An AI agent can use this repository to reproduce the setup. The user supplies the inference origin, the SSH destination, and the inference credential (through a secure store); everything else is derived from the templates and scripts.

Use [gateway-settings.env.example](gateway-settings.env.example) as the checklist for input values. Copy it outside the repository, or to the ignored `gateway-settings.env` file. Do not place an actual token in either file.

## Required user inputs

1. The inference router origin (`GATEWAY_UPSTREAM_ORIGIN`), for example `https://router.example.com` or `https://router.example.com/v1`. Both forms work.
2. The remote SSH destination, for example `user@cpu-host.example.com` or a configured SSH alias.
3. The inference credential, stored by the user in the macOS Keychain or a mode-`0600` file. A raw token is never repository input and must never appear in a command line, prompt, or log.
4. The model's real capabilities: slug, context window, reasoning levels, and input modalities. Confirm them against the backend instead of assuming the example values.

The examples use `gpuheater` as the provider ID, `my-model` as the slug, and `~/.codex/model-catalogs/custom.json` as the catalog. Change them to match the deployment.

## How to work as the agent

- Read this file, [README.md](README.md), and [docs/validation.md](docs/validation.md) before editing anything.
- Work idempotently and say which host receives each command.
- `configure_gateway.py` is a dry run by default and prints a diff. Show the diff to the user before running it with `--apply`. A dry run must not install helpers, start services, or modify SSH targets.
- Back up files before modifying them. The configurator makes its own `config.toml.bak-*` backups; back up catalogs, service files, and remote configuration yourself.
- Keep credentials out of prompts, diffs, tool output, service definitions, git commits, and process arguments. Let the user type secrets into `security add-generic-password ... -w` or a silent `read -s` prompt.
- Never rewrite `.codex-global-state.json` to force project or onboarding restoration.
- Do not patch Codex or ChatGPT binaries.
- Do not interrupt an active turn or restart the desktop app without telling the user. Arrange the final restart after producing a working configuration.
- Preserve existing model providers, projects, plugins, MCP settings, sandbox choices, and permissions. Do not replace an existing `config.toml` with an example wholesale.
- If a prerequisite or check fails, stop at that stage and report it. Text-only success does not prove image inference, account persistence, or background daemon availability.

## Stage 1: verify without changes

1. Run `make check` in the repository.
2. Record `codex --version` locally. Read `python3 src/configure_gateway.py status`; it prints only non-secret settings. Do not print auth helpers or token files.
3. Confirm `ssh <REMOTE_SSH_DESTINATION> true` works non-interactively with the intended remote user and key.
4. On the remote host, check the CPU architecture, `$HOME`, `systemctl --user status`, and `codex --version`.
5. If Codex is absent remotely, use the official standalone installer. If its version differs materially from the desktop package, stop and choose compatible versions.
6. If `config.toml` is a symlink (dotfile managers), note it: the configurator refuses it unless `--follow-symlink` is passed.

## Stage 2: desktop proxy and dual authentication

1. Create the directories and install the proxy:

   ```bash
   mkdir -p -m 700 ~/.codex/model-catalogs
   install -m 755 src/gateway_proxy.py ~/.codex/gateway_proxy.py
   ```

2. Set up the upstream credential. If the user already has a provider `auth` helper in `config.toml`, the configurator migrates it in step 5; otherwise:
   - Keychain: ask the user to run `security add-generic-password -U -s <KEYCHAIN_SERVICE> -a "$USER" -w` (with `-w` last, so it prompts), then `install -m 600 templates/upstream-auth.example.json ~/.codex/gateway-upstream-auth.json` and set the service name.
   - File: ask the user to create `~/.codex/gateway-upstream.token` as described in [README.md#credential-helpers](README.md#credential-helpers), then `install -m 600 templates/upstream-auth.file.example.json ~/.codex/gateway-upstream-auth.json` and set the absolute path.
3. Generate the catalog from a spec that reflects the real backend, and confirm it parses:

   ```bash
   cp templates/models.spec.example.json ~/.codex/model-catalogs/custom.spec.json   # then edit
   python3 src/build_catalog.py --spec ~/.codex/model-catalogs/custom.spec.json \
     --out ~/.codex/model-catalogs/custom.json
   ```

   Add `--force` only after backing up an existing catalog.
4. Render the launchd plist with absolute paths (Python, proxy, `GATEWAY_AUTH_CONFIG`, log file) and the user's origin, then load it as described in [README.md#services](README.md#services). If an agent session is currently using an existing proxy, validate the replacement on a different `GATEWAY_PROXY_PORT` before switching.
5. Preview and apply the configuration:

   ```bash
   python3 src/configure_gateway.py custom --provider <PROVIDER_ID> --model <MODEL_SLUG> \
     --catalog ~/.codex/model-catalogs/custom.json
   python3 src/configure_gateway.py custom --provider <PROVIDER_ID> --model <MODEL_SLUG> \
     --catalog ~/.codex/model-catalogs/custom.json --apply
   ```

   This sets `requires_openai_auth = true` for the desktop provider, writes a mode-`0600` `config.toml.bak-*` backup, and records the previous OpenAI model in `~/.codex/gateway-previous.json`. If it reports an `env_key` migration, the proxy service must export that variable; prefer switching to a Keychain or file helper.
6. Run the credential-boundary and full-turn checks in [docs/validation.md](docs/validation.md) before restarting the desktop app.

## Stage 3: remote SSH host

Start from [templates/remote-config.toml.example](templates/remote-config.toml.example). It deliberately differs from the desktop configuration: `requires_openai_auth = false` and **no** provider `auth` block. The remote proxy injects the credential, so Codex must not send any real token to it.

1. Back up any existing remote config, catalog, proxy, and service before editing them.
2. Copy the proxy, the verified catalog, the file-helper template, and the service unit to the remote host (the repository is not on the host), then install them below the remote user's home (not the laptop's paths):

   ```bash
   # laptop, from the repository root
   scp src/gateway_proxy.py ~/.codex/model-catalogs/custom.json \
     templates/upstream-auth.file.example.json templates/codex-gateway-proxy.service \
     <REMOTE_SSH_DESTINATION>:
   # remote
   mkdir -p -m 700 ~/.codex/model-catalogs
   install -m 755 gateway_proxy.py ~/.codex/gateway_proxy.py
   install -m 600 custom.json ~/.codex/model-catalogs/custom.json
   ```

3. Create the remote proxy credential explicitly. Have the user create `~/.codex/gateway-upstream.token` with `umask 077` and a silent `read -s` prompt (or an editor) in their own SSH session, then install the copied `upstream-auth.file.example.json` as `~/.codex/gateway-upstream-auth.json` (`install -m 600 upstream-auth.file.example.json ~/.codex/gateway-upstream-auth.json`) with the absolute remote token path.
4. Merge the remote provider settings into the remote `config.toml`:
   - `model` is the selected slug and `model_provider` the provider ID.
   - `model_catalog_json` is the absolute remote catalog path.
   - `base_url = "http://127.0.0.1:18100/v1"`, `wire_api = "responses"`, `requires_openai_auth = false`.
   - No `auth`, `env_key`, or `experimental_bearer_token` on this provider.
   - If the remote proxy uses `GATEWAY_CLIENT_KEY_FILE`, have the user create the key with `(umask 077; openssl rand -hex 32 > ~/.codex/gateway-client.key)` (at least 16 printable characters, one line, mode `0600`, or the proxy refuses to start), then add `http_headers = { "X-Gateway-Client-Key" = "<key>" }`, or `env_http_headers = { "X-Gateway-Client-Key" = "CODEX_GATEWAY_CLIENT_KEY" }` with that variable exported in the app-server's environment.
5. Install the copied `codex-gateway-proxy.service` (from [templates/codex-gateway-proxy.service](templates/codex-gateway-proxy.service)) with `mkdir -p ~/.config/systemd/user && install -m 644 codex-gateway-proxy.service ~/.config/systemd/user/`, and set the origin in it. The token stays in the mode-`0600` file, never in the unit. Then:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now codex-gateway-proxy.service
   sudo loginctl enable-linger "$USER"
   ```

   Without lingering, user services stop when the last SSH session closes.
6. Validate the remote catalog, proxy, and inference before changing the selected default model.
7. If an old app-server is unmanaged, migrate it using a packaged Codex installation and `codex app-server daemon bootstrap`. Do not kill an app-server with active user work to force migration.
8. When configuration or catalog changes require it, restart the managed daemon and proxy, then verify:

   ```bash
   ~/.local/bin/codex debug models
   ~/.local/bin/codex app-server daemon version
   systemctl --user is-active codex-gateway-proxy.service
   ```

   For Docker or LXC isolation caveats, keep the user's chosen security model rather than enabling `danger-full-access` by default.

## Stage 4: register and recover SSH in the desktop UI

1. Add or enable the host in `Settings → Connections` and save the remote project. If no explicit alias exists in `~/.ssh/config`, add one as recommended by the remote-connections documentation.
2. Enable automatic connection once after account and project persistence works. Do not edit `.codex-global-state.json` to do this.
3. Restart the desktop app only after telling the user. Let the account and SSH initialization finish rather than immediately clicking Connect again.
4. Repeat a full app restart to confirm that the project and connection remain. See the restart matrix in [docs/validation.md](docs/validation.md).

## Rollback

- `python3 src/configure_gateway.py openai --apply` restores the recorded OpenAI model and provider.
- Or copy the newest `~/.codex/config.toml.bak-*` over `~/.codex/config.toml`.
- Stop the proxy with `launchctl bootout gui/$(id -u)/com.example.codex-gateway-proxy` (macOS) or `systemctl --user disable --now codex-gateway-proxy.service` (Linux).

## Definition of done

Do not stop after files are installed. Confirm every applicable item:

- `make check` passes and the catalog was generated with `build_catalog.py` and accepted by `codex debug models`.
- The credential-boundary check in [docs/validation.md](docs/validation.md) shows the gateway credential upstream and no client `Authorization`, `Cookie`, or `ChatGPT-Account-ID`.
- The custom model returns a full turn through the proxy.
- A screenshot works through the custom provider, if its catalog declares `image`.
- Switching to OpenAI and back preserves the custom provider table and catalog, and restores the previous OpenAI model.
- The account shows `hasAccount=true`, projects persist across two app restarts, and first-time onboarding does not repeat.
- The remote catalog and proxy are healthy, the proxy service is enabled with lingering, and the remote daemon is managed.
- A fresh SSH connection restores the user's selected remote project without replacing hosts or duplicating projects.
- No token, private hostname, account identifier, or local private path was introduced into the repository.
