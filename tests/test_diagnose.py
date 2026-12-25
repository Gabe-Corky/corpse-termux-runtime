"""Unit tests for deterministic CLI error-diagnosis & fix-suggestion engine (P6.06)."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from corpse_runtime.catalog import diagnose_cli_failure
from corpse_runtime.ctl import main


class DiagnoseTests(unittest.TestCase):
    def test_zero_exit_returns_ok_without_hint(self) -> None:
        res = diagnose_cli_failure("python3", 0)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["matchedRule"])
        self.assertEqual(res["hint"], "")

    def test_known_signatures_match_deterministically(self) -> None:
        cases = [
            ("foo_missing", 127, "command not found", "missing_binary"),
            ("corpse-lab", 1, "stop_sentinel_present", "stop_sentinel"),
            ("script.sh", 126, "Permission denied", "permission_denied"),
            ("clang++", 137, "Killed (OOM lmkd)", "oom_lmkd"),
            ("ndk-clang", 1, "Exec format error", "arch_mismatch"),
            ("readelf", 1, "PT_LOAD not 16 KB aligned", "elf_16kb_align"),
            ("broker", 1, "OSError: Address already in use", "port_in_use"),
            ("curl", 1, "HTTP Error 401: Unauthorized", "auth_rejected"),
            ("gdrive", 1, "429 Too Many Requests", "rate_limited"),
            ("corpse-bus", 1, "Connection refused", "service_unreachable"),
            ("npm", 1, "requires the Node.js version pinned in .nvmrc", "node_nvmrc_mismatch"),
            ("python3", 1, "ModuleNotFoundError: No module named 'foo'", "python_missing_module"),
            ("git", 1, "Not possible to fast-forward, aborting", "git_conflict_or_diverged"),
        ]
        for cmd, rc, stderr, expected_rule in cases:
            res = diagnose_cli_failure(cmd, rc, stderr_tail=stderr)
            self.assertFalse(res["ok"], cmd)
            self.assertEqual(res["matchedRule"], expected_rule, f"{cmd}: {res}")
            self.assertTrue(res["hint"])

    def test_secret_redaction_and_unclassified_fallback(self) -> None:
        fake_pat = "ghp_1234567890abcdefghijklmnop"
        res = diagnose_cli_failure("curl", 1, stderr_tail=f"token={fake_pat} mysterious failure")
        self.assertNotIn(fake_pat, res["stderrExcerpt"])
        self.assertIn("[REDACTED]", res["stderrExcerpt"])
        self.assertEqual(res["matchedRule"], "unclassified_failure")

        auth_red = diagnose_cli_failure("curl", 1, stderr_tail=f"401 token={fake_pat}")
        self.assertNotIn(fake_pat, auth_red["stderrExcerpt"])
        self.assertEqual(auth_red["matchedRule"], "auth_rejected")

        unk = diagnose_cli_failure("python3", 42, stderr_tail="weird exit")
        self.assertEqual(unk["matchedRule"], "unclassified_failure")

    def test_cli_diagnose_json_output_and_exit_code(self) -> None:
        buf = io.StringIO()
        with (
            mock.patch("sys.argv", ["corpse-runtime", "diagnose", "--cmd", "npm", "--exit-code", "1", "--stderr", "pinned in .nvmrc", "--json"]),
            redirect_stdout(buf),
        ):
            rc = main()
        self.assertEqual(rc, 1)
        obj = json.loads(buf.getvalue())
        self.assertEqual(obj["matchedRule"], "node_nvmrc_mismatch")


if __name__ == "__main__":
    unittest.main()
