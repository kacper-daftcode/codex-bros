# Validation checklist

## Capabilities

```bash
codex debug models | jq '.models[] | select(.slug == "kimi-k3.1") | {slug,input_modalities}'
```

Expect the exact selected model slug and its real modalities. `image` is required for screenshot attachments.

## Credential boundary

Run the proxy, then request a simple endpoint with an intentionally invalid client credential:

```bash
curl --fail --show-error \
  -H 'Authorization: Bearer dummy-client-token' \
  http://127.0.0.1:18100/v1/models -o /tmp/gateway-models.json
```

A successful response proves the upstream accepted the proxy's gateway credential rather than passing the dummy client token through. Review proxy logs to make sure no credential was emitted.

## Full turn

```bash
printf '%s\n' 'Reply with exactly GATEWAY_OK.' | \
  codex exec --skip-git-repo-check --cd /tmp --sandbox read-only
```

Use an isolated working directory for any other tool-loop test, and test attachment input separately with a harmless screenshot.

## Desktop restart matrix

For each of two complete app restarts:

- Custom model remains selected.
- No repeat first-time onboarding appears.
- Account-linked projects and chat history remain available.
- The automatic SSH connection restores after initialization.
- Screenshot attachment works in a fresh remote chat.

`hasAccount=true` in the current startup log should accompany project persistence. An automatic SSH connection and resuming a specific conversation are separate behaviors.

## Remote environment

```bash
codex app-server daemon version
systemctl --user is-active codex-your-proxy.service
```

Verify that a running managed daemon, not merely an SSH child process, survives reconnection. Keep a rollback copy of configuration files and note that a restart of the current app-server can interrupt active work.
