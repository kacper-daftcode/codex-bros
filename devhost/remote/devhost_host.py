#!/usr/bin/env python3
"""Host-side helper for the laptop driver `devhost login` and `devhost status`.

The driver does not depend on the setup payload for these commands: it sends
this file inline (base64 in `python3 -I -c`) over ssh and runs one subcommand.
Secrets only ever arrive on stdin and are never printed.

Subcommands:
  claude-token        stdin: a `claude setup-token` token. Merges it into
                      ~/.claude/settings.json env.CLAUDE_CODE_OAUTH_TOKEN
                      (dir 0700, file 0600, atomic) and marks onboarding done
                      in ~/.claude.json.
  claude-clear-token  removes env.CLAUDE_CODE_OAUTH_TOKEN (before a full login).
  claude-status       "yes <authMethod>" | "no -" | "missing -" | "error -".
  claude-probe        one tiny inference with the configured login: "ok" | "failed".
  codex-status        one line per Codex home: "<label> yes|no|missing".
  codex-t3-link       ensures ~/.codex-t3/auth.json -> ../.codex/auth.json.
  agy-status          "t3 yes|no" and, with --cli, "cli yes|no|missing|unknown".
  status              the full non-interactive status table.
  extract-token FILE  (laptop side) the last `claude setup-token` token in a
                      terminal transcript; --width COLUMNS undoes terminal wrapping.
  port-owner          who listens on 127.0.0.1:PORT: free | pid | mine | other <uid>.
  free-port           the first port from --start with no listener.
  daemon-info         stdin: `codex app-server daemon version` JSON ->
                      "<kind> <app-server> <managed package> <cli>" ("-" when unknown).

Standard library only; works with Python 3.8+ (tomllib is used when present).
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
BIN = HOME / ".local" / "bin"
TOKEN_RE = re.compile(r"^sk-ant-oat01-[A-Za-z0-9_-]{20,}$")
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
T3_USERDATA = HOME / ".t3" / "userdata"
CODEX_HOMES = (("~/.codex", HOME / ".codex"), ("~/.codex-t3", HOME / ".codex-t3"))
T3_AUTH_LINK_TARGET = "../.codex/auth.json"
# OpenCode v2's managed background service (`opencode serve --service`, also what
# T3 starts when serverUrl is empty) listens here unless `opencode service set port`.
OPENCODE_SERVICE_PORT = 49374


class HostError(Exception):
    pass


# --- Small file helpers -----------------------------------------------------------------------


def load_json_object(path):
    """Return the JSON object in path, {} when the file is absent; refuse anything else."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise HostError(f"{path} is not valid JSON ({error}); left unchanged") from None
    if not isinstance(data, dict):
        raise HostError(f"{path} does not hold a JSON object; left unchanged")
    return data


