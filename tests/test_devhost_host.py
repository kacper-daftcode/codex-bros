import base64
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "devhost" / "remote"
DRIVER = ROOT / "devhost" / "devhost"
sys.path.insert(0, str(REMOTE))

import devhost_host  # noqa: E402

BASH = "/bin/bash" if os.path.exists("/bin/bash") else "bash"
TOKEN = "sk-ant-oat01-" + "A1b2_C3d4-" * 8


class ClaudeTokenTests(unittest.TestCase):
    def test_validate_token_accepts_setup_tokens_and_strips_whitespace(self):
        self.assertEqual(devhost_host.validate_token(f"  {TOKEN}\n"), TOKEN)

    def test_validate_token_rejects_other_input(self):
        for value in ("", "sk-ant-api03-" + "x" * 40, "sk-ant-oat01-short", TOKEN + " extra", "hello"):
            with self.assertRaises(devhost_host.HostError):
                devhost_host.validate_token(value)

    def test_merge_keeps_other_settings_and_env(self):
        settings = {"env": {"FOO": "1"}, "model": "opus"}
        merged, changed = devhost_host.merge_claude_token(settings, TOKEN)
        self.assertTrue(changed)
        self.assertEqual(merged, {"env": {"FOO": "1", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, "model": "opus"})
        self.assertEqual(settings, {"env": {"FOO": "1"}, "model": "opus"})  # input untouched
        again, changed = devhost_host.merge_claude_token(merged, TOKEN)
        self.assertFalse(changed)
        self.assertEqual(again, merged)

    def test_merge_refuses_non_object_env(self):
        with self.assertRaises(devhost_host.HostError):
            devhost_host.merge_claude_token({"env": ["x"]}, TOKEN)

    def test_clear_token(self):
        merged, changed = devhost_host.clear_claude_token({"env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN, "A": "b"}})
        self.assertTrue(changed)
        self.assertEqual(merged, {"env": {"A": "b"}})
        merged, changed = devhost_host.clear_claude_token({"env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, "x": 1})
        self.assertEqual(merged, {"x": 1})
        merged, changed = devhost_host.clear_claude_token({"x": 1})
        self.assertFalse(changed)

    def test_mark_onboarding(self):
        merged, changed = devhost_host.mark_onboarding({"projects": {}})
        self.assertTrue(changed)
        self.assertIs(merged["hasCompletedOnboarding"], True)
        _, changed = devhost_host.mark_onboarding(merged)
        self.assertFalse(changed)

    def test_parse_claude_status_never_returns_account_details(self):
        text = json.dumps({"loggedIn": True, "authMethod": "oauth_token", "email": "a@b.c"})
        self.assertEqual(devhost_host.parse_claude_status(text), (True, "oauth_token"))
        self.assertEqual(devhost_host.parse_claude_status('{"loggedIn": false}'), (False, "-"))
        self.assertEqual(devhost_host.parse_claude_status("Not logged in"), (False, "-"))


class ClaudeTokenCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.patch = mock.patch.object(devhost_host, "HOME", self.home)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def run_command(self, name, stdin=""):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), mock.patch("sys.stdout", out):
            code = devhost_host.main([name])
        return code, out.getvalue()

    def test_token_written_private_and_merged(self):
        (self.home / ".claude").mkdir(mode=0o755)
        (self.home / ".claude" / "settings.json").write_text('{"theme": "dark"}')
        os.chmod(self.home / ".claude" / "settings.json", 0o644)
        (self.home / ".claude.json").write_text('{"numStartups": 3}')
        code, out = self.run_command("claude-token", TOKEN + "\n")
        self.assertEqual((code, out), (0, "changed\n"))
        self.assertNotIn(TOKEN, out)
        settings = self.home / ".claude" / "settings.json"
        self.assertEqual(json.loads(settings.read_text()), {"theme": "dark", "env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}})
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.home / ".claude").stat().st_mode), 0o700)
        state = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual(state, {"numStartups": 3, "hasCompletedOnboarding": True})
        self.assertEqual(stat.S_IMODE((self.home / ".claude.json").stat().st_mode), 0o600)
        self.assertEqual(self.run_command("claude-token", TOKEN)[1], "unchanged\n")
        self.assertEqual([p.name for p in (self.home / ".claude").iterdir()], ["settings.json"])

    def test_invalid_settings_are_left_alone(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text("{broken")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code, _ = self.run_command("claude-token", TOKEN)
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, err.getvalue())
        self.assertEqual((self.home / ".claude" / "settings.json").read_text(), "{broken")

    def test_bad_token_rejected_without_echo(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code, _ = self.run_command("claude-token", "sk-ant-api03-secretvalue")
        self.assertEqual(code, 1)
        self.assertNotIn("secretvalue", err.getvalue())
        self.assertFalse((self.home / ".claude" / "settings.json").exists())

    def test_clear_token_command(self):
        self.run_command("claude-token", TOKEN)
        self.assertEqual(self.run_command("claude-clear-token")[1], "changed\n")
        self.assertEqual(json.loads((self.home / ".claude" / "settings.json").read_text()), {})
        self.assertEqual(self.run_command("claude-clear-token")[1], "unchanged\n")


class CodexLinkTests(unittest.TestCase):
    def test_link_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            t3, codex = home / ".codex-t3", home / ".codex"
            codex.mkdir()
            self.assertEqual(devhost_host.t3_auth_link_state(t3, codex), "absent")
            self.assertEqual(devhost_host.ensure_t3_auth_link(t3, codex), ("link-dangling", True))
            self.assertEqual(os.readlink(t3 / "auth.json"), "../.codex/auth.json")
            self.assertEqual(stat.S_IMODE(t3.stat().st_mode), 0o700)
            (codex / "auth.json").write_text("{}")
            self.assertEqual(devhost_host.ensure_t3_auth_link(t3, codex), ("link", False))
            (t3 / "auth.json").unlink()
            (t3 / "auth.json").write_text("{}")
            self.assertEqual(devhost_host.ensure_t3_auth_link(t3, codex), ("file", False))
            (t3 / "auth.json").unlink()
            os.symlink("/elsewhere/auth.json", t3 / "auth.json")
            self.assertEqual(devhost_host.ensure_t3_auth_link(t3, codex), ("other-link", False))


class StatusHelperTests(unittest.TestCase):
    def test_antigravity_profile_matches_t3(self):
        profile = devhost_host.antigravity_profile("antigravity", Path("/h/.t3/userdata"))
        self.assertEqual(
            profile,
            Path("/h/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32"),
        )
        self.assertEqual(profile.name, hashlib.sha256(b"antigravity").hexdigest())

    def test_agy_t3_logged_in_detects_current_and_legacy_token_files(self):
        for name in ("antigravity-oauth-token", "acp_token.json"):
            with tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(devhost_host, "T3_USERDATA", Path(directory)):
                app_data = devhost_host.antigravity_profile("antigravity") / "antigravity-acp"
                app_data.mkdir(parents=True)
                (app_data / "settings.json").write_text("{}")
                self.assertEqual(devhost_host.agy_t3_logged_in("antigravity"), "no")
                (app_data / name).write_text("x")
                self.assertEqual(devhost_host.agy_t3_logged_in("antigravity"), "yes", name)

    def test_unit_port(self):
        text = "[Service]\nEnvironment=GATEWAY_PROXY_PORT=18100\nEnvironment=GATEWAY_PROXY_PORT=18200\n"
        self.assertEqual(devhost_host.unit_port(text), 18200)
        self.assertIsNone(devhost_host.unit_port("[Service]\n"))

    def test_catalog_slugs(self):
        self.assertEqual(devhost_host.catalog_slugs({"models": [{"slug": "a"}, {"x": 1}, {"slug": "b"}]}), ["a", "b"])
        self.assertEqual(devhost_host.catalog_slugs([]), [])

    def test_codex_defaults(self):
        text = 'model = "m1"\nmodel_provider = "gpuheater"\n[profiles.x]\nmodel = "other"\n'
        self.assertEqual(devhost_host.codex_defaults(text), ("m1", "gpuheater"))
        self.assertEqual(devhost_host.codex_defaults('[projects."/x"]\ntrust_level = "trusted"\n'), ("-", "openai (default)"))
        self.assertEqual(devhost_host.codex_defaults("model = "), ("invalid", "invalid"))

    def test_daemon_info(self):
        # Shape of `codex app-server daemon version` (codex 0.174, managed daemon).
        managed = {
            "status": "running", "backend": "pid",
            "managedCodexPath": "/h/.codex/packages/app-server-daemon/current/bin/codex",
            "managedCodexVersion": "0.172.0", "socketPath": "/h/s.sock",
            "cliVersion": "0.174.0", "appServerVersion": "0.172.0",
        }
        unmanaged = {"status": "running", "appServerVersion": "0.170.0", "cliVersion": "0.174.0"}
        self.assertEqual(devhost_host.daemon_info(json.dumps(managed)), ("managed", "0.172.0", "0.172.0", "0.174.0"))
        self.assertEqual(devhost_host.daemon_info(json.dumps(unmanaged)), ("unmanaged", "0.170.0", "", "0.174.0"))
        self.assertEqual(devhost_host.daemon_info('{"status":"stopped","cliVersion":"0.174.0"}'), ("none", "", "", "0.174.0"))
        self.assertEqual(devhost_host.daemon_info("garbage"), ("none", "", "", ""))
        self.assertEqual(devhost_host.daemon_kind(json.dumps(managed)), ("managed", "0.172.0"))
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(unmanaged))), \
                mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out:
            devhost_host.main(["daemon-info"])
        self.assertEqual(out.getvalue(), "unmanaged 0.170.0 - 0.174.0\n")

    def test_t3_provider_instances(self):
        data = {"providerInstances": {"codex": {"driver": "codex"}, "opencode": {"enabled": False}, "x": 3}}
        self.assertEqual(devhost_host.t3_provider_instances(data), ["codex", "opencode (disabled)"])
        self.assertEqual(devhost_host.t3_provider_instances({}), [])

    def test_tilde_and_table(self):
        with mock.patch.object(devhost_host, "HOME", Path("/home/u")):
            self.assertEqual(devhost_host.tilde(Path("/home/u/.codex/x.json")), "~/.codex/x.json")
            self.assertEqual(devhost_host.tilde(Path("/home/user2/x")), "/home/user2/x")
        self.assertEqual(devhost_host.format_table([("a", "1"), ("long", "2")]), "  a     1\n  long  2")


PROC_NET_TCP = """\
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:C0EE 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 174001 1 0
   1: 0100007F:46B4 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001        0 174002 1 0
   2: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1003 1 0
   3: 0100007F:C0EE 0100007F:9C40 01 00000000:00000000 00:00000000 00000000  1001        0 174003 1 0
   4: 0A000005:C0EF 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 174004 1 0
"""
PROC_NET_TCP6 = """\
  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000000000000000000000000000:C0F0 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 174005 1 0
   1: 00000000000000000000000001000000:C0F1 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 174006 1 0
"""


class PortTests(unittest.TestCase):
    def setUp(self):
        self.listeners = devhost_host.tcp_listeners([PROC_NET_TCP, PROC_NET_TCP6])

    def test_parses_only_listeners(self):
        ports = sorted(entry[1] for entry in self.listeners)
        self.assertEqual(ports, [22, 18100, 49390, 49391, 49392, 49393])  # 0xC0EE.. ; the ESTABLISHED row is skipped
        self.assertIn(("0100007F", 49390, 1000, "174001"), self.listeners)

    def test_port_owner(self):
        owner = devhost_host.port_owner
        # OpenCode's default service port held by another user (the E2E collision).
        self.assertEqual(owner(49390, self.listeners, 1001), ("other", 1000))
        self.assertEqual(owner(49390, self.listeners, 1000), ("mine", 1000))
        self.assertEqual(owner(49390, self.listeners, 1000, {"174001"}), ("pid", 1000))
        self.assertEqual(owner(18100, self.listeners, 1001, {"174002"}), ("pid", 1001))
        self.assertEqual(owner(12345, self.listeners, 1000), ("free", None))
        # 10.0.0.5:49391 does not block 127.0.0.1:49391; [::]:49392 does, [::1]:49393 does not.
        self.assertEqual(owner(49391, self.listeners, 1001), ("free", None))
        self.assertEqual(owner(49392, self.listeners, 1001), ("other", 1000))
        self.assertEqual(owner(49393, self.listeners, 1001), ("free", None))

    def test_first_free_port(self):
        self.assertEqual(devhost_host.first_free_port(49390, self.listeners), 49391)
        self.assertEqual(devhost_host.first_free_port(18100, self.listeners), 18101)
        self.assertIsNone(devhost_host.first_free_port(49390, self.listeners, count=1))


class ExtractTokenTests(unittest.TestCase):
    def test_plain_and_ansi(self):
        text = f"\x1b[32m\u2713 Long-lived token created\x1b[0m\r\n\r\n\x1b[1m{TOKEN}\x1b[0m\r\n\r\nStore it safely.\r\n"
        self.assertEqual(devhost_host.extract_claude_token(text), TOKEN)

    def test_wrapped_token_is_joined_when_the_width_is_known(self):
        token = "sk-ant-oat01-" + "Zx9_-Yw8Vu" * 10
        text = f"Your token:\r\n\r\n{token[:40]}\r\n{token[40:80]}\r\n{token[80:]}\r\nDone\r\n"
        self.assertEqual(devhost_host.extract_claude_token(text, width=40), token)
        # Without a width nothing is joined; the fragment is too short to pass as a token.
        self.assertEqual(devhost_host.extract_claude_token(text), "")

    def test_boxed_wrapped_token(self):
        # Ink pads every line of a box to the same width: │ <content padded to 56> │ (60 columns).
        token = "sk-ant-oat01-" + "Q" * 95
        rows = [token[:56], token[56:], "Done"]
        text = "\u256d" + "\u2500" * 58 + "\u256e\n" + "".join(f"\u2502 {row.ljust(56)} \u2502\n" for row in rows)
        self.assertEqual(devhost_host.extract_claude_token(text, width=60), token)

    def test_unwrapped_token_does_not_swallow_the_next_word(self):
        text = f"{TOKEN}\nDone\n"
        self.assertEqual(devhost_host.extract_claude_token(text, width=200), TOKEN)

    def test_following_prose_is_not_joined(self):
        text = f"{TOKEN}\nUse it with CLAUDE_CODE_OAUTH_TOKEN.\n"
        self.assertEqual(devhost_host.extract_claude_token(text), TOKEN)

    def test_short_fragment_and_nothing(self):
        self.assertEqual(devhost_host.extract_claude_token("sk-ant-oat01-short\n\nmore text"), "")
        self.assertEqual(devhost_host.extract_claude_token("no token here"), "")

    def test_cli_reads_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "t"
            transcript.write_bytes(f"x\r\n{TOKEN}\r\n".encode())
            result = subprocess.run([sys.executable, "-B", "-I", str(REMOTE / "devhost_host.py"), "extract-token",
                                     str(transcript)], capture_output=True, text=True, check=False)
        self.assertEqual(result.stdout, TOKEN + "\n")


class InlineExecutionTests(unittest.TestCase):
    """The driver runs the helper as `python3 -I -c 'exec(base64...)' SUBCOMMAND`."""

    def test_runs_from_base64_exec(self):
        encoded = base64.b64encode((REMOTE / "devhost_host.py").read_bytes()).decode()
        code = f'import base64; exec(compile(base64.b64decode("{encoded}"), "devhost_host.py", "exec"))'
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, HOME=tmp)
            result = subprocess.run(
                [sys.executable, "-I", "-c", code, "claude-token"],
                input=TOKEN, capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "changed\n")
            settings = json.loads((Path(tmp) / ".claude" / "settings.json").read_text())
            self.assertEqual(settings["env"]["CLAUDE_CODE_OAUTH_TOKEN"], TOKEN)


class DriverTests(unittest.TestCase):
    def run_driver(self, *arguments, env=None):
        environment = dict(os.environ, DEVHOST_CONFIG=os.devnull)
        environment.pop("DEVHOST_ROUTER_ORIGIN", None)
        environment.update(env or {})
        return subprocess.run([BASH, str(DRIVER), *arguments], capture_output=True, text=True,
                              env=environment, check=False)

    def test_help(self):
        result = self.run_driver("--help")
        self.assertEqual(result.returncode, 0)
        for command in ("setup", "login", "status", "DEVHOST_ROUTER_ORIGIN"):
            self.assertIn(command, result.stdout)

    def test_setup_requires_origin(self):
        result = self.run_driver("setup", "somehost")
        self.assertEqual(result.returncode, 1)
        self.assertIn("DEVHOST_ROUTER_ORIGIN is not set", result.stderr)

    def test_setup_rejects_plain_http_and_option_like_targets(self):
        result = self.run_driver("setup", "somehost", env={"DEVHOST_ROUTER_ORIGIN": "http://x"})
        self.assertIn("must start with https://", result.stderr)
        result = self.run_driver("setup", "-oProxyCommand=x", env={"DEVHOST_ROUTER_ORIGIN": "https://x"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown option", result.stderr)

    def test_unknown_command_and_option(self):
        self.assertIn("unknown command", self.run_driver("bogus").stderr)
        self.assertIn("unknown option", self.run_driver("status", "--bogus").stderr)
        self.assertIn("--only takes", self.run_driver("login", "h", "--only", "claude,nope").stderr)

    def test_config_file_is_parsed_not_sourced(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pwned"
            config = Path(tmp) / "config"
            config.write_text(f'DEVHOST_ROUTER_ORIGIN="http://from-config"\n$(touch {marker})\nPATH=/nowhere\n')
            result = self.run_driver("setup", "somehost", env={"DEVHOST_CONFIG": str(config)})
            self.assertIn("must start with https://", result.stderr)
            self.assertFalse(marker.exists())
            result = self.run_driver("setup", "somehost", env={
                "DEVHOST_CONFIG": str(config),
                "DEVHOST_ROUTER_ORIGIN": "https://env.example",  # the environment wins
                "DEVHOST_CATALOG_SPEC": str(Path(tmp) / "missing.json"),  # stop before ssh
            })
            self.assertNotIn("must start with https://", result.stderr)
            self.assertIn("missing.json not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
