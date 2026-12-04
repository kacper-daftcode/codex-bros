import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import sys
import tempfile
import tomllib
import unittest

from src import build_catalog


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
PROXY_ENVIRONMENT = (
    "GATEWAY_UPSTREAM_ORIGIN",
    "GATEWAY_AUTH_CONFIG",
    "GATEWAY_PROXY_HOST",
    "GATEWAY_PROXY_PORT",
    "GATEWAY_READ_TIMEOUT",
    "GATEWAY_CLIENT_TIMEOUT",
    "GATEWAY_MAX_BODY_BYTES",
    "GATEWAY_AUTH_TTL_SECONDS",
    "GATEWAY_CLIENT_KEY_FILE",
    "GATEWAY_DEVELOPER_TO_SYSTEM",
    "GATEWAY_ACCESS_LOG",
)
BASE_PROMPT = "You are Codex. " + "Long agent prompt. " * 200


def bundled_models():
    common = {
        "display_name": "x",
        "shell_type": "unified_exec",
        "visibility": "list",
        "supported_in_api": True,
        "priority": 1,
        "support_verbosity": True,
        "experimental_supported_tools": ["clock"],
        "truncation_policy": {"mode": "tokens", "limit": 12345},
    }
    return {
        "models": [
            dict(common, slug="codex-auto-review", base_instructions="review prompt"),
            dict(
                common,
                slug="gpt-first",
                base_instructions=BASE_PROMPT,
                model_messages={"instructions_template": BASE_PROMPT, "approvals": None},
                include_apps_usage_instructions=False,
                supported_reasoning_levels=[
                    {"effort": "low", "description": "Base low"},
                    {"effort": "high", "description": "Base high"},
                ],
                service_tiers=[{"id": "priority"}],
                additional_speed_tiers=["fast"],
                tool_mode="code_mode_only",
                multi_agent_version="v2",
                use_responses_lite=True,
                supports_search_tool=True,
                apply_patch_tool_type="freeform",
                default_reasoning_summary="auto",
                effective_context_window_percent=95,
            ),
            dict(common, slug="gpt-second", base_instructions="second prompt", shell_type="shell_command"),
        ]
    }


def spec_model(**overrides):
    model = {
        "slug": "my-model",
        "display_name": "My Model",
        "context_window": 200000,
        "reasoning_levels": ["low", "high", "turbo"],
        "default_reasoning_level": "high",
        "input_modalities": ["text", "image"],
    }
    model.update(overrides)
    return model