def atomic_write_json(path, data, mode=0o600):
    """Write JSON next to path and rename it over path; the file never exists half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def run(command, env=None, timeout=30, cwd=None):
    """Run a command and return (returncode, stdout, stderr); 127 when it is missing."""
    try:
        result = subprocess.run(
            command, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except FileNotFoundError:
        return 127, "", ""
    except subprocess.TimeoutExpired:
        return 124, "", ""
    except OSError:
        return 126, "", ""
    return result.returncode, result.stdout, result.stderr


# --- Claude -----------------------------------------------------------------------------------


def validate_token(token):
    token = token.strip()
    if not TOKEN_RE.match(token):
        raise HostError("the input is not a Claude setup-token (sk-ant-oat01-...)")
    return token


ANSI_PATTERNS = (
    re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"),  # OSC
    re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]"),  # CSI
    re.compile(r"\x1b[@-Z\\-_]"),  # other two-byte escapes
)
# Whitespace and box-drawing characters a TUI puts around a wrapped line.
LINE_FRAME = " \t\u2500\u2501\u2502\u2503\u250c\u2510\u2514\u2518\u256d\u256e\u256f\u2570\u2575\u2577"
TOKEN_PREFIX = "sk-ant-oat01-"
TOKEN_CHARS = re.compile(r"[A-Za-z0-9_-]+")


def strip_terminal(text):
    for pattern in ANSI_PATTERNS:
        text = pattern.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def extract_claude_token(text, width=0):
    """The last setup-token in a terminal transcript; "" when there is none.

    A terminal narrower than the ~108-character token wraps it over several
    lines. With the terminal width known, a token that runs to the end of a
    full-width line is joined with the following lines that consist only of
    token characters, up to the first line that is not full (the last piece).
    Without a width nothing is joined (a wrapped token then fails validation
    on the host and the driver asks for a paste).
    """
    lines = [line.strip(LINE_FRAME) for line in strip_terminal(text).split("\n")]

    def full(index):
        # Frame-stripped content of a wrapped line fills the width, minus a box border and padding.
        return width > 0 and len(lines[index]) >= width - 6

    found = []
    for index, line in enumerate(lines):
        for match in re.finditer(re.escape(TOKEN_PREFIX) + r"[A-Za-z0-9_-]*", line):
            token = match.group(0)
            current = index
            if match.end() == len(line):
                while full(current) and current + 1 < len(lines) and TOKEN_CHARS.fullmatch(lines[current + 1]):
                    current += 1
                    token += lines[current]
            if len(token) >= len(TOKEN_PREFIX) + 40:
                found.append(token)
    return found[-1] if found else ""


def command_extract_token(arguments):
    with open(arguments.file, "rb") as handle:
        text = handle.read().decode("utf-8", "replace")
    print(extract_claude_token(text, arguments.width))
    return 0


def merge_claude_token(settings, token):
    """settings.json with env.CLAUDE_CODE_OAUTH_TOKEN = token; returns (new, changed)."""
    merged = dict(settings)
    env = merged.get("env")
    if env is None:
        env = {}
    if not isinstance(env, dict):
        raise HostError("env in ~/.claude/settings.json is not an object; left unchanged")
    env = dict(env)
    changed = env.get(TOKEN_ENV) != token
    env[TOKEN_ENV] = token
    merged["env"] = env
    return merged, changed


def clear_claude_token(settings):
    """settings.json without env.CLAUDE_CODE_OAUTH_TOKEN; returns (new, changed)."""
    env = settings.get("env")
    if not isinstance(env, dict) or TOKEN_ENV not in env:
        return dict(settings), False
    merged = dict(settings)
    env = {key: value for key, value in env.items() if key != TOKEN_ENV}
    if env:
        merged["env"] = env
    else:
        merged.pop("env", None)
    return merged, True


def mark_onboarding(state):
    """~/.claude.json with hasCompletedOnboarding true; returns (new, changed)."""
    if state.get("hasCompletedOnboarding") is True:
        return dict(state), False
    merged = dict(state)
    merged["hasCompletedOnboarding"] = True
    return merged, True


def claude_paths():
    return HOME / ".claude", HOME / ".claude" / "settings.json", HOME / ".claude.json"


def command_claude_token(arguments):
    token = validate_token(sys.stdin.read())
    directory, settings_path, state_path = claude_paths()
    private_dir(directory)
    merged, changed = merge_claude_token(load_json_object(settings_path), token)
    if changed or not settings_path.exists():
        atomic_write_json(settings_path, merged)
    os.chmod(settings_path, 0o600)
    try:
        state, state_changed = mark_onboarding(load_json_object(state_path))
    except HostError as error:
        print(f"warning: {error}", file=sys.stderr)
    else:
        if state_changed:
            atomic_write_json(state_path, state)
    print("changed" if changed else "unchanged")
    return 0


def command_claude_clear_token(arguments):
    _, settings_path, _ = claude_paths()
    merged, changed = clear_claude_token(load_json_object(settings_path))
    if changed:
        atomic_write_json(settings_path, merged)
    print("changed" if changed else "unchanged")
    return 0


def parse_claude_status(text):
    """`claude auth status --json` -> (logged_in, auth_method); never returns account details."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return False, "-"
    if not isinstance(data, dict):
        return False, "-"
    logged_in = data.get("loggedIn") is True
    method = data.get("authMethod")
    return logged_in, str(method) if logged_in and method else "-"


