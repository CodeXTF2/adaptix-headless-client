import base64
import json
import tempfile
import unittest
from pathlib import Path

from adaptix_client import cli
from adaptix_client.commands import (
    ArgumentDef,
    CommandDef,
    CommandGroup,
    CommandParser,
    unserialize_params,
)
from adaptix_client.config import load_profile, normalize_endpoint
from adaptix_client.errors import (
    ConfigError,
    UsageError,
    classify_server_message,
)
from adaptix_client.output import project_fields, render_text


class CommandParserTest(unittest.TestCase):
    def test_unserialize_quotes(self):
        self.assertEqual(
            unserialize_params('shell "whoami /all" plain'),
            ["shell", "whoami /all", "plain"],
        )
        self.assertEqual(unserialize_params('a "b\\"c"'), ["a", 'b"c'])

    def test_wide_arguments_fold_into_first_argument(self):
        shell = CommandDef(
            name="shell",
            args=[ArgumentDef(type="STRING", name="arguments", required=True)],
        )
        parser = CommandParser([CommandGroup(name="default", commands=[shell])])
        result = parser.parse("shell whoami /all")
        self.assertEqual(
            result, {"command": "shell", "arguments": "whoami /all"}
        )

    def test_subcommand_and_flags(self):
        sub = CommandDef(
            name="run",
            args=[
                ArgumentDef(type="BOOL", name="hidden", flag=True, mark="-h"),
                ArgumentDef(type="STRING", name="path", flag=True, mark="-p", required=True),
            ],
        )
        base = CommandDef(name="file", subcommands=[sub])
        parser = CommandParser([CommandGroup(name="fs", commands=[base])])
        result = parser.parse('file run -h -p "/tmp/a b"')
        self.assertEqual(result["command"], "file")
        self.assertEqual(result["subcommand"], "run")
        self.assertEqual(result["path"], "/tmp/a b")
        self.assertTrue(result["-h"])

    def test_missing_subcommand_and_unknown_command(self):
        base = CommandDef(name="file", subcommands=[CommandDef(name="list")])
        parser = CommandParser([CommandGroup(name="fs", commands=[base])])
        with self.assertRaises(UsageError):
            parser.parse("file")
        with self.assertRaises(UsageError):
            parser.parse("nope")
        with self.assertRaises(UsageError):
            parser.parse("file nope")

    def test_disabled_group_rejected(self):
        cmd = CommandDef(name="shell", args=[ArgumentDef(type="STRING", name="arguments")])
        parser = CommandParser([
            CommandGroup(name="default", commands=[cmd], default_enabled=False, enabled=False)
        ])
        with self.assertRaises(UsageError):
            parser.parse("shell whoami")

    def test_help_command(self):
        cmd = CommandDef(
            name="shell",
            description="run a shell command",
            args=[ArgumentDef(type="STRING", name="arguments", required=True)],
        )
        parser = CommandParser([CommandGroup(name="default", commands=[cmd])])
        help_result = parser.parse("help")
        self.assertTrue(help_result["__help__"])
        self.assertIn("shell", help_result["text"])
        self.assertIn("Usage:", parser.parse("help shell")["text"])

    def test_payload_ref_and_small_file(self):
        upload = CommandDef(
            name="upload",
            args=[ArgumentDef(type="FILE", name="local_file", required=True)],
        )
        parser = CommandParser([CommandGroup(name="fs", commands=[upload])])
        ref = parser.parse("upload __payload:#12")
        self.assertEqual(ref["local_file"], {"__payload_id": 12})
        self.assertEqual(ref["local_file_path"], "__payload:#12")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "small.txt"
            path.write_text("hello")
            result = parser.parse(f'upload "{path}"')
            self.assertEqual(result["local_file_path"], str(path))
            self.assertEqual(base64.b64decode(result["local_file"]), b"hello")

    def test_large_file_uses_upload_callback(self):
        upload = CommandDef(
            name="upload",
            args=[ArgumentDef(type="FILE", name="local_file", required=True)],
        )
        uploaded = []
        parser = CommandParser(
            [CommandGroup(name="fs", commands=[upload])],
            upload_file=lambda path: uploaded.append(path) or 777,
        )
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.bin"
            big.write_bytes(b"x" * (3 * 1024 * 1024 + 1))
            result = parser.parse(f'upload "{big}"')
            self.assertEqual(uploaded, [str(big)])
            self.assertEqual(
                result["local_file"],
                {"__file_ref": 777, "__file_path": str(big)},
            )

    def test_missing_local_file_raises(self):
        upload = CommandDef(
            name="upload",
            args=[ArgumentDef(type="FILE", name="local_file", required=True)],
        )
        parser = CommandParser([CommandGroup(name="fs", commands=[upload])])
        with self.assertRaises(UsageError):
            parser.parse("upload /does/not/exist")