class Workspace(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.bundled = self.root / "bundled.json"
        self.bundled.write_text(json.dumps(bundled_models()))
        self.output = self.root / "catalogs" / "custom.json"

    def tearDown(self):
        self.directory.cleanup()

    def write_spec(self, *models):
        path = self.root / "spec.json"
        path.write_text(json.dumps({"models": list(models)}))
        return path

    def run_main(self, *extra, spec=None):
        spec = spec or self.write_spec(spec_model())
        arguments = ["--spec", str(spec), "--output", str(self.output), *extra]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = build_catalog.main(arguments)
        return code, stdout.getvalue(), stderr.getvalue()

    def fake_codex(self, body):
        path = self.root / "bin" / "codex"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!{sys.executable}\nimport json, os, sys\n{body}\n")
        path.chmod(0o700)
        return path


class BuildEntryTests(Workspace):
    def build(self, *models, base_model=None):
        base = build_catalog.pick_base(build_catalog.load_bundled(self.bundled), base_model)
        return build_catalog.build_catalog(list(models), base)["models"]

    def test_copies_full_prompt_from_first_gpt_model(self):
        entry = self.build(spec_model())[0]
        self.assertEqual(entry["base_instructions"], BASE_PROMPT)
        self.assertEqual(entry["model_messages"]["instructions_template"], BASE_PROMPT)
        self.assertEqual(entry["truncation_policy"], {"mode": "tokens", "limit": 12345})
        self.assertIs(entry["include_apps_usage_instructions"], False)
        self.assertEqual(entry["shell_type"], "unified_exec")

    def test_non_openai_defaults(self):
        entry = self.build(spec_model())[0]
        self.assertEqual(entry["default_reasoning_summary"], "none")
        self.assertIsNone(entry["apply_patch_tool_type"])
        self.assertEqual(entry["effective_context_window_percent"], 90)
        self.assertEqual(entry["service_tiers"], [])
        self.assertEqual(entry["additional_speed_tiers"], [])
        self.assertEqual(entry["experimental_supported_tools"], [])
        self.assertIs(entry["support_verbosity"], False)
        self.assertIs(entry["use_responses_lite"], False)
        for key in entry:
            if key.startswith("supports_"):
                self.assertIs(entry[key], False, key)
        for key in ("tool_mode", "multi_agent_version", "auto_compact_token_limit"):
            self.assertNotIn(key, entry)

    def test_spec_fields(self):
        entry = self.build(spec_model(max_output=32000, shell_type="shell_command", apply_patch_tool_type="freeform"))[0]
        self.assertEqual(entry["slug"], "my-model")
        self.assertEqual(entry["context_window"], 200000)
        self.assertEqual(entry["max_context_window"], 200000)
        self.assertEqual(entry["auto_compact_token_limit"], 168000)
        self.assertEqual(entry["input_modalities"], ["text", "image"])
        self.assertEqual(entry["shell_type"], "shell_command")
        self.assertEqual(entry["apply_patch_tool_type"], "freeform")
        self.assertEqual(entry["default_reasoning_level"], "high")
        self.assertEqual(
            entry["supported_reasoning_levels"],
            [
                {"effort": "low", "description": "Base low"},
                {"effort": "high", "description": "Base high"},
                {"effort": "turbo", "description": "Turbo reasoning effort"},
            ],
        )

    def test_without_reasoning(self):
        entry = self.build(spec_model(reasoning_levels=[], default_reasoning_level=None, input_modalities=["text"]))[0]
        self.assertEqual(entry["supported_reasoning_levels"], [])
        self.assertIsNone(entry["default_reasoning_level"])
        self.assertEqual(entry["input_modalities"], ["text"])

    def test_priorities_follow_spec_order(self):
        models = self.build(spec_model(), spec_model(slug="other", priority=7), spec_model(slug="third"))
        self.assertEqual([model["priority"] for model in models], [1, 7, 3])

    def test_base_model_option(self):
        entry = self.build(spec_model(), base_model="gpt-second")[0]
        self.assertEqual(entry["base_instructions"], "second prompt")
        self.assertEqual(entry["shell_type"], "shell_command")
        self.assertNotIn("model_messages", entry)

    def test_base_model_errors(self):
        models = build_catalog.load_bundled(self.bundled)
        with self.assertRaisesRegex(build_catalog.CatalogError, "not in the bundled catalog"):
            build_catalog.pick_base(models, "gpt-missing")
        with self.assertRaisesRegex(build_catalog.CatalogError, "pass --base-model"):
            build_catalog.pick_base([models[0]])
        with self.assertRaisesRegex(build_catalog.CatalogError, "no base instructions"):
            build_catalog.pick_base([{"slug": "gpt-empty", "base_instructions": ""}])

    def test_bad_bundled_json(self):
        self.bundled.write_text("[]")
        with self.assertRaisesRegex(build_catalog.CatalogError, "models list"):
            build_catalog.load_bundled(self.bundled)

    def test_generated_catalog_has_required_keys(self):
        catalog = {"models": self.build(spec_model())}
        build_catalog.check_catalog(catalog, ["my-model"])
        del catalog["models"][0]["visibility"]
        with self.assertRaisesRegex(build_catalog.CatalogError, "missing visibility"):
            build_catalog.check_catalog(catalog)

    def test_check_catalog_requires_instructions_and_slug(self):
        catalog = {"models": self.build(spec_model())}
        with self.assertRaisesRegex(build_catalog.CatalogError, "does not contain other"):
            build_catalog.check_catalog(catalog, ["other"])
        catalog["models"][0]["base_instructions"] = ""
        catalog["models"][0].pop("model_messages")
        with self.assertRaisesRegex(build_catalog.CatalogError, "needs base_instructions"):
            build_catalog.check_catalog(catalog)
        with self.assertRaisesRegex(build_catalog.CatalogError, "at least one"):
            build_catalog.check_catalog({"models": []})


class SpecTests(Workspace):
    def assertSpecError(self, pattern, *models):
        with self.assertRaisesRegex(build_catalog.CatalogError, pattern):
            build_catalog.load_spec(self.write_spec(*models))

    def test_accepts_bare_list(self):
        path = self.root / "list.json"
        path.write_text(json.dumps([spec_model()]))
        self.assertEqual(build_catalog.load_spec(path)[0]["slug"], "my-model")

    def test_rejects_invalid_specs(self):
        self.assertSpecError("non-empty")
        self.assertSpecError("unknown keys: base_instructions", spec_model(base_instructions="x"))
        self.assertSpecError("slug", spec_model(slug="bad slug"))
        self.assertSpecError("display_name", spec_model(display_name=""))
        self.assertSpecError("context_window", spec_model(context_window=True))
        self.assertSpecError("context_window", spec_model(context_window=0))
        self.assertSpecError("max_output", spec_model(max_output=200000))
        self.assertSpecError("default_reasoning_level", spec_model(default_reasoning_level="medium"))
        self.assertSpecError("default_reasoning_level", spec_model(reasoning_levels=[], default_reasoning_level="high"))
        self.assertSpecError("unique", spec_model(reasoning_levels=["low", "low"], default_reasoning_level="low"))
        self.assertSpecError("input_modalities", spec_model(input_modalities=["image"]))
        self.assertSpecError("input_modalities", spec_model(input_modalities=["text", "video"]))
        self.assertSpecError("shell_type", spec_model(shell_type="bash"))
        self.assertSpecError("apply_patch_tool_type", spec_model(apply_patch_tool_type="function"))
        self.assertSpecError("duplicate", spec_model(), spec_model())

    def test_unreadable_spec(self):
        path = self.root / "broken.json"
        path.write_text("{")
        with self.assertRaisesRegex(build_catalog.CatalogError, "Cannot read spec"):
            build_catalog.load_spec(path)


class MainTests(Workspace):
    def test_writes_private_file_and_refuses_overwrite(self):
        code, stdout, stderr = self.run_main("--bundled-json", str(self.bundled), "--skip-codex-check")
        self.assertEqual(code, 0, stderr)
        self.assertIn("codex check skipped", stdout)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.output.parent.stat().st_mode), 0o700)
        first = self.output.read_text()
        self.assertEqual(json.loads(first)["models"][0]["base_instructions"], BASE_PROMPT)

        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--skip-codex-check")
        self.assertEqual(code, 1)
        self.assertIn("--force", stderr)
        self.assertEqual(self.output.read_text(), first)

        spec = self.write_spec(spec_model(display_name="Renamed"))
        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--skip-codex-check", "--force", spec=spec)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(self.output.read_text())["models"][0]["display_name"], "Renamed")
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(os.listdir(self.output.parent), ["custom.json"])

    def test_out_alias(self):
        spec = self.write_spec(spec_model())
        with contextlib.redirect_stdout(io.StringIO()):
            code = build_catalog.main(
                ["--spec", str(spec), "--out", str(self.output), "--bundled-json", str(self.bundled), "--skip-codex-check"]
            )
        self.assertEqual(code, 0)
        self.assertTrue(self.output.exists())

    def test_invalid_spec_writes_nothing(self):
        spec = self.write_spec(spec_model(context_window=-1))
        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--skip-codex-check", spec=spec)
        self.assertEqual(code, 1)
        self.assertIn("context_window", stderr)
        self.assertFalse(self.output.exists())

    def test_missing_codex_is_reported(self):
        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--codex", str(self.root / "no-codex"))
        self.assertEqual(code, 1)
        self.assertIn("--skip-codex-check", stderr)
        self.assertFalse(self.output.exists())

    def test_codex_check_runs_in_throwaway_home(self):
        record = self.root / "record.json"
        codex = self.fake_codex(
            f"""
home = os.environ["CODEX_HOME"]
assert os.getcwd() == os.path.realpath(home) or os.getcwd() == home
assert "OPENAI_API_KEY" not in os.environ
if sys.argv[1:] == ["debug", "models", "--bundled"]:
    print(open({str(self.bundled)!r}).read())
    sys.exit(0)
assert sys.argv[1:3] == ["debug", "models"] and sys.argv[3] == "-c"
key, value = sys.argv[4].split("=", 1)
assert key == "model_catalog_json"
catalog = json.load(open(json.loads(value)))
json.dump({{"home": home, "path": json.loads(value)}}, open({str(record)!r}, "w"))
print(json.dumps(catalog))
"""
        )
        os.environ["OPENAI_API_KEY"] = "must-not-leak"
        try:
            code, stdout, stderr = self.run_main("--codex", str(codex))
        finally:
            del os.environ["OPENAI_API_KEY"]
        self.assertEqual(code, 0, stderr)
        self.assertIn("prompt from gpt-first, codex check passed", stdout)
        seen = json.loads(record.read_text())
        self.assertNotEqual(seen["home"], str(Path.home() / ".codex"))
        self.assertFalse(Path(seen["home"]).exists())
        self.assertNotEqual(Path(seen["path"]), self.output.resolve())
        self.assertEqual(json.loads(self.output.read_text())["models"][0]["slug"], "my-model")

    def test_codex_rejection_writes_nothing(self):
        codex = self.fake_codex(
            'sys.stderr.write("Error: failed to parse model_catalog_json: missing field `display_name`\\n")\nsys.exit(1)'
        )
        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--codex", str(codex))
        self.assertEqual(code, 1)
        self.assertIn("missing field `display_name`", stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(os.listdir(self.output.parent), [])

    def test_codex_must_load_every_slug(self):
        codex = self.fake_codex('print(json.dumps({"models": [{"slug": "something-else"}]}))')
        code, _, stderr = self.run_main("--bundled-json", str(self.bundled), "--codex", str(codex))
        self.assertEqual(code, 1)
        self.assertIn("did not load my-model", stderr)
        self.assertFalse(self.output.exists())

    def test_codex_bundled_dump_failure(self):
        codex = self.fake_codex('print("not json")')
        code, _, stderr = self.run_main("--codex", str(codex))
        self.assertEqual(code, 1)
        self.assertIn("did not print JSON", stderr)

    @unittest.skipUnless(shutil.which("codex"), "codex CLI not installed")
    def test_real_codex_accepts_generated_catalog(self):
        spec = TEMPLATES / "models.spec.example.json"
        code, stdout, stderr = self.run_main(spec=spec)
        self.assertEqual(code, 0, stderr)
        entry = json.loads(self.output.read_text())["models"][0]
        self.assertGreater(len(entry["base_instructions"]), 1000)


class TemplateTests(unittest.TestCase):
    def test_templates_have_no_private_paths(self):
        for path in TEMPLATES.iterdir():
            text = path.read_text()
            self.assertNotIn("/Users/", text, path.name)
            self.assertNotRegex(text, r'(^|[\s"=])/home/', path.name)

    def test_spec_example_builds(self):
        specs = build_catalog.load_spec(TEMPLATES / "models.spec.example.json")
        self.assertEqual(specs[0]["slug"], "my-model")
        base = build_catalog.pick_base(bundled_models()["models"])
        build_catalog.check_catalog(build_catalog.build_catalog(specs, base), ["my-model"])

    def test_models_example_is_marked_generated(self):
        catalog = json.loads((TEMPLATES / "models.example.json").read_text())
        build_catalog.check_catalog(catalog, ["my-model"])
        self.assertTrue(catalog["models"][0]["base_instructions"].startswith("GENERATED: run src/build_catalog.py"))

    def test_credential_helper_examples(self):
        for name in ("upstream-auth.example.json", "upstream-auth.file.example.json"):
            helper = json.loads((TEMPLATES / name).read_text())
            self.assertTrue(helper["command"].startswith("/"), name)
            self.assertTrue(all(isinstance(argument, str) for argument in helper["args"]), name)
            self.assertIsInstance(helper["timeout_ms"], int, name)
        keychain = json.loads((TEMPLATES / "upstream-auth.example.json").read_text())
        self.assertEqual(keychain["args"][-1], "-w")
        file_helper = json.loads((TEMPLATES / "upstream-auth.file.example.json").read_text())
        self.assertEqual(file_helper, {"command": "/bin/cat", "args": ["/absolute/path/to/token-file"], "timeout_ms": 5000})

    def test_local_config_example(self):
        config = tomllib.loads((TEMPLATES / "config.toml.example").read_text())
        provider = config["model_providers"][config["model_provider"]]
        self.assertEqual(provider["base_url"], "http://127.0.0.1:18100/v1")
        self.assertEqual(provider["wire_api"], "responses")
        self.assertIs(provider["requires_openai_auth"], True)
        self.assertEqual(provider["stream_idle_timeout_ms"], 600000)
        self.assertNotIn("auth", provider)
        self.assertNotIn("supports_websockets", provider)
        self.assertIn("X-Gateway-Client-Key", (TEMPLATES / "config.toml.example").read_text())

    def test_local_config_example_does_not_overclaim_configurator(self):
        # configure_gateway.py custom does not write stream_idle_timeout_ms, so
        # the template must not say it writes "the same keys" and must tell the
        # user to add the idle timeout by hand.
        text = (TEMPLATES / "config.toml.example").read_text()
        self.assertNotIn("writes the same keys", text)
        self.assertIn("does NOT write stream_idle_timeout_ms", text)

    def test_remote_config_example_has_no_auth_block(self):
        text = (TEMPLATES / "remote-config.toml.example").read_text()
        config = tomllib.loads(text)
        provider = config["model_providers"][config["model_provider"]]
        self.assertIs(provider["requires_openai_auth"], False)
        self.assertTrue(provider["base_url"].startswith("http://127.0.0.1:"))
        for key in ("auth", "env_key", "experimental_bearer_token"):
            self.assertNotIn(key, provider)
        self.assertIn("http_headers", text)

    def test_launchd_plist(self):
        plist = plistlib.loads((TEMPLATES / "com.example.codex-gateway-proxy.plist").read_bytes())
        self.assertEqual(plist["ThrottleInterval"], 10)
        self.assertTrue(plist["StandardOutPath"].endswith("Library/Logs/codex-gateway-proxy.log"))
        self.assertTrue(plist["StandardErrorPath"].endswith("Library/Logs/codex-gateway-proxy.log"))
        self.assertTrue(all(argument.startswith("/") for argument in plist["ProgramArguments"]))
        text = (TEMPLATES / "com.example.codex-gateway-proxy.plist").read_text()
        for name in PROXY_ENVIRONMENT:
            self.assertIn(f"<key>{name}</key>", text)
        self.assertTrue(plist["EnvironmentVariables"]["GATEWAY_AUTH_CONFIG"].startswith("/"))

    def test_systemd_unit(self):
        text = (TEMPLATES / "codex-gateway-proxy.service").read_text()
        lines = {line.strip() for line in text.splitlines()}
        for line in (
            "Restart=on-failure",
            "RestartSec=5",
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectSystem=strict",
            "ProtectHome=read-only",
        ):
            self.assertIn(line, lines)
        self.assertNotIn("Restart=always", lines)
        self.assertIn("loginctl enable-linger", text)
        for name in PROXY_ENVIRONMENT:
            self.assertIn(f"Environment={name}=", text)


if __name__ == "__main__":
    unittest.main()
