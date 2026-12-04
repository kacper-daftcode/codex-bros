#!/usr/bin/env bash
# devhost remote setup: runs ON the dev host (Linux, user level) and turns it
# into an agent box: Claude Code, Codex, OpenCode, Antigravity, the T3 runtime,
# the codex-bros gateway proxy (systemd user unit), the Codex model catalog,
# Codex/OpenCode/T3 configuration and the Codex app-server daemon.
#
# Normally started by `devhost setup <host>` from the laptop, which streams the
# payload to ~/.cache/devhost/payload and pushes the router key to
# ~/.config/gpuheater/api-key first. Idempotent: rerun it at any time.
#
# Secrets: this script never reads, prints or passes the router key; it only
# references the key file by path (proxy helper config, OpenCode {file:...}).
set -euo pipefail
umask 077

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

PROVIDER_ID=gpuheater
PROVIDER_NAME=""
ORIGIN=""
DEFAULT_MODEL=""
PROXY_PORT=18100
CODEX_DEFAULT=""
SPEC=""
KEY_FILE="$HOME/.config/gpuheater/api-key"
OPENCODE_MODELS=""
T3_VERSION=""
NO_DAEMON=0
NO_T3_RUNTIME=0
UPGRADE=0
DRY_RUN=0
MIN_CODEX=0.167.0

usage() {
  cat <<'EOF'
Usage: remote-setup.sh --origin URL [options]

Required:
  --origin URL            router origin (https://...), with or without /v1

Options:
  --provider-id ID        Codex/OpenCode provider id (default: gpuheater)
  --provider-name NAME    display name for the provider (default: the id)
  --default-model SLUG    default router model (default: first model in the spec)
  --proxy-port N          loopback port of the gateway proxy (default: 18100)
  --codex-default WHICH   default of ~/.codex: the provider id / "gpuheater" (router
                          models, default) or "openai" (router models via
                          `codex --profile <id>`)
  --spec PATH             models spec (default: models.spec.json next to this script)
  --key-file PATH         router key file, mode 0600 (default: ~/.config/gpuheater/api-key)
  --opencode-models LIST  comma list for the OpenCode whitelist (default: all spec models)
  --t3-version VER        T3 runtime version to preinstall (default: latest stable)
  --no-t3-runtime         do not preinstall the T3 runtime
  --no-daemon             do not bootstrap/restart the Codex app-server daemon
  --upgrade               update already installed tools (claude update, codex update, ...)
  --dry-run               show what would change; change nothing
  -h, --help              this help
EOF
}

die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

need_value() {
  if [ "$#" -lt 2 ] || [ -z "$2" ]; then die "$1 needs a value"; fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --origin) need_value "$@"; ORIGIN=$2; shift ;;
    --provider-id) need_value "$@"; PROVIDER_ID=$2; shift ;;
    --provider-name) need_value "$@"; PROVIDER_NAME=$2; shift ;;
    --default-model) need_value "$@"; DEFAULT_MODEL=$2; shift ;;
    --proxy-port) need_value "$@"; PROXY_PORT=$2; shift ;;
    --codex-default) need_value "$@"; CODEX_DEFAULT=$2; shift ;;
    --spec) need_value "$@"; SPEC=$2; shift ;;
    --key-file) need_value "$@"; KEY_FILE=$2; shift ;;
    --opencode-models) need_value "$@"; OPENCODE_MODELS=$2; shift ;;
    --t3-version) need_value "$@"; T3_VERSION=$2; shift ;;
    --no-t3-runtime) NO_T3_RUNTIME=1 ;;
    --no-daemon) NO_DAEMON=1 ;;
    --upgrade) UPGRADE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
  shift
done

# --- Logging and summary -------------------------------------------------------

SUMMARY=()
FAILURES=0
WARNINGS=0

step() { printf '\n==> %s\n' "$*"; }
ok() { printf '    ok    %s\n' "$*"; }
info() { printf '    ..    %s\n' "$*"; }
warn() { WARNINGS=$((WARNINGS + 1)); printf '    WARN  %s\n' "$*" >&2; }
soft_fail() { FAILURES=$((FAILURES + 1)); printf '    FAIL  %s\n' "$*" >&2; }
row() { SUMMARY+=("$(printf '%-22s %s' "$1" "$2")"); }
dry() { [ "$DRY_RUN" = 1 ]; }
# Report a change: "ok" for a real run, "would" in dry-run mode.
done_msg() { if dry; then info "[dry-run] would: $*"; else ok "$*"; fi; }

# Run a command, or only show it in dry-run mode. Arguments never hold secrets.
act() {
  if dry; then
    printf '    [dry-run] %s\n' "$*" >&2
  else
    "$@"
  fi
}

# Installers read these; codex's would otherwise offer to start Codex on the tty.
export CODEX_NON_INTERACTIVE=1

TMP_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/devhost-setup.XXXXXX")
cleanup() { rm -rf "$TMP_ROOT"; }
trap cleanup EXIT

# --- Inputs ----------------------------------------------------------------------

find_payload_file() {
  local name=$1 directory
  for directory in "$HERE" "$HERE/../../src" "$HERE/../../templates" "$HERE/.."; do
    if [ -f "$directory/$name" ]; then
      printf '%s\n' "$(cd "$directory" && pwd)/$name"
      return 0
    fi
  done
  return 1
}

payload() { find_payload_file "$1" || die "payload file $1 is missing (rerun devhost setup from the laptop)"; }

MERGE=$(payload devhost_merge.py)
HOST_HELPER=$(payload devhost_host.py)
PROXY_SRC=$(payload gateway_proxy.py)
CATALOG_SRC=$(payload build_catalog.py)
CONFIGURE_SRC=$(payload configure_gateway.py)
UNIT_TEMPLATE=$(payload codex-gateway-proxy.service)
OPENCODE_TEMPLATE=$(payload opencode.template.json)
[ -n "$SPEC" ] || SPEC=$(payload models.spec.json)
[ -f "$SPEC" ] || die "models spec $SPEC not found"

