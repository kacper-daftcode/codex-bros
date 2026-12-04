import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from src import configure_gateway


ROOT = Path(__file__).resolve().parents[1]
BACKUP_NAME = re.compile(r"^config\.toml\.bak-\d{8}-\d{6}-[0-9a-f]{8}$")

SOURCE = """model = "gpt-5.5"  # keep this comment
model_provider = "openai"
model_reasoning_effort = "xhigh"

# Gateway provider
[model_providers.gpuheater]
name = "Local router"
base_url = "http://127.0.0.1:9999/v1"
wire_api = "responses"

[model_providers.gpuheater.auth]
command = "/usr/bin/security"
args = ["find-generic-password", "-s", "dummy-keychain-item", "-w"]

[desktop.custom_file_handlers.keep]
command = "keep-this-setting"
"""


def catalog_entry(slug="kimi-k3.1", **overrides):
    entry = {
        "slug": slug,
        "display_name": "Example",
        "base_instructions": "You are Codex.",
        "default_reasoning_level": "high",
        "supported_reasoning_levels": [{"effort": "high", "description": "High"}],
        "shell_type": "unified_exec",
        "visibility": "list",
        "supported_in_api": True,
        "priority": 1,
        "support_verbosity": False,
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
        "context_window": 131072,
    }
    entry.update(overrides)
    return entry


class ConfigureTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.catalog = self.root / "models.json"
        self.write_catalog([catalog_entry()])
        self.auth_path = self.root / "auth.json"
        self.config = self.root / "config.toml"
        self.previous_path = self.root / "gateway-previous.json"

    def tearDown(self):
        self.directory.cleanup()

    def write_catalog(self, models):
        self.catalog.write_text(json.dumps({"models": models}))

    def arguments(self, mode="custom", *extra):
        return configure_gateway.parse_arguments([
            mode,
            "--config", str(self.config),
            "--catalog", str(self.catalog),
            "--credential-config", str(self.auth_path),
            "--previous-state", str(self.previous_path),
            "--skip-codex-check",
            *extra,
        ])

    def change(self, text, mode="custom", *extra, previous=None):
        return configure_gateway.change_config(text, self.arguments(mode, *extra), previous)

    def cli(self, mode="custom", *extra, config=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [
            mode,
            "--config", str(config or self.config),
            "--catalog", str(self.catalog),
            "--credential-config", str(self.auth_path),
            "--previous-state", str(self.previous_path),
            "--skip-codex-check",
            *extra,
        ]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = configure_gateway.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def backups(self, name="config.toml"):
        return sorted(self.root.glob(f"{name}.bak-*"))


class CustomModeTests(ConfigureTestCase):
    def test_custom_migrates_credentials_and_preserves_other_settings(self):
        plan = self.change(SOURCE)
        parsed = tomllib.loads(plan.text)
        provider = parsed["model_providers"]["gpuheater"]
        self.assertTrue(provider["requires_openai_auth"])
        self.assertEqual(provider["base_url"], "http://127.0.0.1:18100/v1")
        self.assertEqual(provider["name"], "Local router")
        self.assertNotIn("auth", provider)
        self.assertEqual(parsed["model"], "kimi-k3.1")
        self.assertEqual(parsed["model_provider"], "gpuheater")
        self.assertEqual(parsed["model_catalog_json"], str(self.catalog.resolve()))
        self.assertEqual(plan.credential["command"], "/usr/bin/security")
        self.assertEqual(parsed["desktop"], {"custom_file_handlers": {"keep": {"command": "keep-this-setting"}}})
        self.assertIn('model = "kimi-k3.1"  # keep this comment\n', plan.text)
        self.assertIn("# Gateway provider\n", plan.text)
        self.assertEqual(plan.previous_state, {
            "model": "gpt-5.5", "model_provider": "openai", "model_reasoning_effort": "xhigh",
        })

    def test_custom_is_byte_identical_when_repeated(self):
        first = self.change(SOURCE)
        self.auth_path.write_text(json.dumps(first.credential))
        second = self.change(first.text)
        third = self.change(second.text)
        self.assertEqual(first.text, second.text)
        self.assertEqual(second.text, third.text)
        self.assertIsNone(second.credential)
        self.assertIsNone(second.previous_state)

    def test_new_provider_is_appended_once_to_empty_and_headed_files(self):
        self.auth_path.write_text("{}")
        for source in ("", "[projects.\"/tmp/x\"]\ntrust_level = \"trusted\"\n", "# just a comment\n"):
            with self.subTest(source=source):
                first = self.change(source).text
                self.assertEqual(self.change(first).text, first)
                self.assertEqual(first.count("[model_providers.gpuheater]"), 1)
                self.assertEqual(tomllib.loads(first)["model_provider"], "gpuheater")

    def test_apply_twice_is_byte_identical_and_makes_one_backup(self):
        self.config.write_text(SOURCE)
        self.assertEqual(self.cli("custom", "--apply")[0], 0)
        written = self.config.read_bytes()
        code, stdout, _ = self.cli("custom", "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.config.read_bytes(), written)
        self.assertEqual(len(self.backups()), 1)
        self.assertIsNone(json.loads(stdout)["updated"])

    def test_reserved_and_invalid_provider_ids_are_rejected(self):
        for provider in ("openai", "OpenAI", "ollama", "LMStudio", "oss", "bad id", "a.b", ""):
            with self.subTest(provider=provider):
                with self.assertRaises(ValueError):
                    self.change(SOURCE, "custom", "--provider", provider)

    def test_base_url_must_be_loopback_unless_allowed(self):
        self.auth_path.write_text("{}")
        for url in ("http://127.0.0.1:18100/v1", "http://localhost:18100/v1", "https://[::1]:18100/v1"):
            with self.subTest(url=url):
                self.assertEqual(self.change("", "custom", "--base-url", url).warnings, [])
        for url in ("https://router.example.com/v1", "ftp://127.0.0.1/v1", "http://user:pw@127.0.0.1/v1",
                    "http://127.0.0.1:99999/v1", "not a url"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    self.change("", "custom", "--base-url", url)
        plan = self.change("", "custom", "--base-url", "https://router.example.com/v1", "--allow-remote-base-url")
        self.assertTrue(any("ChatGPT access token" in warning for warning in plan.warnings))
        self.assertIn('base_url = "https://router.example.com/v1"', plan.text)

    def test_literal_bearer_is_rejected(self):
        invalid = SOURCE.replace("wire_api = \"responses\"", "wire_api = \"responses\"\nexperimental_bearer_token = \"x\"")
        with self.assertRaises(ValueError):
            self.change(invalid)

    def test_non_literal_provider_tables_are_refused(self):
        layouts = {
            "dotted": 'model_providers.gpuheater.base_url = "http://127.0.0.1:1/v1"\n',
            "quoted": '[model_providers."gpuheater"]\nbase_url = "http://127.0.0.1:1/v1"\n',
            "inline": '[model_providers]\ngpuheater = { base_url = "http://127.0.0.1:1/v1" }\n',
            "parent inline": 'model_providers = { gpuheater = { base_url = "x" } }\n',
        }
        self.auth_path.write_text("{}")
        for name, source in layouts.items():
            with self.subTest(layout=name):
                with self.assertRaisesRegex(ValueError, "literal \\[model_providers.gpuheater\\]"):
                    self.change(source)

    def test_unusual_layout_is_refused_instead_of_duplicated(self):
        self.auth_path.write_text("{}")
        with self.assertRaises(ValueError):
            self.change('"model" = "gpt-5.5"\n')

    def test_inline_and_dotted_auth_are_removed(self):
        variants = (
            'auth = { command = "/bin/cat", args = ["/path/token"] }\n',
            'auth = { command = "/bin/cat", args = [\n  "/path/token",\n] }\n',
            'auth.command = "/bin/cat"\nauth.args = ["/path/token"]\n',
        )
        for auth in variants:
            with self.subTest(auth=auth):
                source = '[model_providers.gpuheater]\nname = "x"\n' + auth + 'wire_api = "responses"\n'
                plan = self.change(source)
                provider = tomllib.loads(plan.text)["model_providers"]["gpuheater"]
                self.assertNotIn("auth", provider)
                self.assertEqual(provider["wire_api"], "responses")
                self.assertEqual(plan.credential, {"command": "/bin/cat", "args": ["/path/token"]})

    def test_env_key_migrates_with_warning(self):
        source = '[model_providers.gpuheater]\nname = "x"\nenv_key = "ROUTER_TOKEN"\n'
        plan = self.change(source)
        self.assertEqual(plan.credential, {"env": "ROUTER_TOKEN"})
        self.assertNotIn("env_key", tomllib.loads(plan.text)["model_providers"]["gpuheater"])
        joined = " ".join(plan.warnings)
        self.assertIn("command helper", joined)
        self.assertIn("EnvironmentFile=", joined)
        self.assertNotIn("export it in the service", joined)

    def test_credential_config_defaults_to_config_directory(self):
        arguments = configure_gateway.parse_arguments(["custom", "--config", str(self.config)])
        self.assertEqual(arguments.credential_config, self.root / "gateway-upstream-auth.json")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            arguments = configure_gateway.parse_arguments(["custom"])
        self.assertEqual(arguments.credential_config, self.root / "gateway-upstream-auth.json")

    def test_non_default_credential_config_names_gateway_auth_config(self):
        plan = self.change(SOURCE)
        self.assertTrue(any(f"GATEWAY_AUTH_CONFIG={self.auth_path}" in warning for warning in plan.warnings))

    def test_codex_home_run_writes_nothing_outside_codex_home(self):
        for name, auth in (("helper", None), ("env_key", 'env_key = "MY_TOKEN"\n')):
            with self.subTest(name), tempfile.TemporaryDirectory() as fake_home, \
                    tempfile.TemporaryDirectory() as codex_home:
                home, codex = Path(fake_home), Path(codex_home)
                (codex / "model-catalogs").mkdir()
                (codex / "model-catalogs" / "gpuheater.json").write_text(
                    json.dumps({"models": [catalog_entry()]}))
                source = SOURCE if auth is None else (
                    '[model_providers.gpuheater]\nname = "x"\n' + auth)
                (codex / "config.toml").write_text(source)
                environment = {"CODEX_HOME": str(codex), "HOME": str(home)}
                stdout = io.StringIO()
                with mock.patch.dict(os.environ, environment), contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(configure_gateway.main(["custom", "--skip-codex-check", "--apply"]), 0)
                self.assertEqual(list(home.rglob("*")), [])
                credential = codex / "gateway-upstream-auth.json"
                self.assertTrue(credential.exists())
                self.assertEqual(stat.S_IMODE(credential.stat().st_mode), 0o600)
                self.assertEqual(json.loads(stdout.getvalue())["credential"], str(credential))

    def test_missing_credential_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "credential-config"):
            self.change('[model_providers.gpuheater]\nname = "x"\n')

    def test_crlf_files_keep_their_line_endings(self):
        self.config.write_bytes(SOURCE.replace("\n", "\r\n").encode())
        self.assertEqual(self.cli("custom", "--apply")[0], 0)
        written = self.config.read_bytes()
        self.assertNotIn(b"\n", written.replace(b"\r\n", b""))
        self.assertEqual(tomllib.loads(written.decode())["model"], "kimi-k3.1")


class CatalogTests(ConfigureTestCase):
    def test_slug_must_exist(self):
        self.write_catalog([catalog_entry("other")])
        with self.assertRaisesRegex(ValueError, "does not contain model kimi-k3.1"):
            self.change(SOURCE, "custom", "--model", "kimi-k3.1")

    def test_required_fields_are_checked(self):
        entry = catalog_entry()
        del entry["shell_type"], entry["truncation_policy"]
        self.write_catalog([entry])
        with self.assertRaisesRegex(ValueError, "missing shell_type, truncation_policy"):
            self.change(SOURCE)

    def test_bad_values_and_placeholders_are_rejected(self):
        cases = {
            "shell_type": catalog_entry(shell_type="bash"),
            "visibility": catalog_entry(visibility="public"),
            "placeholder": catalog_entry(base_instructions="GENERATED: run src/build_catalog.py"),
            "base_instructions": catalog_entry(base_instructions=""),
        }
        for expected, entry in cases.items():
            with self.subTest(case=expected):
                self.write_catalog([entry])
                with self.assertRaisesRegex(ValueError, expected):
                    self.change(SOURCE)

    def test_invalid_json_and_missing_file(self):
        self.catalog.write_text("{")
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            self.change(SOURCE)
        self.catalog.unlink()
        with self.assertRaisesRegex(ValueError, "build_catalog.py"):
            self.change(SOURCE)

    def test_missing_modalities_and_unsupported_effort_warn(self):
        entry = catalog_entry()
        del entry["input_modalities"]
        self.write_catalog([entry])
        warnings = self.change(SOURCE).warnings
        self.assertTrue(any("input_modalities" in warning for warning in warnings))
        self.assertTrue(any("'xhigh'" in warning for warning in warnings))

    def fake_codex(self, script):
        bin_directory = self.root / "bin"
        bin_directory.mkdir(exist_ok=True)
        codex = bin_directory / "codex"
        codex.write_text("#!/bin/sh\n" + script)
        codex.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": str(bin_directory) + os.pathsep + os.environ.get("PATH", "")})

    def test_codex_check_reports_rejection_before_writing(self):
        self.config.write_text(SOURCE)
        script = 'echo "Error: failed to parse model_catalog_json path missing field display_name" >&2\nexit 1\n'
        argv = ["custom", "--config", str(self.config), "--catalog", str(self.catalog),
                "--credential-config", str(self.auth_path), "--previous-state", str(self.previous_path), "--apply"]
        stderr = io.StringIO()
        with self.fake_codex(script), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            code = configure_gateway.main(argv)
        self.assertEqual(code, 2)
        self.assertIn("codex rejected the catalog", stderr.getvalue())
        self.assertIn("--skip-codex-check", stderr.getvalue())
        self.assertEqual(self.config.read_text(), SOURCE)
        self.assertFalse(self.auth_path.exists())
        with self.fake_codex(script), contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(configure_gateway.main(argv + ["--skip-codex-check"]), 0)

    def test_codex_check_uses_throwaway_home_and_requires_slug(self):
        script = (
            'test "$CODEX_HOME" != "$HOME/.codex" || exit 9\n'
            'grep -q model_catalog_json "$CODEX_HOME/config.toml" || exit 8\n'
            'echo \'{"models":[{"slug":"something-else"}]}\'\n'
        )
        with self.fake_codex(script):
            with self.assertRaisesRegex(ValueError, "did not list model kimi-k3.1"):
                configure_gateway.codex_check_catalog(self.catalog, "kimi-k3.1", shutil.which("codex"))
            configure_gateway.codex_check_catalog(self.catalog, "something-else", shutil.which("codex"))

    @unittest.skipUnless(shutil.which("codex"), "codex binary not installed")
    def test_real_codex_accepts_minimal_catalog(self):
        configure_gateway.codex_check_catalog(self.catalog, "kimi-k3.1", shutil.which("codex"))
        entry = catalog_entry()
        del entry["display_name"]
        self.write_catalog([entry])
        with self.assertRaisesRegex(ValueError, "display_name"):
            configure_gateway.codex_check_catalog(self.catalog, "kimi-k3.1", shutil.which("codex"))


class OpenAIModeTests(ConfigureTestCase):
    def custom_text(self):
        plan = self.change(SOURCE)
        return plan.text, plan.previous_state

    def test_openai_restores_previous_model_and_keeps_provider(self):
        custom, previous = self.custom_text()
        plan = self.change(custom, "openai", previous=previous)
        parsed = tomllib.loads(plan.text)
        self.assertEqual(parsed["model"], "gpt-5.5")
        self.assertEqual(parsed["model_reasoning_effort"], "xhigh")
        self.assertEqual(parsed["model_provider"], "openai")
        self.assertNotIn("model_catalog_json", parsed)
        self.assertTrue(parsed["model_providers"]["gpuheater"]["requires_openai_auth"])
        self.assertEqual(self.change(plan.text, "openai", previous=previous).text, plan.text)

    def test_openai_without_record_removes_model_settings(self):
        custom, _ = self.custom_text()
        parsed = tomllib.loads(self.change(custom, "openai").text)
        self.assertNotIn("model", parsed)
        self.assertNotIn("model_reasoning_effort", parsed)
        self.assertEqual(parsed["model_provider"], "openai")

    def test_openai_restores_unset_provider(self):
        source = SOURCE.replace('model_provider = "openai"\n', "")
        plan = self.change(source)
        self.assertNotIn("model_provider", plan.previous_state)
        parsed = tomllib.loads(self.change(plan.text, "openai", previous=plan.previous_state).text)
        self.assertNotIn("model_provider", parsed)
        self.assertEqual(parsed["model"], "gpt-5.5")

    def test_openai_overrides_and_never_hardcodes_a_model(self):
        custom, previous = self.custom_text()
        parsed = tomllib.loads(self.change(custom, "openai", "--model", "gpt-x", "--effort", "low", previous=previous).text)
        self.assertEqual((parsed["model"], parsed["model_reasoning_effort"]), ("gpt-x", "low"))
        self.assertNotIn("gpt-6.1-sol", Path(configure_gateway.__file__).read_text())

    def test_openai_keeps_current_choice_when_not_on_custom(self):
        plan = self.change(SOURCE, "openai", previous={"model": "stale-model"})
        parsed = tomllib.loads(plan.text)
        self.assertEqual(parsed["model"], "gpt-5.5")

    def test_round_trip_through_cli_uses_sidecar(self):
        self.config.write_text(SOURCE)
        self.assertEqual(self.cli("custom", "--apply")[0], 0)
        self.assertEqual(stat.S_IMODE(self.previous_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.previous_path.read_text())["model"], "gpt-5.5")
        self.assertEqual(self.cli("custom", "--apply")[0], 0)
        self.assertEqual(json.loads(self.previous_path.read_text())["model"], "gpt-5.5")
        self.assertEqual(self.cli("openai", "--apply")[0], 0)
        parsed = tomllib.loads(self.config.read_text())
        self.assertEqual((parsed["model"], parsed["model_provider"]), ("gpt-5.5", "openai"))


class FileHandlingTests(ConfigureTestCase):
    def test_apply_creates_unique_private_backups(self):
        self.config.write_text(SOURCE)
        old_umask = os.umask(0)
        try:
            code, stdout, _ = self.cli("custom", "--apply")
            self.assertEqual(code, 0)
            self.assertEqual(self.cli("custom", "--apply", "--effort", "high")[0], 0)
        finally:
            os.umask(old_umask)
        self.assertNotIn("dummy-keychain-item", stdout)
        backups = self.backups()
        self.assertEqual(len(backups), 2)
        for backup in backups:
            self.assertRegex(backup.name, BACKUP_NAME)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertIn(SOURCE.encode(), [backup.read_bytes() for backup in backups])
        for path in (self.config, self.auth_path):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_backup_file_is_never_world_readable(self):
        old_umask = os.umask(0)
        try:
            names = {configure_gateway.backup_file(self.config, b"x") for _ in range(3)}
        finally:
            os.umask(old_umask)
        self.assertEqual(len(names), 3)
        for name in names:
            self.assertEqual(stat.S_IMODE(name.stat().st_mode), 0o600)

    def test_existing_different_credential_is_backed_up(self):
        self.config.write_text(SOURCE)
        self.auth_path.write_text('{"command": "/bin/cat", "args": ["/old"]}\n')
        code, stdout, _ = self.cli("custom", "--apply")
        self.assertEqual(code, 0)
        backups = self.backups("auth.json")
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertIn("/old", backups[0].read_text())
        self.assertEqual(json.loads(self.auth_path.read_text())["command"], "/usr/bin/security")
        self.assertEqual(json.loads(stdout)["credential_backup"], str(backups[0]))

    def test_symlinked_config_is_refused_without_flag(self):
        real = self.root / "dotfiles" / "codex.toml"
        real.parent.mkdir()
        real.write_text(SOURCE)
        self.config.symlink_to(real)
        code, _, stderr = self.cli("custom", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("--follow-symlink", stderr)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(real.read_text(), SOURCE)

    def test_symlinked_config_is_followed_with_flag(self):
        real = self.root / "dotfiles" / "codex.toml"
        real.parent.mkdir()
        real.write_text(SOURCE)
        self.config.symlink_to(real)
        code, stdout, _ = self.cli("custom", "--apply", "--follow-symlink")
        self.assertEqual(code, 0)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(tomllib.loads(real.read_text())["model"], "kimi-k3.1")
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o600)
        self.assertEqual(json.loads(stdout)["updated"], str(real.resolve()))
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(list(real.parent.glob("*.tmp")), [])

    def test_dry_run_prints_redacted_diff_and_writes_nothing(self):
        source = SOURCE.replace(
            "[desktop.custom_file_handlers.keep]",
            '[model_providers.gpuheater.http_headers]\n"X-Gateway-Client-Key" = "dummy-client-secret"\n\n'
            "[desktop.custom_file_handlers.keep]",
        )
        self.config.write_text(source)
        code, stdout, _ = self.cli("custom")
        self.assertEqual(code, 0)
        self.assertIn('-model = "gpt-5.5"  # keep this comment', stdout)
        self.assertIn('+model = "kimi-k3.1"  # keep this comment', stdout)
        self.assertIn("+requires_openai_auth = true", stdout)
        self.assertIn("Dry run only", stdout)
        self.assertNotIn("dummy-client-secret", stdout)
        self.assertEqual(self.config.read_text(), source)
        self.assertFalse(self.auth_path.exists())
        self.assertFalse(self.previous_path.exists())
        self.assertEqual(self.backups(), [])

    def test_status_reports_non_secret_settings(self):
        self.config.write_text(SOURCE)
        self.cli("custom", "--apply")
        code, stdout, _ = self.cli("status")
        status = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(status["provider"], "gpuheater")
        self.assertTrue(status["requires_openai_auth"])
        self.assertNotIn("dummy-keychain-item", stdout)

    def test_script_runs_as_subprocess(self):
        self.config.write_text(SOURCE)
        command = [
            sys.executable, str(ROOT / "src/configure_gateway.py"), "custom",
            "--config", str(self.config), "--catalog", str(self.catalog),
            "--credential-config", str(self.auth_path), "--skip-codex-check", "--provider", "openai",
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("reserved", result.stderr)


if __name__ == "__main__":
    unittest.main()