def claude_status():
    binary = BIN / "claude"
    if not os.access(binary, os.X_OK):
        return "missing", "-"
    code, stdout, _ = run([str(binary), "auth", "status", "--json"], timeout=60)
    if code in (124, 126, 127):
        return "error", "-"
    logged_in, method = parse_claude_status(stdout)
    return ("yes" if logged_in else "no"), method


def command_claude_status(arguments):
    print(" ".join(claude_status()))
    return 0


def command_claude_probe(arguments):
    binary = BIN / "claude"
    if not os.access(binary, os.X_OK):
        print("failed")
        return 0
    code, stdout, _ = run(
        [str(binary), "-p", "Reply with the single word OK.", "--max-turns", "1"],
        timeout=arguments.timeout,
        cwd=str(HOME),
    )
    print("ok" if code == 0 and stdout.strip() else "failed")
    return 0


# --- Codex ------------------------------------------------------------------------------------


def codex_logged_in(home):
    binary = BIN / "codex"
    if not os.access(binary, os.X_OK):
        return "missing"
    env = dict(os.environ, CODEX_HOME=str(home))
    code, _, _ = run([str(binary), "login", "status"], env=env, timeout=60)
    if code == 0:
        return "yes"
    return "no" if code == 1 else "error"


def t3_auth_link_state(t3_home=None, codex_home=None):
    """State of ~/.codex-t3/auth.json: link | link-dangling | other-link | file | absent."""
    t3_home = t3_home or HOME / ".codex-t3"
    codex_home = codex_home or HOME / ".codex"
    link = t3_home / "auth.json"
    if link.is_symlink():
        target = os.readlink(link)
        resolved = (link.parent / target).resolve(strict=False)
        if resolved != (codex_home / "auth.json").resolve(strict=False):
            return "other-link"
        return "link" if resolved.exists() else "link-dangling"
    if link.exists():
        return "file"
    return "absent"


def ensure_t3_auth_link(t3_home=None, codex_home=None):
    t3_home = t3_home or HOME / ".codex-t3"
    state = t3_auth_link_state(t3_home, codex_home)
    if state == "absent":
        private_dir(t3_home)
        os.symlink(T3_AUTH_LINK_TARGET, t3_home / "auth.json")
        state = t3_auth_link_state(t3_home, codex_home)
        return state, True
    return state, False


def command_codex_status(arguments):
    for label, home in CODEX_HOMES:
        print(f"{label} {codex_logged_in(home)}")
    print(f"t3-auth-link {t3_auth_link_state()}")
    return 0


def command_codex_t3_link(arguments):
    state, created = ensure_t3_auth_link()
    print(f"{state} {'created' if created else 'kept'}")
    return 0


# --- Antigravity ------------------------------------------------------------------------------


def antigravity_profile(instance_id="antigravity", userdata=None):
    """T3's private --gemini-dir: <userdata>/providers/antigravity/<sha256hex(instance id)>."""
    userdata = userdata or T3_USERDATA
    key = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
    return userdata / "providers" / "antigravity" / key


# File-based token store names used by agy's ACP login (1.5.x writes
# antigravity-oauth-token; acp_token.json is kept for older builds).
AGY_TOKEN_FILES = ("antigravity-oauth-token", "acp_token.json")


def agy_t3_logged_in(instance_id="antigravity"):
    # By name only: the token file is never opened.
    app_data = antigravity_profile(instance_id) / "antigravity-acp"
    return "yes" if any((app_data / name).is_file() for name in AGY_TOKEN_FILES) else "no"


def agy_cli_logged_in():
    binary = BIN / "agy"
    if not os.access(binary, os.X_OK):
        return "missing"
    env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    code, stdout, stderr = run([str(binary), "usage"], env=env, timeout=45)
    if code in (124, 126, 127):
        return "unknown"
    if "please sign in" in (stdout + stderr).lower():
        return "no"
    return "yes" if code == 0 else "unknown"


def command_agy_status(arguments):
    print(f"t3 {agy_t3_logged_in(arguments.instance)}")
    if arguments.cli:
        print(f"cli {agy_cli_logged_in()}")
    return 0


