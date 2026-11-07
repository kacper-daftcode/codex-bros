# Codex Dual-Auth Gateway

Use self-hosted/custom models in Codex while keeping the signed-in ChatGPT UI.

The desktop UI, projects, onboarding state, and plugins keep using the ChatGPT identity. A loopback proxy supplies a separate credential to the custom Responses gateway. The user's OpenAI credential is not forwarded to that gateway.

## What the full setup required

| Layer | Why it was needed |
| --- | --- |
| Codex-compatible model catalog | Custom aliases must declare the real capabilities, including `text` and `image` for multimodal screenshots. |
| Responses proxy | It rewrites top-level `developer` input roles to `system` for chat-template models while preserving streaming and other request content. |
| Dual authentication | `requires_openai_auth = true` preserves the ChatGPT account used by desktop projects and onboarding state. |
| Gateway-owned upstream credential | Codex can use ChatGPT sign-in while the proxy, rather than the client, authenticates to the private inference router. |
| Persistent proxy | A launchd or systemd user service restarts the proxy when it exits. |
| Remote Codex environment | A packaged Codex installation and managed app-server daemon on the CPU host support reconnecting SSH projects and long-running work without keeping the laptop in the compute loop. |

The proxy does **not** patch the desktop application or its binaries.

## Give it to an AI agent

Point an agent at [AGENT_SETUP.md](AGENT_SETUP.md). It contains the complete desktop and remote-SSH procedure, including host preparation, backups, dual-auth, daemon bootstrap, service setup, and validation. The user only needs to provide the inference origin, SSH destination, and credential through a secure store.

Use [gateway-settings.env.example](gateway-settings.env.example) to collect those values without putting a token in the repository.

## Architecture

```text
ChatGPT desktop → account credentials for UI persistence
                ↓
        127.0.0.1 reverse proxy
                ↓  upstream Authorization supplied by the proxy
        custom Responses gateway → your model

Laptop SSH → managed Codex daemon on an always-on CPU host → custom model endpoint
```

Account authentication and inference authentication are deliberately separate. The proxy removes incoming `Authorization` and `ChatGPT-Account-ID` headers before setting the upstream gateway credential.

## Quick start

Requirements: Python 3.11+, an already working custom Responses endpoint, and the matching Codex model metadata.

1. Copy the proxy and credential configuration. Edit the helper's args for your credential store; do not put a credential in the repository.

   ```bash
   install -m 755 src/gateway_proxy.py ~/.codex/gateway_proxy.py
   install -m 600 templates/upstream-auth.example.json ~/.codex/gateway-upstream-auth.json
   ```

   The example reads a macOS Keychain item. On Linux, use a restricted helper such as `/usr/bin/cat` with a mode-`0600` token file.

2. Run the proxy in a separate terminal:

   ```bash
   GATEWAY_UPSTREAM_ORIGIN=https://router.example.com \
     python3 ~/.codex/gateway_proxy.py
   ```

3. Adapt `templates/models.example.json` to the model's actual modalities, context limits, reasoning settings, and API behavior. The example ID is an alias, not an assertion that every deployment supports it.

   ```bash
   install -m 600 templates/models.example.json ~/.codex/model-catalogs/custom.json
   ```

4. Preview and apply the provider configuration. Use your provider ID, model slug, and catalog path:

   ```bash
   python3 src/configure_gateway.py custom \
     --provider gpuheater --model kimi-k3.1 \
     --catalog ~/.codex/model-catalogs/custom.json

   python3 src/configure_gateway.py custom \
     --provider gpuheater --model kimi-k3.1 \
     --catalog ~/.codex/model-catalogs/custom.json --apply
   ```

   A mode-`0600` backup is created beside `config.toml`. Existing provider auth helpers migrate to the separate proxy credential file. Environment-based credentials and command-backed helpers are supported.

5. Return to the built-in provider without deleting your custom settings:

   ```bash
   python3 src/configure_gateway.py openai
   ```

6. Inspect the non-secret active settings:

   ```bash
   python3 src/configure_gateway.py status
   codex debug models
   ```

After changing the proxy, catalog, or provider configuration, restart the relevant proxy and desktop app. The current app-server may otherwise use older metadata.

## Services

- macOS: adapt `templates/com.example.codex-gateway-proxy.plist` with absolute Python, proxy, and auth-helper paths, then load it in the user launchd domain.
- Linux: adapt `templates/codex-gateway-proxy.service`, then enable it with `systemctl --user enable --now codex-gateway-proxy.service`. Use `templates/remote-config.toml.example` for a fresh remote provider configuration, but merge it conservatively into an existing host configuration rather than replacing it.

For an always-on CPU host and SSH projects, follow [docs/remote-cpu-pod.md](docs/remote-cpu-pod.md). Complete the [validation checklist](docs/validation.md) before calling the setup finished.

## Security boundaries

- No hostnames, credentials, or real account metadata are included.
- The proxy listens only on loopback.
- Plain HTTP is rejected except for a local test upstream.
- Credentials come from an environment variable or a helper invoked without a shell. No credential is logged.
- A token loaded by the proxy stays in process memory. Restart the proxy after rotating it.
- Catalog metadata must match the actual backend. Declaring image support cannot make a text-only backend multimodal.
- This proxy is intentionally small: it forwards Responses traffic and only rewrites top-level `developer` input roles. It is not a universal API protocol converter.
- Do not expose the proxy or the remote app-server directly on a public network.

The configuration tool defaults to a dry run, validates TOML and the model alias, and creates a backup before writing. Test it on a copy first when working with managed or organization-controlled settings.

## Related projects checked

- [Better Codex App Custom Provider Support](https://github.com/Keksuccino/Better-Codex-App-Custom-Provider-Support): selects providers per task but modifies the desktop application. This repository uses the documented provider configuration and a separate local proxy instead.
- [nonoroazoro/codex-dual-auth](https://github.com/nonoroazoro/codex-dual-auth): switches API/OAuth usage in Codex CLI, rather than the full persistent UI plus custom gateway setup.
- [codex-dual-auth-launcher](https://github.com/Rana-Faraz/codex-dual-auth-launcher): separates the account used for built-in connectors, a different dual-account problem.

## OpenAI documentation

- [Custom gateway and ChatGPT sign-in](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway)
- [Model catalogs](https://learn.chatgpt.com/docs/enterprise/roll-out-a-gateway)
- [Remote SSH connections](https://learn.chatgpt.com/docs/remote-connections)

Choose a license before publishing a public fork.
