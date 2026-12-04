#!/usr/bin/env python3
"""Build a Codex model catalog for custom models from a small spec file.

The agent prompt (base_instructions and model_messages) and a few behaviour
fields are copied from a model bundled with the installed Codex CLI, so a
custom model gets the full Codex agent prompt instead of a one-line stub.
OpenAI-only features (speed tiers, hosted tools, code mode, verbosity) are
switched off.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


# Fields Codex 0.173 refuses to load without (found with `codex debug models`
# against a catalog missing one field at a time). A model additionally needs
# base_instructions or model_messages.instructions_template.
REQUIRED_MODEL_KEYS = (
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
SHELL_TYPES = ("default", "local", "shell_command", "unified_exec", "disabled")
INPUT_MODALITIES = ("text", "image", "audio")
SPEC_KEYS = {
    "slug",
    "display_name",
    "description",
    "context_window",
    "max_output",
    "reasoning_levels",
    "default_reasoning_level",
    "input_modalities",
    "shell_type",
    "apply_patch_tool_type",
    "priority",
}
# Copied verbatim from the base model when present.
COPIED_KEYS = (
    "base_instructions",
    "model_messages",
    "truncation_policy",
    "include_skills_usage_instructions",
    "include_plugin_usage_instructions",
    "include_apps_usage_instructions",
)
CODEX_TIMEOUT_SECONDS = 60


class CatalogError(ValueError):
    pass


def positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CatalogError(f"{name} must be a positive integer")
    return value


def check_spec_model(model, index):
    where = f"spec model #{index + 1}"
    if not isinstance(model, dict):
        raise CatalogError(f"{where} must be an object")
    unknown = sorted(set(model) - SPEC_KEYS)
    if unknown:
        raise CatalogError(f"{where} has unknown keys: {', '.join(unknown)}")
    slug = model.get("slug")
    if not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", slug):
        raise CatalogError(f"{where} needs a slug of letters, digits, '.', '_', ':', '/' or '-'")
    where = f"spec model {slug!r}"
    if not isinstance(model.get("display_name"), str) or not model["display_name"].strip():
        raise CatalogError(f"{where} needs a display_name")
    if not isinstance(model.get("description", ""), str):
        raise CatalogError(f"{where} description must be a string")
    context_window = positive_int(model.get("context_window"), f"{where} context_window")
    if model.get("max_output") is not None:
        max_output = positive_int(model["max_output"], f"{where} max_output")
        if max_output >= context_window:
            raise CatalogError(f"{where} max_output must be smaller than context_window")
    if "priority" in model:
        positive_int(model["priority"], f"{where} priority")
    levels = model.get("reasoning_levels", [])
    if (
        not isinstance(levels, list)
        or not all(isinstance(level, str) and level for level in levels)
        or len(set(levels)) != len(levels)
    ):
        raise CatalogError(f"{where} reasoning_levels must be a list of unique effort names")
    default = model.get("default_reasoning_level")
    if levels and default not in levels:
        raise CatalogError(f"{where} default_reasoning_level must be one of reasoning_levels")
    if not levels and default is not None:
        raise CatalogError(f"{where} default_reasoning_level needs reasoning_levels")
    modalities = model.get("input_modalities", ["text"])
    if (
        not isinstance(modalities, list)
        or "text" not in modalities
        or not set(modalities) <= set(INPUT_MODALITIES)
    ):
        raise CatalogError(f"{where} input_modalities must include 'text' and use only {', '.join(INPUT_MODALITIES)}")
    if model.get("shell_type") is not None and model["shell_type"] not in SHELL_TYPES:
        raise CatalogError(f"{where} shell_type must be one of {', '.join(SHELL_TYPES)}")
    if model.get("apply_patch_tool_type") not in (None, "freeform"):
        raise CatalogError(f"{where} apply_patch_tool_type must be 'freeform' or null")


def load_spec(path):
    try:
        spec = json.loads(Path(path).read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CatalogError(f"Cannot read spec {path}: {error}") from None
    models = spec.get("models") if isinstance(spec, dict) else spec
    if not isinstance(models, list) or not models:
        raise CatalogError("Spec must be a non-empty list of models or {\"models\": [...]}")
    for index, model in enumerate(models):
        check_spec_model(model, index)
    slugs = [model["slug"] for model in models]
    if len(set(slugs)) != len(slugs):
        raise CatalogError("Spec contains duplicate slugs")
    return models


def codex_environment(codex_home):
    # Keep credentials and the user's real CODEX_HOME away from the check.
    environment = {"CODEX_HOME": str(codex_home), "HOME": str(codex_home)}
    for name in ("PATH", "TMPDIR", "LANG", "SYSTEMROOT"):
        if name in os.environ:
            environment[name] = os.environ[name]
    return environment


def run_codex(codex, arguments):
    with tempfile.TemporaryDirectory(prefix="codex-home-") as codex_home:
        try:
            result = subprocess.run(
                [codex, "debug", "models", *arguments],
                cwd=codex_home,
                env=codex_environment(codex_home),
                capture_output=True,
                text=True,
                timeout=CODEX_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            raise CatalogError(f"Codex binary not found: {codex} (pass --codex or --bundled-json)") from None
        except subprocess.TimeoutExpired:
            raise CatalogError("codex debug models timed out") from None
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip().splitlines()
        raise CatalogError("codex debug models failed: " + (message[0][:500] if message else f"exit {result.returncode}"))
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise CatalogError("codex debug models did not print JSON") from None


def models_of(document, source):
    models = document.get("models") if isinstance(document, dict) else None
    if not isinstance(models, list) or not all(isinstance(model, dict) for model in models):
        raise CatalogError(f"{source} does not contain a models list")
    return models


def load_bundled(bundled_json=None, codex="codex"):
    if bundled_json is not None:
        try:
            document = json.loads(Path(bundled_json).read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CatalogError(f"Cannot read bundled models {bundled_json}: {error}") from None
        return models_of(document, str(bundled_json))
    return models_of(run_codex(codex, ["--bundled"]), "codex debug models --bundled")


def has_instructions(model):
    messages = model.get("model_messages")
    template = messages.get("instructions_template") if isinstance(messages, dict) else None
    return bool(model.get("base_instructions")) or bool(template)


def pick_base(models, slug=None):
    if slug is not None:
        matches = [model for model in models if model.get("slug") == slug]
        if not matches:
            raise CatalogError(f"Base model {slug} is not in the bundled catalog")
        base = matches[0]
    else:
        candidates = [model for model in models if str(model.get("slug", "")).startswith("gpt-")]
        if not candidates:
            raise CatalogError("No bundled model starting with gpt-; pass --base-model")
        base = candidates[0]
    if not has_instructions(base):
        raise CatalogError(f"Base model {base.get('slug')} has no base instructions")
    return base


def reasoning_levels(efforts, base):
    descriptions = {
        level.get("effort"): level.get("description")
        for level in base.get("supported_reasoning_levels", [])
        if isinstance(level, dict)
    }
    return [
        {"effort": effort, "description": descriptions.get(effort) or f"{effort.capitalize()} reasoning effort"}
        for effort in efforts
    ]


def build_entry(spec, base, priority):
    entry = {
        "slug": spec["slug"],
        "display_name": spec["display_name"],
        "description": spec.get("description") or "Custom model served through the Codex gateway.",
        "default_reasoning_level": spec.get("default_reasoning_level"),
        "supported_reasoning_levels": reasoning_levels(spec.get("reasoning_levels", []), base),
        "shell_type": spec.get("shell_type") or base.get("shell_type") or "shell_command",
        "visibility": "list",
        "supported_in_api": True,
        "priority": spec.get("priority", priority),
        "additional_speed_tiers": [],
        "service_tiers": [],
        "availability_nux": None,
        "upgrade": None,
        "default_reasoning_summary": "none",
        "support_verbosity": False,
        "default_verbosity": None,
        "apply_patch_tool_type": spec.get("apply_patch_tool_type"),
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "supports_image_detail_original": False,
        "supports_search_tool": False,
        "supports_experimental_context": False,
        "supports_reasoning_effort_updates": False,
        "use_responses_lite": False,
        "context_window": spec["context_window"],
        "max_context_window": spec["context_window"],
        "effective_context_window_percent": 90,
        "experimental_supported_tools": [],
        "input_modalities": list(spec.get("input_modalities", ["text"])),
    }
    if spec.get("max_output"):
        # Compact before the history leaves too little room for a full reply.
        entry["auto_compact_token_limit"] = spec["context_window"] - spec["max_output"]
    for key in COPIED_KEYS:
        if key in base:
            entry[key] = base[key]
    return entry


def build_catalog(specs, base):
    return {"models": [build_entry(spec, base, index + 1) for index, spec in enumerate(specs)]}


def check_catalog(catalog, slugs=()):
    """Offline schema check matching what Codex 0.173 requires."""
    models = models_of(catalog, "Catalog")
    if not models:
        raise CatalogError("Catalog must contain at least one model")
    for model in models:
        missing = [key for key in REQUIRED_MODEL_KEYS if key not in model]
        if missing:
            raise CatalogError(f"Model {model.get('slug')!r} is missing {', '.join(missing)}")
        if not has_instructions(model):
            raise CatalogError(f"Model {model['slug']!r} needs base_instructions")
    present = {model["slug"] for model in models}
    absent = [slug for slug in slugs if slug not in present]
    if absent:
        raise CatalogError(f"Catalog does not contain {', '.join(absent)}")


def codex_check(path, codex, slugs):
    value = json.dumps(str(Path(path).resolve()))
    document = run_codex(codex, ["-c", f"model_catalog_json={value}"])
    loaded = {model.get("slug") for model in models_of(document, "codex debug models")}
    absent = [slug for slug in slugs if slug not in loaded]
    if absent:
        raise CatalogError(f"Codex did not load {', '.join(absent)} from the catalog")


def write_catalog(path, text, force=False, codex=None, slugs=()):
    """Write text with mode 0600; optionally let Codex parse it before it lands."""
    path = Path(path)
    if (path.exists() or path.is_symlink()) and not force:
        raise CatalogError(f"{path} already exists; pass --force to replace it")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
        if codex is not None:
            codex_check(temporary, codex, slugs)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True, help="Spec JSON (see templates/models.spec.example.json)")
    parser.add_argument("--output", "--out", type=Path, required=True, help="Catalog to write, e.g. ~/.codex/model-catalogs/custom.json")
    parser.add_argument("--base-model", help="Bundled model whose prompt to copy (default: first gpt-* model)")
    parser.add_argument("--bundled-json", type=Path, help="Use this `codex debug models --bundled` dump instead of running codex")
    parser.add_argument("--codex", default="codex", help="Codex binary (default: codex on PATH)")
    parser.add_argument("--skip-codex-check", action="store_true", help="Do not let Codex parse the result before writing")
    parser.add_argument("--force", action="store_true", help="Replace an existing output file")
    arguments = parser.parse_args(argv)
    output = arguments.output.expanduser()
    try:
        specs = load_spec(arguments.spec.expanduser())
        bundled_json = arguments.bundled_json.expanduser() if arguments.bundled_json else None
        base = pick_base(load_bundled(bundled_json, arguments.codex), arguments.base_model)
        catalog = build_catalog(specs, base)
        slugs = [spec["slug"] for spec in specs]
        check_catalog(catalog, slugs)
        codex = None
        if not arguments.skip_codex_check:
            codex = shutil.which(arguments.codex)
            if codex is None:
                raise CatalogError(f"{arguments.codex} not found; install Codex or pass --skip-codex-check")
        text = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
        write_catalog(output, text, arguments.force, codex, slugs)
    except CatalogError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    checked = "skipped" if arguments.skip_codex_check else "passed"
    print(f"Wrote {len(specs)} model(s) to {output} (prompt from {base.get('slug')}, codex check {checked})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