# --- Ports and the app-server daemon -----------------------------------------------------------

# Listeners that block binding 127.0.0.1:PORT: loopback, any address (v4) and :: (v6 dual stack).
BLOCKING_ADDRESSES = {"0100007F", "00000000", "0" * 32, "0000000000000000FFFF00000100007F"}


def tcp_listeners(texts):
    """/proc/net/tcp{,6} texts -> [(address_hex, port, uid, inode)] of LISTEN sockets."""
    listeners = []
    for text in texts:
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A" or ":" not in fields[1]:
                continue
            address, port = fields[1].rsplit(":", 1)
            try:
                listeners.append((address.upper(), int(port, 16), int(fields[7]), fields[9]))
            except ValueError:
                continue
    return listeners


def read_proc_net():
    texts = []
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii", errors="replace") as handle:
                texts.append(handle.read())
        except OSError:
            pass
    return texts


def socket_inodes(pid):
    """Inodes of the sockets process pid holds (only readable for our own processes)."""
    inodes = set()
    directory = f"/proc/{pid}/fd"
    try:
        names = os.listdir(directory)
    except OSError:
        return inodes
    for name in names:
        try:
            target = os.readlink(os.path.join(directory, name))
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    return inodes


def port_owner(port, listeners, uid, pid_inodes=()):
    """("free"|"pid"|"mine"|"other", uid): who blocks binding 127.0.0.1:port."""
    blocking = [entry for entry in listeners if entry[1] == port and entry[0] in BLOCKING_ADDRESSES]
    if not blocking:
        return "free", None
    if any(entry[3] in pid_inodes for entry in blocking):
        return "pid", uid
    foreign = [entry[2] for entry in blocking if entry[2] != uid]
    if foreign:
        return "other", foreign[0]
    return "mine", uid


def command_port_owner(arguments):
    inodes = socket_inodes(arguments.pid) if arguments.pid else set()
    kind, owner = port_owner(arguments.port, tcp_listeners(read_proc_net()), os.getuid(), inodes)
    print(f"other {owner}" if kind == "other" else kind)
    return 0


def first_free_port(start, listeners, count=500):
    taken = {entry[1] for entry in listeners if entry[0] in BLOCKING_ADDRESSES}
    for port in range(start, min(start + count, 65536)):
        if port not in taken:
            return port
    return None


def command_free_port(arguments):
    port = first_free_port(arguments.start, tcp_listeners(read_proc_net()), arguments.count)
    if port is None:
        print(f"error: no free port in {arguments.start}..{arguments.start + arguments.count - 1}", file=sys.stderr)
        return 1
    print(port)
    return 0


def opencode_binary():
    binary = BIN / "opencode"
    return binary if os.access(binary, os.X_OK) else HOME / ".opencode" / "bin" / "opencode"


def opencode_service_port(binary=None):
    """(port, configured) of the OpenCode background service; None when opencode is missing."""
    binary = binary or opencode_binary()
    if not os.access(binary, os.X_OK):
        return None, False
    code, stdout, _ = run([str(binary), "service", "get", "port"], timeout=30)
    value = stdout.strip()
    if code == 0 and value.isdigit():
        return int(value), True
    return OPENCODE_SERVICE_PORT, False


