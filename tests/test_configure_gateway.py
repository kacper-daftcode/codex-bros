import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from src import configure_gateway


ROOT = Path(__file__).resolve().parents[1]


class ConfigureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.catalog = root / "models.json"
        self.catalog.write_text(json.dumps({"models": [{"slug": "kimi-k3.1", "input_modalities": ["text", "image"]}]}))
        self.auth_path = root / "auth.json"
        self.source = """model = "gpt-6.1-sol"
model_provider = "openai"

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
        self.arguments = SimpleNamespace(
            mode="custom",
            provider="gpuheater",
            model="kimi-k3.1",
            catalog=self.catalog,
            base_url="http://127.0.0.1:18100/v1",
            credential_config=self.auth_path,
            effort=None,
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_custom_migrates_credentials_and_preserves_other_settings(self):
        updated, credential = configure_gateway.change_config(self.source, self.arguments)
        parsed = configure_gateway.tomllib.loads(updated)
        provider = parsed["model_providers"]["gpuheater"]
        self.assertTrue(provider["requires_openai_auth"])
        self.assertNotIn("auth", provider)
        self.assertEqual(parsed["model"], "kimi-k3.1")
        self.assertEqual(parsed["model_catalog_json"], str(self.catalog.resolve()))
        self.assertEqual(credential["command"], "/usr/bin/security")
        self.assertIn("keep-this-setting", updated)

    def test_custom_is_idempotent_and_openai_preserves_custom_provider(self):
        custom, credential = configure_gateway.change_config(self.source, self.arguments)
        self.auth_path.write_text(json.dumps(credential))
        again, _ = configure_gateway.change_config(custom, self.arguments)
        self.assertIn("requires_openai_auth = true", again)
        self.arguments.mode = "openai"
        self.arguments.openai_model = "gpt-6.1-sol"
        official, _ = configure_gateway.change_config(again, self.arguments)
        reopened = configure_gateway.tomllib.loads(official)
        self.assertNotIn("model_catalog_json", reopened)
        self.assertTrue(reopened["model_providers"]["gpuheater"]["requires_openai_auth"])

    def test_literal_bearer_is_rejected_without_writing_source(self):
        invalid = self.source.replace(
            "[model_providers.gpuheater.auth]",
            "experimental_bearer_token = \"dummy-unused-secret\"\n\n[model_providers.gpuheater.auth]",
        )
        with self.assertRaises(ValueError):
            configure_gateway.change_config(invalid, self.arguments)

    def test_apply_creates_backup_and_private_helper(self):
        root = Path(self.directory.name)
        config_path = root / "config.toml"
        config_path.write_text(self.source)
        command = [
            sys.executable,
            str(ROOT / "src/configure_gateway.py"),
            "custom",
            "--provider", "gpuheater",
            "--model", "kimi-k3.1",
            "--catalog", str(self.catalog),
            "--config", str(config_path),
            "--credential-config", str(self.auth_path),
            "--apply",
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertNotIn("dummy-keychain-item", result.stdout)
        self.assertEqual(self.auth_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        backups = list(root.glob("config.toml.backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), self.source)


if __name__ == "__main__":
    unittest.main()
