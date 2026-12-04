import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "devhost" / "remote"
sys.path.insert(0, str(REMOTE))

import devhost_merge  # noqa: E402

EXAMPLE_SPEC = ROOT / "devhost" / "models.spec.example.json"
OPENCODE_TEMPLATE = REMOTE / "opencode.template.json"
UNIT_TEMPLATE = ROOT / "templates" / "codex-gateway-proxy.service"
SLUGS = "example-model,example-fast-model"

EXISTING_CONFIG = """model = "example-fast-model"  # picked by the user
model_provider = "gpuheater"
model_catalog_json = "/home/u/.codex/model-catalogs/gpuheater.json"

[model_providers.gpuheater]
name = "Our models"
base_url = "http://127.0.0.1:9999/v1"
wire_api = "responses"
env_key = "OLD_KEY_VARIABLE"

[model_providers.gpuheater.auth]
command = "/usr/bin/cat"
args = ["/home/u/.config/gpuheater/api-key"]

[projects."/home/u/work"]
trust_level = "trusted"
"""


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = devhost_merge.main([str(argument) for argument in argv])
    return code, out.getvalue().strip(), err.getvalue()


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def backups(self, path):
        return sorted(path.parent.glob(path.name + ".bak-*"))


class ValidationTests(unittest.TestCase):
    def test_origin_accepts_https_and_normalises_v1(self):
        self.assertEqual(devhost_merge.check_origin("https://router.example.com/"), "https://router.example.com")
        self.assertEqual(devhost_merge.api_base("https://router.example.com"), "https://router.example.com/v1")
        self.assertEqual(devhost_merge.api_base("https://router.example.com/v1/"), "https://router.example.com/v1")
        self.assertEqual(devhost_merge.api_base("http://127.0.0.1:8080"), "http://127.0.0.1:8080/v1")

    def test_origin_rejects_unsafe_values(self):
        for origin in (
            "",
            "router.example.com",
            "http://router.example.com",
            "https://user:pw@router.example.com",
            "https://router.example.com/?x=1",
            "https://router.example.com\nExecStartPre=/bin/sh",
            "https://router.example.com/%h",
            "https://router .example.com",
            "ftp://router.example.com",
        ):
            with self.subTest(origin=origin), self.assertRaises(devhost_merge.MergeError):
                devhost_merge.check_origin(origin)

    def test_absolute_paths_only(self):
        self.assertEqual(devhost_merge.check_absolute("/home/u/key", "x"), "/home/u/key")
        for value in ("key", "/home/u/my key", "/home/%u/key", '/home/"u'):
            with self.subTest(value=value), self.assertRaises(devhost_merge.MergeError):
                devhost_merge.check_absolute(value, "x")

    def test_spec_info(self):
        self.assertEqual(run_cli("spec-info", "--spec", EXAMPLE_SPEC), (0, SLUGS, ""))
        self.assertEqual(run_cli("spec-info", "--spec", EXAMPLE_SPEC, "--field", "default")[1], "example-model")
        code, _, err = run_cli("spec-info", "--spec", EXAMPLE_SPEC, "--field", "default", "--default-model", "nope")
        self.assertEqual(code, 1)
        self.assertIn("not in the spec", err)