[ -n "$ORIGIN" ] || die "--origin is required (DEVHOST_ROUTER_ORIGIN in the laptop's devhost config)"
case "$PROXY_PORT" in '' | *[!0-9]*) die "--proxy-port must be a number" ;; esac
if [ "$PROXY_PORT" -lt 1024 ] || [ "$PROXY_PORT" -gt 65535 ]; then die "--proxy-port must be between 1024 and 65535"; fi
case "$PROVIDER_ID" in '' | *[!A-Za-z0-9_-]*) die "--provider-id may contain only letters, digits, _ and -" ;; esac
case "$PROVIDER_ID" in openai | ollama | lmstudio | oss) die "--provider-id $PROVIDER_ID is reserved by Codex" ;; esac
[ -n "$PROVIDER_NAME" ] || PROVIDER_NAME=$PROVIDER_ID
case "${CODEX_DEFAULT:-provider}" in
  openai) CODEX_DEFAULT=openai ;;
  provider | gpuheater | "$PROVIDER_ID") CODEX_DEFAULT=provider ;;
  *) die "--codex-default must be openai or $PROVIDER_ID" ;;
esac
if [ -n "$T3_VERSION" ]; then
  T3_VERSION=${T3_VERSION#t3 }
  T3_VERSION=${T3_VERSION#v}
  printf '%s\n' "$T3_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?$' || die "--t3-version $T3_VERSION is not a version"
fi
case "$KEY_FILE" in /*) ;; *) die "--key-file must be an absolute path" ;; esac
export T3CODE_VERSION="$T3_VERSION"  # empty: the T3 installer picks the latest stable

BIN="$HOME/.local/bin"
CODEX_HOME_DIR="$HOME/.codex"
GATEWAY_DIR="$CODEX_HOME_DIR/gateway"
AUTH_CONFIG="$CODEX_HOME_DIR/gateway-upstream-auth.json"
CATALOG_DIR="$CODEX_HOME_DIR/model-catalogs"
CATALOG="$CATALOG_DIR/$PROVIDER_ID.json"
# devhost's own copy of the spec the catalog was built from. Not <id>.spec.json:
# codex-bros users keep their hand-written spec under that name.
SPEC_COPY="$CATALOG_DIR/$PROVIDER_ID.devhost-spec.json"
UNIT_NAME="codex-$PROVIDER_ID-proxy.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_PATH="$UNIT_DIR/$UNIT_NAME"
T3_SETTINGS="$HOME/.t3/userdata/settings.json"
OPENCODE_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/opencode.json"
PROXY_URL="http://127.0.0.1:$PROXY_PORT/v1"

CONFIG_CHANGED=0
CATALOG_CHANGED=0
PROXY_CHANGED=0

printf 'devhost remote setup on %s (%s)%s\n' "$(hostname 2>/dev/null || uname -n)" "$(uname -m)" "$(dry && printf ' [dry-run]')"

# --- a. Preflight ------------------------------------------------------------------

step "a. Preflight"
[ "$(uname -s)" = Linux ] || die "this script supports Linux hosts only"
case "$(uname -m)" in
  x86_64 | amd64 | aarch64 | arm64) ok "platform $(uname -s) $(uname -m)" ;;
  *) die "unsupported architecture $(uname -m) (need x86_64 or aarch64)" ;;
esac

PY=""
for candidate in /usr/bin/python3 "$(command -v python3 || true)" "$(command -v python3.13 || true)" "$(command -v python3.12 || true)" "$(command -v python3.11 || true)"; do
  if [ -z "$candidate" ] || [ ! -x "$candidate" ]; then continue; fi
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY=$candidate
    break
  fi
done
[ -n "$PY" ] || die "python3 >= 3.11 is required (sudo apt install python3)"
ok "python $("$PY" -c 'import platform; print(platform.python_version())') at $PY"

# -B: no __pycache__ next to the payload or the installed proxy scripts.
merge() { "$PY" -B -I "$MERGE" "$@"; }
host_helper() { "$PY" -B -I "$HOST_HELPER" "$@"; }
merge_dry() { if dry; then merge "$@" --dry-run; else merge "$@"; fi; }

for tool in curl tar; do
  command -v "$tool" >/dev/null 2>&1 || die "$tool is required (sudo apt install $tool)"
done
ok "curl and tar present"

SLUGS=$(merge spec-info --spec "$SPEC") || die "models spec $SPEC is invalid"
default_args=(--spec "$SPEC" --field default)
[ -z "$DEFAULT_MODEL" ] || default_args+=(--default-model "$DEFAULT_MODEL")
DEFAULT_MODEL=$(merge spec-info "${default_args[@]}") || die "default model is not in the spec"
ok "spec: ${SLUGS//,/, } (default $DEFAULT_MODEL)"

RUNTIME_DIR="/run/user/$(id -u)"
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "$RUNTIME_DIR" ]; then
  XDG_RUNTIME_DIR=$RUNTIME_DIR
  export XDG_RUNTIME_DIR
fi
SUDO=0
if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then SUDO=1; fi
linger_state() { loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo unknown; }
SYSTEMD_USER=0
if systemctl --user show-environment >/dev/null 2>&1; then
  SYSTEMD_USER=1
elif [ "$SUDO" = 1 ] && ! dry; then
  info "systemd --user is not reachable; enabling linger to start the user manager"
  sudo -n loginctl enable-linger "$USER" || true
  sleep 3
  if [ -d "$RUNTIME_DIR" ]; then XDG_RUNTIME_DIR=$RUNTIME_DIR; export XDG_RUNTIME_DIR; fi
  systemctl --user show-environment >/dev/null 2>&1 && SYSTEMD_USER=1
fi
if [ "$SYSTEMD_USER" = 1 ]; then
  ok "systemd --user available (linger: $(linger_state))"
elif dry; then
  warn "systemd --user is not reachable (the proxy step needs it)"
else
  die "systemd --user is not reachable. Run 'sudo loginctl enable-linger $USER', reconnect and rerun."
fi

# Quick probe here; once codex is installed (step b) its own Linux sandbox is
# tried, which also catches Ubuntu's AppArmor userns restriction (unshare -U
# succeeds there, but the namespace gets no capabilities).
NO_USERNS=0
if command -v unshare >/dev/null 2>&1; then
  unshare -Ur true >/dev/null 2>&1 || NO_USERNS=1
elif [ "$(cat /proc/sys/user/max_user_namespaces 2>/dev/null || echo 1)" = 0 ]; then
  NO_USERNS=1
fi
if [ "$NO_USERNS" = 1 ]; then
  info "unprivileged user namespaces unavailable: Codex sandbox off (danger-full-access)"
else
  ok "unprivileged user namespaces available (Codex sandbox is probed after install)"
fi

# ~/.local/bin must be on the PATH of a non-interactive login shell: T3 starts
# its server through `$SHELL -l`, and the agents live in ~/.local/bin.
login_shell=${SHELL:-/bin/bash}
[ -x "$login_shell" ] || login_shell=/bin/bash
login_path() {
  # shellcheck disable=SC2016 # $PATH must expand in the login shell, not here
  env -i HOME="$HOME" USER="$USER" LOGNAME="$USER" SHELL="$login_shell" TERM=dumb \
    timeout 20 "$login_shell" -lc 'printf "%s" "$PATH"' </dev/null 2>/dev/null || true
}
profile_file() {
  case "${login_shell##*/}" in
    zsh) printf '%s\n' "${ZDOTDIR:-$HOME}/.zprofile" ;;
    bash)
      for name in .bash_profile .bash_login .profile; do
        if [ -f "$HOME/$name" ]; then printf '%s\n' "$HOME/$name"; return; fi
      done
      printf '%s\n' "$HOME/.profile"
      ;;
    *) printf '%s\n' "$HOME/.profile" ;;
  esac
}
add_path_line() {
  # shellcheck disable=SC2016 # the line is written literally, for the login shell to expand
  {
    printf '\n# Added by devhost (codex-bros): agent CLIs for login shells (T3 Code, SSH)\n'
    printf 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) PATH="$HOME/.local/bin:$PATH"; export PATH ;; esac\n'
  } >>"$1"
}
act mkdir -p "$BIN"
LOGIN_PATH_OK=0
case ":$(login_path):" in *":$BIN:"*) LOGIN_PATH_OK=1 ;; esac
if [ "$LOGIN_PATH_OK" = 0 ]; then
  profile=$(profile_file)
  if dry; then
    info "[dry-run] would add $BIN to PATH in $profile"
  else
    add_path_line "$profile"
    case ":$(login_path):" in *":$BIN:"*) LOGIN_PATH_OK=1 ;; esac
    if [ "$LOGIN_PATH_OK" = 1 ]; then
      ok "added $BIN to PATH in $profile"
    else
      warn "$BIN is still not on the login-shell PATH; check $profile"
    fi
  fi
