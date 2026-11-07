#!/usr/bin/env python3
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import tomllib


def provider_pattern(provider_id, suffix=""):
    return re.compile(
        rf'(?ms)^\[model_providers\.{re.escape(provider_id)}{re.escape(suffix)}\]\s*\n.*?(?=^\[|\Z)'
    )


def update_values(text, values, removals=()):
    match = re.search(r"(?m)^\[", text)
    boundary = match.start() if match else len(text)
    prefix, suffix = text[:boundary], text[boundary:]
    for key in removals:
        prefix = re.sub(rf'(?m)^{re.escape(key)}\s*=.*(?:\n|$)', "", prefix)
    for key, value in values.items():
        serialized = json.dumps(value)
        replacement = f"{key} = {serialized}"
        pattern = re.compile(rf'(?m)^{re.escape(key)}\s*=.*(?:\n|$)')
        if pattern.search(prefix):
            prefix = pattern.sub(replacement + "\n", prefix, count=1)
        else:
            prefix = prefix.rstrip("\n") + "\n" + replacement + "\n"
    return prefix.rstrip("\n") + "\n\n" + suffix


def update_provider(text, provider_id, base_url):
    match = provider_pattern(provider_id).search(text)
    values = {
        "base_url": base_url,
        "wire_api": "responses",
        "requires_openai_auth": True,
    }
    if not match:
        block = f'[model_providers.{provider_id}]\nname = "{provider_id}"\n'
        for key, value in values.items():
            block += f"{key} = {json.dumps(value)}\n"
        return text.rstrip() + "\n\n" + block
    block = match.group(0)
    for key, value in values.items():
        pattern = re.compile(rf'(?m)^{re.escape(key)}\s*=.*(?:\n|$)')
        replacement = f"{key} = {json.dumps(value)}\n"
        if pattern.search(block):
            block = pattern.sub(replacement, block, count=1)
        else:
            block = block.rstrip("\n") + "\n" + replacement
    block = re.sub(r'(?m)^env_key\s*=.*(?:\n|$)', "", block)
    block = re.sub(r'(?m)^experimental_bearer_token\s*=.*(?:\n|$)', "", block)
    return text[:match.start()] + block + "\n" + text[match.end():]


def change_config(text, arguments):
    parsed = tomllib.loads(text)
    provider_id = arguments.provider
    if not re.fullmatch(r"[A-Za-z0-9_-]+", provider_id):
        raise ValueError("Provider ID may contain only letters, digits, underscores, and hyphens")
    if arguments.mode == "custom":
        provider = parsed.get("model_providers", {}).get(provider_id, {})
        helper = provider.get("auth")
        environment = provider.get("env_key")
        if "experimental_bearer_token" in provider:
            raise ValueError("Move experimental_bearer_token into a credential helper before rerunning")
        credential = helper or ({"env": environment} if environment else None)
        if credential is None and not arguments.credential_config.exists():
            raise ValueError("Create --credential-config or define provider auth before applying")
        text = provider_pattern(provider_id, ".auth").sub("", text)
        text = update_provider(text, provider_id, arguments.base_url)
        text = update_values(
            text,
            {
                "model": arguments.model,
                "model_provider": provider_id,
                "model_catalog_json": str(arguments.catalog.expanduser().resolve()),
            },
        )
        if arguments.effort:
            text = update_values(text, {"model_reasoning_effort": arguments.effort})
    else:
        credential = None
        text = update_values(
            text,
            {"model": arguments.openai_model, "model_provider": "openai"},
            removals=("model_catalog_json",),
        )
        if arguments.effort:
            text = update_values(text, {"model_reasoning_effort": arguments.effort})
    parsed = tomllib.loads(text)
    if arguments.mode == "custom":
        provider = parsed["model_providers"][provider_id]
        if provider.get("requires_openai_auth") is not True:
            raise ValueError("ChatGPT authentication was not enabled")
        if any(key in provider for key in ("auth", "env_key", "experimental_bearer_token")):
            raise ValueError("Provider authentication migration was incomplete")
        catalog = json.loads(arguments.catalog.expanduser().read_text())
        slugs = {model.get("slug") for model in catalog.get("models", [])}
        if arguments.model not in slugs:
            raise ValueError(f"Catalog does not contain model {arguments.model}")
    else:
        credential = None
    return text, credential


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(text)
    temporary.chmod(0o600)
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("custom", "openai", "status"))
    parser.add_argument("--config", type=Path, default=Path.home() / ".codex" / "config.toml")
    parser.add_argument("--provider", default="gpuheater")
    parser.add_argument("--model", default="kimi-k3.1")
    parser.add_argument("--catalog", type=Path, default=Path.home() / ".codex" / "model-catalogs" / "gpuheater.json")
    parser.add_argument("--base-url", default="http://127.0.0.1:18100/v1")
    parser.add_argument("--credential-config", type=Path, default=Path.home() / ".codex" / "gateway-upstream-auth.json")
    parser.add_argument("--openai-model", default="gpt-6.1-sol")
    parser.add_argument("--effort")
    parser.add_argument("--apply", action="store_true", help="Create a backup and write changes")
    arguments = parser.parse_args()
    arguments.config = arguments.config.expanduser()
    arguments.credential_config = arguments.credential_config.expanduser()
    text = arguments.config.read_text() if arguments.config.exists() else ""
    if arguments.mode == "status":
        config = tomllib.loads(text)
        provider_id = config.get("model_provider")
        provider = config.get("model_providers", {}).get(provider_id, {})
        print(json.dumps({
            "model": config.get("model"),
            "provider": provider_id,
            "catalog": config.get("model_catalog_json"),
            "requires_openai_auth": provider.get("requires_openai_auth"),
        }, indent=2))
        return
    updated, credential = change_config(text, arguments)
    if not arguments.apply:
        print("Dry run only. Recheck with --apply to create a backup and write changes.")
        return
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = arguments.config.with_name(f"{arguments.config.name}.backup-{timestamp}")
    if arguments.config.exists():
        backup.write_text(text)
        backup.chmod(0o600)
    if credential is not None:
        atomic_write(arguments.credential_config, json.dumps(credential, indent=2) + "\n")
    atomic_write(arguments.config, updated)
    print(json.dumps({"updated": str(arguments.config), "backup": str(backup)}, indent=2))


if __name__ == "__main__":
    main()
