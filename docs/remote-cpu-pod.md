# Always-on CPU host

Use SSH for the connection, not for model inference. The remote Codex daemon runs shell commands and project tools; model requests go to your separate inference endpoint.

For an end-to-end agent-orientated recipe, use [../AGENT_SETUP.md](../AGENT_SETUP.md). That procedure separates desktop dual-auth from the remote daemon's own credential helper.

```text
Desktop app → SSH → packaged remote Codex/daemon → remote files and tools
                         ↘ Responses gateway → model endpoint
```

## Prepare the host

1. Add the host as a concrete alias in `~/.ssh/config` and verify `ssh devbox` works with a key. Use a least-privilege account and a private network or VPN.
2. Install a packaged Codex release compatible with the desktop app on the remote Linux host. The standalone installer is documented by OpenAI:

   ```bash
   curl -fsSL https://chatgpt.com/codex/install.sh | sh
   ```

   A manually copied standalone binary can lack the package needed by the managed daemon. Confirm a non-interactive login shell can find `codex` through `~/.local/bin`.

3. Start durable management:

   ```bash
   ~/.local/bin/codex app-server daemon bootstrap
   ~/.local/bin/codex app-server daemon version
   ```

   Expected: a running managed app-server with its own package and PID management. An ordinary process started through an SSH session is not an equivalent availability test.

4. Configure the remote provider using Linux paths. Keep separate model and proxy credentials in appropriately restricted files and enable the proxy through a user service where needed.
5. Connect the host in desktop `Settings → Connections`, choose or enable it, and save the remote project. Re-enable automatic connection once after fixing account/project restoration.

## Verify what survives

- `codex debug models` shows the intended slug and `["text","image"]` for a multimodal deployment.
- The remote proxy is active and enabled through its service manager.
- Start a short task, close the laptop UI, reconnect later, and inspect the remote result.
- Restart the app twice: the account projects remain, the SSH host reconnects, and the selected project is restored.

An SSH reconnection can take several seconds while the account and remote handshake initialize. Do not manually race it during normal startup.