else
  ok "$BIN is on the login-shell PATH"
fi
case ":$PATH:" in *":$BIN:"*) ;; *) PATH="$BIN:$PATH" ;; esac
export PATH

# --- b. Installers ----------------------------------------------------------------------

step "b. Agent CLIs"

# Download an installer to a private temp dir and run it with bash; never curl | sh.
run_installer() {
  local name=$1 url=$2 script
  shift 2
  script="$TMP_ROOT/$name-install.sh"
  if dry; then
    printf '    [dry-run] would download %s and run it\n' "$url"
    return 0
  fi
  info "installing $name from $url"
  curl -fsSL --proto '=https' --tlsv1.2 --retry 3 --connect-timeout 20 -o "$script" "$url" || return 1
  head -c 2 "$script" | grep -q '^#!' || { printf 'installer from %s is not a script\n' "$url" >&2; return 1; }
  bash "$script" "$@" </dev/null
}

tool_version() {
  local binary=$1
  [ -x "$binary" ] || { printf 'missing'; return; }
  timeout 20 "$binary" --version 2>/dev/null </dev/null | head -n 1 || printf 'unknown'
}

# Codex: official standalone installer (releases.openai.com with GitHub fallback,
# SHA-256 verified, ~/.codex/packages/standalone + ~/.local/bin/codex symlink).
if [ -x "$BIN/codex" ]; then
  if [ "$UPGRADE" = 1 ]; then
    act "$BIN/codex" update </dev/null || warn "codex update failed"
  else
    info "codex present"
  fi
else
  run_installer codex https://chatgpt.com/codex/install.sh \
    || die "Codex install failed (https://chatgpt.com/codex/install.sh)"
fi
CODEX_BIN="$BIN/codex"
if [ -x "$CODEX_BIN" ]; then
  codex_version=$(tool_version "$CODEX_BIN")
  ok "codex: $codex_version"
  # 0.167 brought atomic, lock-sharing auth.json writes (the ~/.codex-t3 symlink
  # relies on them) and `codex app-server daemon`.
  case "$(merge version-at-least --version "$codex_version" --minimum "$MIN_CODEX")" in
    yes) ;;
    no)
      if dry; then
        warn "codex $codex_version is older than $MIN_CODEX; a real run stops here (rerun with --upgrade)"
      else
        die "codex $codex_version is too old (devhost needs $MIN_CODEX or later). Rerun: devhost setup <host> --upgrade"
      fi
      ;;
    *) warn "could not read the codex version ($codex_version); devhost needs $MIN_CODEX or later" ;;
  esac
elif dry; then
  CODEX_BIN=codex
else
  die "codex is not at $CODEX_BIN after installation"
fi