class CodexConfigTests(TempDirTestCase):
    def codex_config(self, *extra, path=None):
        path = path or self.root / "config.toml"
        return run_cli(
            "codex-config", "--path", path, "--provider-id", "gpuheater", "--base-url", "http://127.0.0.1:18100/v1",
            "--catalog", "/home/u/.codex/model-catalogs/gpuheater.json", "--model", "example-model",
            "--slugs", SLUGS, *extra,
        )

    def test_new_config_with_sandbox_fallback(self):
        code, out, _ = self.codex_config("--no-userns")
        self.assertEqual((code, out), (0, "changed"))
        path = self.root / "config.toml"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        parsed = tomllib.loads(path.read_text())
        self.assertEqual(parsed["model"], "example-model")
        self.assertEqual(parsed["model_provider"], "gpuheater")
        self.assertEqual(parsed["sandbox_mode"], "danger-full-access")
        self.assertEqual(parsed["approval_policy"], "never")
        provider = parsed["model_providers"]["gpuheater"]
        self.assertEqual(provider["base_url"], "http://127.0.0.1:18100/v1")
        self.assertIs(provider["requires_openai_auth"], False)
        self.assertEqual(provider["stream_idle_timeout_ms"], 600000)
        self.assertNotIn("auth", provider)
        self.assertEqual(self.codex_config("--no-userns")[1], "unchanged")
        self.assertEqual(self.backups(path), [])

    def test_new_config_without_sandbox_lines_when_userns_works(self):
        self.codex_config("--userns")
        parsed = tomllib.loads((self.root / "config.toml").read_text())
        self.assertNotIn("sandbox_mode", parsed)

    def test_merge_removes_auth_keeps_unrelated_tables_and_user_model(self):
        path = self.root / "config.toml"
        path.write_text(EXISTING_CONFIG)
        code, out, err = self.codex_config("--no-userns")
        self.assertEqual((code, out), (0, "changed"), err)
        text = path.read_text()
        parsed = tomllib.loads(text)
        self.assertEqual(parsed["model"], "example-fast-model")
        self.assertIn("# picked by the user", text)
        provider = parsed["model_providers"]["gpuheater"]
        self.assertEqual(provider["name"], "Our models")
        self.assertEqual(provider["base_url"], "http://127.0.0.1:18100/v1")
        self.assertNotIn("auth", provider)
        self.assertNotIn("env_key", provider)
        self.assertEqual(parsed["projects"]["/home/u/work"]["trust_level"], "trusted")
        self.assertEqual(parsed["sandbox_mode"], "danger-full-access")
        backups = self.backups(path)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), EXISTING_CONFIG)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(self.codex_config("--no-userns")[1], "unchanged")

    def test_up_to_date_config_keeps_its_layout(self):
        path = self.root / "config.toml"
        original = (
            'model = "example-fast-model"\nmodel_provider = "gpuheater"\n'
            'model_catalog_json = "/home/u/.codex/model-catalogs/gpuheater.json"\n'
            "# comment that belongs to the table below\n"
            '[model_providers.gpuheater]\nname = "x"\nbase_url = "http://127.0.0.1:18100/v1"\n'
            'wire_api = "responses"\nrequires_openai_auth = false\nstream_idle_timeout_ms = 600000\n'
        )
        path.write_text(original)
        self.assertEqual(self.codex_config()[1], "unchanged")
        self.assertEqual(path.read_text(), original)

    def test_merge_replaces_foreign_model(self):
        path = self.root / "config.toml"
        path.write_text('model = "gpt-5.5"\nmodel_provider = "openai"\n')
        self.codex_config()
        parsed = tomllib.loads(path.read_text())
        self.assertEqual((parsed["model"], parsed["model_provider"]), ("example-model", "gpuheater"))
        self.assertEqual(parsed["model_catalog_json"], "/home/u/.codex/model-catalogs/gpuheater.json")

    def test_existing_sandbox_choice_is_kept(self):
        path = self.root / "config.toml"
        path.write_text('sandbox_mode = "workspace-write"\n')
        _, _, err = self.codex_config("--no-userns")
        parsed = tomllib.loads(path.read_text())
        self.assertEqual(parsed["sandbox_mode"], "workspace-write")
        self.assertEqual(parsed["approval_policy"], "never")
        self.assertIn("user namespaces are unavailable", err)

    def test_openai_default_removes_router_defaults(self):
        path = self.root / "config.toml"
        path.write_text(EXISTING_CONFIG)
        code, out, _ = self.codex_config("--default", "openai")
        self.assertEqual((code, out), (0, "changed"))
        parsed = tomllib.loads(path.read_text())
        for key in ("model", "model_provider", "model_catalog_json"):
            self.assertNotIn(key, parsed)
        self.assertIn("gpuheater", parsed["model_providers"])
        self.assertEqual(self.codex_config("--default", "openai")[1], "unchanged")

    def test_switching_the_default_back_restores_the_layout(self):
        path = self.root / "config.toml"
        self.codex_config("--no-userns")
        original = path.read_text()
        self.assertEqual(self.codex_config("--no-userns", "--default", "openai")[1], "changed")
        self.assertNotIn("model_provider", tomllib.loads(path.read_text()))
        self.assertEqual(self.codex_config("--no-userns")[1], "changed")
        text = path.read_text()
        self.assertEqual(text, original)
        self.assertLess(text.index("model_provider ="), text.index(devhost_merge.SANDBOX_COMMENT))

    def test_refuses_inline_provider_definition(self):
        path = self.root / "config.toml"
        original = 'model_providers.gpuheater = { name = "x", base_url = "http://127.0.0.1:1/v1" }\n'
        path.write_text(original)
        code, _, err = self.codex_config()
        self.assertEqual(code, 1)
        self.assertIn("literal [model_providers.gpuheater] table", err)
        self.assertEqual(path.read_text(), original)

    def test_dry_run_writes_nothing(self):
        code, out, err = self.codex_config("--dry-run")
        self.assertEqual((code, out), (0, "changed"))
        self.assertIn("would create", err)
        self.assertFalse((self.root / "config.toml").exists())

    def test_reserved_provider_id(self):
        code, _, err = run_cli(
            "codex-config", "--path", self.root / "c.toml", "--provider-id", "openai", "--base-url",
            "http://127.0.0.1:1/v1", "--catalog", "/x.json", "--model", "m",
        )
        self.assertEqual(code, 1)
        self.assertIn("reserved", err)

    def test_profile_file(self):
        path = self.root / "gpuheater.config.toml"
        arguments = (
            "codex-profile", "--path", path, "--provider-id", "gpuheater", "--base-url", "http://127.0.0.1:18100/v1",
            "--catalog", "/home/u/.codex/model-catalogs/gpuheater.json", "--model", "example-model",
        )
        self.assertEqual(run_cli(*arguments)[1], "changed")
        parsed = tomllib.loads(path.read_text())
        self.assertEqual(parsed["model_provider"], "gpuheater")
        self.assertEqual(parsed["model_providers"]["gpuheater"]["wire_api"], "responses")
        self.assertEqual(run_cli(*arguments)[1], "unchanged")

    def test_t3_codex_home(self):
        path = self.root / "codex-t3" / "config.toml"
        self.assertEqual(run_cli("codex-t3-config", "--path", path, "--no-userns")[1], "changed")
        parsed = tomllib.loads(path.read_text())
        self.assertEqual(parsed["model_provider"], "openai")
        self.assertEqual(parsed["sandbox_mode"], "danger-full-access")
        path.write_text('model_provider = "openai"\nmodel = "gpt-5.5"\n')
        self.assertEqual(run_cli("codex-t3-config", "--path", path)[1], "unchanged")
        self.assertIn("gpt-5.5", path.read_text())