def daemon_info(text):
    """`codex app-server daemon version` JSON -> (kind, app-server, managed package, cli versions)."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = None
    if not isinstance(data, dict):
        return "none", "", "", ""
    cli = str(data.get("cliVersion") or "")
    if data.get("status") != "running":
        return "none", "", str(data.get("managedCodexVersion") or ""), cli
    kind = "managed" if data.get("backend") else "unmanaged"
    return kind, str(data.get("appServerVersion") or ""), str(data.get("managedCodexVersion") or ""), cli


def daemon_kind(text):
    """(kind, app-server version); kind is managed|unmanaged|none."""
    kind, version, _, _ = daemon_info(text)
    return kind, version


def command_daemon_info(arguments):
    print(" ".join(value or "-" for value in daemon_info(sys.stdin.read())))
    return 0


# --- Full status ------------------------------------------------------------------------------


def first_line(text):
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def tool_version(binary):
    if not os.access(binary, os.X_OK):
        return "missing"
    code, stdout, stderr = run([str(binary), "--version"], timeout=30)
    if code != 0:
        return "unknown"
    return first_line(stdout) or first_line(stderr) or "unknown"


def unit_port(text):
    """GATEWAY_PROXY_PORT from a rendered unit file, or None."""
    port = None
    for line in text.splitlines():
        match = re.match(r"^\s*Environment=\"?GATEWAY_PROXY_PORT=(\d+)\"?\s*$", line)
        if match:
            port = int(match.group(1))
    return port


def catalog_slugs(data):
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [str(model.get("slug")) for model in models if isinstance(model, dict) and model.get("slug")]


def codex_defaults(text):
    """(model, model_provider) of the root table of a Codex config.toml."""
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return "invalid", "invalid"
        return str(data.get("model") or "-"), str(data.get("model_provider") or "openai (default)")
    values = {}
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            break
        match = re.match(r'^\s*(model|model_provider)\s*=\s*"([^"]*)"', line)
        if match:
            values[match.group(1)] = match.group(2)
    return values.get("model", "-"), values.get("model_provider", "openai (default)")


def t3_provider_instances(data):
    instances = data.get("providerInstances") if isinstance(data, dict) else None
    if not isinstance(instances, dict):
        return []
    result = []
    for name, instance in instances.items():
        if not isinstance(instance, dict):
            continue
        enabled = instance.get("enabled")
        result.append(f"{name}{'' if enabled is not False else ' (disabled)'}")
    return result


def http_code(url, timeout=30):
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return str(response.status)
    except urllib.error.HTTPError as error:
        return str(error.code)
    except (urllib.error.URLError, OSError):
        return "no answer"


def systemctl_user(*arguments):
    env = dict(os.environ)
    runtime = f"/run/user/{os.getuid()}"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(runtime):
        env["XDG_RUNTIME_DIR"] = runtime
    return run(["systemctl", "--user", *arguments], env=env, timeout=20)


def tilde(path):
    text = str(path)
    home = str(HOME)
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def format_table(rows):
    width = max((len(label) for label, _ in rows), default=0)
    return "\n".join(f"  {label.ljust(width)}  {value}" for label, value in rows)


def collect_status(provider_id, proxy_port, agy_instance="antigravity", probe_agy_cli=True):
    rows = []
    opencode = opencode_binary()
    for name, binary in (
        ("claude", BIN / "claude"),
        ("codex", BIN / "codex"),
        ("opencode", opencode),
        ("agy", BIN / "agy"),
        ("t3", BIN / "t3"),
    ):
        rows.append((name, tool_version(binary)))

    unit = f"codex-{provider_id}-proxy.service"
    unit_path = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "systemd" / "user" / unit
    try:
        port = unit_port(unit_path.read_text(encoding="utf-8")) or proxy_port
    except OSError:
        port = proxy_port
    code, stdout, _ = systemctl_user("is-active", unit)
    state = stdout.strip() or ("unknown" if code in (124, 126, 127) else "inactive")
    models_code = http_code(f"http://127.0.0.1:{port}/v1/models")
    rows.append(("proxy", f"{unit} {state}, GET 127.0.0.1:{port}/v1/models -> {models_code}"))

    catalog = HOME / ".codex" / "model-catalogs" / f"{provider_id}.json"
    try:
        slugs = catalog_slugs(json.loads(catalog.read_text(encoding="utf-8")))
        rows.append(("catalog", ", ".join(slugs) if slugs else f"{tilde(catalog)} has no models"))
    except FileNotFoundError:
        rows.append(("catalog", f"missing ({tilde(catalog)})"))
    except (OSError, json.JSONDecodeError):
        rows.append(("catalog", f"unreadable ({tilde(catalog)})"))

    try:
        model, provider = codex_defaults((HOME / ".codex" / "config.toml").read_text(encoding="utf-8"))
        rows.append(("codex default", f"model {model}, provider {provider}"))
    except OSError:
        rows.append(("codex default", "no ~/.codex/config.toml"))
    profile = HOME / ".codex" / f"{provider_id}.config.toml"
    if profile.exists():
        rows.append(("codex profile", f"codex --profile {provider_id}"))

    service_port, configured = opencode_service_port(opencode)
    if service_port is not None:
        kind, owner = port_owner(service_port, tcp_listeners(read_proc_net()), os.getuid())
        holder = {
            "free": "not running",
            "mine": "running (this user)",
            "other": f"PORT HELD BY ANOTHER USER (uid {owner}): rerun devhost setup",
        }.get(kind, kind)
        origin = "set" if configured else "default"
        rows.append(("opencode service", f"127.0.0.1:{service_port} ({origin}), {holder}"))

    logged_in, method = claude_status()
    rows.append(("login claude", logged_in if method == "-" else f"{logged_in} ({method})"))
    for label, home in CODEX_HOMES:
        rows.append((f"login codex {label}", codex_logged_in(home)))
    rows.append(("codex-t3 auth.json", t3_auth_link_state()))
    rows.append(("login agy (T3)", agy_t3_logged_in(agy_instance)))
    if probe_agy_cli:
        rows.append(("login agy (CLI)", agy_cli_logged_in()))

    settings = T3_USERDATA / "settings.json"
    try:
        instances = t3_provider_instances(load_json_object(settings))
        rows.append(("t3 providers", ", ".join(instances) if instances else "none configured"))
    except HostError:
        rows.append(("t3 providers", "settings.json is invalid JSON"))

    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    code, stdout, _ = run(["loginctl", "show-user", user, "-p", "Linger", "--value"], timeout=15)
    rows.append(("linger", stdout.strip() if code == 0 and stdout.strip() else "unknown"))

    codex = BIN / "codex"
    if os.access(codex, os.X_OK):
        code, stdout, _ = run([str(codex), "app-server", "daemon", "version"], timeout=30)
        kind, version, package, cli = daemon_info(stdout) if code == 0 else ("none", "", "", "")
        if kind == "none":
            rows.append(("app-server daemon", "not running"))
        else:
            value = f"{kind} {version}".strip()
            if kind == "managed" and package and cli and package != cli:
                value += f" (package {package}, CLI {cli}: devhost setup --upgrade)"
            rows.append(("app-server daemon", value))
    else:
        rows.append(("app-server daemon", "codex missing"))
    return rows


def command_status(arguments):
    rows = collect_status(arguments.provider_id, arguments.proxy_port, arguments.agy_instance, not arguments.no_agy_cli)
    print(format_table(rows))
    return 0


# --- CLI --------------------------------------------------------------------------------------


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(prog="devhost_host.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, function):
        sub = commands.add_parser(name)
        sub.set_defaults(function=function)
        return sub

    add("claude-token", command_claude_token)
    add("claude-clear-token", command_claude_clear_token)
    add("claude-status", command_claude_status)
    sub = add("claude-probe", command_claude_probe)
    sub.add_argument("--timeout", type=int, default=120)
    add("codex-status", command_codex_status)
    add("codex-t3-link", command_codex_t3_link)
    sub = add("agy-status", command_agy_status)
    sub.add_argument("--instance", default="antigravity")
    sub.add_argument("--cli", action="store_true")
    sub = add("extract-token", command_extract_token)
    sub.add_argument("file")
    sub.add_argument("--width", type=int, default=0, help="terminal columns the transcript was written with")
    sub = add("port-owner", command_port_owner)
    sub.add_argument("--port", type=int, required=True)
    sub.add_argument("--pid", type=int, default=0, help="a listener held by this pid counts as 'pid'")
    sub = add("free-port", command_free_port)
    sub.add_argument("--start", type=int, required=True)
    sub.add_argument("--count", type=int, default=500)
    add("daemon-info", command_daemon_info)
    sub = add("status", command_status)
    sub.add_argument("--provider-id", default="gpuheater")
    sub.add_argument("--proxy-port", type=int, default=18100)
    sub.add_argument("--agy-instance", default="antigravity")
    sub.add_argument("--no-agy-cli", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    arguments = parse_arguments(argv)
    try:
        return arguments.function(arguments)
    except (HostError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