# Codex's own Linux sandbox is what config.toml's sandbox_mode needs. If it
# cannot start here, fall back to danger-full-access (see step f).
if [ "$NO_USERNS" = 0 ] && [ -x "$CODEX_BIN" ]; then
  # A throwaway CODEX_HOME: the user's config (maybe danger-full-access) must not
  # turn the probe into an unsandboxed run.
  mkdir -p "$TMP_ROOT/codex-probe"
  if (cd "$TMP_ROOT" && CODEX_HOME="$TMP_ROOT/codex-probe" timeout 30 "$CODEX_BIN" sandbox \
    -c 'sandbox_mode="workspace-write"' -- true </dev/null >/dev/null 2>&1); then
    ok "Codex Linux sandbox works"
  else
    NO_USERNS=1
    info "Codex Linux sandbox cannot start on this host: Codex sandbox off (danger-full-access)"
  fi
fi

# Claude Code: native installer (~/.local/bin/claude).
if [ -x "$BIN/claude" ]; then
  if [ "$UPGRADE" = 1 ]; then act "$BIN/claude" update </dev/null || warn "claude update failed"; else info "claude present"; fi
else
  run_installer claude https://claude.ai/install.sh || warn "Claude Code install failed"
fi

# OpenCode v2: installs to ~/.opencode/bin; link it into ~/.local/bin.
if [ -x "$BIN/opencode" ] && [ "$UPGRADE" = 0 ]; then
  info "opencode present"
elif [ -x "$HOME/.opencode/bin/opencode" ] && [ "$UPGRADE" = 0 ]; then
  info "opencode present in ~/.opencode/bin"
else
  run_installer opencode https://opencode.ai/v2/install --no-modify-path || warn "OpenCode install failed"
fi
if [ -x "$HOME/.opencode/bin/opencode" ]; then
  if [ -L "$BIN/opencode" ] || [ ! -e "$BIN/opencode" ]; then
    if [ "$(readlink "$BIN/opencode" 2>/dev/null || true)" != "$HOME/.opencode/bin/opencode" ]; then
      act ln -sfn "$HOME/.opencode/bin/opencode" "$BIN/opencode"
    fi
  else
    info "$BIN/opencode is a regular file; left as is"
  fi
fi

# Antigravity CLI: installer puts agy in ~/.local/bin and appends PATH lines.
if [ -x "$BIN/agy" ]; then
  if [ "$UPGRADE" = 1 ]; then act "$BIN/agy" update </dev/null || warn "agy update failed"; else info "agy present"; fi
else
  run_installer agy https://antigravity.google/cli/install.sh || warn "Antigravity CLI install failed"
fi
if [ "$LOGIN_PATH_OK" = 1 ] && [ -x "$BIN/agy" ]; then
  # ~/.local/bin is usually on PATH already, so the installer's own PATH lines are
  # redundant. Only the login shell's startup files are tidied, and the PATH is
  # checked again afterwards: if those lines were what put ~/.local/bin there,
  # devhost's guarded line takes over.
  case "${login_shell##*/}" in
    zsh) agy_files=("${ZDOTDIR:-$HOME}/.zshrc" "${ZDOTDIR:-$HOME}/.zprofile" "${ZDOTDIR:-$HOME}/.zshenv") ;;
    bash) agy_files=("$HOME/.bashrc" "$HOME/.profile" "$HOME/.bash_profile" "$HOME/.bash_login") ;;
    *) agy_files=() ;;
  esac
  if [ "${#agy_files[@]}" -gt 0 ]; then
    result=$(merge_dry strip-path-lines "${agy_files[@]}") || { warn "could not tidy the Antigravity PATH lines"; result=unchanged; }
    if [ "$result" = changed ] && ! dry; then
      case ":$(login_path):" in
        *":$BIN:"*) ok "removed the Antigravity installer's redundant PATH lines" ;;
        *)
          add_path_line "$(profile_file)"
          case ":$(login_path):" in
            *":$BIN:"*) ok "replaced the Antigravity PATH lines with devhost's line in $(profile_file)" ;;
            *) warn "$BIN dropped off the login-shell PATH; restore it from the .bak-* copy of your shell profile" ;;
          esac
          ;;
      esac
    fi
  fi
fi

# T3 runtime: same layout the desktop app's SSH launcher uses (~/.t3/runtime/versions/<ver>).
if [ "$NO_T3_RUNTIME" = 1 ]; then
  info "T3 runtime skipped (--no-t3-runtime)"
elif [ -n "$T3_VERSION" ] && [ -x "$BIN/t3" ] && \
  [ "$(cat "$HOME/.t3/runtime/versions/$T3_VERSION/.install-complete" 2>/dev/null || true)" = "$T3_VERSION" ]; then
  info "T3 runtime $T3_VERSION present"
elif [ -z "$T3_VERSION" ] && [ -x "$BIN/t3" ] && [ "$UPGRADE" = 0 ]; then
  info "T3 runtime present"
else
  run_installer t3 https://t3.codes/install.sh || warn "T3 runtime install failed (the desktop app downloads it on first connect)"
fi

for tool in claude codex opencode agy t3; do
  binary="$BIN/$tool"
  [ "$tool" = opencode ] && [ ! -x "$binary" ] && binary="$HOME/.opencode/bin/opencode"
  row "$tool" "$(tool_version "$binary")"
done

# --- c. Router key ------------------------------------------------------------------------

step "c. Router key"
if [ -f "$KEY_FILE" ] && [ ! -L "$KEY_FILE" ] && [ -s "$KEY_FILE" ]; then
  act chmod 600 "$KEY_FILE"
  act chmod 700 "$(dirname "$KEY_FILE")"
  ok "router key present at $KEY_FILE (mode 0600; contents not read)"
elif dry; then
  warn "router key missing at $KEY_FILE (devhost setup pushes it)"
else
  die "router key missing or empty at $KEY_FILE. Run 'devhost setup' from the laptop (it pushes the key over ssh stdin), or create the file with mode 0600."
fi

# --- d. Gateway proxy -------------------------------------------------------------------------

step "d. codex-bros gateway proxy ($UNIT_NAME, 127.0.0.1:$PROXY_PORT)"

