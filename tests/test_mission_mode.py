from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mission_mode  # noqa: E402


class MissionModeTests(unittest.TestCase):
    def run_cli(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "frontier_audit.py"), "mission", *args],
            cwd=cwd,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def test_init_request_mock_read_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            init = self.run_cli(cwd, "init", "--mission", "sample", "--goal", "Keep the user's exact goal")
            self.assertEqual(init.returncode, 0, init.stderr)
            target = cwd / ".ai" / "frontier-auditor" / "mission" / "sample"
            for name in ("charter.md", "mission-state.json", "journal.jsonl", "session.json", "mission-serve.ps1", "mission-talk.ps1"):
                self.assertTrue((target / name).exists(), name)
            serve_script = (target / "mission-serve.ps1").read_text(encoding="utf-8-sig")
            self.assertIn(str((ROOT / "fable_audit.py").resolve()).replace("'", "''"), serve_script)
            self.assertIn("mission serve", serve_script)
            self.assertIn("--auditor-profile supervisor --audit-depth standard", serve_script)
            self.assertIn("Keep the user's exact goal", (target / "charter.md").read_text(encoding="utf-8-sig"))
            request = self.run_cli(
                cwd, "request", "--mission", "sample", "--kind", "checkpoint",
                "--progress", "Implemented the minimum path", "--agent-self-assessment", "on track",
            )
            self.assertEqual(request.returncode, 0, request.stderr)
            run = self.run_cli(cwd, "run-once", "--mission", "sample", "--mock")
            self.assertEqual(run.returncode, 0, run.stderr)
            read = self.run_cli(cwd, "read", "--mission", "sample", "--directive")
            self.assertEqual(read.returncode, 0, read.stderr)
            result = json.loads(read.stdout)
            self.assertEqual(result["directive"]["directive_id"], "dir-0001")
            self.assertEqual(result["directive"]["request_ids"], ["req-0001"])
            self.assertEqual(result["state"]["seq"], 1)
            self.assertFalse(list((target / "inbox").glob("req-*.json")))
            self.assertTrue(list((target / "archive").glob("req-*.json")))
            self.assertTrue((target / "runs" / "0001" / "report.md").exists())

    def test_invalid_mission_ids_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for value in ("../escape", "C:/escape", "bad/name"):
                result = self.run_cli(Path(tmp), "init", "--mission", value, "--goal", "x")
                self.assertNotEqual(result.returncode, 0, value)

    def test_wait_returns_immediately_when_serve_is_not_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self.assertEqual(self.run_cli(cwd, "init", "--mission", "wait", "--goal", "x").returncode, 0)
            result = self.run_cli(
                cwd, "request", "--mission", "wait", "--progress", "x",
                "--agent-self-assessment", "on track", "--wait", "30",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["wait_status"], "serve_not_running")

    def test_concurrent_requests_receive_unique_sequences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "concurrent")

            def submit(index: int):
                args = argparse.Namespace(
                    mission="concurrent", kind="checkpoint", blocking=False, wait=0,
                    progress=f"parallel request {index}", evidence_anchor=[], file_touched=[],
                    decision_question="", option=[], preferred_option="",
                    agent_self_assessment="on track", agent_name="codex", agent_model="",
                    budget_hint="quick", allow_duplicate=False,
                )
                return mission_mode.request_mission(args, cwd)

            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(submit, range(5)))
            self.assertEqual(len({item["request_id"] for item in results}), 5)
            self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 5)
            self.assertEqual(mission_mode.read_json(target / "mission-state.json")["request_seq"], 5)

    def test_invalid_directive_does_not_mutate_mission_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "atomic")
            self.run_cli(cwd, "request", "--mission", "atomic", "--progress", "x", "--agent-self-assessment", "ok")
            before = (target / "mission-state.json").read_bytes()
            bad = {"directive_id": "dir-0001"}
            with self.assertRaises(mission_mode.MissionError):
                mission_mode.validate_directive(bad, "dir-0001")
            self.assertEqual((target / "mission-state.json").read_bytes(), before)
            self.assertFalse(list((target / "outbox").iterdir()))

    def test_malformed_live_output_keeps_request_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "malformed")
            self.run_cli(cwd, "request", "--mission", "malformed", "--progress", "x", "--agent-self-assessment", "ok")
            before = (target / "mission-state.json").read_bytes()
            args = self._run_args("malformed")
            completed = subprocess.CompletedProcess(["claude"], 0, stdout='{"result":"not-json"}', stderr="")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=completed):
                result = mission_mode.run_once(args, cwd)
            self.assertEqual(result["terminal_reason"], "invalid_structured_output")
            self.assertEqual((target / "mission-state.json").read_bytes(), before)
            self.assertTrue(list((target / "inbox").glob("req-*.json")))
            self.assertFalse(list((target / "outbox").iterdir()))

    def test_unknown_failed_call_reserves_budget_and_blocks_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "budget")
            config = cwd / ".ai" / "frontier-auditor" / "config.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"mission": {"max_mission_cost_usd": "0.60"}}), encoding="utf-8")
            self.run_cli(cwd, "request", "--mission", "budget", "--progress", "x", "--agent-self-assessment", "ok")
            args = self._run_args("budget")
            malformed = subprocess.CompletedProcess(["claude"], 0, stdout="not-json", stderr="")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=malformed):
                first = mission_mode.run_once(args, cwd)
            self.assertEqual(first["terminal_reason"], "invalid_structured_output")
            self.assertEqual(mission_mode.ledger_spend(target), mission_mode.Decimal("0.60"))
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                second = mission_mode.run_once(args, cwd)
            self.assertEqual(second["terminal_reason"], "mission_cost_limit")
            runner.assert_not_called()

    def test_two_ignored_directives_pause_for_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "ignored")
            args = self._run_args("ignored", mock_run=True)
            original = mission_mode.mock_directive

            def ignored_directive(requests, directive_id, charter):
                value = original(requests, directive_id, charter)
                value["directive_compliance"] = {"assessment": "ignored", "ignored_items": ["previous do_now"]}
                return value

            with mock.patch.object(mission_mode, "mock_directive", side_effect=ignored_directive):
                for seq in (1, 2):
                    request_args = argparse.Namespace(
                        mission="ignored", kind="checkpoint", blocking=True, wait=0,
                        progress=f"request {seq}", evidence_anchor=[], file_touched=[],
                        decision_question="", option=[], preferred_option="",
                        agent_self_assessment="ignored previous directive", agent_name="codex",
                        agent_model="", budget_hint="quick", allow_duplicate=False,
                    )
                    mission_mode.request_mission(request_args, cwd)
                    result = mission_mode.run_once(args, cwd)
                    self.assertTrue(result["ok"])
            state = mission_mode.read_json(target / "mission-state.json")
            self.assertEqual(state["status"], "paused")
            self.assertEqual(state["ignored_streak"], 2)
            self.assertTrue(result["directive"]["ask_user"]["required"])

    def test_serve_rejects_paid_fable_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "serve-fable")
            args = self._run_args("serve-fable", mock_run=True)
            args.auditor_profile = "fable"
            with self.assertRaises(mission_mode.MissionError):
                mission_mode.serve(args, cwd)

    def test_serve_lock_is_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "exclusive")
            lock = mission_mode.acquire_lock(target)
            try:
                with self.assertRaises(mission_mode.MissionError):
                    mission_mode.acquire_lock(target)
            finally:
                lock.unlink(missing_ok=True)

    def test_run_once_lock_prevents_duplicate_paid_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "run-lock")
            self.run_cli(cwd, "request", "--mission", "run-lock", "--progress", "x", "--agent-self-assessment", "ok")
            with mission_mode.file_lock(target / "lock" / "run-once.lock"):
                with self.assertRaises(mission_mode.MissionError):
                    mission_mode.run_once(self._run_args("run-lock", mock_run=True), cwd)

    def test_pending_commit_is_recovered_without_another_model_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "recover")
            self.run_cli(cwd, "request", "--mission", "recover", "--progress", "x", "--agent-self-assessment", "ok")
            request_file = next((target / "inbox").glob("req-*.json"))
            state = mission_mode.read_json(target / "mission-state.json")
            state.update({"seq": 1, "last_directive_id": "dir-0001", "last_directive_at": mission_mode.utc_now()})
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            directive["request_ids"] = ["req-0001"]
            transaction = {
                "schema_version": 1, "created_at": mission_mode.utc_now(), "state": state,
                "directive": directive, "out_name": "dir-0001-req-0001.json",
                "request_files": [request_file.name], "journal_events": [],
            }
            mission_mode.atomic_json(target / "lock" / "commit-transaction.json", transaction)
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                result = mission_mode.run_once(self._run_args("recover"), cwd)
            self.assertEqual(result["terminal_reason"], "recovered_pending_commit")
            runner.assert_not_called()
            self.assertTrue((target / "outbox" / "dir-0001-req-0001.json").exists())
            self.assertTrue((target / "archive" / request_file.name).exists())

    def test_batched_directive_lookup_matches_every_request_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "batch")
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            directive["request_ids"] = ["req-0001", "req-0002"]
            mission_mode.atomic_json(target / "outbox" / "dir-0001-req-0001.json", directive)
            self.assertEqual(mission_mode.directive_for_request(target, "req-0002")["directive_id"], "dir-0001")

    def test_supervisor_command_is_read_only_and_session_persistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "command")
            state = mission_mode.read_json(target / "mission-state.json")
            schema = target / "schema.json"
            mission_mode.atomic_json(schema, mission_mode.DIRECTIVE_SCHEMA)
            args = argparse.Namespace(
                auditor_profile="supervisor", model=None, effort=None, max_turns=None,
                max_budget_usd=None, allow_paid_fable=False, claude_bin="claude",
            )
            command = mission_mode.claude_command(args, cwd, state, state["session"], "quick", schema)
            joined = " ".join(command)
            self.assertIn("--permission-mode plan", joined)
            self.assertIn("--tools Read,Grep,Glob", joined)
            self.assertIn("--disallowedTools Write,Edit,Bash,NotebookEdit", joined)
            self.assertIn("--session-id", command)
            state["session"]["established"] = True
            resumed = mission_mode.claude_command(args, cwd, state, state["session"], "quick", schema)
            self.assertIn("--resume", resumed)
            self.assertNotIn("--no-session-persistence", resumed)

    def test_paid_fable_requires_per_run_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "paid")
            state = mission_mode.read_json(target / "mission-state.json")
            schema = target / "schema.json"
            mission_mode.atomic_json(schema, mission_mode.DIRECTIVE_SCHEMA)
            args = argparse.Namespace(
                auditor_profile="supervisor", model="claude-fable-5", effort=None,
                max_turns=None, max_budget_usd=None, allow_paid_fable=False, claude_bin="claude",
            )
            with self.assertRaises(mission_mode.MissionError):
                mission_mode.claude_command(args, cwd, state, state["session"], "quick", schema)

    def test_schema_uses_host_independent_agent_fields(self) -> None:
        properties = mission_mode.REQUEST_SCHEMA["properties"]
        self.assertIn("agent_self_assessment", properties)
        self.assertIn("agent", properties)
        self.assertNotIn("codex_self_assessment", properties)
        self.assertEqual(mission_mode.DIRECTIVE_SCHEMA["properties"]["do_now"]["maxItems"], 3)
        self.assertEqual(mission_mode.DIRECTIVE_SCHEMA["properties"]["stop_doing"]["maxItems"], 3)
        invalid = mission_mode.mock_directive([], "dir-0001", "goal")
        invalid["ask_user"] = {"required": "false", "question": ""}
        with self.assertRaises(mission_mode.MissionError):
            mission_mode.validate_directive(invalid, "dir-0001")

    def test_mcp_exposes_four_model_free_mission_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "mcp")
            env = os.environ.copy()
            env["FRONTIER_AUDITOR_PYTHON"] = sys.executable
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "frontier_audit_mission_status", "arguments": {"cwd": str(cwd), "mission": "mcp"}},
                },
                {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "frontier_audit_mission_should_check", "arguments": {"cwd": str(cwd), "mission": "mcp"}},
                },
            ]
            completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            responses = {item["id"]: item for item in map(json.loads, completed.stdout.splitlines())}
            names = {tool["name"] for tool in responses[1]["result"]["tools"]}
            self.assertTrue({
                "frontier_audit_mission_request", "frontier_audit_mission_status",
                "frontier_audit_mission_read", "frontier_audit_mission_should_check",
            }.issubset(names))
            self.assertEqual(responses[2]["result"]["structuredContent"]["mission_id"], "mcp")
            self.assertEqual(responses[3]["result"]["structuredContent"]["reason"], "no_directive_yet")

    def _initialized(self, cwd: Path, mission: str) -> Path:
        result = self.run_cli(cwd, "init", "--mission", mission, "--goal", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        return cwd / ".ai" / "frontier-auditor" / "mission" / mission

    def _run_args(self, mission: str, mock_run: bool = False) -> argparse.Namespace:
        return argparse.Namespace(
            mission=mission, mock=mock_run, audit_depth="quick", auditor_profile="supervisor",
            model=None, effort=None, max_turns=None, max_budget_usd=None, timeout_sec=None,
            claude_bin="claude", allow_paid_fable=False, interval=1, max_cycles=1,
        )


if __name__ == "__main__":
    unittest.main()
