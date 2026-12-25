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
        fake_gh_pat = "github_pat_ABCDEF1234567890"
        fake_hex = "a" * 64
        for label, sample in (
            ("ghp", f"token={fake_pat} mysterious failure"),
            ("gh_pat", f"bad header {fake_gh_pat}"),
            ("basic_auth", "Authorization: Basic dXNlcjpzZWNyZXQ="),
            ("hdr_sig", f"X-Corpse-Sig: {fake_hex}"),
            ("userinfo", "https://alice:s3cr3tPass@example.com/api"),
            ("json_kv", '{"token": "supersecret999"}'),
            ("quoted_space", 'token="abc def" failed'),
            ("pem", "-----BEGIN PRIVATE KEY-----\nMIIBVQIBADAN\n-----END PRIVATE KEY-----"),
            ("client_secret", "client_secret=cs_val_999"),
            ("refresh_token", "refresh_token=rt_val_999"),
            ("auth_token", "auth_token=at_val_999"),
            ("db_password", "db_password=pgpass_999"),
            ("api_secret", "api_secret=apisec_999"),
            ("hmac_sig", "hmac_sig=sig_val_999"),
            ("pg_url", "postgres://bob:pg@ssword@db.local:5432/app"),
            ("apikey_hdr", "Authorization: ApiKey ak_secret_999"),
        ):
            res = diagnose_cli_failure("curl", 1, stderr_tail=sample)
            for secret in (
                fake_pat, fake_gh_pat, fake_hex, "dXNlcjpzZWNyZXQ=", "s3cr3tPass", "supersecret999", "def\"", "MIIBVQIBADAN",
                "cs_val_999", "rt_val_999", "at_val_999", "pgpass_999", "apisec_999", "sig_val_999", "pg@ssword", "ak_secret_999",
            ):
                self.assertNotIn(secret, res["stderrExcerpt"], f"{label} leaked {secret}: {res}")

        # Word-boundary prevents over-redacting compat=true; command field redacted too.
        compat = diagnose_cli_failure("TOKEN=xyz123", 1, stderr_tail="compat=true")
        self.assertIn("compat=true", compat["stderrExcerpt"])
        self.assertNotIn("xyz123", compat["command"])

        auth_red = diagnose_cli_failure("curl", 1, stderr_tail=f"HTTP 401 token={fake_pat}")
        self.assertNotIn(fake_pat, auth_red["stderrExcerpt"])
        self.assertEqual(auth_red["matchedRule"], "auth_rejected")

        unk = diagnose_cli_failure("my_nonexistent_helper_xyz", 42, stderr_tail="weird exit")
        self.assertEqual(unk["matchedRule"], "unclassified_failure")

    def test_rule_ordering_truncation_types_and_resolve_bin_env(self) -> None:
        from corpse_runtime.catalog import resolve_bin

        # Exit code priority + tightened regexes
        self.assertEqual(diagnose_cli_failure("curl", 1, "Failed to connect to 127.0.0.1:8080/stop: Connection refused")["matchedRule"], "service_unreachable")
        self.assertEqual(diagnose_cli_failure("sh", 126, "/data/tmp/stop: Permission denied")["matchedRule"], "permission_denied")
        self.assertEqual(diagnose_cli_failure("curl", 1, "upload 16 KB failed: connection refused")["matchedRule"], "service_unreachable")
        self.assertEqual(diagnose_cli_failure("tool", 1, "line 401: timed out waiting for peer")["matchedRule"], "service_unreachable")
        self.assertEqual(diagnose_cli_failure("tool", 1, "429 ms timeout expired")["matchedRule"], "service_unreachable")
        self.assertEqual(diagnose_cli_failure("git", 1, "CONFLICT (content): Merge conflict in .nvmrc")["matchedRule"], "git_conflict_or_diverged")
        self.assertEqual(diagnose_cli_failure("curl", 1, "HTTP 403 Forbidden: permission denied")["matchedRule"], "auth_rejected")
        self.assertEqual(diagnose_cli_failure("app", 1, "No such file or directory: /data/cabin/log")["matchedRule"], "unclassified_failure")
        self.assertEqual(diagnose_cli_failure("corpse-runtime", 124, "")["matchedRule"], "service_unreachable")
        self.assertEqual(diagnose_cli_failure("cli", 1, "unrecognized arguments: --timeout")["matchedRule"], "unclassified_failure")

        # Match before 240-char excerpting
        long_err = "ModuleNotFoundError: No module named 'foo'\n" + ("x" * 300)
        self.assertEqual(diagnose_cli_failure("python3", 1, long_err)["matchedRule"], "python_missing_module")

        # Invalid returncode / bytes / None
        self.assertEqual(diagnose_cli_failure("python3", False)["matchedRule"], "invalid_input")
        self.assertEqual(diagnose_cli_failure("python3", None)["matchedRule"], "invalid_input")
        self.assertEqual(diagnose_cli_failure("python3", 1, b"Connection refused")["matchedRule"], "service_unreachable")

        # Explicit empty env must not fall back to extra_path_dirs
        self.assertIsNone(resolve_bin("python3", env={"PATH": ""}))
        self.assertIsNone(resolve_bin("python3", env={}))

        # Bounded linear latency on long URL-like / scheme-less strings (anti-ReDoS)
        import time
        t0 = time.monotonic()
        diagnose_cli_failure("curl", 1, "http://" + ("a" * 16384))
        diagnose_cli_failure("curl", 1, "z" * 16384)
        self.assertLess((time.monotonic() - t0) * 1000.0, 200.0)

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

    def test_redact_left_edge_and_windows_diagnose_import(self) -> None:
        import importlib
        import sys
        from corpse_runtime.catalog import _redact_diagnostic

        # Unrelated short bracket prefix must NOT be stripped at the left edge.
        msg = "x" * 10 + "foo]bar" + ("y" * 233)
        self.assertEqual(_redact_diagnostic(msg, limit=240), "foo]bar" + ("y" * 233))
        # Bisected [REDACTED] suffix IS trimmed cleanly.
        sec = "prefix " + ("z" * 20) + " token=" + "a" * 40 + " " + ("q" * 234)
        exc = _redact_diagnostic(sec, limit=240)
        self.assertFalse(exc.startswith("REDACTED]"))
        self.assertFalse(exc.startswith("EDACTED]"))
        self.assertFalse(exc.startswith("]"))

        # Simulate Windows lacking POSIX `fcntl` and verify ctl imports + diagnoses cleanly.
        import corpse_runtime as pkg
        missing = object()
        saved_mods = {
            k: sys.modules.get(k)
            for k in ("corpse_runtime.ctl", "corpse_runtime.bridge", "corpse_runtime.ws_pty")
        }
        saved_attrs = {
            attr: getattr(pkg, attr, missing)
            for attr in ("ctl", "bridge", "ws_pty")
        }
        try:
            with mock.patch.dict(sys.modules, {"fcntl": None}):
                for k in saved_mods:
                    sys.modules.pop(k, None)
                win_ctl = importlib.import_module("corpse_runtime.ctl")
                buf = io.StringIO()
                with (
                    mock.patch("sys.argv", ["corpse-runtime", "diagnose", "--cmd", "npm", "--exit-code", "1", "--stderr", "pinned in .nvmrc", "--json"]),
                    redirect_stdout(buf),
                ):
                    self.assertEqual(win_ctl.main(), 1)
                self.assertEqual(json.loads(buf.getvalue())["matchedRule"], "node_nvmrc_mismatch")
        finally:
            for k, mod in saved_mods.items():
                if mod is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = mod
            for attr, val in saved_attrs.items():
                if val is missing:
                    if hasattr(pkg, attr):
                        delattr(pkg, attr)
                else:
                    setattr(pkg, attr, val)


if __name__ == "__main__":
    unittest.main()