install_payload_file() {
  local source=$1 target=$2
  if [ -f "$target" ] && cmp -s "$source" "$target"; then
    return 0
  fi
  act install -m 600 "$source" "$target"
  PROXY_CHANGED=1
}
act mkdir -p "$GATEWAY_DIR"
act chmod 700 "$GATEWAY_DIR"
install_payload_file "$PROXY_SRC" "$GATEWAY_DIR/gateway_proxy.py"
install_payload_file "$CATALOG_SRC" "$GATEWAY_DIR/build_catalog.py"
install_payload_file "$CONFIGURE_SRC" "$GATEWAY_DIR/configure_gateway.py"
if [ "$PROXY_CHANGED" = 1 ]; then
  done_msg "proxy scripts updated in $GATEWAY_DIR"
else
  ok "proxy scripts up to date in $GATEWAY_DIR"
fi

CAT_BIN=$(command -v cat)
result=$(merge_dry auth-config --path "$AUTH_CONFIG" --key-file "$KEY_FILE" --cat "$CAT_BIN") \
  || die "could not write $AUTH_CONFIG"
if [ "$result" = changed ]; then
  PROXY_CHANGED=1
  done_msg "credential helper config $AUTH_CONFIG written"
else
  ok "credential helper config $AUTH_CONFIG"
fi

unit_active() { systemctl --user is-active --quiet "$UNIT_NAME" 2>/dev/null; }
port_open() {
  "$PY" -B -I -c 'import socket, sys
s = socket.socket()
s.settimeout(1)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)' "$PROXY_PORT"
}

# The port is ours when the socket listening on it belongs to our unit's main
# process (whatever the unit file says, quoted Environment= lines included).
unit_pid=0
if unit_active; then unit_pid=$(systemctl --user show -p MainPID --value "$UNIT_NAME" 2>/dev/null || echo 0); fi
case "$unit_pid" in '' | *[!0-9]*) unit_pid=0 ;; esac
port_state=$(host_helper port-owner --port "$PROXY_PORT" --pid "$unit_pid") || port_state=unknown
case "$port_state" in
  free | pid) ;;
  *)
    if port_open; then
      listeners=$(ss -ltnpH "sport = :$PROXY_PORT" 2>/dev/null | head -n 3 || true)
      case "$port_state" in other*) owner=" (uid ${port_state#other })" ;; *) owner="" ;; esac
      die "port $PROXY_PORT is in use by another process$owner, not $UNIT_NAME. Stop it or pass --proxy-port.${listeners:+ Listener: $listeners}"
    fi
    ;;
esac

# Systemd sandboxing in user units needs namespaces; probe it with a throwaway
# transient unit (no side effects, so dry-run probes too) instead of guessing.
HARDENING=1
hardening_note=""
if [ "$SYSTEMD_USER" = 1 ]; then
  if ! timeout 30 systemd-run --user --quiet --wait --collect \
    -p PrivateTmp=yes -p ProtectSystem=strict -p ProtectHome=read-only -p NoNewPrivileges=yes \
    /bin/true >/dev/null 2>&1; then
    HARDENING=0
  fi
else
  hardening_note=" (not probed: systemd --user unreachable)"
  [ "$NO_USERNS" = 0 ] || HARDENING=0
fi
if [ "$HARDENING" = 1 ]; then
  ok "systemd sandboxing works; unit keeps PrivateTmp/ProtectSystem/ProtectHome$hardening_note"
else
  info "systemd sandboxing unavailable; unit keeps only NoNewPrivileges$hardening_note"
fi

render_unit() {
  local hardening_flag=--hardening
  [ "$1" = 1 ] || hardening_flag=--no-hardening
  act mkdir -p "$UNIT_DIR"
  merge_dry render-unit --template "$UNIT_TEMPLATE" --output "$UNIT_PATH" --origin "$ORIGIN" \
    --port "$PROXY_PORT" --proxy "$GATEWAY_DIR/gateway_proxy.py" --python "$PY" \
    --auth-config "$AUTH_CONFIG" --provider-id "$PROVIDER_ID" "$hardening_flag"
}
result=$(render_unit "$HARDENING") || die "could not render $UNIT_PATH"
if [ "$result" = changed ]; then PROXY_CHANGED=1; fi

wait_for_proxy() {
  local _
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if unit_active && port_open; then return 0; fi
    if [ "$(systemctl --user show -p ActiveState --value "$UNIT_NAME" 2>/dev/null)" = failed ]; then return 1; fi
    sleep 1
  done
  return 1
}

PROXY_OK=0
if dry; then
  info "[dry-run] would daemon-reload, enable and (re)start $UNIT_NAME"
elif [ "$SYSTEMD_USER" = 1 ]; then
  systemctl --user daemon-reload || die "systemctl --user daemon-reload failed"
  systemctl --user enable "$UNIT_NAME" >/dev/null 2>&1 || die "systemctl --user enable $UNIT_NAME failed"
  if [ "$PROXY_CHANGED" = 1 ] || ! unit_active; then
    systemctl --user reset-failed "$UNIT_NAME" >/dev/null 2>&1 || true
    systemctl --user restart "$UNIT_NAME" || true
  fi
  if wait_for_proxy; then
    PROXY_OK=1
  else
    status=$(systemctl --user show -p ExecMainStatus --value "$UNIT_NAME" 2>/dev/null || true)
    if [ "$HARDENING" = 1 ] && { [ "$status" = 226 ] || [ "$status" = 218 ]; }; then
      info "unit failed with status $status (namespaces); retrying without Protect*/PrivateTmp"
      HARDENING=0
      render_unit 0 >/dev/null || die "could not render $UNIT_PATH"
      systemctl --user daemon-reload
      systemctl --user reset-failed "$UNIT_NAME" >/dev/null 2>&1 || true
      systemctl --user restart "$UNIT_NAME" || true
      wait_for_proxy && PROXY_OK=1
    fi
  fi
  if [ "$PROXY_OK" = 1 ]; then
    ok "$UNIT_NAME active"
  else
    journalctl --user -u "$UNIT_NAME" -n 15 --no-pager 2>/dev/null | sed 's/^/          /' >&2 || true
    die "$UNIT_NAME did not start (see the log above; journalctl --user -u $UNIT_NAME)"
  fi
