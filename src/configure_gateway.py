#!/usr/bin/env python3
"""Switch Codex between the built-in OpenAI provider and a loopback gateway provider.

Runs as a dry run by default and prints a unified diff. With --apply it writes a
mode-0600 backup first and replaces files atomically.
"""
import argparse
import copy
from datetime import datetime
import difflib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import tomllib
from urllib.parse import urlsplit

DEFAULT_PROVIDER = "gpuheater"
DEFAULT_CUSTOM_MODEL = "kimi-k3.1"
RESERVED_PROVIDER_IDS = {"openai", "ollama", "lmstudio", "oss"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
PREVIOUS_KEYS = ("model", "model_reasoning_effort", "model_provider")
# Codex 0.173 refuses a catalog entry without these fields (found with `codex debug models`).
REQUIRED_CATALOG_KEYS = (
    "slug",
    "display_name",
    "supported_reasoning_levels",
    "shell_type",
    "visibility",
    "supported_in_api",
    "priority",
    "support_verbosity",
    "truncation_policy",
    "experimental_supported_tools",
)
SHELL_TYPES = {"default", "local", "shell_command", "unified_exec", "disabled"}
VISIBILITIES = {"list", "hide", "none"}
GENERATED_MARKER = "GENERATED:"
HEADER = re.compile(r"(?m)^\[[^\n]*\][ \t]*(?:#[^\n]*)?$")
SECRET_LIKE = re.compile(r"(?i)token|secret|passw|bearer|authorization|cookie|api[_-]?key|client[_-]?key")


def default_config_path():
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "config.toml"


def parse_toml(text, label="config.toml"):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{label} is not valid TOML: {error}") from None


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value)


# --- Line-based TOML editing -------------------------------------------------


def assignment_end(lines, start):
    """Return the index after the last line of the assignment starting at `start`."""
    for end in range(start + 1, len(lines) + 1):
        try:
            tomllib.loads("".join(lines[start:end]))
        except tomllib.TOMLDecodeError:
            continue
        return end
    return start + 1


def key_spans(lines, key, dotted=False):
    operator = r"[=.]" if dotted else "="
    pattern = re.compile(rf"[ \t]*{re.escape(key)}[ \t]*{operator}")
    spans = []
    index = 0
    while index < len(lines):
        if pattern.match(lines[index]):
            end = assignment_end(lines, index)
            spans.append((index, end))
            index = end
        else:
            index += 1
    return spans


def trailing_comment(line):
    body = line.rstrip("\n")
    for match in re.finditer("#", body):
        value = body[:match.start()]
        try:
            tomllib.loads(value)
        except tomllib.TOMLDecodeError:
            continue
        return body[len(value.rstrip()):]
    return ""


def last_content_line(lines):
    for index in range(len(lines) - 1, -1, -1):
        stripped = lines[index].strip()
        if stripped and not stripped.startswith("#"):
            return index
    return -1


def remove_keys(section, keys, dotted=False):
    lines = section.splitlines(keepends=True)
    for key in keys:
        for start, end in reversed(key_spans(lines, key, dotted)):
            del lines[start:end]
    return "".join(lines)


def set_keys(section, values):
    lines = section.splitlines(keepends=True)
    for key, value in values.items():
        assignment = f"{key} = {toml_value(value)}"
        spans = key_spans(lines, key)
        if spans:
            start, end = spans[0]
            comment = trailing_comment(lines[start]) if end == start + 1 else ""
            lines[start:end] = [assignment + comment + "\n"]
        else:
            lines.insert(last_content_line(lines) + 1, assignment + "\n")
    return "".join(lines)


def edit_root(text, values, removals=()):
    match = HEADER.search(text)
    boundary = match.start() if match else len(text)
    prefix, suffix = text[:boundary], text[boundary:]
    prefix = set_keys(remove_keys(prefix, removals), values)
    if prefix.strip() and suffix and not prefix.endswith("\n\n"):
        prefix += "\n"
    return prefix + suffix


def table_span(text, name):
    header = re.compile(rf"(?m)^\[{re.escape(name)}\][ \t]*(?:#[^\n]*)?\n")
    matches = list(header.finditer(text))
    if len(matches) > 1:
        raise ValueError(f"[{name}] appears more than once")
    if not matches:
        return None
    following = HEADER.search(text, matches[0].end())
    return matches[0].start(), matches[0].end(), following.start() if following else len(text)


def remove_table(text, name):
    span = table_span(text, name)
    return text if span is None else text[:span[0]] + text[span[2]:]


