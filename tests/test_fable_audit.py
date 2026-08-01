from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "fable_audit.py"
SCRIPT_PATH = ROOT / "fable_audit.ps1"
FRONTIER_MODULE_PATH = ROOT / "frontier_audit.py"
FRONTIER_SCRIPT_PATH = ROOT / "frontier_audit.ps1"
POWERSHELL_BIN = (
    os.environ.get("FRONTIER_AUDITOR_POWERSHELL")
    or os.environ.get("FABLE_AUDITOR_POWERSHELL")
    or ("powershell" if sys.platform == "win32" else "pwsh")
)
spec = importlib.util.spec_from_file_location("fable_audit", MODULE_PATH)
assert spec and spec.loader
fable_audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fable_audit)


def json_summary_from_stdout(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        if line.startswith("JSON_SUMMARY: "):
            return json.loads(line[len("JSON_SUMMARY: ") :])
    raise AssertionError(f"JSON_SUMMARY line not found in stdout:\n{stdout}")


def test_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["FABLE_AUDITOR_PYTHON"] = sys.executable
    if extra:
        env.update(extra)
    return env


def powershell_file_args(script_path: Path) -> list[str]:
    args = [POWERSHELL_BIN, "-NoProfile"]
    if sys.platform == "win32":
        args.extend(["-ExecutionPolicy", "Bypass"])
    args.extend(["-File", str(script_path)])
    return args


def powershell_command_args(command: str) -> list[str]:
    args = [POWERSHELL_BIN, "-NoProfile"]
    if sys.platform == "win32":
        args.extend(["-ExecutionPolicy", "Bypass"])
    args.extend(["-Command", command])
    return args


def mcp_request(requests: list[dict], env: dict[str, str] | None = None) -> dict[int, dict]:
    completed = subprocess.run(
        ["node", str(ROOT / "mcp-server.js")],
        input="".join(json.dumps(request) + "\n" for request in requests),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env or test_env(),
        timeout=120,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr + completed.stdout)
    responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    return {response["id"]: response for response in responses}


def stable_preflight_result(structured: dict) -> dict:
    volatile_keys = {
        "created_at",
        "updated_at",
        "run_dir",
        "report_path",
        "summary_path",
        "send_live_script",
        "send_live_command",
        "packet_path",
        "prompt_path",
        "index_status_path",
        "finalization_id",
        "prompt_sha256",
        "packet_sha256",
    }
    stable = {key: value for key, value in structured.items() if key not in volatile_keys}
    history_gate = dict(stable.get("history_gate") or {})
    history_gate.pop("duplicate_run_dir", None)
    stable["history_gate"] = history_gate
    return stable


class FableAuditTests(unittest.TestCase):
    def test_frontier_python_entrypoint_smoke_and_legacy_compatibility(self) -> None:
        results = []
        for entrypoint in (FRONTIER_MODULE_PATH, MODULE_PATH):
            completed = subprocess.run(
                [sys.executable, str(entrypoint), "--help"],
                cwd=ROOT,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env(),
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("--goal", completed.stdout)
            results.append(completed.stdout)
        for option in ("--config", "--auditor-profile", "--preset", "--preflight", "--latest-report"):
            self.assertTrue(all(option in output for output in results), option)

    def test_frontier_powershell_entrypoint_smoke_and_legacy_compatibility(self) -> None:
        results = []
        for entrypoint in (FRONTIER_SCRIPT_PATH, SCRIPT_PATH):
            completed = subprocess.run(
                [*powershell_file_args(entrypoint), "--help"],
                cwd=ROOT,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FRONTIER_AUDITOR_PYTHON": sys.executable}),
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("--goal", completed.stdout)
            results.append(completed.stdout)
        for option in ("--config", "--auditor-profile", "--preset", "--preflight", "--latest-report"):
            self.assertTrue(all(option in output for output in results), option)

    def test_frontier_environment_names_take_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontier_config = root / "frontier-config.json"
            legacy_config = root / "legacy-config.json"
            frontier_config.write_text(json.dumps({"active_profile": "opus5"}), encoding="utf-8")
            legacy_config.write_text(json.dumps({"active_profile": "fable"}), encoding="utf-8")
            env = {
                "FRONTIER_AUDITOR_CONFIG": str(frontier_config),
                "FABLE_AUDITOR_CONFIG": str(legacy_config),
                "FRONTIER_AUDITOR_MODEL": "claude-opus-5",
                "FABLE_AUDITOR_MODEL": "claude-fable-5",
                "FRONTIER_AUDITOR_GLOBAL_DIR": str(root / "frontier-global"),
                "FABLE_AUDITOR_GLOBAL_DIR": str(root / "legacy-global"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                args = fable_audit.parse_args(["--goal", "frontier env precedence"])
                global_dir = fable_audit.default_global_auditor_dir()
        self.assertEqual(args.auditor_config_path, str(frontier_config.resolve()))
        self.assertEqual(args.model, "claude-opus-5")
        self.assertEqual(global_dir, root / "frontier-global")

    def test_legacy_environment_names_remain_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_config = root / "legacy-config.json"
            legacy_config.write_text(json.dumps({"active_profile": "fable"}), encoding="utf-8")
            env = {
                "FABLE_AUDITOR_CONFIG": str(legacy_config),
                "FABLE_AUDITOR_MODEL": "claude-fable-5",
                "FABLE_AUDITOR_GLOBAL_DIR": str(root / "legacy-global"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                args = fable_audit.parse_args(["--goal", "legacy env fallback"])
                global_dir = fable_audit.default_global_auditor_dir()
        self.assertEqual(args.auditor_config_path, str(legacy_config.resolve()))
        self.assertEqual(args.model, "claude-fable-5")
        self.assertEqual(global_dir, root / "legacy-global")

    def test_legacy_config_environment_precedes_project_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            legacy_env_config = cwd / "legacy-env-config.json"
            project_config = cwd / ".ai" / "frontier-auditor" / "config.json"
            project_config.parent.mkdir(parents=True)
            legacy_env_config.write_text(
                json.dumps({"active_profile": "opus5"}),
                encoding="utf-8",
            )
            project_config.write_text(
                json.dumps({"active_profile": "fable"}),
                encoding="utf-8",
            )
            previous_cwd = Path.cwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(
                    os.environ,
                    {"FABLE_AUDITOR_CONFIG": str(legacy_env_config)},
                    clear=True,
                ):
                    args = fable_audit.parse_args(["--goal", "legacy env precedence"])
            finally:
                os.chdir(previous_cwd)
        self.assertEqual(args.auditor_config_path, str(legacy_env_config.resolve()))
        self.assertEqual(args.auditor_profile, "opus5")

    def test_frontier_project_config_precedes_legacy_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            frontier_config = cwd / ".ai" / "frontier-auditor" / "config.json"
            legacy_config = cwd / ".ai" / "fable-auditor" / "config.json"
            frontier_config.parent.mkdir(parents=True)
            legacy_config.parent.mkdir(parents=True)
            frontier_config.write_text(json.dumps({"active_profile": "fable"}), encoding="utf-8")
            legacy_config.write_text(json.dumps({"active_profile": "opus5"}), encoding="utf-8")
            previous_cwd = Path.cwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(os.environ, {}, clear=True):
                    args = fable_audit.parse_args(["--goal", "frontier config precedence"])
            finally:
                os.chdir(previous_cwd)
        self.assertEqual(args.auditor_config_path, str(frontier_config.resolve()))
        self.assertEqual(args.auditor_profile, "fable")

    def test_legacy_project_config_path_remains_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            legacy_config = cwd / ".ai" / "fable-auditor" / "config.json"
            legacy_config.parent.mkdir(parents=True)
            legacy_config.write_text(json.dumps({"active_profile": "fable"}), encoding="utf-8")
            previous_cwd = Path.cwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(os.environ, {}, clear=True):
                    args = fable_audit.parse_args(["--goal", "legacy config fallback"])
            finally:
                os.chdir(previous_cwd)
        self.assertEqual(args.auditor_config_path, str(legacy_config.resolve()))
        self.assertEqual(args.auditor_profile, "fable")

    def test_mcp_server_info_keeps_stable_legacy_machine_name(self) -> None:
        package_version = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
        responses = mcp_request(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {},
                }
            ]
        )
        self.assertEqual(
            responses[1]["result"]["serverInfo"],
            {"name": "fable-auditor", "version": package_version},
        )

    def test_mcp_tools_list_exposes_frontier_names_and_legacy_aliases(self) -> None:
        responses = mcp_request(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                }
            ]
        )
        names = {tool["name"] for tool in responses[1]["result"]["tools"]}
        self.assertTrue(
            {
                "frontier_audit_run",
                "frontier_audit_summarize_history",
                "frontier_audit_approve_project",
                "frontier_audit_latest_report",
                "fable_audit_run",
                "fable_audit_summarize_history",
                "fable_audit_approve_project",
                "fable_audit_latest_report",
            }.issubset(names)
        )
        frontier_run = next(
            tool for tool in responses[1]["result"]["tools"] if tool["name"] == "frontier_audit_run"
        )
        self.assertEqual(
            frontier_run["inputSchema"]["properties"]["effort"]["enum"],
            ["low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(frontier_run["inputSchema"]["properties"]["maxTurns"]["minimum"], 1)

    def test_frontier_and_legacy_mcp_run_aliases_return_equivalent_preflight_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            env = test_env({"FRONTIER_AUDITOR_GLOBAL_DIR": str(cwd / "global")})
            structured_results = []
            for request_id, tool_name in enumerate(("frontier_audit_run", "fable_audit_run"), start=1):
                responses = mcp_request(
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": "tools/call",
                            "params": {
                                "name": tool_name,
                                "arguments": {
                                    "goal": "MCP rename alias equivalence",
                                    "goalId": "mcp-rename-alias-equivalence",
                                    "preset": "minimal",
                                    "mode": "preflight",
                                    "cwd": str(cwd),
                                },
                            },
                        }
                    ],
                    env=env,
                )
                response = responses[request_id]
                self.assertNotIn("error", response, response)
                structured_results.append(response["result"]["structuredContent"])
        self.assertEqual(
            stable_preflight_result(structured_results[0]),
            stable_preflight_result(structured_results[1]),
        )

    def test_frontier_and_legacy_mcp_history_aliases_are_equivalent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            fable_audit.append_jsonl(
                cwd / ".ai" / "audits" / "index.jsonl",
                {
                    "run_dir": ".ai/audits/legacy-run",
                    "terminal_reason": "completed",
                    "requested_model": "claude-opus-5",
                    "total_cost_usd": 0.1,
                },
            )
            responses = mcp_request(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": {"cwd": str(cwd)}},
                    }
                    for request_id, tool_name in enumerate(
                        ("frontier_audit_summarize_history", "fable_audit_summarize_history"),
                        start=1,
                    )
                ],
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
            )
        frontier = responses[1]["result"]["structuredContent"]
        legacy = responses[2]["result"]["structuredContent"]
        self.assertEqual(frontier, legacy)
        self.assertEqual(legacy["terminal_reason"], "history_summary")

    def test_frontier_and_legacy_mcp_latest_report_aliases_are_equivalent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            expected = {
                "terminal_reason": "completed",
                "report_path": str(cwd / ".ai" / "audits" / "legacy-run" / "report.md"),
                "verdict": "approve",
            }
            fable_audit.write_json(cwd / ".ai" / "audits" / "latest-summary.json", expected)
            responses = mcp_request(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": {"cwd": str(cwd)}},
                    }
                    for request_id, tool_name in enumerate(
                        ("frontier_audit_latest_report", "fable_audit_latest_report"),
                        start=1,
                    )
                ],
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
            )
        self.assertEqual(responses[1]["result"]["structuredContent"], expected)
        self.assertEqual(responses[2]["result"]["structuredContent"], expected)

    def test_frontier_and_legacy_mcp_approval_aliases_write_equivalent_policies(self) -> None:
        summaries = []
        policies = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for request_id, tool_name in enumerate(
                ("frontier_audit_approve_project", "fable_audit_approve_project"),
                start=1,
            ):
                cwd = root / str(request_id)
                cwd.mkdir()
                responses = mcp_request(
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": "tools/call",
                            "params": {"name": tool_name, "arguments": {"cwd": str(cwd)}},
                        }
                    ],
                    env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(root / "global")}),
                )
                summaries.append(responses[request_id]["result"]["structuredContent"])
                policy = json.loads(
                    (cwd / ".ai" / "frontier-auditor" / "project-policy.json").read_text(
                        encoding="utf-8"
                    )
                )
                policies.append(policy)
        for summary in summaries:
            self.assertEqual(summary["terminal_reason"], "project_approved")
            self.assertTrue(summary["project_policy_approved"])
        for policy in policies:
            policy.pop("approved_at", None)
            policy.pop("cwd", None)
        self.assertEqual(policies[0], policies[1])

    def test_legacy_default_global_directory_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / ".ai" / "fable-auditor"
            legacy.mkdir(parents=True)
            with mock.patch.object(Path, "home", return_value=home):
                with mock.patch.dict(os.environ, {}, clear=True):
                    legacy_selected = fable_audit.default_global_auditor_dir()
                    current = home / ".ai" / "frontier-auditor"
                    current.mkdir()
                    current_selected = fable_audit.default_global_auditor_dir()
        self.assertEqual(legacy_selected, legacy)
        self.assertEqual(current_selected, current)

    def test_legacy_project_policy_path_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            legacy = cwd / ".ai" / "fable-auditor" / "project-policy.json"
            legacy.parent.mkdir(parents=True)
            expected = {
                "approved": True,
                "scope": "project",
                "allowed_routes": ["Claude Code", "Anthropic Claude/Fable"],
            }
            legacy.write_text(json.dumps(expected), encoding="utf-8")
            self.assertEqual(fable_audit.project_policy_path(cwd), legacy)
            self.assertEqual(fable_audit.load_project_policy(cwd), expected)
            args = fable_audit.parse_args(
                ["--goal", "legacy policy", "--require-project-approval"]
            )
            fable_audit.apply_project_policy_to_args(args, cwd)
        self.assertTrue(args.allow_external_send)
        self.assertTrue(args.allow_git_metadata_send)
        self.assertTrue(args.allow_file_content_send)
        self.assertTrue(args.allow_cwd_send)

    def test_legacy_mcp_python_environment_variables_drive_default_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            env = os.environ.copy()
            for name in tuple(env):
                if name.startswith("FRONTIER_AUDITOR_") or name.startswith("FABLE_AUDITOR_"):
                    env.pop(name)
            env.update(
                {
                    "FABLE_AUDITOR_DEFAULT_CWD": str(cwd),
                    "FABLE_AUDITOR_PYTHON": sys.executable,
                    "FABLE_AUDITOR_PYTHON_SCRIPT": str(MODULE_PATH),
                    "FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global"),
                }
            )
            responses = mcp_request(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "fable_audit_run",
                            "arguments": {
                                "goal": "legacy MCP Python environment smoke",
                                "preset": "minimal",
                                "mode": "preflight",
                            },
                        },
                    }
                ],
                env=env,
            )
        structured = responses[1]["result"]["structuredContent"]
        self.assertEqual(structured["terminal_reason"], "preflight_ok")
        self.assertEqual(structured["cwd"], str(cwd.resolve()))

    def test_legacy_mcp_wrapper_environment_variables_drive_default_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            env = os.environ.copy()
            for name in tuple(env):
                if name.startswith("FRONTIER_AUDITOR_") or name.startswith("FABLE_AUDITOR_"):
                    env.pop(name)
            env.update(
                {
                    "FABLE_AUDITOR_DEFAULT_CWD": str(cwd),
                    "FABLE_AUDITOR_SCRIPT": str(SCRIPT_PATH),
                    "FABLE_AUDITOR_PYTHON": sys.executable,
                    "FABLE_AUDITOR_POWERSHELL": POWERSHELL_BIN,
                    "FABLE_AUDITOR_FORCE_POWERSHELL": "1",
                    "FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global"),
                }
            )
            responses = mcp_request(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "fable_audit_run",
                            "arguments": {
                                "goal": "legacy MCP environment smoke",
                                "preset": "minimal",
                                "mode": "preflight",
                            },
                        },
                    }
                ],
                env=env,
            )
        structured = responses[1]["result"]["structuredContent"]
        self.assertEqual(structured["terminal_reason"], "preflight_ok")
        self.assertEqual(structured["cwd"], str(cwd.resolve()))

    def test_redacts_common_secret_shapes(self) -> None:
        text = (
            "api_key=abc123 password: hunter2 Authorization: Bearer abcdefghijklmnopqrstuvwxyz\n"
            "AKIAABCDEFGHIJKLMNOP ghp_abcdefghijklmnopqrstuvwxyz123456\n"
            "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
        )
        redacted = fable_audit.redact(text)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("hunter2", redacted)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", redacted)
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", redacted)
        self.assertNotIn("BEGIN PRIVATE KEY", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_redacts_quoted_json_secret_values(self) -> None:
        redacted = fable_audit.redact(
            '{"password": "secret-value", "authorization": "Bearer abcdefghijklmnopqrstuvwxyz"}'
        )
        self.assertNotIn("secret-value", redacted)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", redacted)
        self.assertIn('"password": "[REDACTED]"', redacted)

    def test_cap_text_keeps_head_and_tail(self) -> None:
        capped = fable_audit.cap_text("abcdefghij", 6, "sample")
        self.assertIn("abc", capped)
        self.assertIn("hij", capped)
        self.assertIn("truncated 4 chars", capped)

    def test_cap_text_zero_omits_all_content(self) -> None:
        capped = fable_audit.cap_text("secret-body", 0, "sample")
        self.assertNotIn("secret-body", capped)
        self.assertIn("omitted", capped)

    def test_read_included_files_refuses_outside_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            result = fable_audit.read_included_files(["../outside.txt"], cwd, 100)
        self.assertEqual(result[0]["error"], "Refusing to read outside cwd")

    def test_packet_stats_estimates_prompt_tokens(self) -> None:
        packet = {"git": {"diff": {"stdout": "abcd"}}, "included_files": [{"content": "efgh"}]}
        prompt = "a" * 9
        stats = fable_audit.packet_stats(packet, prompt)
        self.assertEqual(stats["estimated_prompt_tokens"], 3)
        self.assertEqual(stats["diff_chars"], 4)
        self.assertEqual(stats["included_file_chars"], 4)

    def test_token_estimate_is_conservative_for_japanese(self) -> None:
        self.assertGreaterEqual(fable_audit.estimate_tokens("これは日本語です"), 8)

    def test_fable_plus_haiku_auxiliary_is_not_fallback(self) -> None:
        telemetry = fable_audit.summarize_model_usage(
            {
                "total_cost_usd": 0.123,
                "modelUsage": {
                    "claude-haiku-4-5-20251001": {"inputTokens": 10, "outputTokens": 2, "costUSD": 0.001},
                    "claude-fable-5": {"inputTokens": 100, "outputTokens": 50, "costUSD": 0.122},
                },
            },
            "fable",
        )
        self.assertEqual(telemetry["fallback_status"], "none")
        self.assertEqual(telemetry["expected_primary_model"], "claude-fable-5")
        self.assertEqual(telemetry["actual_primary_models"], ["claude-fable-5"])
        self.assertEqual(telemetry["auxiliary_models"], ["claude-haiku-4-5-20251001"])
        self.assertEqual(telemetry["output_tokens"], 52)

    def test_fable_requested_but_only_opus_is_fallback(self) -> None:
        telemetry = fable_audit.summarize_model_usage(
            {
                "modelUsage": {
                    "claude-opus-4-8": {"inputTokens": 100, "outputTokens": 40, "costUSD": 0.08},
                },
            },
            "fable",
        )
        self.assertEqual(telemetry["fallback_status"], "fallback")
        self.assertEqual(telemetry["fallback_models"], ["claude-opus-4-8"])

    def test_fable_and_opus_together_is_mixed(self) -> None:
        telemetry = fable_audit.summarize_model_usage(
            {
                "modelUsage": {
                    "claude-fable-5": {"inputTokens": 100, "outputTokens": 40, "costUSD": 0.08},
                    "claude-opus-4-8": {"inputTokens": 10, "outputTokens": 5, "costUSD": 0.01},
                },
            },
            "claude-fable-5",
        )
        self.assertEqual(telemetry["fallback_status"], "mixed")
        self.assertEqual(telemetry["actual_primary_models"], ["claude-fable-5", "claude-opus-4-8"])

    def test_missing_model_usage_is_unknown(self) -> None:
        telemetry = fable_audit.summarize_model_usage({"result": "{}"}, "fable")
        self.assertEqual(telemetry["fallback_status"], "unknown")
        self.assertEqual(telemetry["actual_primary_models"], [])

    def test_opus5_model_telemetry_is_primary(self) -> None:
        telemetry = fable_audit.summarize_model_usage(
            {"modelUsage": {"claude-opus-5": {"inputTokens": 100, "outputTokens": 40, "costUSD": 0.01}}},
            "opus5",
        )
        self.assertEqual(telemetry["expected_primary_model"], "claude-opus-5")
        self.assertEqual(telemetry["fallback_status"], "none")

    def test_any_primary_model_fallback_is_failure(self) -> None:
        self.assertTrue(fable_audit.model_fallback_is_failure({"fallback_status": "fallback"}))
        self.assertTrue(fable_audit.model_fallback_is_failure({"fallback_status": "mixed"}))
        self.assertFalse(fable_audit.model_fallback_is_failure({"fallback_status": "none"}))

    def test_compact_schema_limits_output_length(self) -> None:
        schema = fable_audit.audit_schema_for_profile("compact")
        self.assertEqual(schema["properties"]["summary"]["maxLength"], 500)
        self.assertEqual(schema["properties"]["findings"]["maxItems"], 3)
        finding_props = schema["properties"]["findings"]["items"]["properties"]
        self.assertEqual(finding_props["title"]["maxLength"], 100)
        self.assertEqual(finding_props["evidence"]["maxLength"], 200)
        self.assertEqual(finding_props["recommendation"]["maxLength"], 240)
        self.assertEqual(schema["properties"]["missing_evidence"]["maxItems"], 3)
        self.assertEqual(schema["properties"]["next_actions"]["maxItems"], 3)
        self.assertEqual(schema["properties"]["cost_control_notes"]["maxItems"], 3)
        maximal_payload = {
            "verdict": "request_changes",
            "confidence": "high",
            "summary": "s" * 500,
            "findings": [
                {
                    "severity": "high",
                    "title": "t" * 100,
                    "evidence": "e" * 200,
                    "recommendation": "r" * 240,
                }
                for _ in range(3)
            ],
            "missing_evidence": ["m" * 180 for _ in range(3)],
            "next_actions": ["n" * 180 for _ in range(3)],
            "cost_control_notes": ["c" * 180 for _ in range(3)],
        }
        self.assertLessEqual(len(json.dumps(maximal_payload, separators=(",", ":"))), 6_000)

    def test_checkpoint_schema_adds_autonomy_decision_fields(self) -> None:
        schema = fable_audit.audit_schema_for_profile("compact", "checkpoint")
        self.assertIn("autonomy_decision", schema["required"])
        self.assertEqual(
            schema["properties"]["autonomy_decision"]["enum"],
            ["complete", "continue", "pivot", "stop", "ask_user", "escalate_budget"],
        )
        self.assertIn("grounding", schema["properties"])

    def test_delivery_efficiency_schema_requires_minimum_completion_contract(self) -> None:
        schema = fable_audit.audit_schema_for_profile(
            "compact", "review", "delivery_efficiency_auditor"
        )
        for key in ("goal_satisfied", "minimum_completion", "must_do_now", "defer_or_drop"):
            self.assertIn(key, schema["required"])
        for key in ("missing_evidence", "next_actions", "cost_control_notes"):
            self.assertNotIn(key, schema["required"])
        self.assertEqual(schema["properties"]["goal_satisfied"]["enum"], ["not_met", "met", "blocked"])
        self.assertEqual(schema["properties"]["must_do_now"]["maxItems"], 2)
        self.assertEqual(schema["properties"]["defer_or_drop"]["maxItems"], 3)

    def test_no_git_hide_cwd_minimal_packet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "minimal",
                    "--notes",
                    "api_key=abc123",
                    "--no-git",
                    "--hide-cwd",
                ]
            )
            packet = fable_audit.build_packet(args, cwd)
        self.assertEqual(packet["cwd"], "[hidden]")
        self.assertTrue(packet["git"]["omitted"])
        self.assertEqual(packet["notes"], "api_key=[REDACTED]")
        self.assertEqual(packet["included_files"], [])
        prompt = fable_audit.build_prompt(packet)
        preflight = fable_audit.preflight_checks(packet, prompt, args)
        self.assertTrue(preflight["ok"], preflight)

    def test_preflight_blocks_cwd_and_unsafe_claude_settings(self) -> None:
        args = fable_audit.parse_args(
            [
                "--goal",
                "unsafe settings",
                "--no-git",
                "--tools",
                "Read",
                "--permission-mode",
                "default",
                "--no-safe-mode",
            ]
        )
        packet = {"cwd": "F:\\secret\\path", "git": {"omitted": True}, "included_files": []}
        prompt = fable_audit.build_prompt(packet)
        preflight = fable_audit.preflight_checks(packet, prompt, args)
        self.assertFalse(preflight["ok"])
        self.assertTrue(any("workspace path" in warning for warning in preflight["warnings"]))
        self.assertTrue(any("tools" in issue for issue in preflight["issues"]))
        self.assertTrue(any("permission mode" in issue for issue in preflight["issues"]))
        self.assertTrue(any("safe-mode" in issue for issue in preflight["issues"]))

    def test_minimal_preset_applies_safe_defaults(self) -> None:
        args = fable_audit.parse_args(
            [
                "--preset",
                "minimal",
                "--goal",
                "preset smoke",
            ]
        )
        self.assertTrue(args.no_git)
        self.assertTrue(args.hide_cwd)
        self.assertEqual(args.audit_depth, "quick")
        self.assertEqual(args.model, "claude-opus-5")
        self.assertEqual(args.auditor_profile, "opus5")
        self.assertEqual(args.live_execution, "manual")
        self.assertEqual(args.max_live_prompt_tokens, 4000)
        self.assertEqual(args.max_input_chars, 12000)
        self.assertEqual(args.max_budget_usd, "0.45")
        self.assertEqual(args.effort, "low")
        self.assertEqual(args.max_turns, 4)
        self.assertEqual(args.reserved_output_tokens, 8_000)
        self.assertEqual(args.timeout_sec, 180)
        full_quick_estimate = fable_audit.budget_estimate(
            {"estimated_prompt_tokens": args.max_live_prompt_tokens},
            args,
        )
        self.assertEqual(full_quick_estimate["budget_status"], "ok")

    def test_config_switches_between_opus5_and_fable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({"active_profile": "fable"}), encoding="utf-8")
            args = fable_audit.parse_args(["--config", str(config), "--goal", "switch profile"])
        self.assertEqual(args.auditor_profile, "fable")
        self.assertEqual(args.model, "claude-fable-5")

    def test_explicit_model_alias_selects_matching_profile_limits(self) -> None:
        args = fable_audit.parse_args(
            ["--model", "fable", "--goal", "explicit model profile", "--audit-depth", "quick"]
        )
        self.assertEqual(args.auditor_profile, "fable")
        self.assertEqual(args.model, "fable")
        self.assertEqual(args.max_budget_usd, "0.80")

    def test_explicit_profile_beats_model_environment_variable(self) -> None:
        previous = os.environ.get("FABLE_AUDITOR_MODEL")
        os.environ["FABLE_AUDITOR_MODEL"] = "claude-opus-5"
        try:
            args = fable_audit.parse_args(["--auditor-profile", "fable", "--goal", "explicit profile"])
        finally:
            if previous is None:
                os.environ.pop("FABLE_AUDITOR_MODEL", None)
            else:
                os.environ["FABLE_AUDITOR_MODEL"] = previous
        self.assertEqual(args.auditor_profile, "fable")
        self.assertEqual(args.model, "claude-fable-5")

    def test_conversation_keeps_user_prompt_and_summarizes_assistant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            conversation = cwd / "conversation.json"
            conversation.write_text(
                json.dumps(
                    {
                        "turns": [
                            {"role": "user", "content": "ユーザーの依頼全文"},
                            {
                                "role": "assistant",
                                "content": "x" * 5000,
                                "summary": "リポジトリを調査し、最小変更を提案した。",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            args = fable_audit.parse_args(
                ["--goal", "conversation", "--conversation-file", str(conversation), "--no-git"]
            )
            packet = fable_audit.build_packet(args, cwd)
        turns = packet["conversation_context"]["turns"]
        self.assertEqual(turns[0]["content"], "ユーザーの依頼全文")
        self.assertEqual(turns[0]["representation"], "full_prompt")
        self.assertEqual(turns[1]["content"], "リポジトリを調査し、最小変更を提案した。")
        self.assertEqual(turns[1]["representation"], "summary")
        prompt = fable_audit.build_prompt(packet)
        self.assertIn("simplest sufficient path", prompt)
        self.assertIn("Opus minimum-completion rules", prompt)
        self.assertIn("fewest necessary edits, tool calls, and verification steps", prompt)

    def test_conversation_file_refuses_path_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as project_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            cwd = Path(project_tmp)
            outside = Path(outside_tmp) / "conversation.json"
            outside.write_text('{"turns": []}', encoding="utf-8")
            args = fable_audit.parse_args(
                ["--goal", "outside conversation", "--conversation-file", str(outside), "--no-git"]
            )
            with self.assertRaises(SystemExit):
                fable_audit.build_packet(args, cwd)

    def test_diff_preset_default_budget_passes_opus_fable_floor(self) -> None:
        args = fable_audit.parse_args(
            [
                "--preset",
                "diff",
                "--goal",
                "diff budget",
            ]
        )
        self.assertGreaterEqual(float(args.max_budget_usd), fable_audit.DEFAULT_OPUS_FABLE_MIN_BUDGET_USD)

    def test_audit_depth_profiles_expand_limits_and_output_profile(self) -> None:
        quick = fable_audit.parse_args(["--goal", "quick", "--audit-depth", "quick"])
        standard = fable_audit.parse_args(["--goal", "standard", "--audit-depth", "standard"])
        deep = fable_audit.parse_args(["--goal", "deep", "--audit-depth", "deep"])
        max_depth = fable_audit.parse_args(["--goal", "max", "--audit-depth", "max"])
        fable_max = fable_audit.parse_args(
            ["--auditor-profile", "fable", "--goal", "fable max", "--audit-depth", "max"]
        )
        self.assertEqual(quick.output_profile, "compact")
        self.assertEqual(standard.output_profile, "compact")
        self.assertEqual(deep.output_profile, "standard")
        self.assertEqual(max_depth.output_profile, "standard")
        self.assertLess(quick.max_live_prompt_tokens, standard.max_live_prompt_tokens)
        self.assertLess(standard.max_live_prompt_tokens, deep.max_live_prompt_tokens)
        self.assertLess(deep.max_live_prompt_tokens, max_depth.max_live_prompt_tokens)
        self.assertEqual(fable_max.max_budget_usd, "4.50")

    def test_max_turns_rejects_zero(self) -> None:
        with self.assertRaises(SystemExit):
            fable_audit.parse_args(["--goal", "invalid turns", "--max-turns", "0"])

    def test_context_profile_summary_only_omits_git_and_file_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / "details.txt").write_text("full local details", encoding="utf-8")
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "summary only",
                    "--audit-depth",
                    "max",
                    "--context-profile",
                    "summary-only",
                    "--include-file",
                    "details.txt",
                ]
            )
            packet = fable_audit.build_packet(args, cwd)
        self.assertTrue(packet["git"]["omitted"])
        self.assertEqual(packet["context_profile"], "summary-only")
        self.assertNotIn("full local details", packet["included_files"][0]["content"])
        self.assertIn("omitted", packet["included_files"][0]["content"])

    def test_project_policy_applies_live_send_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "policy",
                    "--call",
                    "--require-project-approval",
                ]
            )
            self.assertFalse(args.allow_external_send)
            fable_audit.write_project_policy(cwd)
            policy = fable_audit.apply_project_policy_to_args(args, cwd)
        self.assertIsNotNone(policy)
        self.assertTrue(args.allow_external_send)
        self.assertTrue(args.allow_git_metadata_send)
        self.assertTrue(args.allow_file_content_send)
        self.assertTrue(args.allow_cwd_send)

    def test_fable_minimal_preflight_uses_compact_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            args = fable_audit.parse_args(
                [
                    "--preset",
                    "minimal",
                    "--model",
                    "fable",
                    "--goal",
                    "fable preflight smoke",
                ]
            )
            packet = fable_audit.build_packet(args, cwd)
            prompt = fable_audit.build_prompt(packet)
            preflight = fable_audit.preflight_checks(packet, prompt, args)
        self.assertEqual(args.output_profile, "compact")
        self.assertTrue(packet["git"]["omitted"])
        self.assertTrue(preflight["ok"], preflight)

    def test_checkpoint_packet_contains_decision_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            args = fable_audit.parse_args(
                [
                    "--preset",
                    "checkpoint",
                    "--goal",
                    "autonomy checkpoint",
                    "--decision-question",
                    "Continue or pivot?",
                    "--decision-option",
                    "continue current plan",
                    "--decision-option",
                    "pivot to smaller scope",
                    "--preferred-option",
                    "continue current plan",
                    "--evidence-anchor",
                    "pytest exit code 0",
                ]
            )
            packet = fable_audit.build_packet(args, cwd)
            prompt = fable_audit.build_prompt(packet)
        self.assertEqual(packet["audit_kind"], "checkpoint")
        self.assertEqual(packet["checkpoint"]["decision_question"], "Continue or pivot?")
        self.assertIn("autonomy_decision", prompt)

    def test_preflight_warns_too_low_opus_budget(self) -> None:
        args = fable_audit.parse_args(
            [
                "--preset",
                "minimal",
                "--goal",
                "low budget",
                "--max-budget-usd",
                "0.02",
            ]
        )
        packet = {"cwd": "[hidden]", "git": {"omitted": True}, "included_files": []}
        prompt = fable_audit.build_prompt(packet)
        preflight = fable_audit.preflight_checks(packet, prompt, args)
        self.assertTrue(preflight["ok"])
        self.assertTrue(any("budget" in warning.lower() for warning in preflight["warnings"]))

    def test_budget_estimator_v4_accounts_for_cache_and_auxiliary_costs(self) -> None:
        args = fable_audit.parse_args(
            [
                "--goal",
                "cache-aware estimate",
                "--audit-depth",
                "deep",
                "--max-budget-usd",
                "1.50",
            ]
        )
        estimate = fable_audit.budget_estimate({"estimated_prompt_tokens": 59_346}, args)
        self.assertEqual(estimate["budget_estimator_version"], 4)
        self.assertEqual(estimate["estimated_cache_creation_tokens"], int(59_346 * 2.10))
        self.assertEqual(estimate["estimated_cache_read_tokens"], 59_346 * 2)
        self.assertEqual(estimate["estimated_auxiliary_input_tokens"], int(59_346 * 1.5))
        self.assertEqual(estimate["cache_creation_usd_per_mtok"], 10.0)
        self.assertEqual(estimate["cache_read_usd_per_mtok"], 0.5)
        self.assertEqual(estimate["auxiliary_input_usd_per_mtok"], 1.0)
        self.assertGreater(estimate["recommended_budget_usd"], 1.573198)
        self.assertIn(estimate["budget_status"], {"insufficient", "below_recommended"})
        components = estimate["cost_components_usd"]
        self.assertAlmostEqual(
            components["cache_creation_usd"],
            estimate["estimated_cache_creation_tokens"] * 10.0 / 1_000_000,
            places=6,
        )
        self.assertAlmostEqual(
            components["cache_read_usd"],
            estimate["estimated_cache_read_tokens"] * 0.5 / 1_000_000,
            places=6,
        )

    def test_budget_estimator_v4_calibrates_v033_quick_failure_fixture(self) -> None:
        fixture = json.loads(
            (ROOT / "tests" / "fixtures" / "quick_budget_failure_v033.json").read_text(encoding="utf-8")
        )
        args = fable_audit.parse_args(
            [
                "--preset",
                "minimal",
                "--goal",
                "v033 failure calibration",
                "--max-budget-usd",
                str(fixture["configured_max_budget_usd"]),
            ]
        )
        estimate = fable_audit.budget_estimate(
            {"estimated_prompt_tokens": fixture["estimated_prompt_tokens"]},
            args,
        )
        self.assertEqual(estimate["budget_estimator_version"], 4)
        self.assertEqual(estimate["budget_status"], "insufficient")
        self.assertGreaterEqual(estimate["reserved_output_tokens"], fixture["actual_output_tokens"])
        self.assertGreaterEqual(
            estimate["estimated_cache_creation_tokens"],
            fixture["actual_cache_creation_tokens"],
        )
        self.assertGreaterEqual(
            estimate["estimated_cache_read_tokens"],
            fixture["actual_cache_read_tokens"],
        )
        self.assertGreaterEqual(
            estimate["recommended_budget_usd"],
            estimate["estimated_min_budget_usd"],
        )
        args.max_budget_usd = str(estimate["recommended_budget_usd"])
        recommended = fable_audit.budget_estimate(
            {"estimated_prompt_tokens": fixture["estimated_prompt_tokens"]},
            args,
        )
        self.assertEqual(recommended["budget_status"], "ok")

    def test_opus5_auto_live_blocks_when_claude_version_is_unavailable(self) -> None:
        args = fable_audit.parse_args(
            [
                "--goal",
                "version gate",
                "--call",
                "--live-execution",
                "auto",
                "--claude-bin",
                "definitely-not-a-real-claude-binary",
                "--no-git",
                "--hide-cwd",
            ]
        )
        packet = {"cwd": "[hidden]", "git": {"omitted": True}, "included_files": []}
        preflight = fable_audit.preflight_checks(packet, fable_audit.build_prompt(packet), args)
        self.assertFalse(preflight["ok"])
        self.assertTrue(any("2.1.219" in issue for issue in preflight["issues"]))

    def test_live_budget_reserve_blocks_before_claude_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(Path(tmp) / "global")})
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "budget reserve",
                "--model",
                "fable",
                "--no-git",
                "--hide-cwd",
                "--call",
                "--live-execution",
                "auto",
                "--allow-external-send",
                "--allow-paid-fable",
                "--max-budget-usd",
                "0.01",
                "--emit-json-summary",
                "--out-dir",
                "audits",
                "--tag",
                "budget-reserve",
            ]
            completed = subprocess.run(
                cmd,
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(completed.returncode, 68, completed.stderr + completed.stdout)
            summary = json_summary_from_stdout(completed.stdout)
            self.assertEqual(summary["terminal_reason"], "budget_reserve_insufficient")
            self.assertEqual(summary["budget_estimate"]["budget_status"], "insufficient")

    def test_max_depth_below_recommended_budget_requires_explicit_risk_override(self) -> None:
        args = fable_audit.parse_args(
            [
                "--auditor-profile",
                "fable",
                "--goal",
                "max budget gate",
                "--audit-depth",
                "max",
                "--max-budget-usd",
                "2.50",
            ]
        )
        probe_stats = {"estimated_prompt_tokens": 42_949}
        args.max_budget_usd = "999"
        probe = fable_audit.budget_estimate(probe_stats, args)
        args.max_budget_usd = str(
            round((probe["estimated_min_budget_usd"] + probe["recommended_budget_usd"]) / 2, 3)
        )
        stats = dict(probe_stats)
        stats["budget_estimate"] = fable_audit.budget_estimate(stats, args)
        self.assertEqual(stats["budget_estimate"]["budget_status"], "below_recommended")
        self.assertEqual(fable_audit.budget_gate_reason(stats, args), "budget_below_recommended")
        self.assertTrue(fable_audit.budget_reserve_insufficient(stats, args))
        args.allow_budget_risk = True
        self.assertEqual(fable_audit.budget_gate_reason(stats, args), "")
        self.assertFalse(fable_audit.budget_reserve_insufficient(stats, args))

    def test_max_preflight_reports_below_recommended_against_recommended_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [
                    *powershell_file_args(SCRIPT_PATH),
                    "--goal",
                    "max preflight budget reason",
                    "--model",
                    "fable",
                    "--audit-depth",
                    "max",
                    "--no-git",
                    "--hide-cwd",
                    "--preflight",
                    "--max-budget-usd",
                    "3.00",
                    "--emit-json-summary",
                    "--out-dir",
                    "audits",
                    "--tag",
                    "below-recommended",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(Path(tmp) / "global")}),
            )
            summary = json_summary_from_stdout(completed.stdout)
        self.assertEqual(completed.returncode, 68, completed.stderr + completed.stdout)
        self.assertEqual(summary["terminal_reason"], "budget_below_recommended")
        self.assertEqual(summary["budget_estimate"]["budget_status"], "below_recommended")
        self.assertFalse(summary["preflight_ok"])
        recommended = f"${summary['budget_estimate']['recommended_budget_usd']:.6f}"
        minimum = f"${summary['budget_estimate']['estimated_min_budget_usd']:.6f}"
        self.assertTrue(any(recommended in issue for issue in summary["preflight_issues"]))
        self.assertFalse(any(minimum in issue for issue in summary["preflight_issues"]))

    def test_fable_auto_live_requires_per_run_paid_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            fable_audit.write_project_policy(cwd)
            completed = subprocess.run(
                [
                    *powershell_file_args(SCRIPT_PATH),
                    "--goal",
                    "paid Fable guard",
                    "--model",
                    "fable",
                    "--no-git",
                    "--hide-cwd",
                    "--call",
                    "--live-execution",
                    "auto",
                    "--allow-external-send",
                    "--max-budget-usd",
                    "3.00",
                    "--emit-json-summary",
                    "--out-dir",
                    "audits",
                    "--tag",
                    "paid-fable-guard",
                ],
                cwd=cwd,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
            )
            summary = json_summary_from_stdout(completed.stdout)
            report = Path(summary["report_path"]).read_text(encoding="utf-8")
        self.assertEqual(completed.returncode, 69, completed.stderr + completed.stdout)
        self.assertEqual(summary["terminal_reason"], "fable_paid_opt_in_required")
        self.assertEqual(summary["total_cost_usd"], 0)
        self.assertTrue(summary["project_policy_approved"])
        self.assertTrue(summary["paid_fable_opt_in_required"])
        self.assertFalse(summary["paid_fable_opt_in_granted"])
        self.assertIn("Paid Fable opt-in required | True", report)

    def test_opus5_never_requires_paid_fable_opt_in(self) -> None:
        args = fable_audit.parse_args(["--goal", "Opus guard", "--auditor-profile", "opus5"])
        self.assertFalse(fable_audit.paid_fable_opt_in_required(args))

    def test_goal_cost_cap_blocks_projected_budget_even_with_budget_risk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            try:
                fable_audit.append_jsonl(
                    fable_audit.GLOBAL_AUDITOR_DIR / "global-index.jsonl",
                    {
                        "cwd": str(cwd),
                        "run_dir": str(cwd / ".ai" / "audits" / "old"),
                        "goal": "projected cap",
                        "goal_id": "projected-cap",
                        "packet_sha256": "old",
                        "terminal_reason": "completed",
                        "total_cost_usd": 4.35,
                    },
                )
                args = fable_audit.parse_args(
                    [
                        "--goal",
                        "projected cap",
                        "--goal-id",
                        "projected-cap",
                        "--max-budget-usd",
                        "3.00",
                        "--max-live-cost-per-goal-usd",
                        "6.00",
                        "--allow-budget-risk",
                    ]
                )
                packet = {"goal": "projected cap", "goal_id": "projected-cap"}
                gate = fable_audit.live_history_gate(cwd, packet, {"packet_sha256": "new"}, args)
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["terminal_reason"], "call_cap_exceeded")
        self.assertAlmostEqual(gate["remaining_cost_budget_usd"], 1.65)
        self.assertAlmostEqual(gate["projected_max_cost_usd"], 7.35)
        self.assertTrue(any("would exceed" in issue for issue in gate["issues"]))

    def test_live_history_gate_detects_duplicate_packet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            try:
                args = fable_audit.parse_args(
                    [
                        "--goal",
                        "duplicate goal",
                        "--goal-id",
                        "duplicate-goal",
                        "--call",
                        "--allow-external-send",
                    ]
                )
                packet = {
                    "goal": "duplicate goal",
                    "goal_id": "duplicate-goal",
                    "git": {"omitted": True},
                    "included_files": [],
                }
                prompt = fable_audit.build_prompt(packet)
                stats = fable_audit.packet_stats(packet, prompt)
                fable_audit.append_jsonl(
                    fable_audit.GLOBAL_AUDITOR_DIR / "global-index.jsonl",
                    {
                        "cwd": str(cwd),
                        "run_dir": str(cwd / ".ai" / "audits" / "old"),
                        "goal": "duplicate goal",
                        "goal_id": "duplicate-goal",
                        "packet_sha256": stats["packet_sha256"],
                        "terminal_reason": "completed",
                        "total_cost_usd": 0.12,
                    },
                )
                gate = fable_audit.live_history_gate(cwd, packet, stats, args)
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["terminal_reason"], "duplicate_packet")

    def test_history_gate_deduplicates_absolute_global_and_relative_local_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            run_dir = cwd / ".ai" / "audits" / "same-run"
            local_index = cwd / ".ai" / "audits" / "index.jsonl"
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            common = {
                "cwd": str(cwd),
                "goal": "dedupe history",
                "goal_id": "dedupe-history",
                "packet_sha256": "old",
                "terminal_reason": "completed",
                "total_cost_usd": 0.10,
            }
            try:
                fable_audit.append_jsonl(
                    fable_audit.GLOBAL_AUDITOR_DIR / "global-index.jsonl",
                    {**common, "run_dir": str(run_dir)},
                )
                fable_audit.append_jsonl(
                    local_index,
                    {**common, "run_dir": ".ai/audits/same-run"},
                )
                args = fable_audit.parse_args(
                    [
                        "--goal",
                        "dedupe history",
                        "--goal-id",
                        "dedupe-history",
                        "--max-live-calls-per-goal",
                        "3",
                        "--max-live-cost-per-goal-usd",
                        "1.00",
                        "--max-budget-usd",
                        "0.45",
                    ]
                )
                gate = fable_audit.live_history_gate(
                    cwd,
                    {"goal": "dedupe history", "goal_id": "dedupe-history"},
                    {"packet_sha256": "new"},
                    args,
                )
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global
        self.assertEqual(gate["live_calls_for_goal"], 1)
        self.assertAlmostEqual(gate["live_cost_for_goal_usd"], 0.10)
        self.assertTrue(gate["ok"])

    def test_active_run_marker_blocks_repeat_before_history_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "active-run"
            run_dir.mkdir(parents=True)
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "active duplicate",
                    "--goal-id",
                    "active-duplicate",
                    "--call",
                    "--allow-external-send",
                    "--allow-repeat-packet",
                ]
            )
            packet = {
                "goal": "active duplicate",
                "goal_id": "active-duplicate",
                "git": {"omitted": True},
                "included_files": [],
            }
            stats = fable_audit.packet_stats(packet, fable_audit.build_prompt(packet))
            lease = fable_audit.acquire_active_run_marker(cwd, run_dir, packet, stats, args)
            self.assertTrue(lease["ok"])
            try:
                gate = fable_audit.live_history_gate(cwd, packet, stats, args)
                self.assertFalse(gate["ok"])
                self.assertEqual(gate["terminal_reason"], "live_call_in_progress")
                self.assertTrue(any("already running" in issue for issue in gate["issues"]))
            finally:
                fable_audit.release_active_run_marker(lease, run_dir, "completed")
            self.assertFalse(
                fable_audit.active_run_marker_dir(cwd, stats["packet_sha256"]).exists()
            )
            local_state = json.loads(
                (run_dir / fable_audit.ACTIVE_RUN_STATE_FILE).read_text(encoding="utf-8")
            )
            self.assertEqual(local_state["status"], "succeeded")
            self.assertEqual(local_state["process_status"], "exited")
            self.assertEqual(local_state["structured_output_status"], "not_run")
            self.assertEqual(local_state["terminal_reason"], "completed")

    def test_live_marker_stays_active_while_local_owner_process_is_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            packet_sha256 = "a" * 64
            marker_dir = fable_audit.active_run_marker_dir(cwd, packet_sha256)
            marker_dir.mkdir(parents=True)
            fable_audit.write_json(
                marker_dir / "marker.json",
                {
                    "status": "running",
                    "packet_sha256": packet_sha256,
                    "hostname": fable_audit.socket.gethostname(),
                    "owner_pid": os.getpid(),
                    "claude_pid": None,
                    "started_at": "2000-01-01T00:00:00+00:00",
                    "stale_after": "2000-01-01T00:15:00+00:00",
                },
            )
            state, stale = fable_audit.read_active_run_marker(cwd, packet_sha256)
        self.assertIsNotNone(state)
        self.assertTrue(state["process_alive"])
        self.assertFalse(stale)

    def test_stale_live_marker_is_archived_before_new_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "replacement"
            run_dir.mkdir(parents=True)
            args = fable_audit.parse_args(["--goal", "replace stale", "--goal-id", "replace-stale"])
            packet = {"goal": "replace stale", "goal_id": "replace-stale"}
            stats = fable_audit.packet_stats(packet, fable_audit.build_prompt(packet))
            marker_dir = fable_audit.active_run_marker_dir(cwd, stats["packet_sha256"])
            marker_dir.mkdir(parents=True)
            fable_audit.write_json(
                marker_dir / "marker.json",
                {
                    "lease_id": "old",
                    "status": "running",
                    "packet_sha256": stats["packet_sha256"],
                    "hostname": fable_audit.socket.gethostname(),
                    "owner_pid": 999_999_999,
                    "claude_pid": None,
                    "started_at": "2000-01-01T00:00:00+00:00",
                    "stale_after": "2000-01-01T00:15:00+00:00",
                },
            )
            lease = fable_audit.acquire_active_run_marker(cwd, run_dir, packet, stats, args)
            self.assertTrue(lease["ok"])
            stale_markers = list(marker_dir.parent.glob(f"{stats['packet_sha256']}.stale-*.json"))
            self.assertEqual(len(stale_markers), 1)
            fable_audit.release_active_run_marker(lease, run_dir, "completed")

    def test_diff_preset_git_metadata_is_warning_not_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--preset",
                "diff",
                "--goal",
                "unit diff warning",
                "--preflight",
                "--out-dir",
                "audits",
                "--tag",
                "unit-diff-warning",
            ]
            completed = subprocess.run(cmd, cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=test_env())
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("git metadata", completed.stdout)
            self.assertIn("Preflight: ok", completed.stdout)

    def test_mock_mode_writes_structured_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "unit mock",
                "--mock",
                "--out-dir",
                "audits",
                "--tag",
                "unit-mock",
            ]
            completed = subprocess.run(cmd, cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=test_env())
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            run_files = list(Path(tmp).glob("audits/*unit-mock/run.json"))
            self.assertEqual(len(run_files), 1)
            run = json.loads(run_files[0].read_text(encoding="utf-8"))
            self.assertEqual(run["auditor_json"]["verdict"], "needs_more_evidence")
            self.assertEqual(run["auditor_json"]["goal_satisfied"], "not_met")
            self.assertIn("minimum_completion", run["auditor_json"])
            self.assertTrue((run_files[0].parent / "send-live.ps1").is_file())
            report = (run_files[0].parent / "report.md").read_text(encoding="utf-8")
            summary = json.loads((run_files[0].parent / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("Fallback status", report)
            self.assertIn("Prompt SHA-256", report)
            self.assertIn("Auditor Output", report)
            self.assertIn("Manual Live Handoff", report)
            self.assertIn("Must Do Now", report)
            self.assertIn("Defer Or Drop", report)
            self.assertTrue(summary["manual_handoff_supported"])
            self.assertEqual(summary["goal_satisfied"], "not_met")
            self.assertTrue(summary["must_do_now"])
            self.assertTrue(summary["defer_or_drop"])
            self.assertTrue(summary["send_live_script"].endswith("send-live.ps1"))
            self.assertIn("send-live.ps1", summary["send_live_command"])

    def test_checkpoint_mock_writes_autonomy_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(Path(tmp) / "global")})
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--preset",
                "checkpoint",
                "--goal",
                "unit checkpoint mock",
                "--decision-question",
                "Continue?",
                "--decision-option",
                "continue",
                "--decision-option",
                "ask user",
                "--mock",
                "--emit-json-summary",
                "--out-dir",
                "audits",
                "--tag",
                "unit-checkpoint-mock",
            ]
            completed = subprocess.run(
                cmd,
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            summary = json_summary_from_stdout(completed.stdout)
            report = Path(summary["report_path"]).read_text(encoding="utf-8")
        self.assertEqual(summary["autonomy_decision"], "continue")
        self.assertIn("Autonomy decision: continue", report)

    def test_powershell_wrapper_forwards_stdin_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = powershell_command_args(
                "'stdin evidence marker' | & "
                f"'{SCRIPT_PATH}' "
                "--goal 'stdin notes' --stdin-notes --no-git --hide-cwd "
                "--preflight --emit-json-summary --out-dir audits --tag stdin-notes"
            )
            completed = subprocess.run(cmd, cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=test_env())
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            summary = json_summary_from_stdout(completed.stdout)
            packet = json.loads(Path(summary["packet_path"]).read_text(encoding="utf-8"))
        self.assertIn("stdin evidence marker", packet["notes"])

    @unittest.skipUnless(sys.platform == "win32", "Windows launcher fallback coverage")
    def test_powershell_wrapper_skips_broken_python_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken_python = Path(tmp) / "broken-python.cmd"
            broken_python.write_text("@exit /b 9\r\n", encoding="ascii")
            env = test_env(
                {
                    "FABLE_AUDITOR_PYTHON": str(broken_python),
                    "PATH": str(Path(sys.executable).parent)
                    + os.pathsep
                    + os.environ.get("PATH", ""),
                }
            )
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "python fallback",
                "--no-git",
                "--hide-cwd",
                "--preflight",
                "--emit-json-summary",
                "--out-dir",
                "audits",
                "--tag",
                "python-fallback",
            ]
            completed = subprocess.run(
                cmd,
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertEqual(json_summary_from_stdout(completed.stdout)["terminal_reason"], "preflight_ok")

    def test_live_call_requires_external_send_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "unit guard",
                "--call",
                "--live-execution",
                "auto",
                "--out-dir",
                "audits",
                "--tag",
                "unit-guard",
            ]
            completed = subprocess.run(cmd, cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=test_env())
            self.assertEqual(completed.returncode, 64, completed.stderr + completed.stdout)
            self.assertIn("Refusing live Claude call", completed.stdout)

    def test_live_call_with_git_metadata_no_longer_blocks_in_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "unit git warning",
                "--preflight",
                "--out-dir",
                "audits",
                "--tag",
                "unit-git-warning",
            ]
            completed = subprocess.run(cmd, cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=test_env())
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("git metadata", completed.stdout)
            self.assertIn("workspace path", completed.stdout)

    def test_require_project_approval_blocks_live_without_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(Path(tmp) / "global")})
            cmd = [
                *powershell_file_args(SCRIPT_PATH),
                "--goal",
                "needs approval",
                "--call",
                "--live-execution",
                "auto",
                "--require-project-approval",
                "--emit-json-summary",
                "--out-dir",
                "audits",
                "--tag",
                "needs-approval",
            ]
            completed = subprocess.run(
                cmd,
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(completed.returncode, 66, completed.stderr + completed.stdout)
            summary = json_summary_from_stdout(completed.stdout)
            self.assertEqual(summary["terminal_reason"], "needs_project_approval")
            self.assertTrue(Path(summary["summary_path"]).is_file())
            self.assertTrue(Path(summary["report_path"]).is_file())

    def test_from_run_dir_reuses_existing_packet_for_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_cmd = [
                *powershell_file_args(SCRIPT_PATH),
            ]
            dry = subprocess.run(
                [
                    *base_cmd,
                    "--goal",
                    "unit reusable dry run",
                    "--out-dir",
                    "audits",
                    "--tag",
                    "unit-reuse",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env(),
            )
            self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
            run_dir = next(Path(tmp).glob("audits/*unit-reuse"))
            before = json.loads((run_dir / "stats.json").read_text(encoding="utf-8"))

            mock = subprocess.run(
                [
                    *base_cmd,
                    "--from-run-dir",
                    str(run_dir.relative_to(tmp)),
                    "--mock",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env(),
            )
            self.assertEqual(mock.returncode, 0, mock.stderr + mock.stdout)
            after = json.loads((run_dir / "stats.json").read_text(encoding="utf-8"))
            self.assertEqual(before["prompt_sha256"], after["prompt_sha256"])
            self.assertIn("Reusing audit packet", mock.stdout)

    def test_from_run_dir_accepts_absolute_path_outside_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as project_tmp, tempfile.TemporaryDirectory() as out_tmp:
            project = Path(project_tmp)
            run_dir = Path(out_tmp) / "audit-run"
            run_dir.mkdir()
            packet = {
                "created_at": "2026-07-04T00:00:00+00:00",
                "goal": "absolute run dir",
                "git": {"omitted": True},
                "included_files": [],
            }
            prompt = fable_audit.build_prompt(packet)
            fable_audit.write_json(run_dir / "packet.json", packet)
            (run_dir / "prompt.md").write_text(prompt + "\n", encoding="utf-8")
            resolved = fable_audit.resolve_run_dir(project, str(run_dir))
        self.assertEqual(resolved, run_dir.resolve())

    def test_from_run_dir_rejects_relative_escape_outside_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as project_tmp, tempfile.TemporaryDirectory() as out_tmp:
            project = Path(project_tmp)
            run_dir = Path(out_tmp) / "audit-run"
            run_dir.mkdir()
            fable_audit.write_json(run_dir / "packet.json", {"goal": "escape"})
            (run_dir / "prompt.md").write_text("prompt\n", encoding="utf-8")
            relative_escape = os.path.relpath(run_dir, project)
            self.assertTrue(relative_escape.startswith(".."))
            with self.assertRaises(SystemExit):
                fable_audit.resolve_run_dir(project, relative_escape)

    def test_write_send_script_handles_run_dir_outside_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as project_tmp, tempfile.TemporaryDirectory() as out_tmp:
            project = Path(project_tmp)
            run_dir = Path(out_tmp) / "audit-run"
            run_dir.mkdir()
            fable_audit.write_send_script(run_dir, project)
            send_live = (run_dir / "send-live.ps1").read_text(encoding="utf-8")
        self.assertIn("$ProjectRoot", send_live)
        self.assertIn("$BridgePython", send_live)
        self.assertIn(str(run_dir.resolve()).replace("'", "''"), send_live)
        self.assertIn(str(Path(sys.executable).resolve()).replace("'", "''"), send_live)
        self.assertNotIn("Get-Command python", send_live)
        self.assertNotIn("FRONTIER_AUDITOR_PYTHON", send_live)
        self.assertIn(str(Path(fable_audit.__file__).resolve()).replace("'", "''"), send_live)
        self.assertIn("& $BridgePython -X utf8 $BridgePy @CommonArgs", send_live)
        self.assertIn("'--live-execution', 'auto'", send_live)
        self.assertIn("'--effort', $Effort", send_live)
        self.assertIn("'--max-turns', $MaxTurns", send_live)
        self.assertIn('[string] $Effort = "low"', send_live)
        self.assertIn("[int] $MaxTurns = 4", send_live)
        self.assertIn("[switch] $AllowPaidFable", send_live)
        self.assertIn("if ($AllowPaidFable) { $CommonArgs += '--allow-paid-fable' }", send_live)
        self.assertEqual(send_live.count("--allow-paid-fable"), 1)

    def test_write_send_script_preserves_deep_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / "run"
            run_dir.mkdir()
            fable_audit.write_send_script(run_dir, cwd, timeout_sec=600)
            send_live = (run_dir / "send-live.ps1").read_text(encoding="utf-8")
        self.assertIn("'--timeout-sec', '600'", send_live)
        self.assertIn("Do not apply a shorter parent-shell timeout", send_live)
        self.assertIn("live-run-state.json", send_live)

    def test_write_send_script_preserves_checkpoint_policy_and_uses_utf8_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / "run"
            run_dir.mkdir()
            fable_audit.write_send_script(
                run_dir,
                cwd,
                audit_kind="checkpoint",
                audit_depth="max",
                reserved_output_tokens=8_000,
                max_live_calls_per_goal=4,
                max_live_cost_per_goal_usd="6.00",
                allow_repeat_packet=True,
                decision_question="Which runtime should be used?",
                decision_options=["isolated SDPA", "patch shared install", "pivot generator"],
                preferred_option="isolated SDPA",
                checkpoint_state="runtime blocked",
                evidence_anchors=["raw S1 absent"],
            )
            script_path = run_dir / "send-live.ps1"
            raw = script_path.read_bytes()
            send_live = script_path.read_text(encoding="utf-8-sig")
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("'--reserved-output-tokens', '8000'", send_live)
        self.assertIn("'--max-live-calls-per-goal', '4'", send_live)
        self.assertIn("'--max-live-cost-per-goal-usd', '6.00'", send_live)
        self.assertIn("'--decision-question', 'Which runtime should be used?'", send_live)
        self.assertEqual(send_live.count("'--decision-option'"), 3)
        self.assertIn("'--preferred-option', 'isolated SDPA'", send_live)
        self.assertIn("'--allow-repeat-packet'", send_live)

    def test_restore_args_from_run_recovers_checkpoint_and_budget_policy(self) -> None:
        argv = ["--from-run-dir", "run"]
        args = fable_audit.parse_args(argv)
        packet = {
            "goal": "runtime decision",
            "goal_id": "runtime-decision",
            "auditor_profile": "fable",
            "requested_model": "claude-fable-5",
            "audit_kind": "checkpoint",
            "audit_depth": "max",
            "context_profile": "full",
            "output_profile": "standard",
            "limits": {
                "max_input_chars": 180_000,
                "max_diff_chars": 90_000,
                "max_file_chars": 28_000,
                "max_live_prompt_tokens": 60_000,
                "max_budget_usd": "3.00",
                "reserved_output_tokens": 8_000,
            },
            "execution_policy": {
                "budget_estimator_version": 4,
                "recommended_budget_floor_usd": 3.0,
                "expected_output_tokens": 8_000,
                "effort": "high",
                "max_turns": 6,
                "input_usd_per_mtok": 10,
                "output_usd_per_mtok": 50,
                "approval_mode": "single",
                "timeout_sec": 600,
                "max_live_calls_per_goal": 4,
                "max_live_cost_per_goal_usd": "6.00",
                "allow_repeat_packet": True,
                "allow_budget_risk": False,
                "allow_paid_fable": True,
            },
            "checkpoint": {
                "state": "runtime blocked",
                "decision_question": "Which runtime should be used?",
                "options": ["isolated SDPA", "patch shared install", "pivot generator"],
                "codex_preferred_option": "isolated SDPA",
                "evidence_anchors": ["raw S1 absent"],
            },
        }
        fable_audit.restore_args_from_run(args, packet, None, argv)
        self.assertEqual(args.auditor_profile, "fable")
        self.assertEqual(args.model, "claude-fable-5")
        self.assertEqual(args.audit_kind, "checkpoint")
        self.assertEqual(args.audit_depth, "max")
        self.assertEqual(args.max_budget_usd, "3.00")
        self.assertEqual(args.reserved_output_tokens, 8_000)
        self.assertEqual(args.effort, "high")
        self.assertEqual(args.max_turns, 6)
        self.assertEqual(args.max_live_calls_per_goal, 4)
        self.assertEqual(args.max_live_cost_per_goal_usd, "6.00")
        self.assertEqual(args.decision_option, packet["checkpoint"]["options"])
        self.assertTrue(args.allow_repeat_packet)
        self.assertFalse(args.allow_paid_fable)
        self.assertEqual(fable_audit.model_pricing(args), (10.0, 50.0))
        self.assertEqual(args.restored_expected_output_tokens, 8_000)
        self.assertEqual(fable_audit.depth_budget_floor(args), 3.0)

    def test_restore_args_from_v3_migrates_to_current_output_calibration(self) -> None:
        argv = ["--from-run-dir", "run", "--reserved-output-tokens", "2500"]
        args = fable_audit.parse_args(argv)
        packet = {
            "goal": "legacy quick budget",
            "requested_model": "claude-opus-5",
            "audit_kind": "review",
            "audit_depth": "quick",
            "context_profile": "summary-only",
            "output_profile": "compact",
            "limits": {
                "max_budget_usd": "0.30",
                "reserved_output_tokens": 2_500,
            },
            "execution_policy": {
                "budget_estimator_version": 3,
                "recommended_budget_floor_usd": 0.30,
                "expected_output_tokens": 2_000,
                "input_usd_per_mtok": 5,
                "output_usd_per_mtok": 25,
            },
        }
        fable_audit.restore_args_from_run(args, packet, None, argv)
        estimate = fable_audit.budget_estimate({"estimated_prompt_tokens": 1_028}, args)
        self.assertEqual(args.audit_depth, "quick")
        self.assertEqual(args.effort, "low")
        self.assertEqual(args.max_turns, 4)
        self.assertEqual(args.reserved_output_tokens, 8_000)
        self.assertFalse(hasattr(args, "restored_expected_output_tokens"))
        self.assertFalse(hasattr(args, "restored_budget_floor_usd"))
        self.assertNotEqual(estimate["budget_status"], "ok")

    def test_manual_live_execution_never_invokes_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [
                    *powershell_file_args(SCRIPT_PATH),
                    "--goal",
                    "manual handoff",
                    "--call",
                    "--claude-bin",
                    "definitely-not-a-real-claude-binary",
                    "--emit-json-summary",
                    "--out-dir",
                    "audits",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(Path(tmp) / "global")}),
            )
            summary = json_summary_from_stdout(completed.stdout)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertEqual(summary["terminal_reason"], "manual_handoff_required")
        self.assertEqual(summary["live_execution"], "manual")

    def test_from_run_dir_blocks_prompt_hash_mismatch_for_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_cmd = [
                *powershell_file_args(SCRIPT_PATH),
            ]
            dry = subprocess.run(
                [
                    *base_cmd,
                    "--preset",
                    "minimal",
                    "--goal",
                    "unit hash dry run",
                    "--out-dir",
                    "audits",
                    "--tag",
                    "unit-hash",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env(),
            )
            self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
            run_dir = next(Path(tmp).glob("audits/*unit-hash"))
            prompt = run_dir / "prompt.md"
            prompt.write_text(prompt.read_text(encoding="utf-8") + "\nchanged", encoding="utf-8")

            live = subprocess.run(
                [
                    *base_cmd,
                    "--from-run-dir",
                    str(run_dir.relative_to(tmp)),
                    "--call",
                    "--live-execution",
                    "auto",
                    "--allow-external-send",
                ],
                cwd=tmp,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env(),
            )
            self.assertEqual(live.returncode, 65, live.stderr + live.stdout)
            self.assertIn("hash mismatch", live.stdout)

    def test_report_includes_model_telemetry_and_structured_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            args = fable_audit.parse_args(["--goal", "report smoke", "--model", "fable", "--no-git", "--hide-cwd"])
            packet = {
                "created_at": "2026-07-02T00:00:00+00:00",
                "goal": "report smoke",
                "preset": "custom",
                "output_profile": "compact",
                "requested_model": "fable",
                "expected_primary_model": "claude-fable-5",
                "git": {"omitted": True},
                "included_files": [],
                "notes": "",
            }
            prompt = fable_audit.build_prompt(packet)
            stats = fable_audit.packet_stats(packet, prompt)
            preflight = {"ok": True, "issues": [], "warnings": [], "stats": stats}
            run_result = {
                "returncode": 0,
                "timed_out": False,
                "duration_sec": 1.23,
                "auditor_json": {
                    "verdict": "approve",
                    "confidence": "high",
                    "summary": "Looks good.",
                    "findings": [],
                    "missing_evidence": [],
                    "next_actions": ["Ship it."],
                    "cost_control_notes": ["No extra Fable call needed."],
                },
                "model_telemetry": fable_audit.summarize_model_usage(
                    {
                        "total_cost_usd": 0.245477,
                        "modelUsage": {
                            "claude-haiku-4-5-20251001": {
                                "inputTokens": 1,
                                "outputTokens": 1,
                                "costUSD": 0.0001,
                            },
                            "claude-fable-5": {
                                "inputTokens": 10,
                                "outputTokens": 20,
                                "costUSD": 0.245377,
                            },
                        },
                    },
                    "fable",
                ),
            }
            fable_audit.write_report(run_dir, packet, prompt, stats, preflight, run_result, args)
            report = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("Requested model | fable", report)
        self.assertIn("Actual primary model(s) | claude-fable-5", report)
        self.assertIn("Fallback status | none", report)
        self.assertIn("$0.245477", report)
        self.assertIn(stats["prompt_sha256"], report)
        self.assertIn("Looks good.", report)

    def test_budget_exceeded_summary_and_report_include_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            try:
                run_dir = cwd / ".ai" / "audits" / "partial"
                run_dir.mkdir(parents=True)
                args = fable_audit.parse_args(["--goal", "partial", "--model", "fable", "--no-git", "--hide-cwd"])
                packet = {
                    "created_at": "2026-07-02T00:00:00+00:00",
                    "goal": "partial",
                    "preset": "custom",
                    "audit_depth": args.audit_depth,
                    "output_profile": args.output_profile,
                    "requested_model": "fable",
                    "expected_primary_model": "claude-fable-5",
                    "git": {"omitted": True},
                    "included_files": [],
                    "notes": "",
                }
                prompt = fable_audit.build_prompt(packet)
                stats = fable_audit.packet_stats(packet, prompt)
                preflight = {"ok": True, "issues": [], "warnings": [], "stats": stats}
                run_result = {
                    "returncode": 1,
                    "timed_out": False,
                    "auditor_text": "partial reasoning before budget stop",
                    "claude_json": {"errors": ["Reached maximum budget ($0.25)"]},
                    "model_telemetry": fable_audit.summarize_model_usage(
                        {
                            "total_cost_usd": 0.25,
                            "modelUsage": {
                                "claude-fable-5": {
                                    "inputTokens": 100,
                                    "outputTokens": 4280,
                                    "costUSD": 0.25,
                                }
                            },
                        },
                        "fable",
                    ),
                }
                summary = fable_audit.finalize_run_artifacts(
                    cwd,
                    run_dir,
                    packet,
                    prompt,
                    stats,
                    preflight,
                    run_result,
                    args,
                    fable_audit.detect_terminal_reason(run_result, args, preflight),
                )
                report = (run_dir / "report.md").read_text(encoding="utf-8")
                global_index = fable_audit.GLOBAL_AUDITOR_DIR / "global-index.jsonl"
                self.assertEqual(summary["terminal_reason"], "max_budget")
                self.assertIn("budget_estimate", summary)
                self.assertIn("partial reasoning before budget stop", report)
                self.assertTrue(Path(summary["summary_path"]).is_file())
                self.assertTrue(Path(summary["partial_output_path"]).is_file())
                self.assertTrue(Path(summary["partial_output_json_path"]).is_file())
                self.assertTrue((cwd / ".ai" / "audits" / "latest-summary.json").is_file())
                self.assertTrue(global_index.is_file())
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global

    def test_timeout_authority_survives_global_index_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "timeout"
            run_dir.mkdir(parents=True)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            blocked_global = cwd / "blocked-global"
            blocked_global.write_text("not a directory", encoding="utf-8")
            fable_audit.GLOBAL_AUDITOR_DIR = blocked_global
            try:
                args = fable_audit.parse_args(
                    [
                        "--goal",
                        "timeout authority",
                        "--goal-id",
                        "timeout-authority",
                        "--call",
                        "--allow-external-send",
                    ]
                )
                packet = {
                    "created_at": "2026-07-28T00:00:00+00:00",
                    "goal": "timeout authority",
                    "goal_id": "timeout-authority",
                    "preset": "minimal",
                    "audit_kind": "review",
                    "git": {"omitted": True},
                    "included_files": [],
                }
                prompt = fable_audit.build_prompt(packet)
                stats = fable_audit.packet_stats(packet, prompt)
                preflight = {"ok": True, "issues": [], "warnings": [], "stats": stats}
                run_result = {
                    "returncode": 1,
                    "timed_out": True,
                    "cleanup_status": "forced_terminated",
                    "cleanup_failed": False,
                    "parse_error": "empty stdout",
                    "finalization_id": "timeout-finalization",
                    "model_telemetry": fable_audit.summarize_model_usage({}, args.model),
                }
                fable_audit.write_json(run_dir / "run.json", run_result)
                lease = fable_audit.acquire_active_run_marker(cwd, run_dir, packet, stats, args)
                self.assertTrue(lease["ok"])
                terminal_reason = fable_audit.release_active_run_marker(
                    lease,
                    run_dir,
                    "timeout",
                    run_result,
                )
                summary = fable_audit.finalize_run_artifacts(
                    cwd,
                    run_dir,
                    packet,
                    prompt,
                    stats,
                    preflight,
                    run_result,
                    args,
                    terminal_reason,
                )
                report = (run_dir / "report.md").read_text(encoding="utf-8")
                state = json.loads(
                    (run_dir / fable_audit.ACTIVE_RUN_STATE_FILE).read_text(encoding="utf-8")
                )
                index_status = json.loads(
                    (run_dir / "index-status.json").read_text(encoding="utf-8")
                )
                local_index_exists = (cwd / ".ai" / "audits" / "index.jsonl").is_file()
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global

        self.assertEqual(summary["terminal_reason"], "timeout")
        self.assertEqual(summary["execution_status"], "timed_out")
        self.assertEqual(summary["structured_output_status"], "missing")
        self.assertEqual(summary["cost_status"], "unknown")
        self.assertFalse(summary["structured_verdict_available"])
        self.assertEqual(summary["finalization_id"], "timeout-finalization")
        self.assertEqual(state["status"], "timed_out")
        self.assertEqual(state["terminal_reason"], "timeout")
        self.assertEqual(state["finalization_id"], summary["finalization_id"])
        self.assertEqual(index_status["global_index"], "failed")
        self.assertEqual(index_status["local_index"], "written")
        self.assertEqual(index_status["finalization_id"], summary["finalization_id"])
        self.assertTrue(any(item["component"] == "global_index" for item in summary["artifact_warnings"]))
        self.assertIn("| Terminal reason | timeout |", report)
        self.assertIn("| Execution status | timed_out |", report)
        self.assertIn("| Structured output | missing |", report)
        self.assertIn("| Cost status | unknown |", report)
        self.assertIn("`global_index`", report)
        self.assertTrue(local_index_exists)

    def test_success_authority_artifacts_share_terminal_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "success"
            run_dir.mkdir(parents=True)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            try:
                args = fable_audit.parse_args(["--goal", "success authority"])
                packet = {
                    "created_at": "2026-07-28T00:00:00+00:00",
                    "goal": "success authority",
                    "goal_id": "success-authority",
                    "preset": "minimal",
                    "audit_kind": "review",
                }
                prompt = fable_audit.build_prompt(packet)
                stats = fable_audit.packet_stats(packet, prompt)
                preflight = {"ok": True, "issues": [], "warnings": [], "stats": stats}
                run_result = {
                    "returncode": 0,
                    "timed_out": False,
                    "cleanup_status": "not_needed",
                    "cleanup_failed": False,
                    "finalization_id": "success-finalization",
                    "auditor_json": {
                        "verdict": "approve",
                        "confidence": "high",
                        "summary": "Approved.",
                        "findings": [],
                        "missing_evidence": [],
                        "next_actions": [],
                        "cost_control_notes": [],
                    },
                    "model_telemetry": {
                        "requested_model": "claude-opus-5",
                        "expected_primary_model": "claude-opus-5",
                        "fallback_status": "none",
                        "actual_primary_models": ["claude-opus-5"],
                        "actual_models": ["claude-opus-5"],
                        "total_cost_usd": 0.1,
                        "output_tokens": 100,
                        "model_usage_summary": [],
                    },
                }
                lease = fable_audit.acquire_active_run_marker(cwd, run_dir, packet, stats, args)
                terminal_reason = fable_audit.release_active_run_marker(
                    lease,
                    run_dir,
                    "completed",
                    run_result,
                )
                summary = fable_audit.finalize_run_artifacts(
                    cwd,
                    run_dir,
                    packet,
                    prompt,
                    stats,
                    preflight,
                    run_result,
                    args,
                    terminal_reason,
                )
                report = (run_dir / "report.md").read_text(encoding="utf-8")
                state = json.loads(
                    (run_dir / fable_audit.ACTIVE_RUN_STATE_FILE).read_text(encoding="utf-8")
                )
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global

        self.assertEqual(summary["execution_status"], "succeeded")
        self.assertEqual(summary["terminal_reason"], "completed")
        self.assertEqual(summary["structured_output_status"], "parsed")
        self.assertEqual(summary["cost_status"], "reported")
        self.assertTrue(summary["structured_verdict_available"])
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["finalization_id"], summary["finalization_id"])
        self.assertIn("| Verdict | approve |", report)
        self.assertIn("| Execution status | succeeded |", report)
        self.assertIn("| Structured output | parsed |", report)
        self.assertIn("| Cost status | reported |", report)
        self.assertIn(summary["finalization_id"], report)

    def test_local_index_write_failure_is_a_nonfatal_artifact_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "local-index-failure"
            run_dir.mkdir(parents=True)
            old_global = fable_audit.GLOBAL_AUDITOR_DIR
            fable_audit.GLOBAL_AUDITOR_DIR = cwd / "global"
            original_try_append = fable_audit.try_append_jsonl

            def fail_local_index(path: Path, item: dict, component: str):
                if component == "local_index":
                    return {
                        "component": component,
                        "path": str(path),
                        "error_type": "PermissionError",
                        "message": "local index denied",
                    }
                return original_try_append(path, item, component)

            try:
                args = fable_audit.parse_args(["--goal", "local index failure"])
                packet = {"goal": "local index failure", "goal_id": "local-index-failure"}
                prompt = fable_audit.build_prompt(packet)
                stats = fable_audit.packet_stats(packet, prompt)
                preflight = {"ok": True, "issues": [], "warnings": [], "stats": stats}
                with mock.patch.object(
                    fable_audit,
                    "try_append_jsonl",
                    side_effect=fail_local_index,
                ):
                    summary = fable_audit.finalize_run_artifacts(
                        cwd,
                        run_dir,
                        packet,
                        prompt,
                        stats,
                        preflight,
                        None,
                        args,
                        "manual_handoff_required",
                    )
                report = (run_dir / "report.md").read_text(encoding="utf-8")
                index_status = json.loads(
                    (run_dir / "index-status.json").read_text(encoding="utf-8")
                )
            finally:
                fable_audit.GLOBAL_AUDITOR_DIR = old_global

        self.assertEqual(summary["terminal_reason"], "manual_handoff_required")
        self.assertEqual(summary["execution_status"], "not_run")
        self.assertEqual(index_status["global_index"], "written")
        self.assertEqual(index_status["local_index"], "failed")
        self.assertTrue(any(item["component"] == "local_index" for item in summary["artifact_warnings"]))
        self.assertIn("`local_index`", report)

    def test_cleanup_failure_keeps_active_marker_and_blocks_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "cleanup-failure"
            run_dir.mkdir(parents=True)
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "cleanup failure",
                    "--goal-id",
                    "cleanup-failure",
                    "--call",
                    "--allow-external-send",
                    "--allow-repeat-packet",
                ]
            )
            packet = {"goal": "cleanup failure", "goal_id": "cleanup-failure"}
            stats = fable_audit.packet_stats(packet, fable_audit.build_prompt(packet))
            lease = fable_audit.acquire_active_run_marker(cwd, run_dir, packet, stats, args)
            self.assertTrue(lease["ok"])
            fable_audit.update_active_run_child_pid(lease, run_dir, os.getpid())
            run_result = {
                "returncode": 1,
                "timed_out": True,
                "finalization_id": "cleanup-finalization",
            }
            terminal_reason = fable_audit.release_active_run_marker(
                lease,
                run_dir,
                "timeout",
                run_result,
            )
            state = json.loads(
                (run_dir / fable_audit.ACTIVE_RUN_STATE_FILE).read_text(encoding="utf-8")
            )
            gate = fable_audit.live_history_gate(cwd, packet, stats, args)
            marker_exists = fable_audit.active_run_marker_dir(
                cwd,
                stats["packet_sha256"],
            ).is_dir()

        self.assertEqual(terminal_reason, "cleanup_failed")
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["process_status"], "running")
        self.assertEqual(state["terminal_reason"], "cleanup_failed")
        self.assertTrue(run_result["cleanup_failed"])
        self.assertTrue(marker_exists)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["terminal_reason"], "live_call_in_progress")

    def test_run_claude_timeout_preserves_partial_output_and_cleanup_status(self) -> None:
        class FakeProcess:
            pid = 999_999_998
            returncode = 1

            def __init__(self):
                self.communicate_calls = 0
                self.killed = False

            def communicate(self, input=None, timeout=None):
                self.communicate_calls += 1
                if self.communicate_calls == 1:
                    raise subprocess.TimeoutExpired(
                        cmd=["claude"],
                        timeout=timeout,
                        output="partial stdout",
                        stderr="partial stderr",
                    )
                raise subprocess.TimeoutExpired(
                    cmd=["claude"],
                    timeout=timeout,
                    output="partial stdout",
                    stderr="partial stderr",
                )

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.returncode = 1
                return self.returncode

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            args = fable_audit.parse_args(
                [
                    "--goal",
                    "timeout process",
                    "--timeout-sec",
                    "1",
                    "--call",
                    "--allow-external-send",
                ]
            )
            fake_process = FakeProcess()
            with (
                mock.patch.object(fable_audit.subprocess, "Popen", return_value=fake_process) as popen_mock,
                mock.patch.object(fable_audit, "terminate_tree"),
                mock.patch.object(fable_audit, "process_is_alive", return_value=False),
            ):
                result = fable_audit.run_claude(args, "prompt", run_dir)
            command = popen_mock.call_args.args[0]
            stdout = (run_dir / "claude_stdout.txt").read_text(encoding="utf-8")
            stderr = (run_dir / "claude_stderr.txt").read_text(encoding="utf-8")

        self.assertTrue(result["timed_out"])
        self.assertEqual(result["cleanup_status"], "forced_terminated")
        self.assertFalse(result["cleanup_failed"])
        self.assertEqual(stdout, "partial stdout")
        self.assertIn("partial stderr", stderr)
        self.assertIn("forced termination", stderr)
        self.assertTrue(fake_process.killed)
        self.assertEqual(command[command.index("--effort") + 1], "low")
        self.assertEqual(command[command.index("--max-turns") + 1], "4")
        system_prompt = command[command.index("--system-prompt") + 1]
        self.assertIn("read-only structured audit engine", system_prompt)
        self.assertIn("minimum sufficient completion", system_prompt)
        self.assertLess(len(system_prompt), 500)

    def test_structured_output_failure_flags_parse_error_and_errors(self) -> None:
        self.assertTrue(fable_audit.has_structured_output_failure({"parse_error": "bad json"}))
        self.assertTrue(fable_audit.has_structured_output_failure({"claude_json": {"errors": ["refused"]}}))
        self.assertTrue(fable_audit.has_structured_output_failure({"claude_json": {"result": "not json"}}))
        self.assertFalse(
            fable_audit.has_structured_output_failure(
                {
                    "claude_json": {},
                    "auditor_json": {
                        "verdict": "approve",
                    },
                }
            )
        )

    def test_terminal_reason_does_not_mark_policy_word_in_successful_output_as_blocked(self) -> None:
        args = fable_audit.parse_args(["--goal", "policy word", "--no-git", "--hide-cwd"])
        run_result = {
            "returncode": 0,
            "timed_out": False,
            "auditor_json": {
                "verdict": "approve",
                "confidence": "medium",
                "summary": "The project policy wording is acceptable.",
                "findings": [],
                "missing_evidence": [],
                "next_actions": [],
                "cost_control_notes": [],
            },
            "claude_json": {"result": "{\"summary\":\"project policy\"}"},
            "model_telemetry": {"fallback_status": "none"},
        }
        self.assertEqual(fable_audit.detect_terminal_reason(run_result, args, {"ok": True}), "completed")

    def test_terminal_reason_marks_sandbox_approval_rejection_as_external_review_blocked(self) -> None:
        args = fable_audit.parse_args(["--goal", "sandbox blocked", "--no-git", "--hide-cwd"])
        run_result = {
            "returncode": 1,
            "timed_out": False,
            "stderr_excerpt": "sandbox escalation approval rejected for external send",
            "claude_json": {},
        }
        self.assertEqual(
            fable_audit.detect_terminal_reason(run_result, args, {"ok": True}),
            "external_review_blocked",
        )

    def test_history_index_and_summary_reports_fallback_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            run_dir = cwd / ".ai" / "audits" / "run"
            run_dir.mkdir(parents=True)
            packet = {
                "created_at": "2026-07-02T00:00:00+00:00",
                "goal": "history smoke",
                "preset": "minimal",
                "requested_model": "fable",
                "expected_primary_model": "claude-fable-5",
            }
            stats = {"estimated_prompt_tokens": 123}
            run_result = {
                "auditor_json": {"verdict": "approve"},
                "model_telemetry": {
                    "requested_model": "fable",
                    "expected_primary_model": "claude-fable-5",
                    "fallback_status": "fallback",
                    "actual_models": ["claude-opus-4-8"],
                    "actual_primary_models": ["claude-opus-4-8"],
                    "total_cost_usd": 0.1,
                    "output_tokens": 42,
                },
            }
            fable_audit.append_history_index(cwd, run_dir, packet, stats, run_result)
            summary = fable_audit.summarize_history(cwd)
        self.assertIn("Fable requested runs: 1", summary)
        self.assertIn("Opus fallback count: 1", summary)
        self.assertIn("Opus fallback rate: 100.0%", summary)

    def test_history_summary_distinguishes_entries_unique_runs_and_live_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            result = fable_audit.history_summary_result(cwd)
            self.assertEqual(result["recorded_entries"], 0)
            self.assertEqual(result["unique_runs"], 0)
            self.assertEqual(result["live_attempts"], 0)
            self.assertIn("No audit history found", result["markdown"])
            index_path = cwd / ".ai" / "audits" / "index.jsonl"
            fable_audit.append_jsonl(
                index_path,
                {"run_dir": "same-run", "terminal_reason": "preflight_ok", "total_cost_usd": 0},
            )
            fable_audit.append_jsonl(
                index_path,
                {"run_dir": "same-run", "terminal_reason": "completed", "total_cost_usd": 0.25},
            )
            result = fable_audit.history_summary_result(cwd)
        self.assertEqual(result["recorded_entries"], 2)
        self.assertEqual(result["unique_runs"], 1)
        self.assertEqual(result["live_attempts"], 1)

    def test_mcp_history_summary_returns_structured_content_for_requested_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            fable_audit.append_jsonl(
                cwd / ".ai" / "audits" / "index.jsonl",
                {
                    "run_dir": ".ai/audits/run",
                    "requested_model": "claude-fable-5",
                    "expected_primary_model": "claude-fable-5",
                    "fallback_status": "none",
                    "total_cost_usd": 0.25,
                },
            )
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fable_audit_summarize_history",
                    "arguments": {"cwd": str(cwd)},
                },
            }
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input=json.dumps(request) + "\n",
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            response = json.loads(completed.stdout.splitlines()[-1])
            structured = response["result"]["structuredContent"]
        self.assertEqual(structured["terminal_reason"], "history_summary")
        self.assertEqual(structured["cwd"], str(cwd.resolve()))
        self.assertEqual(structured["recorded_runs"], 1)
        self.assertEqual(structured["recorded_entries"], 1)
        self.assertEqual(structured["unique_runs"], 1)
        self.assertEqual(structured["live_attempts"], 1)
        self.assertIn("Fable requested runs: 1", structured["markdown"])

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell UTF-8 coverage")
    def test_mcp_preserves_japanese_cwd_in_structured_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "日本語プロジェクト"
            cwd.mkdir()
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fable_audit_run",
                    "arguments": {
                        "goal": "日本語 cwd smoke",
                        "preset": "minimal",
                        "mode": "preflight",
                        "cwd": str(cwd),
                    },
                },
            }
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input=json.dumps(request, ensure_ascii=False) + "\n",
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            response = json.loads(completed.stdout.splitlines()[-1])
            structured = response["result"]["structuredContent"]
        self.assertEqual(structured["cwd"], str(cwd.resolve()))

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5 handoff coverage")
    def test_generated_handoff_requires_paid_fable_opt_in_then_reaches_budget_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "日本語プロジェクト"
            cwd.mkdir()
            env = test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")})
            prepared = subprocess.run(
                [
                    *powershell_file_args(SCRIPT_PATH),
                    "--auditor-profile",
                    "fable",
                    "--goal",
                    "日本語 handoff smoke",
                    "--audit-depth",
                    "max",
                    "--max-budget-usd",
                    "0.01",
                    "--no-git",
                    "--call",
                    "--emit-json-summary",
                    "--out-dir",
                    "audits",
                    "--tag",
                    "japanese-handoff",
                ],
                cwd=cwd,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=120,
            )
            self.assertEqual(prepared.returncode, 0, prepared.stderr + prepared.stdout)
            summary = json_summary_from_stdout(prepared.stdout)
            send_live = Path(summary["send_live_script"])
            clean_handoff_env = dict(env)
            clean_handoff_env.pop("FRONTIER_AUDITOR_PYTHON", None)
            clean_handoff_env.pop("FABLE_AUDITOR_PYTHON", None)
            clean_handoff_env["PATH"] = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
            executed = subprocess.run(
                powershell_file_args(send_live),
                cwd=cwd,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=clean_handoff_env,
                timeout=120,
            )
            opted_in = subprocess.run(
                [*powershell_file_args(send_live), "-AllowPaidFable"],
                cwd=cwd,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=120,
            )
        self.assertEqual(executed.returncode, 69, executed.stderr + executed.stdout)
        self.assertIn("paid-fable opt-in", (executed.stdout + executed.stderr).lower())
        self.assertEqual(opted_in.returncode, 68, opted_in.stderr + opted_in.stdout)
        self.assertNotIn("Push-Location", opted_in.stderr)
        self.assertNotIn("does not exist", opted_in.stderr.lower())
        self.assertIn("budget", (opted_in.stdout + opted_in.stderr).lower())

    def test_mcp_run_uses_cwd_for_relative_include_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / "evidence.txt").write_text("relative evidence", encoding="utf-8")
            env = test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")})
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fable_audit_run",
                    "arguments": {
                        "goal": "mcp cwd include",
                        "preset": "minimal",
                        "auditDepth": "quick",
                        "effort": "medium",
                        "maxTurns": 2,
                        "model": "fable",
                        "mode": "preflight",
                        "cwd": str(cwd),
                        "tag": "mcp-cwd-include",
                        "includeFile": ["evidence.txt"],
                    },
                },
            }
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            response = json.loads(completed.stdout.splitlines()[-1])
            structured = response["result"]["structuredContent"]
            packet = json.loads(Path(structured["packet_path"]).read_text(encoding="utf-8"))
        self.assertEqual(structured["terminal_reason"], "preflight_ok")
        self.assertEqual(structured["effort"], "medium")
        self.assertEqual(structured["max_turns"], 2)
        self.assertEqual(packet["included_files"][0]["path"], "evidence.txt")
        self.assertIn("relative evidence", packet["included_files"][0]["content"])

    def test_mcp_run_accepts_structured_conversation_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fable_audit_run",
                    "arguments": {
                        "goal": "mcp conversation",
                        "preset": "minimal",
                        "mode": "preflight",
                        "cwd": str(cwd),
                        "conversationHistory": [
                            {"role": "user", "content": "Build only what is required."},
                            {
                                "role": "assistant",
                                "content": "Long implementation discussion.",
                                "summary": "Proposed a focused implementation.",
                            },
                        ],
                    },
                },
            }
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            response = json.loads(completed.stdout.splitlines()[-1])
            structured = response["result"]["structuredContent"]
            packet = json.loads(Path(structured["packet_path"]).read_text(encoding="utf-8"))
        turns = packet["conversation_context"]["turns"]
        self.assertEqual(turns[0]["content"], "Build only what is required.")
        self.assertEqual(turns[1]["content"], "Proposed a focused implementation.")
        self.assertEqual(structured["auditor_profile"], "opus5")

    def test_mcp_forces_manual_live_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fable_audit_run",
                    "arguments": {
                        "goal": "mcp manual boundary",
                        "preset": "minimal",
                        "mode": "call",
                        "cwd": str(cwd),
                        "liveExecution": "auto",
                    },
                },
            }
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=test_env({"FABLE_AUDITOR_GLOBAL_DIR": str(cwd / "global")}),
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            response = json.loads(completed.stdout.splitlines()[-1])
            structured = response["result"]["structuredContent"]
        self.assertEqual(structured["terminal_reason"], "manual_handoff_required")
        self.assertEqual(structured["live_execution"], "manual")


if __name__ == "__main__":
    unittest.main()