fi

if [ "$(linger_state)" != yes ]; then
  if [ "$SUDO" = 1 ]; then
    if act sudo -n loginctl enable-linger "$USER"; then
      ok "linger enabled (services survive logout)"
    else
      warn "could not enable linger: run 'sudo loginctl enable-linger $USER'"
    fi
  else
    warn "linger is off and sudo needs a password: run 'sudo loginctl enable-linger $USER' so the proxy and daemon survive logout"
  fi
else
  ok "linger enabled"
fi

MODELS_HTTP="-"
if [ "$PROXY_OK" = 1 ]; then
  for _ in 1 2 3; do
    MODELS_HTTP=$(curl -s -o "$TMP_ROOT/models.json" -w '%{http_code}' --max-time 30 "$PROXY_URL/models" || true)
    [ "$MODELS_HTTP" = 200 ] && break
    sleep 2
  done
  case "$MODELS_HTTP" in
    200) ok "GET $PROXY_URL/models -> 200 (router reachable, key accepted)" ;;
    401 | 403) soft_fail "GET $PROXY_URL/models -> $MODELS_HTTP: the router rejected the key in $KEY_FILE (devhost setup --force-key)" ;;
    502)
      if grep -q 'rejected the gateway credential' "$TMP_ROOT/models.json" 2>/dev/null; then
        soft_fail "GET $PROXY_URL/models -> 502: the router rejected the key in $KEY_FILE (push a new one: devhost setup --force-key)"
      else
        soft_fail "GET $PROXY_URL/models -> 502: $(head -c 300 "$TMP_ROOT/models.json" 2>/dev/null) (journalctl --user -u $UNIT_NAME)"
      fi
      ;;
    *) soft_fail "GET $PROXY_URL/models -> $MODELS_HTTP (journalctl --user -u $UNIT_NAME)" ;;
  esac
fi
unit_state="(dry-run)"
dry || unit_state=$(systemctl --user is-active "$UNIT_NAME" 2>/dev/null || true)
hardening_state=off
[ "$HARDENING" = 0 ] || hardening_state=on
row "proxy" "$UNIT_NAME $unit_state, /v1/models HTTP $MODELS_HTTP, hardening $hardening_state"

# --- e. Model catalog -------------------------------------------------------------------------

step "e. Codex model catalog ($CATALOG)"
act mkdir -p "$CATALOG_DIR"
if [ ! -f "$CATALOG" ] || [ ! -f "$SPEC_COPY" ] || ! cmp -s "$SPEC" "$SPEC_COPY" || [ "$UPGRADE" = 1 ]; then
  force_flag=--no-force
  if [ -f "$CATALOG" ]; then
    act cp -p "$CATALOG" "$CATALOG.bak-$(date +%Y%m%d-%H%M%S)"
    force_flag=--force
  fi
  if dry; then
    info "[dry-run] would build the catalog with build_catalog.py ($force_flag)"
  else
    build_args=(--spec "$SPEC" --output "$CATALOG" --codex "$CODEX_BIN")
    [ "$force_flag" = --force ] && build_args+=(--force)
    "$PY" -B -I "$GATEWAY_DIR/build_catalog.py" "${build_args[@]}" || die "build_catalog.py failed"
    install -m 600 "$SPEC" "$SPEC_COPY"
    ok "catalog built from the spec (copy kept as $SPEC_COPY)"
  fi
  CATALOG_CHANGED=1
else
  ok "catalog up to date with the spec"
fi
row "catalog" "$CATALOG (${SLUGS//,/, })"

# --- f. ~/.codex/config.toml ------------------------------------------------------------------

if [ "$CODEX_DEFAULT" = provider ]; then
  codex_default_label="$PROVIDER_ID/$DEFAULT_MODEL"
else
  codex_default_label="openai (codex --profile $PROVIDER_ID)"
fi
step "f. Codex config ($CODEX_HOME_DIR/config.toml, default: $codex_default_label)"
act mkdir -p "$CODEX_HOME_DIR"
userns_flag=--userns
[ "$NO_USERNS" = 1 ] && userns_flag=--no-userns
default_flag=provider
[ "$CODEX_DEFAULT" = openai ] && default_flag=openai
result=$(merge_dry codex-config --path "$CODEX_HOME_DIR/config.toml" --provider-id "$PROVIDER_ID" \
  --provider-name "$PROVIDER_NAME" --base-url "$PROXY_URL" --catalog "$CATALOG" --model "$DEFAULT_MODEL" \
  --slugs "$SLUGS" --default "$default_flag" "$userns_flag") || die "could not update $CODEX_HOME_DIR/config.toml"
if [ "$result" = changed ]; then CONFIG_CHANGED=1; fi
if [ "$CODEX_DEFAULT" = openai ]; then
  result=$(merge_dry codex-profile --path "$CODEX_HOME_DIR/$PROVIDER_ID.config.toml" --provider-id "$PROVIDER_ID" \
    --provider-name "$PROVIDER_NAME" --base-url "$PROXY_URL" --catalog "$CATALOG" --model "$DEFAULT_MODEL") \
    || die "could not write $CODEX_HOME_DIR/$PROVIDER_ID.config.toml"
  if [ "$result" = changed ]; then
    CONFIG_CHANGED=1
    done_msg "router models: codex --profile $PROVIDER_ID (profile written)"
  else
    ok "router models: codex --profile $PROVIDER_ID"
  fi
elif [ -f "$CODEX_HOME_DIR/$PROVIDER_ID.config.toml" ]; then
  info "$CODEX_HOME_DIR/$PROVIDER_ID.config.toml kept (codex --profile $PROVIDER_ID still works)"
