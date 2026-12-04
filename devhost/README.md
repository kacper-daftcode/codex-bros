# devhost

Turn a fresh Linux dev host into a full agent box with one command from your laptop, then do every sign-in with one more:

```bash
devhost/devhost setup  user@devhost   # install + configure everything (idempotent)
devhost/devhost login  user@devhost   # Claude, Codex and Antigravity sign-ins
devhost/devhost status user@devhost   # what is installed, running and signed in
```

After that, T3 Code needs one manual step on the laptop: **Settings → Environments → Add environment → SSH → `user@devhost`**. T3 has no CLI or deep link for adding SSH environments, and it keeps them in an encrypted catalog.

The driver (`devhost/devhost`) runs on macOS with the stock `/bin/bash` 3.2 and on Linux. Everything on the host happens as your user. `sudo` is used only to enable linger, and only if it works without a password.

## What you get on the host

| Piece | Where |
| --- | --- |
| Claude Code, Codex, OpenCode, Antigravity CLI (`agy`), T3 runtime | `~/.local/bin` (OpenCode lives in `~/.opencode/bin` and is linked there). `~/.local/bin` is on the login-shell `PATH`. |
| codex-bros gateway proxy | systemd user unit `codex-<provider>-proxy.service` on `127.0.0.1:18100`. It reads the router key from `~/.config/gpuheater/api-key` (0600). |
| Codex model catalog | `~/.codex/model-catalogs/<provider>.json`, built from your models spec. devhost keeps the spec it was built from as `<provider>.devhost-spec.json`, so a hand-written codex-bros `<provider>.spec.json` is never touched. |
| Codex config | `~/.codex/config.toml`: router models by default (`--codex-default openai` keeps OpenAI as the default and adds `codex --profile <provider>`) |
| T3's Codex home | `~/.codex-t3`, OpenAI models. `auth.json` is a symlink to `../.codex/auth.json`, so one ChatGPT login serves both homes. |
| OpenCode config | `~/.config/opencode/opencode.json`: the router provider, its models with reasoning variants, and a whitelist. OpenCode v2 runs one background service per user (`opencode serve --service`, also what T3 starts) on `127.0.0.1:49374` by default. If another user's service already holds that port, setup gives this user its own port with `opencode service set port <n>`. |
| T3 provider settings | `~/.t3/userdata/settings.json` `providerInstances`: codex (`~/.codex-t3`), claudeAgent, opencode, antigravity, all with absolute binary paths |
| Codex app-server daemon | `codex app-server daemon bootstrap`. It restarts only when the config or catalog changed, and an unmanaged app-server is never killed. The managed daemon runs its own pinned copy of codex; `--upgrade` updates it to the CLI's version with `codex app-server daemon update --from-cli`. |

If Codex's Linux sandbox cannot start on the host, the Codex sandbox is set to `danger-full-access` with `approval_policy = "never"` (with a comment in `config.toml`). Setup checks this with `unshare -Ur true` and then with Codex itself (`codex sandbox -- true` in a throwaway `CODEX_HOME`), which also catches Ubuntu's AppArmor user-namespace restriction. Typical cases are LXC containers without user namespaces. The proxy unit's systemd hardening is probed separately with a throwaway `systemd-run --user` unit: it keeps `PrivateTmp`/`Protect*` when that works (also in many LXC containers) and drops them otherwise. Both results are reported in the setup log, in `--dry-run` too.

Codex older than 0.167 stops the setup with a hint to rerun with `--upgrade`: the shared `~/.codex-t3/auth.json` symlink needs its atomic, lock-sharing auth writes, and `codex app-server daemon` needs it too.

## Quick start

1. **SSH key login** must work without prompts. devhost uses `ssh -o BatchMode=yes`:

   ```bash
   ssh-copy-id user@devhost && ssh user@devhost true
   ```

2. **Laptop config** in `~/.config/devhost/config`. It holds `KEY=VALUE` lines and is parsed, not sourced. Environment variables override it.

   ```bash
   mkdir -p -m 700 ~/.config/devhost
   cat > ~/.config/devhost/config <<'EOF'
   DEVHOST_ROUTER_ORIGIN=https://router.example.com
   EOF
   ```

   The repository ships no router origin on purpose, and `devhost setup` stops until you set one.

3. **Models spec.** Copy the example and fill in your router's models (slugs, context window, max output, reasoning levels):

   ```bash
   cp devhost/models.spec.example.json ~/.config/devhost/models.spec.json
   ```

4. **Router key** on the laptop in a mode-0600 file. The default is `~/.config/gpuheater/api-key`:

   ```bash
   mkdir -p -m 700 ~/.config/gpuheater
   (umask 077; read -rs KEY && printf '%s\n' "$KEY" > ~/.config/gpuheater/api-key; unset KEY)
   ```

5. Run `devhost setup user@devhost`, then `devhost login user@devhost`, then add the SSH environment in T3.

## `devhost setup <ssh-target>`

