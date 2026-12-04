#!/usr/bin/env python3
"""File merges for devhost remote-setup.sh (runs on the dev host, Python 3.11+).

Every subcommand edits one file idempotently: it computes the new content,
leaves the file alone when nothing changes, and otherwise writes a mode-0600
backup (<name>.bak-<timestamp>-<hex>) before an atomic replace. Stdout carries
exactly one word, "changed" or "unchanged", so the shell can decide whether a
service needs a restart; human-readable notes go to stderr. No subcommand
reads a credential: the router key is only ever referenced by path.

Subcommands:
  spec-info        validate a models spec, print its slugs
  codex-config     create or merge ~/.codex/config.toml (gateway provider)
  codex-profile    write ~/.codex/<provider>.config.toml (opt-in profile)
  codex-t3-config  create ~/.codex-t3/config.toml (vanilla OpenAI) if absent
  auth-config      write the proxy's credential-helper JSON
  render-unit      render the systemd user unit from the codex-bros template
  opencode         render/merge ~/.config/opencode/opencode.json
  t3-settings      merge providerInstances into ~/.t3/userdata/settings.json
  strip-path-lines remove the PATH lines the Antigravity installer appends
  version-at-least print "yes"/"no"/"unknown": is a `--version` line >= a minimum
"""
import argparse
import copy
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
# Flat payload (~/.cache/devhost/payload) or the repository layout.
for candidate in (HERE, HERE.parent.parent / "src"):
    if (candidate / "configure_gateway.py").is_file() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import build_catalog  # noqa: E402
import configure_gateway as cg  # noqa: E402

MARKER = "devhost (codex-bros)"
SANDBOX_COMMENT = (
    "# devhost: unprivileged user namespaces are unavailable on this host (for example an LXC\n"
    "# container), so Codex's bubblewrap sandbox cannot start. The container is the only isolation.\n"
)
SANDBOX_KEYS = {"sandbox_mode": "danger-full-access", "approval_policy": "never"}
STREAM_IDLE_TIMEOUT_MS = 600000
ANTIGRAVITY_MARKER = "# Added by Antigravity CLI installer"
SAFE_ORIGIN = re.compile(r"[A-Za-z0-9._~:/\[\]-]+")


class MergeError(ValueError):
    pass


def note(message):
    print(f"    {message}", file=sys.stderr)


# --- File helpers --------------------------------------------------------------


def read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise MergeError(f"Cannot read {path}: {error}") from None


def write_if_changed(path, text, dry_run=False, mode=0o600, backup=True):
    """Atomically replace path with text when it differs; return "changed"/"unchanged"."""
    if path.is_symlink():
        raise MergeError(f"{path} is a symlink; refusing to replace it (edit the target by hand)")
    if path.exists() and not path.is_file():
        raise MergeError(f"{path} exists and is not a regular file")
    current = read_text(path)
    if current == text:
        if not dry_run and (path.stat().st_mode & 0o777) != mode:
            os.chmod(path, mode)
        return "unchanged"
    if dry_run:
        note(f"would {'update' if current is not None else 'create'} {path}")
        return "changed"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if current is not None and backup:
        saved = cg.backup_file(path, current.encode("utf-8"))
        note(f"backup: {saved}")
    cg.atomic_write(path, text)
    if mode != 0o600:
        os.chmod(path, mode)
    note(f"{'updated' if current is not None else 'created'} {path}")
    return "changed"


def load_json_object(path, label):
    text = read_text(path)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise MergeError(
            f"{label} {path} is not plain JSON ({error}); fix or move it and rerun "
            "(comments/JSONC are not supported by this merge)"
        ) from None
    if not isinstance(value, dict):
        raise MergeError(f"{label} {path} must contain a JSON object")
    return value


def dump_json(value):
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def write_json_if_changed(path, existing, merged, dry_run=False):
    """Leave a file alone when it already holds the same data (key order and layout ignored)."""
    if existing is not None and existing == merged:
        return write_if_changed(path, path.read_text(encoding="utf-8"), dry_run)
    return write_if_changed(path, dump_json(merged), dry_run)


