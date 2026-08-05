from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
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
            self.assertEqual(json.loads(run.stdout)["cost_usd"], "0")
            read = self.run_cli(cwd, "read", "--mission", "sample", "--directive")
            self.assertEqual(read.returncode, 0, read.stderr)
            result = json.loads(read.stdout)
            self.assertEqual(result["directive"]["directive_id"], "dir-0001")
            self.assertEqual(result["directive"]["request_ids"], ["req-0001"])
            self.assertEqual(result["state"]["seq"], 1)
            self.assertFalse(result["state"]["session"]["established"])
            self.assertFalse(list((target / "inbox").glob("req-*.json")))
            self.assertTrue(list((target / "archive").glob("req-*.json")))
            self.assertTrue((target / "runs" / "0001" / "report.md").exists())

    def test_invalid_mission_ids_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for value in ("../escape", "C:/escape", "bad/name"):
                result = self.run_cli(Path(tmp), "init", "--mission", value, "--goal", "x")
                self.assertNotEqual(result.returncode, 0, value)

    def test_force_reinitialization_fails_closed_without_mixing_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "force")
            self.run_cli(cwd, "request", "--mission", "force", "--progress", "old request", "--agent-self-assessment", "ok")
            before = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
            result = self.run_cli(cwd, "init", "--mission", "force", "--goal", "new goal", "--force")
            self.assertNotEqual(result.returncode, 0)
            after = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
            self.assertEqual(after, before)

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

    def test_invalid_cost_telemetry_preserves_state_request_and_reservation(self) -> None:
        for suffix, invalid_cost in (
            ("null", None), ("bool", True), ("negative", -1),
            ("nan", float("nan")), ("infinity", float("inf")), ("text", "bad"),
        ):
            with self.subTest(cost=suffix), tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                mission = f"invalid-cost-{suffix}"
                target = self._initialized(cwd, mission)
                self.run_cli(cwd, "request", "--mission", mission, "--progress", "x", "--agent-self-assessment", "ok")
                before = (target / "mission-state.json").read_bytes()
                directive = mission_mode.mock_directive([], "dir-0001", "goal")
                completed = subprocess.CompletedProcess(
                    ["claude"], 0,
                    stdout=json.dumps({"result": directive, "total_cost_usd": invalid_cost}), stderr="",
                )
                with mock.patch.object(mission_mode.subprocess, "run", return_value=completed):
                    result = mission_mode.run_once(self._run_args(mission), cwd)
                self.assertEqual(result["terminal_reason"], "invalid_cost_telemetry")
                self.assertEqual((target / "mission-state.json").read_bytes(), before)
                self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 1)
                self.assertFalse(list((target / "archive").glob("req-*.json")))
                ledger = mission_mode.load_cost_ledger(target)["runs"]["dir-0001"]
                self.assertFalse(ledger["finalized"])
                self.assertEqual(mission_mode.ledger_spend(target), mission_mode.Decimal("0.60"))

    def test_invalid_runtime_budget_and_ledger_fail_before_model_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "invalid-budget")
            self.run_cli(cwd, "request", "--mission", "invalid-budget", "--progress", "x", "--agent-self-assessment", "ok")
            before = (target / "mission-state.json").read_bytes()
            args = self._run_args("invalid-budget")
            args.max_budget_usd = "NaN"
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                with self.assertRaises(mission_mode.MissionError):
                    mission_mode.run_once(args, cwd)
            runner.assert_not_called()
            self.assertEqual((target / "mission-state.json").read_bytes(), before)
            self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 1)
            self.assertFalse((target / "cost-ledger.json").exists())

        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "invalid-ledger")
            self.run_cli(cwd, "request", "--mission", "invalid-ledger", "--progress", "x", "--agent-self-assessment", "ok")
            before = (target / "mission-state.json").read_bytes()
            mission_mode.atomic_json(target / "cost-ledger.json", {
                "schema_version": 1,
                "runs": {"prior": {"finalized": False, "reserved_budget_usd": "-1"}},
            })
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                with self.assertRaises(mission_mode.MissionError):
                    mission_mode.run_once(self._run_args("invalid-ledger"), cwd)
            runner.assert_not_called()
            self.assertEqual((target / "mission-state.json").read_bytes(), before)
            self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 1)

    def test_previous_paid_attempt_requires_explicit_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "retry")
            self.run_cli(cwd, "request", "--mission", "retry", "--progress", "x", "--agent-self-assessment", "ok")
            failed = subprocess.CompletedProcess(["claude"], 1, stdout="", stderr="network error")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=failed):
                first = mission_mode.run_once(self._run_args("retry"), cwd)
            self.assertEqual(first["terminal_reason"], "claude_error")
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                second = mission_mode.run_once(self._run_args("retry"), cwd)
            self.assertEqual(second["terminal_reason"], "previous_live_attempt_requires_reconciliation")
            runner.assert_not_called()
            retry_args = self._run_args("retry")
            retry_args.retry_failed = True
            directive = mission_mode.mock_directive([], "dir-0001", "x")
            succeeded = subprocess.CompletedProcess(
                ["claude"], 0,
                stdout=json.dumps({"result": json.dumps(directive), "total_cost_usd": 0.10}),
                stderr="",
            )
            with mock.patch.object(mission_mode.subprocess, "run", return_value=succeeded) as runner:
                retried = mission_mode.run_once(retry_args, cwd)
            self.assertTrue(retried["ok"])
            runner.assert_called_once()

    def test_session_loss_reseed_preserves_request_added_during_live_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "session-loss-request")
            self.run_cli(
                cwd, "request", "--mission", "session-loss-request", "--blocking",
                "--progress", "first", "--agent-self-assessment", "ok",
            )
            state = mission_mode.read_json(target / "mission-state.json")
            state["session"]["established"] = True
            mission_mode.atomic_json(target / "mission-state.json", state)
            mission_mode.atomic_json(target / "session.json", state["session"])
            before_session = dict(state["session"])
            added = {}

            def lose_session(command, **kwargs):
                request_args = argparse.Namespace(
                    mission="session-loss-request", kind="checkpoint", blocking=True, wait=0,
                    progress="second during live call", evidence_anchor=[], file_touched=[],
                    decision_question="", option=[], preferred_option="",
                    agent_self_assessment="on track", agent_name="codex", agent_model="",
                    budget_hint="quick", allow_duplicate=False,
                )
                added.update(mission_mode.request_mission(request_args, cwd))
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="session not found")

            with mock.patch.object(mission_mode.subprocess, "run", side_effect=lose_session):
                result = mission_mode.run_once(self._run_args("session-loss-request"), cwd)
            self.assertEqual(result["terminal_reason"], "session_lost_reseeded")
            latest = mission_mode.read_json(target / "mission-state.json")
            second = mission_mode.read_json(Path(added["request_path"]))
            self.assertEqual(latest["request_seq"], 2)
            self.assertEqual(latest["last_request_sha256"], second["content_sha256"])
            self.assertNotEqual(latest["session"]["id"], before_session["id"])
            self.assertEqual(latest["session"]["generation"], before_session["generation"] + 1)
            self.assertFalse(latest["session"]["established"])
            self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 2)

    def test_serve_parser_namespace_fails_closed_after_previous_paid_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "serve-retry")
            self.run_cli(
                cwd, "request", "--mission", "serve-retry", "--blocking",
                "--progress", "x", "--agent-self-assessment", "ok",
            )
            failed = subprocess.CompletedProcess(["claude"], 1, stdout="", stderr="network error")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=failed):
                first = mission_mode.run_once(self._run_args("serve-retry"), cwd)
            self.assertEqual(first["terminal_reason"], "claude_error")
            serve_args = mission_mode.build_parser().parse_args([
                "serve", "--mission", "serve-retry", "--max-cycles", "1",
            ])
            self.assertFalse(hasattr(serve_args, "retry_failed"))
            with mock.patch.object(mission_mode.subprocess, "run") as runner:
                second = mission_mode.run_once(serve_args, cwd)
            self.assertEqual(second["terminal_reason"], "previous_live_attempt_requires_reconciliation")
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
            note = self.run_cli(cwd, "note", "--mission", "ignored", "--text", "Continue with the mission.")
            self.assertEqual(note.returncode, 0, note.stderr)
            resumed = json.loads(note.stdout)
            self.assertTrue(resumed["mission_resumed"])
            state = mission_mode.read_json(target / "mission-state.json")
            self.assertEqual(state["status"], "active")
            self.assertEqual(state["open_questions"], [])
            pending = next((target / "inbox").glob("req-*.json"))
            self.assertTrue(mission_mode.read_json(pending)["blocking"])
            self.assertTrue(mission_mode.run_once(args, cwd)["ok"])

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
            with mission_mode.acquire_lock(target):
                with self.assertRaises(mission_mode.MissionError):
                    with mission_mode.acquire_lock(target):
                        pass

    def test_stale_serve_metadata_is_not_reported_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "stale-serve")
            mission_mode.atomic_json(target / "lock" / "serve.json", {
                "pid": os.getpid(), "started_at": mission_mode.utc_now(), "owner_token": "stale",
            })
            self.assertEqual(mission_mode.serve_status(target), (False, None))

    def test_serve_reports_run_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "serve-failure")
            args = self._run_args("serve-failure", mock_run=True)
            with mock.patch.object(
                mission_mode, "run_once",
                return_value={"ok": False, "terminal_reason": "mission_cost_limit"},
            ):
                result = mission_mode.serve(args, cwd)
            self.assertFalse(result["ok"])
            self.assertEqual(result["terminal_reason"], "mission_cost_limit")

    def test_os_file_lock_does_not_expire_while_owner_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.lock"
            with mission_mode.file_lock(path):
                old = time.time() - 120
                os.utime(path, (old, old))
                with self.assertRaises(mission_mode.MissionError):
                    with mission_mode.file_lock(path, timeout_sec=0.1):
                        pass
            with mission_mode.file_lock(path, timeout_sec=0.1):
                pass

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

    def test_commit_transaction_preserves_new_request_and_direct_note_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "commit-resume")
            snapshot = mission_mode.read_json(target / "mission-state.json")
            snapshot.update({
                "status": "paused", "open_questions": ["Continue?"], "seq": 1,
                "last_directive_id": "dir-0001", "last_directive_at": mission_mode.utc_now(),
            })
            mission_mode.atomic_json(target / "mission-state.json", snapshot)
            transaction_state = json.loads(json.dumps(snapshot))
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            directive["request_ids"] = ["req-prior"]
            transaction = {
                "schema_version": 1, "created_at": mission_mode.utc_now(), "state": transaction_state,
                "directive": directive, "out_name": "dir-0001-req-prior.json",
                "request_files": [], "journal_events": [],
            }

            note_args = argparse.Namespace(
                mission="commit-resume", kind="user_note", blocking=False, wait=0,
                progress="", text="Continue.", evidence_anchor=[], file_touched=[],
                decision_question="", option=[], preferred_option="", agent_self_assessment="",
                agent_name="user", agent_model="", budget_hint="quick", allow_duplicate=False,
            )
            note = mission_mode.request_mission(note_args, cwd, note=True)
            self.assertTrue(note["mission_resumed"])
            after_note = mission_mode.read_json(target / "mission-state.json")
            note_item = mission_mode.read_json(Path(note["request_path"]))

            mission_mode.finish_commit_transaction(target, transaction)
            final = mission_mode.read_json(target / "mission-state.json")
            self.assertEqual(final["request_seq"], after_note["request_seq"])
            self.assertEqual(final["last_request_sha256"], note_item["content_sha256"])
            self.assertEqual(final["status"], "active")
            self.assertEqual(final["open_questions"], [])
            self.assertEqual(final["resumed_at"], after_note["resumed_at"])

    def test_close_recovers_pending_commit_before_closing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "close-recover")
            self.run_cli(cwd, "request", "--mission", "close-recover", "--progress", "x", "--agent-self-assessment", "ok")
            request_file = next((target / "inbox").glob("req-*.json"))
            state = mission_mode.read_json(target / "mission-state.json")
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            directive["request_ids"] = ["req-0001"]
            state.update({"seq": 1, "last_directive_id": "dir-0001", "last_directive_at": mission_mode.utc_now()})
            mission_mode.atomic_json(target / "lock" / "commit-transaction.json", {
                "schema_version": 1, "created_at": mission_mode.utc_now(), "state": state,
                "directive": directive, "out_name": "dir-0001-req-0001.json",
                "request_files": [request_file.name], "journal_events": [],
            })
            result = mission_mode.close_mission(argparse.Namespace(mission="close-recover"), cwd)
            self.assertEqual(result["status"], "closed")
            self.assertEqual(mission_mode.read_json(target / "mission-state.json")["status"], "closed")
            self.assertEqual(mission_mode.run_once(self._run_args("close-recover", mock_run=True), cwd)["terminal_reason"], "mission_closed")

    def test_closing_rejects_requests_and_survives_pending_commit_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "closing")
            state = mission_mode.read_json(target / "mission-state.json")
            state.update({"status": "closing", "close_requested_at": mission_mode.utc_now(), "open_questions": []})
            mission_mode.atomic_json(target / "mission-state.json", state)
            request_args = argparse.Namespace(
                mission="closing", kind="checkpoint", blocking=False, wait=0,
                progress="must be rejected", evidence_anchor=[], file_touched=[],
                decision_question="", option=[], preferred_option="",
                agent_self_assessment="on track", agent_name="codex", agent_model="",
                budget_hint="quick", allow_duplicate=False,
            )
            with self.assertRaises(mission_mode.MissionError):
                mission_mode.request_mission(request_args, cwd)
            self.assertFalse(list((target / "inbox").glob("req-*.json")))

            transaction_state = dict(state)
            transaction_state["status"] = "active"
            transaction_state.update({"seq": 1, "last_directive_id": "dir-0001", "last_directive_at": mission_mode.utc_now()})
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            directive["request_ids"] = ["req-0001"]
            mission_mode.atomic_json(target / "lock" / "commit-transaction.json", {
                "schema_version": 1, "created_at": mission_mode.utc_now(), "state": transaction_state,
                "directive": directive, "out_name": "dir-0001-req-0001.json",
                "request_files": [], "journal_events": [],
            })
            mission_mode.recover_commit_transaction(target)
            recovered = mission_mode.read_json(target / "mission-state.json")
            self.assertEqual(recovered["status"], "closing")
            self.assertEqual(recovered["close_requested_at"], state["close_requested_at"])

    def test_close_waits_for_run_lock_without_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "close-wait")
            original = mission_mode.file_lock
            calls = []

            def tracking_lock(path, timeout_sec=10.0):
                calls.append((Path(path).name, timeout_sec))
                return original(path, timeout_sec=timeout_sec)

            with mock.patch.object(mission_mode, "file_lock", side_effect=tracking_lock):
                result = mission_mode.close_mission(argparse.Namespace(mission="close-wait"), cwd)
            self.assertEqual(result["status"], "closed")
            self.assertIn(("run-once.lock", None), calls)

    def test_daily_limit_scans_beyond_journal_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "daily")
            today = mission_mode.utc_now()[:10]
            rows = [{"ts": today + "T00:00:00Z", "type": "directive"}]
            rows.extend({"ts": today + "T00:00:01Z", "type": "note", "seq": index} for index in range(1001))
            mission_mode.atomic_text(target / "journal.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
            config = cwd / ".ai" / "frontier-auditor" / "config.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"mission": {"max_directives_per_day": 1}}), encoding="utf-8")
            self.run_cli(cwd, "request", "--mission", "daily", "--progress", "x", "--agent-self-assessment", "ok")
            result = mission_mode.run_once(self._run_args("daily", mock_run=True), cwd)
            self.assertEqual(result["terminal_reason"], "daily_directive_limit")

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

    def test_mock_does_not_establish_a_claude_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "mock-session")
            self.run_cli(cwd, "request", "--mission", "mock-session", "--progress", "x", "--agent-self-assessment", "ok")
            self.assertTrue(mission_mode.run_once(self._run_args("mock-session", mock_run=True), cwd)["ok"])
            state = mission_mode.read_json(target / "mission-state.json")
            self.assertFalse(state["session"]["established"])
            self.assertEqual(state["session"]["directives_since_reseed"], 0)
            schema = target / "schema.json"
            mission_mode.atomic_json(schema, mission_mode.DIRECTIVE_SCHEMA)
            command = mission_mode.claude_command(self._run_args("mock-session"), cwd, state, state["session"], "quick", schema)
            self.assertIn("--session-id", command)
            self.assertNotIn("--resume", command)

    def test_request_transaction_recovers_mid_commit_without_reusing_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "request-recovery")
            state_path = target / "mission-state.json"
            original = mission_mode.atomic_json
            failed = False

            def fail_state_once(path, value):
                nonlocal failed
                if Path(path) == state_path and (target / "lock" / "request-transaction.json").exists() and not failed:
                    failed = True
                    raise OSError("injected state write failure")
                return original(path, value)

            first_args = argparse.Namespace(
                mission="request-recovery", kind="checkpoint", blocking=False, wait=0,
                progress="first", evidence_anchor=[], file_touched=[], decision_question="",
                option=[], preferred_option="", agent_self_assessment="on track",
                agent_name="codex", agent_model="", budget_hint="quick", allow_duplicate=False,
            )
            with mock.patch.object(mission_mode, "atomic_json", side_effect=fail_state_once):
                with self.assertRaises(OSError):
                    mission_mode.request_mission(first_args, cwd)
            self.assertTrue((target / "lock" / "request-transaction.json").exists())
            self.assertEqual(len(list((target / "inbox").glob("req-*.json"))), 1)
            self.assertEqual(mission_mode.read_json(state_path)["request_seq"], 0)

            second_args = argparse.Namespace(**{**vars(first_args), "progress": "second"})
            second = mission_mode.request_mission(second_args, cwd)
            self.assertEqual(second["request_id"], "req-0002")
            requests = [mission_mode.read_json(path) for path in sorted((target / "inbox").glob("req-*.json"))]
            self.assertEqual([item["request_id"] for item in requests], ["req-0001", "req-0002"])
            self.assertEqual(mission_mode.read_json(state_path)["request_seq"], 2)
            self.assertFalse((target / "lock" / "request-transaction.json").exists())
            journal = [json.loads(line) for line in (target / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sum(item.get("type") == "request" for item in journal), 2)

    def test_mock_preserves_an_established_session_at_reseed_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "mock-preserve")
            state = mission_mode.read_json(target / "mission-state.json")
            state["session"].update({"established": True, "directives_since_reseed": 12, "estimated_tokens": 99})
            mission_mode.atomic_json(target / "mission-state.json", state)
            before = dict(state["session"])
            self.run_cli(cwd, "request", "--mission", "mock-preserve", "--progress", "x", "--agent-self-assessment", "ok")
            self.assertTrue(mission_mode.run_once(self._run_args("mock-preserve", mock_run=True), cwd)["ok"])
            self.assertEqual(mission_mode.read_json(target / "mission-state.json")["session"], before)

    def test_live_success_establishes_session_and_finalizes_budget_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "live-session")
            self.run_cli(cwd, "request", "--mission", "live-session", "--progress", "x", "--agent-self-assessment", "ok")
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            envelope = json.dumps({
                "result": directive, "total_cost_usd": "0.12",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            })
            completed = subprocess.CompletedProcess(["claude"], 0, stdout=envelope, stderr="")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=completed) as runner:
                result = mission_mode.run_once(self._run_args("live-session"), cwd)
            self.assertTrue(result["ok"])
            command = runner.call_args.args[0]
            self.assertIn("--permission-mode", command)
            self.assertIn("plan", command)
            self.assertIn("Read,Grep,Glob", command)
            state = mission_mode.read_json(target / "mission-state.json")
            self.assertTrue(state["session"]["established"])
            self.assertEqual(state["session"]["directives_since_reseed"], 1)
            self.assertEqual(state["cost"]["usd_spent"], "0.12")
            ledger = mission_mode.load_cost_ledger(target)["runs"]["dir-0001"]
            self.assertTrue(ledger["finalized"])
            self.assertEqual(ledger["actual_cost_usd"], "0.12")
            self.assertFalse((target / "lock" / "commit-transaction.json").exists())
            self.run_cli(
                cwd, "request", "--mission", "live-session", "--blocking",
                "--progress", "next", "--agent-self-assessment", "ok",
            )
            second_directive = mission_mode.mock_directive([], "dir-0002", "goal")
            second = subprocess.CompletedProcess(
                ["claude"], 0,
                stdout=json.dumps({"result": second_directive, "total_cost_usd": "0.10"}), stderr="",
            )
            with mock.patch.object(mission_mode.subprocess, "run", return_value=second) as second_runner:
                self.assertTrue(mission_mode.run_once(self._run_args("live-session"), cwd)["ok"])
            self.assertIn("--resume", second_runner.call_args.args[0])

    def test_success_without_cost_telemetry_keeps_reserved_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "unknown-cost")
            self.run_cli(cwd, "request", "--mission", "unknown-cost", "--progress", "x", "--agent-self-assessment", "ok")
            directive = mission_mode.mock_directive([], "dir-0001", "goal")
            completed = subprocess.CompletedProcess(["claude"], 0, stdout=json.dumps({"result": directive}), stderr="")
            with mock.patch.object(mission_mode.subprocess, "run", return_value=completed):
                result = mission_mode.run_once(self._run_args("unknown-cost"), cwd)
            self.assertTrue(result["ok"])
            ledger = mission_mode.load_cost_ledger(target)["runs"]["dir-0001"]
            self.assertFalse(ledger["finalized"])
            self.assertEqual(mission_mode.ledger_spend(target), mission_mode.Decimal("0.60"))
            self.assertEqual(mission_mode.read_json(target / "mission-state.json")["cost"]["usd_spent"], "0.60")

    def test_live_timeout_preserves_request_state_and_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "timeout")
            self.run_cli(cwd, "request", "--mission", "timeout", "--progress", "x", "--agent-self-assessment", "ok")
            before = (target / "mission-state.json").read_bytes()
            timeout = subprocess.TimeoutExpired(["claude"], 1, output="", stderr="timed out")
            with mock.patch.object(mission_mode.subprocess, "run", side_effect=timeout):
                result = mission_mode.run_once(self._run_args("timeout"), cwd)
            self.assertEqual(result["terminal_reason"], "timeout")
            self.assertEqual((target / "mission-state.json").read_bytes(), before)
            self.assertTrue(list((target / "inbox").glob("req-*.json")))
            self.assertFalse(list((target / "archive").glob("req-*.json")))
            self.assertFalse(mission_mode.read_json(target / "mission-state.json")["session"]["established"])

    def test_talk_is_charter_scoped_and_restores_invalid_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "talk")
            charter = target / "charter.md"
            original = charter.read_text(encoding="utf-8-sig")
            captured = {}

            def invalid_talk(command, cwd=None):
                captured["command"] = command
                charter.write_text("invalid", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            args = argparse.Namespace(mission="talk", claude_bin="claude", brief=False, allow_repo_write=False)
            with mock.patch.object(mission_mode, "serve_status", return_value=(False, None)):
                with mock.patch.object(mission_mode.subprocess, "run", side_effect=invalid_talk):
                    with self.assertRaises(mission_mode.MissionError):
                        mission_mode.talk(args, cwd)
            self.assertEqual(charter.read_text(encoding="utf-8-sig"), original)
            joined = " ".join(captured["command"])
            self.assertIn(f"Edit({str(charter.resolve()).replace(chr(92), '/')})", joined)
            self.assertNotIn(str(target.resolve()).replace("\\", "/") + "/**", joined)
            self.assertIn("Write,Bash,NotebookEdit", joined)
            self.assertIn("--tools Read,Grep,Glob,Edit", joined)
            self.assertIn("--safe-mode", joined)

    def test_failed_talk_restores_charter_and_reseeds_fresh_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "talk-failed")
            charter = target / "charter.md"
            original = charter.read_text(encoding="utf-8-sig")
            before = mission_mode.read_json(target / "mission-state.json")["session"]

            def failed_talk(command, cwd=None):
                charter.write_text(original + "\nchanged", encoding="utf-8")
                return subprocess.CompletedProcess(command, 1)

            args = argparse.Namespace(mission="talk-failed", claude_bin="claude", brief=False, allow_repo_write=False)
            with mock.patch.object(mission_mode, "serve_status", return_value=(False, None)):
                with mock.patch.object(mission_mode.subprocess, "run", side_effect=failed_talk):
                    result = mission_mode.talk(args, cwd)
            self.assertFalse(result["ok"])
            self.assertEqual(charter.read_text(encoding="utf-8-sig"), original)
            after = mission_mode.read_json(target / "mission-state.json")["session"]
            self.assertNotEqual(after["id"], before["id"])
            self.assertEqual(after["generation"], before["generation"] + 1)
            self.assertFalse(after["established"])

    def test_talk_preserves_request_state_added_while_subprocess_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "talk-race")
            started = threading.Event()
            release = threading.Event()

            def blocked_talk(command, cwd=None):
                started.set()
                self.assertTrue(release.wait(timeout=5))
                return subprocess.CompletedProcess(command, 0)

            talk_args = argparse.Namespace(mission="talk-race", claude_bin="claude", brief=False, allow_repo_write=False)
            request_args = argparse.Namespace(
                mission="talk-race", kind="checkpoint", blocking=False, wait=0,
                progress="arrived during talk", evidence_anchor=[], file_touched=[],
                decision_question="", option=[], preferred_option="",
                agent_self_assessment="on track", agent_name="codex", agent_model="",
                budget_hint="quick", allow_duplicate=False,
            )
            with mock.patch.object(mission_mode, "serve_status", return_value=(False, None)):
                with mock.patch.object(mission_mode.subprocess, "run", side_effect=blocked_talk):
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(mission_mode.talk, talk_args, cwd)
                        self.assertTrue(started.wait(timeout=3))
                        request = mission_mode.request_mission(request_args, cwd)
                        release.set()
                        talk_result = future.result(timeout=5)
            self.assertTrue(talk_result["ok"])
            state = mission_mode.read_json(target / "mission-state.json")
            pending = mission_mode.read_json(Path(request["request_path"]))
            self.assertEqual(state["request_seq"], 1)
            self.assertEqual(state["last_request_sha256"], pending["content_sha256"])
            self.assertTrue(state["session"]["established"])
            self.assertEqual(pending["request_id"], "req-0001")

    def test_talk_rejects_closed_mission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            self._initialized(cwd, "talk-closed")
            mission_mode.close_mission(argparse.Namespace(mission="talk-closed"), cwd)
            args = argparse.Namespace(mission="talk-closed", claude_bin="claude", brief=False, allow_repo_write=False)
            with mock.patch.object(mission_mode, "serve_status", return_value=(False, None)):
                with mock.patch.object(mission_mode.subprocess, "run") as runner:
                    with self.assertRaises(mission_mode.MissionError):
                        mission_mode.talk(args, cwd)
            runner.assert_not_called()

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
            env["CLAUDE_BIN"] = "definitely-not-a-real-claude-binary"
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
            self.assertNotIn("frontier_audit_mission_note", names)
            request_tool = next(tool for tool in responses[1]["result"]["tools"] if tool["name"] == "frontier_audit_mission_request")
            self.assertNotIn("user_note", request_tool["inputSchema"]["properties"]["kind"]["enum"])
            self.assertEqual(responses[2]["result"]["structuredContent"]["mission_id"], "mcp")
            self.assertEqual(responses[3]["result"]["structuredContent"]["reason"], "no_directive_yet")
            request = {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "frontier_audit_mission_request", "arguments": {
                    "cwd": str(cwd), "mission": "mcp", "kind": "checkpoint",
                    "progress": "model-free request", "agentSelfAssessment": "on track",
                }},
            }
            request_completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")], input=json.dumps(request) + "\n",
                text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, timeout=30,
            )
            self.assertEqual(request_completed.returncode, 0, request_completed.stderr)
            request_response = json.loads(request_completed.stdout.strip())
            self.assertEqual(request_response["result"]["structuredContent"]["request_id"], "req-0001")
            self.assertEqual(self.run_cli(cwd, "run-once", "--mission", "mcp", "--mock").returncode, 0)
            read_request = {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "frontier_audit_mission_read", "arguments": {
                    "cwd": str(cwd), "mission": "mcp", "directive": True,
                }},
            }
            read_completed = subprocess.run(
                ["node", str(ROOT / "mcp-server.js")], input=json.dumps(read_request) + "\n",
                text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, timeout=30,
            )
            self.assertEqual(read_completed.returncode, 0, read_completed.stderr)
            read_response = json.loads(read_completed.stdout.strip())
            self.assertEqual(read_response["result"]["structuredContent"]["directive"]["directive_id"], "dir-0001")

    def test_mcp_wait_timeout_is_longer_than_requested_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "mcp-wait")
            mission_mode.atomic_json(target / "lock" / "serve.json", {
                "pid": os.getpid(), "started_at": mission_mode.utc_now(), "owner_token": "test",
            })
            env = os.environ.copy()
            env["FRONTIER_AUDITOR_PYTHON"] = sys.executable
            request = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "frontier_audit_mission_request", "arguments": {
                    "cwd": str(cwd), "mission": "mcp-wait", "progress": "wait",
                    "agentSelfAssessment": "on track", "waitSeconds": 1, "timeoutMs": 1000,
                }},
            }
            with mission_mode.acquire_lock(target):
                completed = subprocess.run(
                    ["node", str(ROOT / "mcp-server.js")], input=json.dumps(request) + "\n",
                    text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=env, timeout=10,
                )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            response = json.loads(completed.stdout.strip())
            self.assertEqual(response["result"]["structuredContent"]["wait_status"], "timeout")

    def test_wait_returns_directive_when_watcher_is_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            target = self._initialized(cwd, "wait-ready")
            mission_mode.atomic_json(target / "lock" / "serve.json", {
                "pid": os.getpid(), "started_at": mission_mode.utc_now(), "owner_token": "test",
            })
            args = argparse.Namespace(
                mission="wait-ready", kind="checkpoint", blocking=True, wait=5,
                progress="wait for directive", evidence_anchor=[], file_touched=[],
                decision_question="", option=[], preferred_option="",
                agent_self_assessment="on track", agent_name="codex", agent_model="",
                budget_hint="quick", allow_duplicate=False,
            )
            with mission_mode.acquire_lock(target):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(mission_mode.request_mission, args, cwd)
                    deadline = time.monotonic() + 3
                    while not list((target / "inbox").glob("req-*.json")) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    directive = mission_mode.mock_directive([], "dir-0001", "x")
                    directive["request_ids"] = ["req-0001"]
                    mission_mode.atomic_json(target / "outbox" / "dir-0001.json", directive)
                    result = future.result(timeout=6)
            self.assertEqual(result["wait_status"], "directive_ready")
            self.assertEqual(result["directive"]["directive_id"], "dir-0001")

    def _initialized(self, cwd: Path, mission: str) -> Path:
        result = self.run_cli(cwd, "init", "--mission", mission, "--goal", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        return cwd / ".ai" / "frontier-auditor" / "mission" / mission

    def _run_args(self, mission: str, mock_run: bool = False) -> argparse.Namespace:
        return argparse.Namespace(
            mission=mission, mock=mock_run, audit_depth="quick", auditor_profile="supervisor",
            model=None, effort=None, max_turns=None, max_budget_usd=None, timeout_sec=None,
            claude_bin="claude", allow_paid_fable=False, retry_failed=False, interval=1, max_cycles=1,
        )


if __name__ == "__main__":
    unittest.main()