1. Checks the laptop side: the origin (https, no whitespace or `%`), the spec, and the key file and its mode. It also reads the local T3 version (`t3 --version`) so the host runtime matches the desktop app.
2. Checks `ssh -o BatchMode=yes`.
3. Streams a tarball over ssh (no scp needed) into a cleared `~/.cache/devhost/payload/`. The tarball holds `remote-setup.sh`, `devhost_merge.py`, `devhost_host.py`, `opencode.template.json`, the proxy scripts from `src/`, the unit template and your spec as `models.spec.json`.
4. Pushes the router key **over ssh stdin**, never as an argument, to `~/.config/gpuheater/api-key` (0600, atomic). It does this only when the host has no key yet, or with `--force-key`.
5. Runs `bash -l ~/.cache/devhost/payload/remote-setup.sh --origin … [flags]` over `ssh -t` and streams its step log and summary.

| Option | Meaning |
| --- | --- |
| `--proxy-port N` | Proxy port on the host (default 18100) |
| `--codex-default gpuheater\|openai` | Default provider of `~/.codex` |
| `--default-model SLUG`, `--opencode-models a,b` | Override the default model and the OpenCode whitelist |
| `--no-daemon`, `--no-t3-runtime` | Skip the Codex app-server daemon or the T3 runtime preinstall |
| `--upgrade` | Update tools that are already installed |
| `--force-key` | Replace the router key on the host, for example after the router rejected it |
| `--dry-run` | Upload the payload and let the host report what it would change; the key is not pushed |

The installers are downloaded to a temp dir and run with `bash`, never `curl | sh`. Rerunning setup is safe. Changed files are backed up as `<file>.bak-<timestamp>-<hex>`.

## `devhost login <ssh-target>`

Each step runs only when the host is not signed in yet, so rerunning is safe. Sign-in pages open in the laptop browser automatically (`--no-open` prints the URLs instead). A final status table follows.

1. **Claude Code.** Checked with `~/.local/bin/claude auth status --json`; only `loggedIn` and `authMethod` are printed.
   - Default: devhost runs `claude setup-token` **on the laptop** (browser approval) and reads the token from the terminal output. The transcript is a 0600 temp file, deleted right away. If the token cannot be read, devhost asks you to paste it (hidden input).
   - The token goes over ssh stdin into the host's `~/.claude/settings.json` as `env.CLAUDE_CODE_OAUTH_TOKEN` (dir 0700, file 0600, atomic merge). Onboarding is marked done in `~/.claude.json`.
   - One tiny `claude -p` request checks that the host can use the token. `claude auth status` only sees that a token is set, so when the host already has a setup-token, `devhost login` runs this check too and replaces a revoked or expired token.
   - `--reuse-claude-token` keeps one token in the macOS Keychain (service `devhost-claude-oauth-token`, account `$USER`) and reuses it for every host. It is minted on first use, and stored only after the host has used it successfully. If the host rejects the Keychain token, a new one is minted.
   - `--full-claude-login` instead runs `claude auth login --claudeai` on the host (open the URL, paste the code) and removes the setup-token from `settings.json`. Use it if you need Remote Control or claude.ai connectors.
2. **Codex.** Checked with `codex login status` for `CODEX_HOME=~/.codex`. If needed, devhost runs `codex login` on the host inside `ssh -L 1455:127.0.0.1:1455 -L 1457:127.0.0.1:1457`. The browser's OAuth redirect to `127.0.0.1:1455` travels through the tunnel to the host. If local port 1455 is busy, devhost stops and says so. It then makes sure `~/.codex-t3/auth.json` → `../.codex/auth.json` and checks both homes.
3. **Antigravity for T3.** T3 does not use the plain `agy` login. Each T3 Antigravity instance has a private profile, `~/.t3/userdata/providers/antigravity/<sha256hex(instance id)>`; for the default instance `antigravity` that is `ac0a3dfd…4c32`. devhost runs the same command T3 runs, with the same environment: `agy acp --gemini-dir <profile> --app-data-dir antigravity-acp --login`. You approve in the browser and paste the code shown on `antigravity.google` back into the terminal. Add `--agy-cli` to also sign in the plain CLI profile (`agy acp --login`).

`--only claude,codex,agy` limits the run to some of the steps.

### Which logins can be copied, and why most are not

| Tool | What devhost does | Why |
| --- | --- | --- |
| Claude Code | Mints a `claude setup-token` on the laptop and writes it on the host | The token lasts 1 year and is scoped to inference only. It is a plain access token with no refresh, so several hosts can use it (`--reuse-claude-token`). A per-host token (the default) can be revoked on its own on claude.ai. The laptop's own login (Keychain) is **not** copied: its refresh token is single-use, so whichever machine refreshes first would log the other out. |
| Codex (ChatGPT) | Runs a fresh `codex login` on the host through an ssh tunnel | ChatGPT refresh tokens rotate. Two machines sharing one `auth.json` log each other out within days, and a `codex login`/`logout` on one revokes the other. The laptop's `auth.json` is never copied. |
| Antigravity | Runs a fresh URL-and-code sign-in on the host, into T3's profile | Google OAuth tokens live in the laptop's Keychain in a different format. The Antigravity terms restrict using its OAuth credentials outside the official runtime, and the official SSH flow works anyway. T3's profile is separate from the CLI's, so the CLI needs its own sign-in if you use it (`--agy-cli`). |
| Router key | Copied over ssh stdin to a 0600 file | It is your own static API key; the proxy and OpenCode read it by path. |

