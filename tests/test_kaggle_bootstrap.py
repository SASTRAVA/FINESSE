from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kaggle import bootstrap_kaggle


class KaggleBootstrapTests(unittest.TestCase):
    def test_postgres_commands_are_valid_for_root_and_non_root(self):
        command = ["psql", "-v", "ON_ERROR_STOP=1"]
        self.assertEqual(
            bootstrap_kaggle._postgres_command(command, is_root=True),
            ["runuser", "-u", "postgres", "--", *command],
        )
        self.assertEqual(
            bootstrap_kaggle._postgres_command(command, is_root=False),
            ["sudo", "-u", "postgres", *command],
        )

    def test_system_commands_use_sudo_only_when_not_root(self):
        command = ["apt-get", "update", "-qq"]
        self.assertEqual(bootstrap_kaggle._system_command(command, is_root=True), command)
        self.assertEqual(
            bootstrap_kaggle._system_command(command, is_root=False),
            ["sudo", *command],
        )

    def test_command_logging_redacts_secret_flags_and_environment_values(self):
        secret = "sensitive-value"
        rendered = bootstrap_kaggle._redacted_command(
            ["tool", "--token", secret, "API_KEY=" + secret, "--mfa-secret", secret]
        )
        self.assertNotIn(secret, rendered)
        self.assertIn("--token", rendered)
        self.assertIn("API_KEY=[REDACTED]", rendered)
        self.assertIn("--mfa-secret", rendered)

    def test_failed_command_does_not_leak_secrets_in_error_or_log(self):
        secret = "sensitive-value"
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
        with (
            patch.object(bootstrap_kaggle.subprocess, "run", return_value=completed) as run,
            patch.object(bootstrap_kaggle, "log") as log,
            self.assertRaisesRegex(RuntimeError, "command failed"),
        ):
            bootstrap_kaggle.run(["tool", "--password", secret], check=True)

        run.assert_called_once()
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertNotIn(secret, str(log.call_args))

    def test_run_rejects_shell_command_strings(self):
        with self.assertRaisesRegex(TypeError, "argument sequence"):
            bootstrap_kaggle.run("echo unsafe")

    def test_sql_literal_escapes_quotes(self):
        self.assertEqual(
            bootstrap_kaggle._sql_literal("it's safe"),
            "'it''s safe'",
        )

    def test_unavailable_full_stack_falls_back_to_local_env(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            with (
                patch.object(bootstrap_kaggle, "ENV_FILE", env_file),
                patch.object(bootstrap_kaggle, "_full_stack_services_ready",
                             return_value=False),
                patch.object(bootstrap_kaggle, "log"),
            ):
                bootstrap_kaggle.write_env(full_stack=True)

            generated = env_file.read_text(encoding="utf-8")
            self.assertIn("QDRANT_MODE=embedded", generated)
            self.assertNotIn("DATABASE_URL=", generated)
            self.assertNotIn("REDIS_URL=", generated)
            self.assertNotIn("QDRANT_URL=", generated)

    def test_local_fallback_skips_full_stack_service_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("QDRANT_MODE=embedded\n", encoding="utf-8")
            with (
                patch.object(bootstrap_kaggle, "ENV_FILE", env_file),
                patch.object(bootstrap_kaggle, "REPO", Path(directory)),
                patch.object(bootstrap_kaggle, "run") as run,
                patch.dict(bootstrap_kaggle.os.environ, {
                    "DATABASE_URL": "",
                    "REDIS_URL": "",
                    "QDRANT_URL": "",
                }),
            ):
                bootstrap_kaggle.verify(skip_services=False)

        self.assertIn("--skip-services", run.call_args.args[0])