class ProxyFileTests(TempDirTestCase):
    def render(self, **overrides):
        values = dict(
            origin="https://router.example.com", port=18100, proxy="/home/u/.codex/gateway/gateway_proxy.py",
            python="/usr/bin/python3", auth_config="/home/u/.codex/gateway-upstream-auth.json", provider_id="gpuheater",
        )
        values.update(overrides)
        return devhost_merge.render_unit(UNIT_TEMPLATE.read_text(), **values)

    def test_unit_rendering(self):
        text = self.render()
        lines = text.splitlines()
        self.assertIn("Environment=GATEWAY_UPSTREAM_ORIGIN=https://router.example.com", lines)
        self.assertIn("Environment=GATEWAY_PROXY_PORT=18100", lines)
        self.assertIn("Environment=GATEWAY_AUTH_CONFIG=/home/u/.codex/gateway-upstream-auth.json", lines)
        self.assertIn("ExecStart=/usr/bin/python3 /home/u/.codex/gateway/gateway_proxy.py", lines)
        self.assertIn("ProtectSystem=strict", lines)
        self.assertNotIn("router.example.com\n", text.replace("ORIGIN=https://router.example.com\n", ""))

    def test_unit_without_hardening(self):
        lines = self.render(hardening=False).splitlines()
        self.assertIn("NoNewPrivileges=yes", lines)
        for option in ("PrivateTmp=yes", "ProtectSystem=strict", "ProtectHome=read-only"):
            self.assertNotIn(option, lines)

    def test_unit_rejects_bad_inputs(self):
        for overrides in ({"port": 80}, {"proxy": "relative.py"}, {"provider_id": "a b"}, {"origin": "https://x\ny"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.render(**overrides)

    def test_unit_template_must_have_the_lines(self):
        with self.assertRaises(devhost_merge.MergeError):
            devhost_merge.render_unit(
                "[Service]\nExecStart=/bin/true\n", "https://router.example.com", 18100, "/p.py",
                "/usr/bin/python3", "/a.json", "gpuheater",
            )

    def test_render_unit_cli_backs_up_a_different_unit(self):
        output = self.root / "codex-gpuheater-proxy.service"
        output.write_text("[Service]\nExecStart=/somebody/else\n")
        arguments = (
            "render-unit", "--template", UNIT_TEMPLATE, "--output", output, "--origin", "https://router.example.com",
            "--port", "18100", "--proxy", "/home/u/.codex/gateway/gateway_proxy.py", "--python", "/usr/bin/python3",
            "--auth-config", "/home/u/.codex/gateway-upstream-auth.json", "--provider-id", "gpuheater",
        )
        self.assertEqual(run_cli(*arguments)[1], "changed")
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o644)
        self.assertEqual(len(self.backups(output)), 1)
        self.assertEqual(run_cli(*arguments)[1], "unchanged")

    def test_auth_config(self):
        path = self.root / "gateway-upstream-auth.json"
        arguments = ("auth-config", "--path", path, "--key-file", "/home/u/.config/gpuheater/api-key", "--cat", "/usr/bin/cat")
        self.assertEqual(run_cli(*arguments)[1], "changed")
        self.assertEqual(
            json.loads(path.read_text()),
            {"command": "/usr/bin/cat", "args": ["/home/u/.config/gpuheater/api-key"], "timeout_ms": 5000},
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(run_cli(*arguments)[1], "unchanged")

    def test_refuses_to_replace_a_symlink(self):
        target = self.root / "real.json"
        target.write_text("{}")
        link = self.root / "link.json"
        link.symlink_to(target)
        code, _, err = run_cli("auth-config", "--path", link, "--key-file", "/k", "--cat", "/usr/bin/cat")
        self.assertEqual(code, 1)
        self.assertIn("symlink", err)
        self.assertEqual(target.read_text(), "{}")


class OpenCodeTests(TempDirTestCase):
    def opencode(self, *extra):
        return run_cli(
            "opencode", "--path", self.root / "opencode.json", "--template", OPENCODE_TEMPLATE, "--spec", EXAMPLE_SPEC,
            "--provider-id", "gpuheater", "--origin", "https://router.example.com", "--key-file",
            "/home/u/.config/gpuheater/api-key", *extra,
        )

    def load(self):
        return json.loads((self.root / "opencode.json").read_text())

    def test_render_from_spec(self):
        self.assertEqual(self.opencode()[1], "changed")
        config = self.load()
        self.assertNotIn("//", config)
        self.assertEqual(config["model"], "gpuheater/example-model")
        self.assertEqual(config["disabled_providers"], ["opencode"])
        self.assertIs(config["agent"]["title"]["disable"], True)
        provider = config["provider"]["gpuheater"]
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["options"]["baseURL"], "https://router.example.com/v1")
        self.assertEqual(provider["options"]["apiKey"], "{file:/home/u/.config/gpuheater/api-key}")
        self.assertIs(provider["options"]["timeout"], False)
        self.assertEqual(provider["options"]["chunkTimeout"], 600000)
        self.assertEqual(provider["whitelist"], ["example-model", "example-fast-model"])
        reasoning = provider["models"]["example-model"]
        self.assertEqual(reasoning["name"], "Example Model")
        self.assertIs(reasoning["reasoning"], True)
        self.assertEqual(reasoning["interleaved"], {"field": "reasoning_content"})
        self.assertEqual(
            reasoning["variants"],
            {level: {"reasoningEffort": level} for level in ("low", "medium", "high")},
        )
        self.assertEqual(reasoning["limit"], {"context": 262144, "output": 32768})
        self.assertIs(reasoning["attachment"], False)
        plain = provider["models"]["example-fast-model"]
        self.assertIs(plain["reasoning"], False)
        self.assertNotIn("variants", plain)
        self.assertNotIn("interleaved", plain)
        self.assertIs(plain["attachment"], True)
        self.assertEqual(plain["modalities"], {"input": ["text", "image"], "output": ["text"]})
        self.assertEqual(stat.S_IMODE((self.root / "opencode.json").stat().st_mode), 0o600)
        self.assertEqual(self.opencode()[1], "unchanged")

    def test_merge_preserves_other_settings(self):
        path = self.root / "opencode.json"
        path.write_text(json.dumps({
            "$schema": "https://example.invalid/custom.json",
            "theme": "grey",
            "disabled_providers": ["somebody"],
            "agent": {"title": {"disable": False, "model": "x"}, "build": {"steps": 3}},
            "provider": {
                "other": {"npm": "x"},
                "gpuheater": {"models": {"stale": {}}, "whitelist": ["stale"]},
            },
        }))
        self.assertEqual(self.opencode("--whitelist", "example-fast-model", "--default-model", "example-fast-model")[1], "changed")
        config = self.load()
        self.assertEqual(config["$schema"], "https://example.invalid/custom.json")
        self.assertEqual(config["theme"], "grey")
        self.assertEqual(config["disabled_providers"], ["somebody", "opencode"])
        self.assertEqual(config["agent"], {"title": {"disable": True, "model": "x"}, "build": {"steps": 3}})
        self.assertEqual(config["provider"]["other"], {"npm": "x"})
        self.assertEqual(list(config["provider"]["gpuheater"]["models"]), ["example-fast-model"])
        self.assertEqual(config["provider"]["gpuheater"]["whitelist"], ["example-fast-model"])
        self.assertEqual(config["model"], "gpuheater/example-fast-model")
        self.assertEqual(len(self.backups(path)), 1)

    def test_same_data_in_another_key_order_is_left_alone(self):
        self.opencode()
        path = self.root / "opencode.json"
        reordered = json.dumps(dict(reversed(list(self.load().items()))), indent=4) + "\n"
        path.write_text(reordered)
        self.assertEqual(self.opencode()[1], "unchanged")
        self.assertEqual(path.read_text(), reordered)
        self.assertEqual(self.backups(path), [])

    def test_whitelist_must_match_spec(self):
        code, _, err = self.opencode("--whitelist", "example-model,missing-model")
        self.assertEqual(code, 1)
        self.assertIn("missing-model", err)
        code, _, err = self.opencode("--whitelist", "example-fast-model")
        self.assertEqual(code, 1)
        self.assertIn("not in the OpenCode whitelist", err)

    def test_jsonc_is_refused(self):
        path = self.root / "opencode.json"
        path.write_text('{\n  // comment\n  "theme": "x"\n}\n')
        code, _, err = self.opencode()
        self.assertEqual(code, 1)
        self.assertIn("not plain JSON", err)


class T3SettingsTests(TempDirTestCase):
    BINARIES = ("--codex", "/home/u/.local/bin/codex", "--claude", "/home/u/.local/bin/claude",
                "--opencode", "/home/u/.local/bin/opencode", "--agy", "/home/u/.local/bin/agy")

    def test_creates_instances_and_private_modes(self):
        path = self.root / "t3" / "userdata" / "settings.json"
        self.assertEqual(run_cli("t3-settings", "--path", path, *self.BINARIES)[1], "changed")
        settings = json.loads(path.read_text())
        instances = settings["providerInstances"]
        self.assertEqual(instances["codex"], {
            "driver": "codex", "enabled": True,
            "config": {"binaryPath": "/home/u/.local/bin/codex", "homePath": "~/.codex-t3"},
        })
        self.assertEqual(instances["claudeAgent"]["config"], {"binaryPath": "/home/u/.local/bin/claude"})
        self.assertEqual(instances["opencode"]["config"], {"binaryPath": "/home/u/.local/bin/opencode", "serverUrl": ""})
        self.assertEqual(instances["opencode"]["displayName"], "OpenCode")
        self.assertEqual(instances["antigravity"]["config"]["authMethod"], "oauth-personal")
        self.assertTrue(all(instance["enabled"] for instance in instances.values()))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(run_cli("t3-settings", "--path", path, *self.BINARIES)[1], "unchanged")

    def test_merge_preserves_user_choices(self):
        existing = {
            "defaultTheme": "grey",
            "providerInstances": {
                "claudeAgent": {"driver": "claudeAgent", "enabled": True},
                "opencode": {"driver": "opencode", "displayName": "Mine", "enabled": False,
                             "config": {"customModels": ["a"]}},
                "antigravity": {"driver": "antigravity", "config": {"authMethod": "gemini-api-key"}},
                "codex": {"driver": "somethingElse"},
                "codex-extra": {"driver": "codex", "config": {"homePath": "~/.codex"}},
            },
        }
        notes = io.StringIO()
        with contextlib.redirect_stderr(notes):
            merged = devhost_merge.merge_t3_settings(existing, {
                "codex": "/b/codex", "claudeAgent": "/b/claude", "opencode": "/b/opencode", "antigravity": "/b/agy",
            })
        self.assertIn("uses another driver", notes.getvalue())
        self.assertIn("left disabled", notes.getvalue())
        instances = merged["providerInstances"]
        self.assertEqual(merged["defaultTheme"], "grey")
        self.assertEqual(instances["codex"], {"driver": "somethingElse"})
        self.assertEqual(instances["codex-extra"], existing["providerInstances"]["codex-extra"])
        self.assertIs(instances["opencode"]["enabled"], False)
        self.assertEqual(instances["opencode"]["displayName"], "Mine")
        self.assertEqual(instances["opencode"]["config"], {"customModels": ["a"], "binaryPath": "/b/opencode", "serverUrl": ""})
        self.assertEqual(instances["antigravity"]["config"], {"authMethod": "gemini-api-key", "binaryPath": "/b/agy"})
        self.assertIs(instances["antigravity"]["enabled"], True)
        self.assertEqual(existing["providerInstances"]["opencode"]["config"], {"customModels": ["a"]})

    def test_missing_binaries_are_skipped(self):
        merged = devhost_merge.merge_t3_settings({}, {"codex": "/b/codex", "antigravity": ""})
        self.assertEqual(list(merged["providerInstances"]), ["codex"])


class ShellAndDaemonTests(TempDirTestCase):
    def test_strip_antigravity_path_lines(self):
        text = (
            "alias ll=ls\n\n# Added by Antigravity CLI installer\n"
            'export PATH="$HOME/.local/bin:$PATH"\nexport EDITOR=vim\n'
        )
        stripped, removed = devhost_merge.strip_path_lines(text)
        self.assertEqual(removed, 1)
        self.assertEqual(stripped, "alias ll=ls\nexport EDITOR=vim\n")
        self.assertEqual(devhost_merge.strip_path_lines(stripped), (stripped, 0))

    def test_strip_restores_the_file_the_installer_appended_to(self):
        # `agy install` (agy 2026-12) appends two blank lines, the marker and the export.
        original = "# ~/.profile\nalias ll=ls\n"
        installed = original + '\n\n# Added by Antigravity CLI installer\nexport PATH="/home/u/.local/bin:$PATH"\n'
        self.assertEqual(devhost_merge.strip_path_lines(installed), (original, 1))
        # Blank lines further up are the user's and stay.
        spaced = "a\n\n\n\nb\n"
        self.assertEqual(devhost_merge.strip_path_lines(spaced + installed[len(original):]), (spaced, 1))

    def test_strip_cli_keeps_mode_and_skips_missing_files(self):
        path = self.root / ".bashrc"
        path.write_text("# Added by Antigravity CLI installer\nexport PATH=\"$HOME/.local/bin:$PATH\"\n")
        os.chmod(path, 0o644)
        code, out, _ = run_cli("strip-path-lines", path, self.root / ".zshrc")
        self.assertEqual((code, out), (0, "changed"))
        self.assertEqual(path.read_text(), "")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertEqual(run_cli("strip-path-lines", path)[1], "unchanged")

    def test_version_at_least(self):
        self.assertIs(devhost_merge.version_at_least("codex-cli 0.174.0", "0.167.0"), True)
        self.assertIs(devhost_merge.version_at_least("codex-cli 0.167.0", "0.167.0"), True)
        self.assertIs(devhost_merge.version_at_least("codex-cli 0.165.2", "0.167.0"), False)
        self.assertIs(devhost_merge.version_at_least("codex-cli 1.2.0-alpha.3", "0.167.0"), True)
        self.assertIsNone(devhost_merge.version_at_least("unknown", "0.167.0"))
        self.assertEqual(run_cli("version-at-least", "--version", "codex-cli 0.160.0", "--minimum", "0.167.0")[1], "no")
        self.assertEqual(run_cli("version-at-least", "--version", "missing", "--minimum", "0.167.0")[1], "unknown")


class RemoteSetupScriptTests(unittest.TestCase):
    SCRIPT = REMOTE / "remote-setup.sh"

    def test_syntax(self):
        subprocess.run(["bash", "-n", str(self.SCRIPT)], check=True)

    def test_help_and_required_origin(self):
        result = subprocess.run(["bash", str(self.SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("--origin URL", result.stdout)
        result = subprocess.run(
            ["bash", str(self.SCRIPT), "--spec", str(EXAMPLE_SPEC)], capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--origin is required", result.stderr)

    def test_rejects_unknown_option(self):
        result = subprocess.run(["bash", str(self.SCRIPT), "--bogus"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown option", result.stderr)


if __name__ == "__main__":
    unittest.main()
