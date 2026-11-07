# Agent handoff

An AI agent can use this repository to reproduce the setup. The user supplies the hostnames and the inference credential; everything else is derived from the templates and scripts.

Use [gateway-settings.env.example](gateway-settings.env.example) as the checklist for input values. Copy it outside the repository or make a local, ignored `gateway-settings.env` file. Do not place an actual token in either file.

## Required user inputs

1. The inference router origin, for example `https://router.example.com`.
2. The remote SSH destination, for example `user@cpu-host.example.com` or a configured SSH alias.
3. The inference credential, provided through the OS credential store or a mode-`0600` local file. A raw token is not repository input and must not be logged.

Defaults provide `gpuheater` as the provider ID and `kimi-k3.1` as a sample model alias. Change the model slug, catalog, or provider ID only when the user's deployment needs it. Confirm model metadata against the actual backend instead of assuming that the example's modalities and context window apply everywhere.

## How to work as the agent

- Read this file and [docs/validation.md](docs/validation.md) before editing anything.
- Work idempotently and show which host receives each command.
- Back up files before modifying them. A dry run must not install helpers, start services, or modify SSH targets.
- Keep credentials out of prompts, diffs, tool output, service definitions, git commits, and remote process arguments.
- Never rewrite `.codex-global-state.json` to force project or onboarding restoration.
- Do not patch ChatGPT binaries.
- Do not interrupt an active turn or restart the desktop app without telling the user. Arrange the final restart after producing the working configuration.
- Preserve existing model providers, projects, plugins, MCP settings, sandbox choices, and permissions. Do not replace an existing remote `config.toml` with an example wholesale.
- If a bootstrap prerequisite or remote check fails, stop at that stage and report it. Do not claim that text-only setup proves image inference, account persistence, or background daemon availability.

## Stage 1: verify without changes

1. Check that the repository tests pass with `make check`.
2. Confirm local Codex is configured for the intended user account and model catalog. Read `python3 src/configure_gateway.py status` without printing auth helpers or token files.
3. Confirm `ssh <REMOTE_SSH_DESTINATION>` works non-interactively, including the intended remote user and key.
4. Check remote CPU architecture, remote `$HOME`, `systemctl --user`, and the remote `codex --version`.
5. If Codex is absent remotely, use the official standalone installer. If its version differs materially from the desktop package, stop and choose compatible versions.
6. Verify that the model catalog contains the chosen slug and truthful `input_modalities`. Confirm that `codex debug models` accepts its schema.

## Stage 2: desktop proxy and dual authentication

1. Install `src/gateway_proxy.py` and the appropriate auth-helper configuration outside the repository, as described in [README.md](README.md).
2. Keep the helper command from an existing provider configuration, or create it from the user's credential store. A command helper may read a keychain item or a mode-`0600` token file; never substitute the token into generated text.
3. Render the launchd template with absolute local paths and the user's inference origin. Start or restart only the loopback proxy. Keep the old proxy running until its replacement has been validated on a separate port when an agent is currently using that proxy.
4. Preview and apply the manager configuration:

   ```bash
   python3 src/configure_gateway.py custom --provider <PROVIDER_ID> --model <MODEL_SLUG> --catalog <CATALOG>
   python3 src/configure_gateway.py custom --provider <PROVIDER_ID> --model <MODEL_SLUG> --catalog <CATALOG> --apply
   ```

   `requires_openai_auth = true` belongs to this desktop configuration. Existing command-backed auth is migrated into the proxy's helper file, and timestamps are saved in a mode-`0600` configuration backup.

5. Prove that the substituted upstream header works before restarting the desktop app. Use [docs/validation.md](docs/validation.md) and a full turn through the proxy. Test a distinct port for ongoing sessions when needed.

## Stage 3: remote SSH host

Start from [templates/remote-config.toml.example](templates/remote-config.toml.example). It deliberately differs from the desktop dual-auth configuration.

1. Back up any existing remote config, catalog, proxy, and service before editing them.
2. Copy the proxy and the verified catalog to the remote host. Use paths below the actual remote user's home, not the laptop's paths.
3. Merge the remote provider settings:
   - `model` is the selected inference alias.
   - `model_provider` is the selected provider ID.
   - `model_catalog_json` uses the absolute remote catalog path.
   - `base_url` targets the remote loopback proxy.
   - `wire_api = "responses"`.
   - `requires_openai_auth = false` **only on this remote daemon**, unless the deployment also needs ChatGPT-authenticated remote inference. Do not force an unavailable ChatGPT login onto the CPU host.
   - Keep or configure a command-backed provider helper for its own credential file. The remote proxy separately uses the same helper pattern for upstream authentication.
4. Render [templates/codex-gateway-proxy.service](templates/codex-gateway-proxy.service) with the remote origin. Keep the token in the mode-`0600` remote credential file; do not place it in the unit.
5. Validate the remote model catalog, proxy, and inference before changing the selected default model.
6. If an old app-server is unmanaged, migrate it using a packaged Codex installation and `codex app-server daemon bootstrap`. Do not simply kill an app-server with active user work to force migration.
7. When configuration or catalog code changes require it, restart the managed daemon and proxy. Verify:

   ```bash
   ~/.local/bin/codex debug models
   ~/.local/bin/codex app-server daemon version
   systemctl --user is-active codex-gateway-proxy.service
   ```

   For any Docker or LXC isolation caveats, retain the user's chosen security model rather than enabling `danger-full-access` by default.

## Stage 4: register and recover SSH in the desktop UI

1. Add or enable the host in `Settings → Connections` and save the remote project. If no explicit alias exists in `~/.ssh/config`, add one as recommended by the remote-connections documentation.
2. Enable automatic connection once after account and project persistence works. Do not edit `.codex-global-state.json` to do this.
3. Restart the desktop app only after telling the user. Let the initial account and SSH initialization finish rather than immediately clicking Connect again.
4. Repeat a full app restart to confirm that the project and connection remain. See the restart matrix in [docs/validation.md](docs/validation.md).

## Definition of done

Do not stop after files are installed. Confirm every applicable item:

- The custom model returns a full turn through the proxy.
- A screenshot works through the same custom provider intended to support it.
- OpenAI and custom-provider switching preserves the custom proxy configuration and catalog.
- The account has `hasAccount=true`, projects persist across two app restarts, and first-time onboarding does not restart.
- The remote model catalog and proxy are healthy, and the remote daemon is managed.
- A fresh SSH connection restores `Temp 1` or the user's actual selected project without replacing hosts or duplicating projects.
- No token, private hostname, account identifier, or local private path was introduced into the repository.