## `devhost status <ssh-target>`

A read-only table:

- Binaries and their versions.
- Proxy unit state and the HTTP code of `GET /v1/models` through the proxy (200 means the router accepted the key).
- Catalog models, and the Codex default model and provider.
- Sign-in state for Claude, Codex (`~/.codex`, `~/.codex-t3`, the auth link) and Antigravity (T3 profile, checked by token file name only; CLI, checked with `agy usage`). `--no-agy-cli` skips the slower CLI probe.
- The OpenCode background service port and who holds it (flags a port held by another user).
- T3 `providerInstances`, linger, and the app-server daemon (managed, unmanaged, or not running) with its version, plus a hint when the daemon's package is older than the CLI.

No secrets are printed.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEVHOST_ROUTER_ORIGIN` | *(none, required for setup)* | Router origin, `https://…`, with or without `/v1` |
| `DEVHOST_ROUTER_KEY_FILE` | `~/.config/gpuheater/api-key` | Laptop file with the router key |
| `DEVHOST_CATALOG_SPEC` | `~/.config/devhost/models.spec.json` | Models spec (see `models.spec.example.json`) |
| `DEVHOST_PROVIDER_ID` / `DEVHOST_PROVIDER_NAME` | `gpuheater` / the id | Codex and OpenCode provider id and display name |
| `DEVHOST_DEFAULT_MODEL` | first spec model | Default router model |
| `DEVHOST_PROXY_PORT` | `18100` | Proxy port on the host |
| `DEVHOST_OPENCODE_MODELS` | all spec models | OpenCode whitelist (comma list) |
| `DEVHOST_CODEX_DEFAULT` | `gpuheater` | `gpuheater` or `openai` |
| `DEVHOST_CLAUDE_KEYCHAIN_SERVICE` | `devhost-claude-oauth-token` | Keychain item for `--reuse-claude-token` |
| `DEVHOST_T3_AGY_INSTANCE` | `antigravity` | T3 Antigravity instance id |
| `DEVHOST_NO_OPEN` | `0` | `1` prints sign-in URLs instead of opening them |
| `DEVHOST_CONFIG` | `~/.config/devhost/config` | Path of the config file |

## Security notes

- Secrets travel only on ssh **stdin**: the router key, and the Claude token when it is pushed. On the laptop the Claude token is stored in the Keychain through `security -i`, which reads the command from stdin. No secret appears in a process argument list, a log, or the output.
- Temp files are 0600 in a private temp dir and are removed on exit, including on Ctrl-C. The scripts never use `set -x`.
- The config file is parsed line by line, and only `DEVHOST_*` keys are read; it is never `source`d.
- `devhost login` and `devhost status` do not need the payload. The driver sends the small host helper (`remote/devhost_host.py`) inline, and it only reads state or merges the Claude settings.

## Troubleshooting

- **`cannot reach … with ssh BatchMode`**: set up key login and accept the host key once with `ssh user@devhost true`.
- **`GET /v1/models -> 502 … rejected the gateway credential`** in the setup summary: the router rejected the key. Fix the key file on the laptop, then run `devhost setup user@devhost --force-key`.
- **`systemd --user is not reachable`**: run `sudo loginctl enable-linger $USER` on the host, reconnect, and rerun setup.
- **`local port 1455 is busy`**: another `codex login` or app is listening on the laptop. Close it and rerun `devhost login … --only codex`.
- **Claude token not captured**: paste it when asked. The `claude setup-token` output stays on screen.
- **`opencode … Managed service port 49374 … is already in use`**: another user's OpenCode service holds the default port. Rerun `devhost setup` (it sets a per-user port), or run `opencode service set port <port>` on the host.
- **`codex … is too old`**: rerun `devhost setup user@devhost --upgrade`.

## Files

- `devhost`: the laptop driver.
- `remote/remote-setup.sh`: the host-side setup, run by `devhost setup`. It can also run straight from a checkout on the host with `--spec`.
- `remote/devhost_merge.py`: the JSON/TOML/unit merges used by `remote-setup.sh`.
- `remote/devhost_host.py`: the login and status helper used by `devhost login` and `devhost status`.
- `remote/opencode.template.json`: the OpenCode config template.
- `models.spec.example.json`: an example models spec with placeholder models.

Tests: `make check` (unit tests in `tests/test_devhost.py` and `tests/test_devhost_host.py`, `bash -n` on both scripts, and `shellcheck` when it is installed).