class ConfigTest(unittest.TestCase):
    def test_normalize_endpoint(self):
        self.assertEqual(normalize_endpoint("endpoint/"), "/endpoint")
        self.assertEqual(normalize_endpoint("/endpoint"), "/endpoint")
        self.assertEqual(normalize_endpoint(""), "/endpoint")

    def test_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "lab.adaptixProfile"
            profile_path.write_text(json.dumps({
                "host": "filehost",
                "port": "9999",
                "endpoint": "/endpoint",
                "username": "fileuser",
                "password": "filepass",
                "subscriptions": ["agents_only_active", "console_history"],
                "consoleMultiuser": False,
                "verify_tls": True,
            }))
            from_env = load_profile(
                {"profile_file": str(profile_path)},
                environ={"ADAPTIX_HOST": "envhost", "ADAPTIX_PORT": "1234"},
            )
            self.assertEqual(from_env.host, "envhost")
            self.assertEqual(from_env.port, "1234")
            self.assertEqual(from_env.username, "fileuser")
            self.assertFalse(from_env.console_team_mode)
            self.assertTrue(from_env.verify_tls)
            self.assertEqual(from_env.subscriptions, ["agents_only_active", "console_history"])

            from_cli = load_profile(
                {
                    "profile_file": str(profile_path),
                    "host": "clihost",
                    "username": "cliuser",
                    "password": "clipass",
                },
                environ={"ADAPTIX_HOST": "envhost"},
            )
            self.assertEqual(from_cli.host, "clihost")
            self.assertEqual(from_cli.username, "cliuser")
            self.assertEqual(from_cli.password, "clipass")

    def test_missing_credentials_errors(self):
        with self.assertRaises(ConfigError):
            load_profile({}, environ={"ADAPTIX_HOST": "h"})
        with self.assertRaises(ConfigError):
            load_profile({}, environ={"ADAPTIX_HOST": "h", "ADAPTIX_USERNAME": "u"})

    def test_url_override(self):
        profile = load_profile(
            {"url": "http://127.0.0.1:8080/endpoint", "username": "u", "password": "p"},
            environ={},
        )
        self.assertEqual(profile.base_url, "http://127.0.0.1:8080/endpoint")
        self.assertEqual(profile.ws_base_url, "ws://127.0.0.1:8080/endpoint")
        self.assertEqual(profile.host, "127.0.0.1")
        self.assertEqual(profile.port, "8080")
        self.assertEqual(profile.endpoint, "/endpoint")


class ErrorsAndOutputTest(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(classify_server_message("incorrect password")[0], "auth")
        self.assertEqual(classify_server_message("Agent 5 not found")[0], "not_found")
        self.assertEqual(classify_server_message("invalid arguments")[0], "usage")
        self.assertEqual(classify_server_message("Client already connected")[0], "auth")
        self.assertEqual(classify_server_message("boom", 503)[0], "retryable")

    def test_error_envelope(self):
        err = UsageError("bad", hint="fix it")
        payload = err.to_dict()["error"]
        self.assertEqual(payload["kind"], "usage")
        self.assertEqual(payload["exit_code"], 2)
        self.assertEqual(payload["hint"], "fix it")

    def test_projection_and_text(self):
        data = {"items": [{"a": 1, "b": 2}], "total": 1}
        self.assertEqual(project_fields(data, "a"), {"items": [{"a": 1}], "total": 1})
        self.assertIn("a", render_text(data))


class CliParsingTest(unittest.TestCase):
    def test_global_connection_options_before_command(self):
        g, rest = cli.extract_global_options(
            ["--host", "srv", "--username", "op", "--password", "pw", "agents", "list", "--json"]
        )
        self.assertEqual((g["host"], g["username"], g["password"]), ("srv", "op", "pw"))
        self.assertEqual(g["format"], "json")
        self.assertEqual(rest, ["agents", "list"])

    def test_command_specific_credential_flags_after_command(self):
        g, rest = cli.extract_global_options(
            ["creds", "add", "--username", "bob", "--password", "x", "--host", "10.0.0.1"]
        )
        self.assertIsNone(g["host"])
        self.assertIsNone(g["username"])
        parser, _specs = cli.build_parser()
        ns = parser.parse_args(rest)
        self.assertEqual(ns.username, "bob")
        self.assertEqual(ns.password, "x")
        self.assertEqual(ns.host, "10.0.0.1")

    def test_run_parses_options_after_agent_id(self):
        parser, _specs = cli.build_parser()
        ns = parser.parse_args(["run", "1", "--cmdline", "shell whoami", "--timeout", "5"])
        self.assertEqual(ns.agent_id, 1)
        self.assertEqual(ns.cmdline, "shell whoami")
        self.assertEqual(ns.timeout, 5.0)

    def test_schema_builds(self):
        schema = cli.build_schema()
        names = {c["name"] for c in schema["commands"]}
        self.assertIn("run", names)
        self.assertIn("events watch", names)
        self.assertIn("agents generate", names)
        self.assertIn("api", names)
        self.assertEqual(schema["errors"]["auth"]["exit_code"], 4)


if __name__ == "__main__":
    unittest.main()