def csv_list(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


# --- Validation ----------------------------------------------------------------


def check_origin(origin):
    """Router origin as written into a unit file and the OpenCode config."""
    origin = (origin or "").strip()
    if not origin:
        raise MergeError("router origin is empty (set DEVHOST_ROUTER_ORIGIN)")
    if not SAFE_ORIGIN.fullmatch(origin):
        raise MergeError("router origin contains characters that are not allowed in a URL origin")
    parts = urlsplit(origin)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise MergeError("router origin must be an https:// URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise MergeError("router origin must not contain credentials, a query or a fragment")
    if parts.scheme == "http" and parts.hostname not in cg.LOOPBACK_HOSTS:
        raise MergeError("plain http router origins are allowed only for loopback testing")
    try:
        parts.port
    except ValueError:
        raise MergeError("router origin has an invalid port") from None
    return origin.rstrip("/")


def api_base(origin):
    """Origin with exactly one trailing /v1."""
    origin = check_origin(origin)
    return origin if origin.endswith("/v1") else origin + "/v1"


def check_port(port):
    if not 1024 <= port <= 65535:
        raise MergeError("proxy port must be between 1024 and 65535")
    return port


def check_absolute(path, label):
    text = str(path)
    if not os.path.isabs(text) or any(character in text for character in "\n\r\0%\"\\ "):
        raise MergeError(f"{label} must be an absolute path without spaces, quotes, % or backslashes")
    return text


def load_models(spec_path):
    try:
        return build_catalog.load_spec(Path(spec_path))
    except build_catalog.CatalogError as error:
        raise MergeError(str(error)) from None


def pick_default_model(models, wanted=None):
    slugs = [model["slug"] for model in models]
    if wanted:
        if wanted not in slugs:
            raise MergeError(f"default model {wanted!r} is not in the spec ({', '.join(slugs)})")
        return wanted
    return slugs[0]


# --- spec-info -----------------------------------------------------------------


def command_spec_info(arguments):
    models = load_models(arguments.spec)
    if arguments.field == "default":
        print(pick_default_model(models, arguments.default_model))
    else:
        print(",".join(model["slug"] for model in models))
    return 0


# --- Codex config.toml -----------------------------------------------------------


def provider_values(base_url):
    return {
        "base_url": base_url,
        "wire_api": "responses",
        "requires_openai_auth": False,
        "stream_idle_timeout_ms": STREAM_IDLE_TIMEOUT_MS,
    }


def provider_block(provider_id, name, base_url):
    lines = [
        f"[model_providers.{provider_id}]",
        "# Loopback codex-bros proxy; it injects the router key, so there is no auth block here.",
        f"name = {cg.toml_value(name)}",
    ]
    lines += [f"{key} = {cg.toml_value(value)}" for key, value in provider_values(base_url).items()]
    return "\n".join(lines) + "\n"


def root_values(arguments):
    return {
        "model": arguments.model,
        "model_provider": arguments.provider_id,
        "model_catalog_json": arguments.catalog,
    }


def new_codex_config(arguments):
    text = f"# Created by {MARKER}. Safe to edit; devhost setup only touches the keys it owns.\n"
    if arguments.default == "provider":
        text += "".join(f"{key} = {cg.toml_value(value)}\n" for key, value in root_values(arguments).items())
    if arguments.no_userns:
        text += "\n" + SANDBOX_COMMENT
        text += "".join(f"{key} = {cg.toml_value(value)}\n" for key, value in SANDBOX_KEYS.items())
    text += "\n" + provider_block(arguments.provider_id, arguments.provider_name, arguments.base_url)
    return text


def add_root_lines(text, block):
    """Append a block of root-level lines after the existing root keys."""
    match = cg.HEADER.search(text)
    boundary = match.start() if match else len(text)
    prefix, suffix = text[:boundary], text[boundary:]
    prefix = prefix.rstrip("\n")
    prefix = (prefix + "\n\n" if prefix else "") + block
    return prefix + ("\n" if suffix else "") + suffix


def insert_root_keys(text, values):
    """Add root keys; above devhost's sandbox comment when it is there (so switching
    --codex-default back and forth restores the original layout)."""
    match = cg.HEADER.search(text)
    boundary = match.start() if match else len(text)
    position = text.find(SANDBOX_COMMENT, 0, boundary)
    if position < 0 or (position > 0 and text[position - 1] != "\n"):
        return cg.edit_root(text, values)
    block = "".join(f"{key} = {cg.toml_value(value)}\n" for key, value in values.items())
    before, after = text[:position], text[position:]
    if before.endswith("\n\n"):
        # Keep the blank line between the new keys and the sandbox comment.
        return before[:-1] + block + "\n" + after
    return before + block + "\n" + after


def merge_codex_config(text, arguments):
    """Return (new_text, expected_parsed) for an existing config.toml."""
    text = text.replace("\r\n", "\n")
    parsed = cg.parse_toml(text)
    provider_id = arguments.provider_id
    name = f"model_providers.{provider_id}"
    providers = parsed.get("model_providers", {})
    if not isinstance(providers, dict):
        raise MergeError("model_providers in config.toml must be a table")
    provider = providers.get(provider_id)
    if provider is not None and (cg.table_span(text, name) is None or not isinstance(provider, dict)):
        raise MergeError(
            f"Provider {provider_id} is defined with dotted keys, a quoted header or an inline table; "
            f"rewrite it as a literal [{name}] table and rerun"
        )
    if provider is not None and "experimental_bearer_token" in provider:
        raise MergeError(f"[{name}] holds experimental_bearer_token; remove it by hand (the proxy injects the key)")

    expected = copy.deepcopy(parsed)
    values = provider_values(arguments.base_url)
    text = cg.remove_table(text, f"{name}.auth")
    span = cg.table_span(text, name)
    if span is None:
        text = text.rstrip("\n") + "\n\n" + provider_block(provider_id, arguments.provider_name, arguments.base_url)
        expected.setdefault("model_providers", {})[provider_id] = {"name": arguments.provider_name, **values}
    else:
        start, body_start, end = span
        body = cg.remove_keys(text[body_start:end], ("auth",), dotted=True)
        body = cg.set_keys(cg.remove_keys(body, ("env_key",)), values)
        text = text[:body_start] + body + text[end:]
        entry = expected["model_providers"][provider_id]
        for key in ("auth", "env_key"):
            if key in entry:
                note(f"removed obsolete {key} from [{name}] (the proxy injects the router key)")
            entry.pop(key, None)
        entry.update(values)

    slugs = set(arguments.slugs)
    if arguments.default == "provider":
        wanted = root_values(arguments)
        if parsed.get("model") in slugs and parsed.get("model_provider") == provider_id:
            wanted.pop("model")  # keep the user's choice among the router models
        changed = {key: value for key, value in wanted.items() if key in parsed and parsed[key] != value}
        missing = {key: value for key, value in wanted.items() if key not in parsed}
        if changed:
            text = cg.edit_root(text, changed)
        if missing:
            text = insert_root_keys(text, missing)
        expected.update(wanted)
    else:
        removals = []
        if parsed.get("model_provider") == provider_id:
            removals.append("model_provider")
        if parsed.get("model_catalog_json") == arguments.catalog:
            removals.append("model_catalog_json")
        if parsed.get("model") in slugs:
            removals += ["model", "model_reasoning_effort"]
        if removals:
            text = cg.edit_root(text, {}, removals)
            for key in removals:
                expected.pop(key, None)

    if arguments.no_userns:
        missing = {key: value for key, value in SANDBOX_KEYS.items() if key not in parsed}
        if missing:
            block = SANDBOX_COMMENT + "".join(f"{key} = {cg.toml_value(value)}\n" for key, value in missing.items())
            text = add_root_lines(text, block)
            expected.update(missing)
        if parsed.get("sandbox_mode", "danger-full-access") != "danger-full-access":
            note("sandbox_mode is set but user namespaces are unavailable; Codex sandboxed commands may fail")
    return cg.finish(text.lstrip("\n")), expected


def command_codex_config(arguments):
    arguments.provider_id = cg.validate_provider_id(arguments.provider_id)
    arguments.provider_name = arguments.provider_name or arguments.provider_id
    arguments.slugs = csv_list(arguments.slugs)
    if arguments.default == "provider" and not arguments.model:
        raise MergeError("--model is required when the provider is the default")
    path = Path(arguments.path)
    current = read_text(path)
    if current is None:
        text = new_codex_config(arguments)
        cg.parse_toml(text, "Generated config.toml")
    else:
        text, expected = merge_codex_config(current, arguments)
        actual = cg.parse_toml(text, "Edited config.toml")
        if actual != expected:
            keys = sorted(key for key in set(actual) | set(expected) if actual.get(key) != expected.get(key))
            raise MergeError(
                "Refusing to write config.toml: the text merge would not produce the expected "
                f"configuration (differences in: {', '.join(keys)}); edit it by hand"
            )
    print(write_if_changed(path, text, arguments.dry_run))
    return 0


def command_codex_profile(arguments):
    """A whole-file profile: `codex --profile <id>` switches to the router models."""
    if not arguments.model:
        raise MergeError("--model is required for the profile")
    provider_id = cg.validate_provider_id(arguments.provider_id)
    name = arguments.provider_name or provider_id
    text = (
        f"# Managed by {MARKER}; rewritten by `devhost setup`.\n"
        f"# Use: codex --profile {provider_id} [-m <model>]\n"
        f"model = {cg.toml_value(arguments.model)}\n"
        f"model_provider = {cg.toml_value(provider_id)}\n"
        f"model_catalog_json = {cg.toml_value(arguments.catalog)}\n\n"
        + provider_block(provider_id, name, arguments.base_url)
    )
    cg.parse_toml(text, "Generated profile")
    path = Path(arguments.path)
    current = read_text(path)
    if current is not None and MARKER not in current:
        note(f"{path} was not written by devhost; it is backed up before replacement")
    print(write_if_changed(path, text, arguments.dry_run))
    return 0


def command_codex_t3_config(arguments):
    path = Path(arguments.path)
    current = read_text(path)
    if current is not None:
        parsed = cg.parse_toml(current, str(path))
        if parsed.get("model_catalog_json"):
            note(f"{path} sets model_catalog_json; T3 will list only those models")
        if parsed.get("model_provider") not in (None, "openai"):
            note(f"{path} uses model_provider {parsed.get('model_provider')!r}, not openai")
        print("unchanged")
        return 0
    text = (
        f"# Created by {MARKER}: CODEX_HOME for T3 Code's Codex provider (OpenAI models,\n"
        "# ChatGPT login shared with ~/.codex through the auth.json symlink).\n"
        'model_provider = "openai"\n'
    )
    if arguments.no_userns:
        text += "\n" + SANDBOX_COMMENT
        text += "".join(f"{key} = {cg.toml_value(value)}\n" for key, value in SANDBOX_KEYS.items())
    print(write_if_changed(path, text, arguments.dry_run))
    return 0


# --- Proxy files -------------------------------------------------------------------


def command_auth_config(arguments):
    key_file = check_absolute(arguments.key_file, "--key-file")
    cat = check_absolute(arguments.cat, "--cat")
    text = json.dumps({"command": cat, "args": [key_file], "timeout_ms": 5000}) + "\n"
    print(write_if_changed(Path(arguments.path), text, arguments.dry_run))
    return 0


HARDENING_LINES = ("PrivateTmp=", "ProtectSystem=", "ProtectHome=")


def render_unit(template, origin, port, proxy, python, auth_config, provider_id, hardening=True):
    origin = check_origin(origin)
    port = check_port(port)
    proxy = check_absolute(proxy, "--proxy")
    python = check_absolute(python, "--python")
    auth_config = check_absolute(auth_config, "--auth-config")
    provider_id = cg.validate_provider_id(provider_id)
    replacements = {
        "Description=": f"Description=codex-bros gateway proxy for provider {provider_id} (managed by devhost)",
        "Environment=GATEWAY_UPSTREAM_ORIGIN=": f"Environment=GATEWAY_UPSTREAM_ORIGIN={origin}",
        "Environment=GATEWAY_AUTH_CONFIG=": f"Environment=GATEWAY_AUTH_CONFIG={auth_config}",
        "Environment=GATEWAY_PROXY_HOST=": "Environment=GATEWAY_PROXY_HOST=127.0.0.1",
        "Environment=GATEWAY_PROXY_PORT=": f"Environment=GATEWAY_PROXY_PORT={port}",
        "ExecStart=": f"ExecStart={python} {proxy}",
    }
    seen = set()
    output = [f"# Generated by {MARKER} from templates/codex-gateway-proxy.service; rerun `devhost setup` to change it."]
    for line in template.splitlines():
        prefix = next((key for key in replacements if line.startswith(key)), None)
        if prefix is not None:
            output.append(replacements[prefix])
            seen.add(prefix)
        elif not hardening and line.startswith(HARDENING_LINES):
            continue
        else:
            output.append(line)
    missing = sorted(set(replacements) - seen)
    if missing:
        raise MergeError(f"unit template lacks lines starting with: {', '.join(missing)}")
    if not hardening:
        index = next(i for i, line in enumerate(output) if line.startswith("NoNewPrivileges="))
        output.insert(index, "# devhost: PrivateTmp/ProtectSystem/ProtectHome removed; this host cannot create the namespaces they need.")
    return "\n".join(output) + "\n"


def command_render_unit(arguments):
    template = read_text(Path(arguments.template))
    if template is None:
        raise MergeError(f"unit template {arguments.template} not found")
    text = render_unit(
        template, arguments.origin, arguments.port, arguments.proxy, arguments.python,
        arguments.auth_config, arguments.provider_id, not arguments.no_hardening,
    )
    print(write_if_changed(Path(arguments.output), text, arguments.dry_run, mode=0o644))
    return 0


# --- OpenCode ------------------------------------------------------------------------

TOKEN = re.compile(r"@@([A-Z_]+)@@")


def substitute(value, tokens):
    if isinstance(value, str):
        if value in ("@@WHITELIST@@",):
            return list(tokens["WHITELIST"])
        return TOKEN.sub(lambda match: str(tokens[match.group(1)]), value)
    if isinstance(value, list):
        return [substitute(item, tokens) for item in value]
    if isinstance(value, dict):
        return {substitute(key, tokens): substitute(item, tokens) for key, item in value.items()}
    return value


def opencode_model(prototype, model):
    levels = model.get("reasoning_levels") or []
    modalities = list(model.get("input_modalities", ["text"]))
    context = model["context_window"]
    output = model.get("max_output") or min(32768, context // 4)
    entry = substitute(prototype, {"MODEL": model["slug"], "MODEL_NAME": model["display_name"]})
    entry["attachment"] = "image" in modalities
    entry["reasoning"] = bool(levels)
    entry["limit"] = {"context": context, "output": output}
    entry["modalities"] = {"input": modalities, "output": ["text"]}
    if levels:
        entry["interleaved"] = {"field": "reasoning_content"}
        # Explicit variants replace OpenCode's defaults, so list every level the router accepts.
        entry["variants"] = {level: {"reasoningEffort": level} for level in levels}
    return entry


def render_opencode(template, models, provider_id, provider_name, origin, key_file, whitelist, default_model):
    provider_id = cg.validate_provider_id(provider_id)
    key_file = check_absolute(key_file, "--key-file")
    slugs = [model["slug"] for model in models]
    whitelist = whitelist or slugs
    unknown = [slug for slug in whitelist if slug not in slugs]
    if unknown:
        raise MergeError(f"OpenCode whitelist names models missing from the spec: {', '.join(unknown)}")
    default_model = pick_default_model(models, default_model)
    if default_model not in whitelist:
        raise MergeError(f"default model {default_model} is not in the OpenCode whitelist")
    tokens = {
        "PROVIDER_ID": provider_id,
        "PROVIDER_NAME": provider_name or provider_id,
        "BASE_URL": api_base(origin),
        "KEY_FILE": key_file,
        "DEFAULT_MODEL": default_model,
        "WHITELIST": whitelist,
    }
    prototypes = template.get("provider", {}).get("@@PROVIDER_ID@@", {}).get("models", {})
    if list(prototypes) != ["@@MODEL@@"]:
        raise MergeError("opencode template needs provider.@@PROVIDER_ID@@.models.@@MODEL@@")
    prototype = prototypes["@@MODEL@@"]
    template = copy.deepcopy({key: value for key, value in template.items() if not key.startswith("//")})
    template["provider"]["@@PROVIDER_ID@@"]["models"] = {}
    rendered = substitute(template, tokens)
    rendered["provider"][provider_id]["models"] = {
        model["slug"]: opencode_model(prototype, model) for model in models if model["slug"] in whitelist
    }
    return rendered


def merge_opencode(existing, rendered, provider_id):
    """Merge only the keys devhost owns; the provider entry is replaced as a whole."""
    result = copy.deepcopy(existing)
    for key, value in rendered.items():
        if key == "$schema":
            result.setdefault(key, value)
        elif key == "provider":
            providers = result.get("provider")
            if not isinstance(providers, dict):
                providers = result["provider"] = {}
            providers[provider_id] = value[provider_id]
        elif isinstance(value, list):
            current = result.get(key) if isinstance(result.get(key), list) else []
            result[key] = current + [item for item in value if item not in current]
        elif isinstance(value, dict):
            result[key] = deep_set(result.get(key), value)
        else:
            result[key] = value
    return result


def deep_set(current, value):
    if not isinstance(current, dict):
        return copy.deepcopy(value)
    merged = copy.deepcopy(current)
    for key, item in value.items():
        merged[key] = deep_set(merged.get(key), item) if isinstance(item, dict) else item
    return merged


def command_opencode(arguments):
    template = load_json_object(Path(arguments.template), "OpenCode template")
    if template is None:
        raise MergeError(f"OpenCode template {arguments.template} not found")
    models = load_models(arguments.spec)
    rendered = render_opencode(
        template, models, arguments.provider_id, arguments.provider_name, arguments.origin,
        arguments.key_file, csv_list(arguments.whitelist), arguments.default_model,
    )
    path = Path(arguments.path)
    existing = load_json_object(path, "OpenCode config")
    merged = rendered if existing is None else merge_opencode(existing, rendered, rendered_provider(rendered))
    print(write_json_if_changed(path, existing, merged, arguments.dry_run))
    return 0


def rendered_provider(rendered):
    return next(iter(rendered["provider"]))


# --- T3 settings --------------------------------------------------------------------------

T3_INSTANCES = (
    # instance id, driver, display name (None: T3 default), config keys devhost owns
    ("codex", "codex", None),
    ("claudeAgent", "claudeAgent", None),
    ("opencode", "opencode", "OpenCode"),
    ("antigravity", "antigravity", "Antigravity"),
)


def t3_wanted_config(driver, binary, codex_home):
    if driver == "codex":
        return {"binaryPath": binary, "homePath": codex_home}
    if driver == "opencode":
        return {"binaryPath": binary, "serverUrl": ""}
    return {"binaryPath": binary}


def merge_t3_settings(settings, binaries, codex_home="~/.codex-t3"):
    settings = copy.deepcopy(settings)
    instances = settings.get("providerInstances")
    if instances is None:
        instances = settings["providerInstances"] = {}
    if not isinstance(instances, dict):
        raise MergeError("providerInstances in T3 settings.json must be an object")
    for instance_id, driver, display_name in T3_INSTANCES:
        binary = binaries.get(driver)
        if not binary:
            continue
        check_absolute(binary, f"{driver} binary")
        instance = instances.get(instance_id)
        if instance is not None and (not isinstance(instance, dict) or instance.get("driver") != driver):
            note(f"T3 instance {instance_id!r} uses another driver; left unchanged")
            continue
        created = instance is None
        instance = instances.setdefault(instance_id, {"driver": driver})
        if display_name and "displayName" not in instance:
            instance["displayName"] = display_name
        if created or "enabled" not in instance:
            instance["enabled"] = True
        elif instance.get("enabled") is False:
            note(f"T3 instance {instance_id!r} is disabled in settings.json; left disabled")
        config = instance.get("config")
        if not isinstance(config, dict):
            config = instance["config"] = {}
        config.update(t3_wanted_config(driver, binary, codex_home))
        if driver == "antigravity":
            config.setdefault("authMethod", "oauth-personal")
        if driver == "codex":
            if config.get("shadowHomePath"):
                note("T3 codex shadowHomePath is set; T3 then uses that home instead of ~/.codex-t3")
            if config.get("setupMode") == "managed":
                note("T3 codex setupMode is 'managed'; T3 then ignores the host CLI login")
    return settings


def command_t3_settings(arguments):
    path = Path(arguments.path)
    existing = load_json_object(path, "T3 settings")
    binaries = {
        "codex": arguments.codex,
        "claudeAgent": arguments.claude,
        "opencode": arguments.opencode,
        "antigravity": arguments.agy,
    }
    merged = merge_t3_settings(existing or {}, binaries, arguments.codex_home)
    if not arguments.dry_run:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
    print(write_json_if_changed(path, existing, merged, arguments.dry_run))
    return 0


# --- Shell profiles -------------------------------------------------------------------------


def strip_path_lines(text, marker=ANTIGRAVITY_MARKER):
    """Drop the installer's marker line, the PATH line right after it and the (up to
    two) blank lines the installer writes before the marker."""
    lines = text.splitlines(keepends=True)
    output, index, removed = [], 0, 0
    while index < len(lines):
        if lines[index].strip() == marker:
            removed += 1
            for _ in range(2):
                if output and not output[-1].strip():
                    output.pop()
            index += 1
            if index < len(lines) and re.match(r"\s*(export\s+PATH=|PATH=|fish_add_path\b|set\s+-gx\s+PATH\b)", lines[index]):
                index += 1
            continue
        output.append(lines[index])
        index += 1
    return "".join(output), removed


def command_strip_path_lines(arguments):
    changed = False
    for name in arguments.files:
        path = Path(name)
        text = read_text(path)
        if text is None or path.is_symlink():
            continue
        stripped, removed = strip_path_lines(text)
        if removed:
            mode = path.stat().st_mode & 0o777
            if write_if_changed(path, stripped, arguments.dry_run, mode=mode) == "changed":
                changed = True
    print("changed" if changed else "unchanged")
    return 0


# --- Versions ----------------------------------------------------------------------------------

VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def version_tuple(text):
    match = VERSION.search(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def version_at_least(text, minimum):
    """True/False, or None when text holds no x.y.z version."""
    found, wanted = version_tuple(text), version_tuple(minimum)
    if found is None or wanted is None:
        return None
    return found >= wanted


def command_version_at_least(arguments):
    result = version_at_least(arguments.version, arguments.minimum)
    print("unknown" if result is None else ("yes" if result else "no"))
    return 0


# --- CLI ----------------------------------------------------------------------------------------


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, function):
        sub = commands.add_parser(name)
        sub.set_defaults(function=function)
        sub.add_argument("--dry-run", action="store_true")
        return sub

    sub = add("spec-info", command_spec_info)
    sub.add_argument("--spec", required=True)
    sub.add_argument("--field", choices=("slugs", "default"), default="slugs")
    sub.add_argument("--default-model")

    for name, function in (("codex-config", command_codex_config), ("codex-profile", command_codex_profile)):
        sub = add(name, function)
        sub.add_argument("--path", required=True)
        sub.add_argument("--provider-id", required=True)
        sub.add_argument("--provider-name")
        sub.add_argument("--base-url", required=True)
        sub.add_argument("--catalog", required=True)
        sub.add_argument("--model")
        if name == "codex-config":
            sub.add_argument("--default", choices=("provider", "openai"), default="provider")
            sub.add_argument("--slugs", default="", help="comma list of the router model slugs")
            sub.add_argument("--no-userns", action="store_true")
            sub.add_argument("--userns", dest="no_userns", action="store_false")

    sub = add("codex-t3-config", command_codex_t3_config)
    sub.add_argument("--path", required=True)
    sub.add_argument("--no-userns", action="store_true")
    sub.add_argument("--userns", dest="no_userns", action="store_false")

    sub = add("auth-config", command_auth_config)
    sub.add_argument("--path", required=True)
    sub.add_argument("--key-file", required=True)
    sub.add_argument("--cat", default="/usr/bin/cat")

    sub = add("render-unit", command_render_unit)
    sub.add_argument("--template", required=True)
    sub.add_argument("--output", required=True)
    sub.add_argument("--origin", required=True)
    sub.add_argument("--port", type=int, required=True)
    sub.add_argument("--proxy", required=True)
    sub.add_argument("--python", required=True)
    sub.add_argument("--auth-config", required=True)
    sub.add_argument("--provider-id", required=True)
    sub.add_argument("--no-hardening", action="store_true")
    sub.add_argument("--hardening", dest="no_hardening", action="store_false")

    sub = add("opencode", command_opencode)
    sub.add_argument("--path", required=True)
    sub.add_argument("--template", required=True)
    sub.add_argument("--spec", required=True)
    sub.add_argument("--provider-id", required=True)
    sub.add_argument("--provider-name")
    sub.add_argument("--origin", required=True)
    sub.add_argument("--key-file", required=True)
    sub.add_argument("--whitelist", default="")
    sub.add_argument("--default-model")

    sub = add("t3-settings", command_t3_settings)
    sub.add_argument("--path", required=True)
    sub.add_argument("--codex-home", default="~/.codex-t3")
    for name in ("codex", "claude", "opencode", "agy"):
        sub.add_argument(f"--{name}", default="", help=f"absolute {name} binary; empty skips the instance")

    sub = add("strip-path-lines", command_strip_path_lines)
    sub.add_argument("files", nargs="+")

    sub = add("version-at-least", command_version_at_least)
    sub.add_argument("--version", required=True, help="e.g. the output of `codex --version`")
    sub.add_argument("--minimum", required=True)
    return parser.parse_args(argv)


def main(argv=None):
    arguments = parse_arguments(argv)
    try:
        return arguments.function(arguments)
    except (MergeError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