def finish(text):
    return text.rstrip("\n") + "\n" if text.strip() else ""


# --- Validation --------------------------------------------------------------


def validate_provider_id(provider_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", provider_id or ""):
        raise ValueError("Provider ID may contain only letters, digits, underscores, and hyphens")
    if provider_id.lower() in RESERVED_PROVIDER_IDS:
        raise ValueError(f"Provider ID {provider_id!r} is reserved by Codex; choose another ID")
    return provider_id


def check_base_url(url, allow_remote=False):
    parts = urlsplit(url)
    try:
        host = parts.hostname
        parts.port
    except ValueError:
        raise ValueError("--base-url has an invalid host or port") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("--base-url must be an http(s) URL")
    if parts.username or parts.password:
        raise ValueError("--base-url must not contain credentials")
    if host in LOOPBACK_HOSTS:
        return []
    if not allow_remote:
        raise ValueError(
            f"--base-url host {host} is not loopback. With requires_openai_auth = true Codex sends "
            "the ChatGPT access token to this URL. Point it at the local gateway proxy "
            "(http://127.0.0.1:18100/v1), or pass --allow-remote-base-url if that host may receive the token."
        )
    return [f"--base-url points at non-loopback host {host}; Codex will send your ChatGPT access token there"]


def validate_catalog(path, slug, effort=None):
    """Check a model catalog against the fields Codex requires. Returns warnings."""
    if not path.is_file():
        raise ValueError(f"Catalog {path} not found; generate it with src/build_catalog.py")
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Catalog {path} is not valid JSON: {error}") from None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models:
        raise ValueError(f"Catalog {path} must be an object with a non-empty models list")
    problems, warnings, seen = [], [], set()
    for index, model in enumerate(models):
        if not isinstance(model, dict):
            problems.append(f"models[{index}] is not an object")
            continue
        name = model.get("slug") if isinstance(model.get("slug"), str) else f"models[{index}]"
        missing = [key for key in REQUIRED_CATALOG_KEYS if key not in model]
        if missing:
            problems.append(f"{name} is missing {', '.join(missing)}")
        messages = model.get("model_messages")
        template = messages.get("instructions_template") if isinstance(messages, dict) else None
        instructions = model.get("base_instructions")
        if not instructions and not template:
            problems.append(f"{name} has neither base_instructions nor model_messages.instructions_template")
        elif isinstance(instructions, str) and instructions.startswith(GENERATED_MARKER):
            problems.append(f"{name} has placeholder base_instructions; generate the catalog with src/build_catalog.py")
        if "shell_type" in model and model["shell_type"] not in SHELL_TYPES:
            problems.append(f"{name} has unknown shell_type {model['shell_type']!r}")
        if "visibility" in model and model["visibility"] not in VISIBILITIES:
            problems.append(f"{name} has unknown visibility {model['visibility']!r}")
        if not isinstance(model.get("supported_reasoning_levels", []), list):
            problems.append(f"{name} supported_reasoning_levels must be a list")
        if name in seen:
            warnings.append(f"Catalog lists {name} more than once")
        seen.add(name)
        if "input_modalities" not in model:
            warnings.append(f"{name} has no input_modalities; Codex then assumes text and image input")
    if problems:
        raise ValueError(f"Catalog {path} is not usable by Codex: " + "; ".join(problems))
    entry = next((model for model in models if model.get("slug") == slug), None)
    if entry is None:
        raise ValueError(f"Catalog does not contain model {slug}")
    levels = [level.get("effort") for level in entry["supported_reasoning_levels"] if isinstance(level, dict)]
    if effort and levels and effort not in levels:
        warnings.append(f"model_reasoning_effort {effort!r} is not in {slug}'s supported levels {levels}")
    return warnings


def codex_check_catalog(path, slug, executable):
    """Load the catalog with the real Codex binary in a throwaway CODEX_HOME."""
    hint = "rerun with --skip-codex-check to skip this check"
    with tempfile.TemporaryDirectory(prefix="codex-catalog-check-") as home:
        copied = Path(home) / "catalog.json"
        shutil.copyfile(path, copied)
        (Path(home) / "config.toml").write_text(f"model_catalog_json = {toml_value(str(copied))}\n")
        try:
            result = subprocess.run(
                [executable, "debug", "models"],
                env=dict(os.environ, CODEX_HOME=home),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"Could not run codex to validate the catalog ({type(error).__name__}); {hint}") from None
        if result.returncode != 0:
            detail = " ".join(result.stderr.split()).replace(str(copied), str(path))[:600]
            raise ValueError(f"codex rejected the catalog: {detail or 'no error output'}; {hint}")
        try:
            slugs = {model.get("slug") for model in json.loads(result.stdout)["models"]}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError(f"codex debug models returned unexpected output; {hint}") from None
    if slug not in slugs:
        raise ValueError(f"codex loaded the catalog but did not list model {slug}; {hint}")


def verify_edit(text, expected):
    actual = parse_toml(text, "Edited config.toml")
    if actual != expected:
        keys = sorted(key for key in set(actual) | set(expected) if actual.get(key) != expected.get(key))
        raise ValueError(
            "Refusing to write: the edit would not produce the expected configuration "
            f"(differences in: {', '.join(keys)}). The file probably uses an unusual TOML layout; edit it manually."
        )


# --- Modes -------------------------------------------------------------------


PROXY_DEFAULT_AUTH_CONFIG = Path("~/.codex/gateway-upstream-auth.json")


def proxy_auth_config_note(credential_config):
    """Tell the user how to point the proxy at a non-default credential file."""
    try:
        default = PROXY_DEFAULT_AUTH_CONFIG.expanduser().resolve()
        if credential_config.expanduser().resolve() == default:
            return None
    except (OSError, RuntimeError):
        pass
    return (
        f"The proxy reads ~/.codex/gateway-upstream-auth.json by default; set "
        f"GATEWAY_AUTH_CONFIG={credential_config} in its service so it uses this file."
    )


def custom_credential(provider, credential_config, warnings):
    if "experimental_bearer_token" in provider:
        raise ValueError("Move experimental_bearer_token into a credential helper before rerunning")
    helper = provider.get("auth")
    environment = provider.get("env_key")
    if helper is not None:
        if environment:
            warnings.append(f"Dropping env_key {environment}; the migrated auth helper takes precedence")
        credential = helper
    elif environment:
        warnings.append(
            f"env_key {environment} migrates to {{\"env\": \"{environment}\"}} in {credential_config}. "
            f"The proxy then reads {environment} from its own environment, and launchd and systemd services do "
            "not inherit your shell. Prefer replacing it with a command helper that reads a mode-0600 file or "
            "the OS keychain (templates/upstream-auth.file.example.json, templates/upstream-auth.example.json). "
            "Do not put the token inline in a plist or unit file; if you keep the env form under systemd, load "
            "it from a mode-0600 EnvironmentFile=."
        )
        credential = {"env": environment}
    else:
        if not credential_config.exists():
            raise ValueError(
                f"Create {credential_config} (--credential-config) or define provider auth before applying"
            )
        return None
    note = proxy_auth_config_note(credential_config)
    if note:
        warnings.append(note)
    return credential


def change_custom(text, parsed, arguments, previous):
    warnings = []
    provider_id = validate_provider_id(arguments.provider)
    warnings += check_base_url(arguments.base_url, arguments.allow_remote_base_url)
    model = arguments.model or DEFAULT_CUSTOM_MODEL
    catalog = arguments.catalog.expanduser().resolve()
    warnings += validate_catalog(catalog, model, arguments.effort or parsed.get("model_reasoning_effort"))

    providers = parsed.get("model_providers", {})
    if not isinstance(providers, dict):
        raise ValueError("model_providers in config.toml must be a table")
    provider = providers.get(provider_id)
    name = f"model_providers.{provider_id}"
    span = table_span(text, name)
    if provider is not None and (span is None or not isinstance(provider, dict)):
        raise ValueError(
            f"Provider {provider_id} is defined with dotted keys, a quoted header, or an inline table. "
            f"Rewrite it as a literal [{name}] table and rerun."
        )
    credential = custom_credential(provider or {}, arguments.credential_config, warnings)

    values = {"base_url": arguments.base_url, "wire_api": "responses", "requires_openai_auth": True}
    text = remove_table(text, f"{name}.auth")
    span = table_span(text, name)
    if span is None:
        block = f"[{name}]\nname = {toml_value(provider_id)}\n"
        block += "".join(f"{key} = {toml_value(value)}\n" for key, value in values.items())
        text = text.rstrip("\n") + "\n\n" + block if text.strip() else block
    else:
        start, body_start, end = span
        body = remove_keys(text[body_start:end], ("auth",), dotted=True)
        body = set_keys(remove_keys(body, ("env_key", "experimental_bearer_token")), values)
        text = text[:body_start] + body + text[end:]
    root = {"model": model, "model_provider": provider_id, "model_catalog_json": str(catalog)}
    if arguments.effort:
        root["model_reasoning_effort"] = arguments.effort
    text = finish(edit_root(text, root))

    expected = copy.deepcopy(parsed)
    entry = expected.setdefault("model_providers", {}).setdefault(provider_id, {"name": provider_id})
    for key in ("auth", "env_key", "experimental_bearer_token"):
        entry.pop(key, None)
    entry.update(values)
    expected.update(root)
    verify_edit(text, expected)

    state = None
    if parsed.get("model_provider") in (None, "openai"):
        recorded = {key: parsed[key] for key in PREVIOUS_KEYS if key in parsed}
        state = recorded if recorded != previous else None
    return SimpleNamespace(text=text, credential=credential, previous_state=state, warnings=warnings)


def change_openai(text, parsed, arguments, previous):
    current = parsed.get("model_provider")
    on_custom = current not in (None, "openai")
    state = (previous or {}) if on_custom else {key: parsed[key] for key in PREVIOUS_KEYS if key in parsed}
    wanted = {
        "model": arguments.model or arguments.openai_model or state.get("model"),
        "model_reasoning_effort": arguments.effort or state.get("model_reasoning_effort"),
    }
    if on_custom:
        provider = "openai" if previous is None or "model_provider" in previous else None
    else:
        provider = current
    wanted["model_provider"] = provider
    values = {key: value for key, value in wanted.items() if value is not None}
    removals = ["model_catalog_json"] + [key for key, value in wanted.items() if value is None]
    text = finish(edit_root(text, values, removals))

    expected = copy.deepcopy(parsed)
    for key in removals:
        expected.pop(key, None)
    expected.update(values)
    verify_edit(text, expected)
    return SimpleNamespace(text=text, credential=None, previous_state=None, warnings=[])


def change_config(text, arguments, previous=None):
    """Return the planned edit: text, credential (or None), previous_state (or None), warnings."""
    text = text.replace("\r\n", "\n")
    parsed = parse_toml(text)
    if arguments.mode == "custom":
        return change_custom(text, parsed, arguments, previous)
    return change_openai(text, parsed, arguments, previous)


# --- Files -------------------------------------------------------------------


def writable_target(path, follow_symlink):
    """Return the file to write; never silently replace a symlink with a regular file."""
    if path.is_symlink():
        if not follow_symlink:
            raise ValueError(f"{path} is a symlink; rerun with --follow-symlink to edit the file it points to")
        target = path.resolve()
        if not target.is_file():
            raise ValueError(f"{path} points to {target}, which is not an existing file")
        return target
    if path.exists() and not path.is_file():
        raise ValueError(f"{path} is not a regular file")
    return path


def backup_file(path, data):
    """Write `data` to a unique mode-0600 backup next to `path`; return the backup path."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}-{secrets.token_hex(4)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(backup, flags, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)
    return backup


def atomic_write(path, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def load_previous(path):
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError(f"{path} is not valid JSON; fix or remove it") from None
    if not isinstance(state, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return {key: state[key] for key in PREVIOUS_KEYS if isinstance(state.get(key), str)}


def redact(line):
    if not line.endswith("\n"):
        line += "\n"
    if line[:1] in " +-" and not line.startswith(("+++", "---")) and "=" in line and SECRET_LIKE.search(line):
        return line.split("=", 1)[0] + '= "<redacted>"\n'
    return line


def config_diff(before, after, label):
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), label, f"{label} (proposed)", n=2
    )
    return "".join(redact(line) for line in lines)


def show_status(path):
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    config = parse_toml(text)
    provider_id = config.get("model_provider")
    provider = config.get("model_providers", {}).get(provider_id, {})
    print(json.dumps({
        "model": config.get("model"),
        "model_reasoning_effort": config.get("model_reasoning_effort"),
        "provider": provider_id,
        "catalog": config.get("model_catalog_json"),
        "base_url": provider.get("base_url") if isinstance(provider, dict) else None,
        "requires_openai_auth": provider.get("requires_openai_auth") if isinstance(provider, dict) else None,
    }, indent=2))


def run(arguments):
    if arguments.mode == "status":
        show_status(arguments.config)
        return 0
    target = writable_target(arguments.config, arguments.follow_symlink)
    raw = target.read_bytes() if target.exists() else b""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{target} is not UTF-8") from None
    previous = load_previous(arguments.previous_state)
    plan = change_config(text, arguments, previous)
    if arguments.mode == "custom" and not arguments.skip_codex_check:
        executable = shutil.which("codex")
        if executable:
            codex_check_catalog(arguments.catalog.expanduser().resolve(), arguments.model or DEFAULT_CUSTOM_MODEL, executable)
        else:
            plan.warnings.append("codex is not on PATH; the catalog was only checked for required fields")
    for warning in plan.warnings:
        print(f"warning: {warning}", file=sys.stderr)

    normalized = text.replace("\r\n", "\n")
    updated = plan.text.replace("\n", "\r\n") if "\r\n" in text else plan.text
    credential = None
    if plan.credential is not None:
        credential_target = writable_target(arguments.credential_config, arguments.follow_symlink)
        credential = json.dumps(plan.credential, indent=2).encode("utf-8") + b"\n"
        existing = credential_target.read_bytes() if credential_target.exists() else None
        if existing == credential:
            credential = None

    if not arguments.apply:
        diff = config_diff(normalized, plan.text, str(arguments.config))
        print(diff if diff else f"No changes to {arguments.config}.", end="" if diff else "\n")
        if credential is not None:
            action = "back up and replace" if credential_target.exists() else "create"
            print(f"Would {action} {arguments.credential_config} with the auth helper migrated from config.toml.")
        if plan.previous_state is not None:
            print(f"Would record the current model settings in {arguments.previous_state}.")
        print("Dry run only. Rerun with --apply to create a backup and write changes.")
        return 0

    result = {"updated": None, "backup": None}
    if plan.previous_state is not None:
        state_target = writable_target(arguments.previous_state, arguments.follow_symlink)
        atomic_write(state_target, json.dumps(plan.previous_state, indent=2, sort_keys=True) + "\n")
        result["previous_state"] = str(arguments.previous_state)
    if credential is not None:
        if credential_target.exists():
            result["credential_backup"] = str(backup_file(arguments.credential_config, credential_target.read_bytes()))
        atomic_write(credential_target, credential)
        result["credential"] = str(arguments.credential_config)
    if updated.encode("utf-8") != raw:
        if target.exists():
            result["backup"] = str(backup_file(arguments.config, raw))
        atomic_write(target, updated)
        result["updated"] = str(target)
    print(json.dumps(result, indent=2))
    return 0


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("custom", "openai", "status"))
    parser.add_argument("--config", type=Path, default=default_config_path(),
                        help="Codex config.toml (default: $CODEX_HOME/config.toml or ~/.codex/config.toml)")
    parser.add_argument("--provider", default=DEFAULT_PROVIDER, help="custom provider ID")
    parser.add_argument("--model", help=f"custom: catalog slug (default {DEFAULT_CUSTOM_MODEL}); openai: model override")
    parser.add_argument("--openai-model", help=argparse.SUPPRESS)
    parser.add_argument("--effort", help="model_reasoning_effort to set")
    parser.add_argument("--catalog", type=Path,
                        help="model catalog JSON (default: <config dir>/model-catalogs/<provider>.json)")
    parser.add_argument("--base-url", default="http://127.0.0.1:18100/v1", help="loopback gateway proxy URL")
    parser.add_argument("--allow-remote-base-url", action="store_true",
                        help="allow a non-loopback --base-url (Codex sends the ChatGPT token there)")
    parser.add_argument("--credential-config", type=Path,
                        help="proxy credential helper file that receives migrated provider auth "
                             "(default: <config dir>/gateway-upstream-auth.json; the proxy must read the "
                             "same file via GATEWAY_AUTH_CONFIG)")
    parser.add_argument("--previous-state", type=Path,
                        help="where custom mode remembers the previous model (default: <config dir>/gateway-previous.json)")
    parser.add_argument("--follow-symlink", action="store_true", help="write to the target of a symlinked file")
    parser.add_argument("--skip-codex-check", action="store_true", help="do not load the catalog with the codex binary")
    parser.add_argument("--apply", action="store_true", help="create a backup and write changes")
    arguments = parser.parse_args(argv)
    arguments.config = arguments.config.expanduser()
    directory = arguments.config.parent
    arguments.catalog = (arguments.catalog or directory / "model-catalogs" / f"{arguments.provider}.json").expanduser()
    arguments.credential_config = (arguments.credential_config or directory / "gateway-upstream-auth.json").expanduser()
    arguments.previous_state = (arguments.previous_state or directory / "gateway-previous.json").expanduser()
    return arguments


def main(argv=None):
    try:
        return run(parse_arguments(argv))
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