fi
if [ "$CONFIG_CHANGED" = 1 ]; then done_msg "Codex config updated"; else ok "Codex config unchanged"; fi
row "codex default" "$codex_default_label"

# --- g. ~/.codex-t3 ------------------------------------------------------------------------------

step "g. T3 Codex home (~/.codex-t3, OpenAI)"
act mkdir -p "$HOME/.codex-t3"
act chmod 700 "$HOME/.codex-t3"
if result=$(merge_dry codex-t3-config --path "$HOME/.codex-t3/config.toml" "$userns_flag"); then
  if [ "$result" = changed ]; then done_msg "created ~/.codex-t3/config.toml (model_provider openai)"; else ok "~/.codex-t3/config.toml present (left as is)"; fi
else
  soft_fail "could not create ~/.codex-t3/config.toml"
fi
T3_AUTH="$HOME/.codex-t3/auth.json"
if [ -L "$T3_AUTH" ]; then
  target=$(readlink "$T3_AUTH")
  case "$target" in
    ../.codex/auth.json | "$CODEX_HOME_DIR/auth.json") ok "auth.json -> $target" ;;
    *) warn "$T3_AUTH points to $target, not ../.codex/auth.json; left as is" ;;
  esac
elif [ -e "$T3_AUTH" ]; then
  warn "$T3_AUTH is a real file (separate login); left as is"
else
  act ln -s ../.codex/auth.json "$T3_AUTH"
  done_msg "link auth.json -> ../.codex/auth.json (shares the ~/.codex ChatGPT login)"
fi

# --- h. OpenCode ------------------------------------------------------------------------------------

step "h. OpenCode config ($OPENCODE_CONFIG)"
if [ -f "${OPENCODE_CONFIG%.json}.jsonc" ]; then
  warn "${OPENCODE_CONFIG%.json}.jsonc also exists; OpenCode merges both files"
fi
act mkdir -p "$(dirname "$OPENCODE_CONFIG")"
if result=$(merge_dry opencode --path "$OPENCODE_CONFIG" --template "$OPENCODE_TEMPLATE" --spec "$SPEC" \
  --provider-id "$PROVIDER_ID" --provider-name "$PROVIDER_NAME" --origin "$ORIGIN" --key-file "$KEY_FILE" \
  --whitelist "$OPENCODE_MODELS" --default-model "$DEFAULT_MODEL"); then
  opencode_msg="provider $PROVIDER_ID, default $PROVIDER_ID/$DEFAULT_MODEL, whitelist ${OPENCODE_MODELS:-$SLUGS}"
  if [ "$result" = changed ]; then done_msg "OpenCode config: $opencode_msg"; else ok "OpenCode config up to date ($opencode_msg)"; fi
  row "opencode" "$PROVIDER_ID/$DEFAULT_MODEL"
else
  soft_fail "could not update $OPENCODE_CONFIG"
  row "opencode" "FAILED"
fi

# OpenCode v2 runs one background service per user (`opencode serve --service`;
# `opencode run`/`models` and T3, whose serverUrl is empty, use it) on a fixed
# loopback port, 49374 unless configured. On a shared host another user's
# service may hold it: give this user its own port then.
OPENCODE_BIN="$BIN/opencode"
[ -x "$OPENCODE_BIN" ] || OPENCODE_BIN="$HOME/.opencode/bin/opencode"
if [ -x "$OPENCODE_BIN" ]; then
  oc_port=$(timeout 30 "$OPENCODE_BIN" service get port </dev/null 2>/dev/null | tr -d '[:space:]' || true)
  oc_origin=configured
  case "$oc_port" in '' | *[!0-9]*) oc_port=49374; oc_origin=default ;; esac
  oc_state=$(host_helper port-owner --port "$oc_port") || oc_state=unknown
  case "$oc_state" in
    other*)
      oc_holder="uid ${oc_state#other }"
      oc_new=$(host_helper free-port --start $((49375 + $(id -u) % 1000))) || oc_new=""
      if [ -z "$oc_new" ]; then
        warn "OpenCode service port $oc_port is held by $oc_holder and no free port was found; run: opencode service set port <port>"
      elif dry; then
        info "[dry-run] would run: opencode service set port $oc_new ($oc_origin port $oc_port is held by $oc_holder)"
      elif timeout 30 "$OPENCODE_BIN" service set port "$oc_new" </dev/null >/dev/null 2>&1; then
        ok "OpenCode service port $oc_new for this user ($oc_origin port $oc_port is held by $oc_holder)"
        oc_port=$oc_new
      else
        warn "OpenCode service port $oc_port is held by $oc_holder; 'opencode service set port $oc_new' failed"
      fi
      ;;
    free | mine) ok "OpenCode service port $oc_port ($oc_origin) is not held by another user" ;;
    *) warn "could not check the OpenCode service port $oc_port" ;;
  esac
  row "opencode service" "127.0.0.1:$oc_port"
fi

# --- i. T3 provider settings ------------------------------------------------------------------------

step "i. T3 provider settings ($T3_SETTINGS)"
t3_flags=(--path "$T3_SETTINGS")
for tool in codex claude opencode agy; do
  if [ -x "$BIN/$tool" ]; then t3_flags+=("--$tool" "$BIN/$tool"); fi
done
if result=$(merge_dry t3-settings "${t3_flags[@]}"); then
  if [ "$result" = changed ]; then
    done_msg "providerInstances: codex (~/.codex-t3), claudeAgent, opencode, antigravity"
  else
    ok "providerInstances up to date: codex (~/.codex-t3), claudeAgent, opencode, antigravity"
  fi
  row "t3 settings" "$T3_SETTINGS"
else
  soft_fail "could not update $T3_SETTINGS"
  row "t3 settings" "FAILED"
fi
# T3's Antigravity provider keeps its own profile: <stateDir>/providers/antigravity/
# <sha256hex(instance id)> used as --gemini-dir with --app-data-dir antigravity-acp,
# and TMPDIR <stateDir>/antigravity-tmp/<first 12 hex> (T3 0.1.13).
AGY_KEY=$("$PY" -B -I -c 'import hashlib; print(hashlib.sha256(b"antigravity").hexdigest())')
AGY_PROFILE="$HOME/.t3/userdata/providers/antigravity/$AGY_KEY"
AGY_TMP="$HOME/.t3/userdata/antigravity-tmp/${AGY_KEY:0:12}"
if [ ! -d "$AGY_PROFILE/antigravity-acp" ] || [ ! -d "$AGY_TMP" ] || [ ! -f "$AGY_PROFILE/antigravity-acp/settings.json" ]; then
  act mkdir -p "$AGY_PROFILE/antigravity-acp" "$AGY_TMP"
  act chmod 700 "$HOME/.t3/userdata" "$AGY_PROFILE" "$AGY_PROFILE/antigravity-acp" "$HOME/.t3/userdata/antigravity-tmp" "$AGY_TMP"
  if [ ! -f "$AGY_PROFILE/antigravity-acp/settings.json" ] && ! dry; then
    printf '{"auth":{"type":"oauth-personal"}}\n' >"$AGY_PROFILE/antigravity-acp/settings.json"
  fi
  done_msg "Antigravity T3 profile dir prepared (sign in with: devhost login <host>)"
else
  ok "Antigravity T3 profile dir ready (sign in with: devhost login <host>)"
fi

# --- j. Codex app-server daemon -----------------------------------------------------------------------

# Run a daemon command quietly (it logs JSON progress lines); show the tail on failure.
daemon_cmd() {
  local seconds=$1 log="$TMP_ROOT/daemon.log"
  shift
  if timeout "$seconds" "$CODEX_BIN" app-server daemon "$@" </dev/null >"$log" 2>&1; then
    return 0
  fi
  tail -n 8 "$log" | sed 's/^/          /'
  return 1
}

step "j. Codex app-server daemon"
DAEMON_STATE="skipped"
if [ "$NO_DAEMON" = 1 ]; then
  info "skipped (--no-daemon)"
else
  version_json=$(timeout 30 "$CODEX_BIN" app-server daemon version 2>/dev/null </dev/null || true)
  daemon_line=$(printf '%s' "$version_json" | host_helper daemon-info) || daemon_line="none - - -"
  read -r daemon_kind daemon_version daemon_package daemon_cli <<<"$daemon_line"
  case "$daemon_kind" in
    none)
      if dry; then
        info "[dry-run] would run: codex app-server daemon bootstrap"
        DAEMON_STATE="none (dry-run: would bootstrap)"
      elif daemon_cmd 300 bootstrap; then
        ok "managed daemon bootstrapped"
        DAEMON_STATE="managed (bootstrapped)"
      else
        soft_fail "codex app-server daemon bootstrap failed (an old codex? rerun devhost setup --upgrade)"
        DAEMON_STATE="FAILED"
      fi
      ;;
    managed)
      # The managed daemon runs its own pinned copy of codex
      # (~/.codex/packages/app-server-daemon); `codex update` does not touch it.
      DAEMON_UPDATED=0
      if [ "$daemon_package" != - ] && [ "$daemon_cli" != - ] && [ "$daemon_package" != "$daemon_cli" ]; then
        if [ "$UPGRADE" = 0 ]; then
          warn "the daemon runs codex $daemon_package, the CLI is $daemon_cli; rerun devhost setup --upgrade to update it"
        elif dry; then
          info "[dry-run] would run: codex app-server daemon update --from-cli --yes ($daemon_package -> $daemon_cli)"
        elif daemon_cmd 300 update --from-cli --yes; then
          DAEMON_UPDATED=1
          version_json=$(timeout 30 "$CODEX_BIN" app-server daemon version 2>/dev/null </dev/null || true)
          daemon_line=$(printf '%s' "$version_json" | host_helper daemon-info) || daemon_line="none - - -"
          read -r _ daemon_version daemon_package _ <<<"$daemon_line"
          ok "daemon package updated from the CLI (now $daemon_package, app-server $daemon_version)"
        else
          soft_fail "codex app-server daemon update --from-cli failed (still $daemon_package)"
        fi
      fi
      restart_reason=""
      if [ "$CONFIG_CHANGED" = 1 ] || [ "$CATALOG_CHANGED" = 1 ]; then
        restart_reason="config or catalog changed"
      elif [ "$DAEMON_UPDATED" = 1 ] && [ "$daemon_version" != "$daemon_package" ]; then
        restart_reason="package updated"
      fi
      if [ -n "$restart_reason" ]; then
        if dry; then
          info "[dry-run] would run: codex app-server daemon restart ($restart_reason)"
        elif daemon_cmd 120 restart; then
          ok "managed daemon restarted ($restart_reason)"
        else
          soft_fail "codex app-server daemon restart failed"
        fi
      else
        ok "managed daemon running ($daemon_version), nothing to reload"
      fi
      DAEMON_STATE="managed $daemon_version"
      ;;
    unmanaged)
      warn "an app-server that codex app-server daemon does not manage is running ($daemon_version); left untouched"
      info "migrate: stop it (close the client that started it), then run: $CODEX_BIN app-server daemon bootstrap"
      DAEMON_STATE="UNMANAGED $daemon_version"
      ;;
  esac
fi
row "app-server daemon" "$DAEMON_STATE"

# --- k. Summary --------------------------------------------------------------------------------------------

step "Summary"
for line in "${SUMMARY[@]}"; do
  printf '    %s\n' "$line"
done
printf '\n    warnings: %s, failures: %s%s\n' "$WARNINGS" "$FAILURES" "$(dry && printf ' (dry-run: nothing changed)')"
printf '\nNext:\n'
printf '    devhost login <host>        # Claude, Codex and Antigravity sign-ins from the laptop\n'
printf '    T3 Code: Settings -> Environments -> Add environment -> SSH (one-time, on the laptop)\n'
[ "$FAILURES" = 0 ] || exit 1
