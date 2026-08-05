#!/usr/bin/env python3
"""Persistent, read-only mission supervision for Frontier Audit Bridge."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
MISSION_KINDS = ("plan", "checkpoint", "decision", "drift_check", "closeout", "user_note")
DEPTHS = ("quick", "standard", "deep")
ALIGNMENTS = ("on_track", "drifting", "off_charter")
GOAL_STATES = ("not_met", "met", "blocked")
MISSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MISSION_CONFIG_DEFAULTS = {
    "min_interval_sec": 600,
    "max_directives_per_day": 24,
    "max_mission_cost_usd": "20.00",
    "session_reseed_every": 12,
    "batch_non_blocking": True,
    "session_token_reseed_threshold": 120000,
}
SUPERVISOR_DEPTHS = {
    "quick": {"budget": "0.60", "effort": "low", "turns": 8, "timeout": 240},
    "standard": {"budget": "1.20", "effort": "medium", "turns": 12, "timeout": 360},
    "deep": {"budget": "3.00", "effort": "high", "turns": 20, "timeout": 600},
}

REQUEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Frontier Audit Mission Request",
    "type": "object",
    "required": [
        "schema_version", "request_id", "mission_id", "created_at", "kind", "blocking",
        "progress", "evidence_anchors", "files_touched", "agent_self_assessment", "budget_hint",
    ],
    "properties": {
        "schema_version": {"const": 1},
        "request_id": {"type": "string"},
        "mission_id": {"type": "string"},
        "created_at": {"type": "string"},
        "kind": {"enum": list(MISSION_KINDS)},
        "blocking": {"type": "boolean"},
        "since_directive": {"type": ["string", "null"]},
        "progress": {"type": "string", "maxLength": 1500},
        "evidence_anchors": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "files_touched": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
        "decision_question": {"type": "string"},
        "options": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
        "preferred_option": {"type": "string"},
        "agent_self_assessment": {"type": "string", "maxLength": 800},
        "agent": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "model": {"type": "string"}},
            "additionalProperties": False,
        },
        "budget_hint": {"enum": list(DEPTHS)},
        "previous_directive": {"type": ["object", "null"]},
        "content_sha256": {"type": "string"},
    },
    "additionalProperties": False,
}

DIRECTIVE_SCHEMA: dict[str, Any] = {
    "title": "Frontier Audit Mission Directive",
    "type": "object",
    "required": [
        "directive_id", "charter_restatement", "alignment", "drift_evidence", "goal_satisfied",
        "minimum_completion", "do_now", "stop_doing", "not_now", "phase_update",
        "milestone_updates", "next_checkpoint_trigger", "ask_user", "charter_amendment_proposal",
        "confidence", "directive_compliance",
    ],
    "properties": {
        "directive_id": {"type": "string"},
        "charter_restatement": {"type": "string", "maxLength": 300},
        "alignment": {"enum": list(ALIGNMENTS)},
        "drift_evidence": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "goal_satisfied": {"enum": list(GOAL_STATES)},
        "minimum_completion": {"type": "string", "maxLength": 500},
        "do_now": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "stop_doing": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "not_now": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "phase_update": {"type": "string", "maxLength": 200},
        "milestone_updates": {
            "type": "array", "maxItems": 20,
            "items": {
                "type": "object",
                "required": ["id", "status"],
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"enum": ["done", "in_progress", "todo"]},
                },
                "additionalProperties": False,
            },
        },
        "next_checkpoint_trigger": {"type": "string", "maxLength": 500},
        "ask_user": {
            "type": "object", "required": ["required", "question"],
            "properties": {"required": {"type": "boolean"}, "question": {"type": "string"}},
            "additionalProperties": False,
        },
        "charter_amendment_proposal": {"type": "string", "maxLength": 1000},
        "confidence": {"enum": ["low", "medium", "high"]},
        "directive_compliance": {
            "type": "object", "required": ["assessment", "ignored_items"],
            "properties": {
                "assessment": {"enum": ["followed", "partial", "ignored", "first_directive"]},
                "ignored_items": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            },
            "additionalProperties": False,
        },
        "request_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
    },
    "additionalProperties": False,
}


class MissionError(RuntimeError):
    """A user-actionable mission-mode failure."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def slug(value: str, fallback: str = "request") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return (cleaned[:40] or fallback)


def atomic_text(path: Path, value: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(value, encoding=encoding)
    os.replace(temporary, path)


def atomic_json(path: Path, value: Any) -> None:
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def file_lock(path: Path, timeout_sec: float | None = 10.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec if timeout_sec is not None else None
    handle = path.open("a+b")
    if path.stat().st_size == 0:
        handle.write(b"0")
        handle.flush()
    acquired = False
    while not acquired:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except (OSError, BlockingIOError):
            if deadline is not None and time.monotonic() >= deadline:
                handle.close()
                raise MissionError(f"Timed out waiting for mission lock: {path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MissionError(f"Cannot read valid JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise MissionError(f"Expected a JSON object: {path}")
    return value


def parse_money(value: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    if value is None or isinstance(value, bool):
        raise MissionError(f"{field} must be a finite {'non-negative' if allow_zero else 'positive'} amount.")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise MissionError(f"{field} must be a finite {'non-negative' if allow_zero else 'positive'} amount.") from exc
    if not amount.is_finite() or amount < 0 or (not allow_zero and amount == 0):
        raise MissionError(f"{field} must be a finite {'non-negative' if allow_zero else 'positive'} amount.")
    return amount


def append_journal(path: Path, event: dict[str, Any]) -> None:
    with file_lock(path.with_suffix(path.suffix + ".lock")):
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        atomic_text(path, existing + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")


def mission_root(project: Path) -> Path:
    return project / ".ai" / "frontier-auditor" / "mission"


def require_mission_id(project: Path, mission_id: str | None) -> str:
    if not mission_id:
        active = mission_root(project) / "active.txt"
        if not active.exists():
            raise MissionError("No mission selected. Pass --mission or run mission init first.")
        mission_id = active.read_text(encoding="utf-8-sig").strip()
    if not MISSION_ID_RE.fullmatch(mission_id):
        raise MissionError("Mission id must use only letters, numbers, dot, underscore, and hyphen.")
    return mission_id


def mission_dir(project: Path, mission_id: str | None) -> Path:
    resolved = require_mission_id(project, mission_id)
    path = mission_root(project) / resolved
    if not (path / "mission-state.json").exists():
        raise MissionError(f"Mission does not exist: {resolved}")
    return path


def merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_bridge_config(project: Path | None = None) -> dict[str, Any]:
    paths = [Path(__file__).resolve().with_name("auditor-config.json")]
    if project:
        local = project / ".ai" / "frontier-auditor" / "config.json"
        legacy = project / ".ai" / "fable-auditor" / "config.json"
        paths.append(local if local.exists() else legacy)
    config: dict[str, Any] = {}
    for path in paths:
        if not path.exists():
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(value, dict):
                config = merge_config(config, value)
        except (OSError, json.JSONDecodeError):
            continue
    return config


def mission_config(project: Path | None = None) -> dict[str, Any]:
    config = dict(MISSION_CONFIG_DEFAULTS)
    config.update(load_bridge_config(project).get("mission", {}))
    return config


def default_charter(mission_id: str, user_goal: str) -> str:
    return (
        f"# Mission: {mission_id}\n\n"
        "## ユーザーの目標\n"
        f"{user_goal.strip() or '(ユーザーの原文を記入してください)'}\n\n"
        "## 非目標\n"
        "- 明示された目標に不要な一般化や追加機能\n\n"
        "## 完了定義\n"
        "- ユーザーの目標を満たす観測可能な結果と検証記録がある\n\n"
        "## 制約\n"
        "- 既存の互換性とユーザーが指定した境界を守る\n\n"
        "## チェックポイント方針\n"
        "- マイルストーン完了、設計分岐、同じ失敗の反復、closeout時\n"
    )


def validate_charter(text: str) -> None:
    required = ("## ユーザーの目標", "## 非目標", "## 完了定義", "## 制約", "## チェックポイント方針")
    missing = [heading for heading in required if heading not in text]
    if missing:
        raise MissionError("Charter is missing required sections: " + ", ".join(missing))


def initial_state(mission_id: str, charter: str) -> dict[str, Any]:
    now = utc_now()
    session_id = str(uuid.uuid4())
    return {
        "schema_version": SCHEMA_VERSION,
        "mission_id": mission_id,
        "created_at": now,
        "charter_sha256": sha256_text(charter),
        "status": "active",
        "phase": "initialized",
        "seq": 0,
        "request_seq": 0,
        "last_directive_id": None,
        "last_directive_at": None,
        "open_questions": [],
        "milestones": [],
        "alignment": "on_track",
        "drift_flags": [],
        "cost": {"live_calls": 0, "usd_spent": "0.00"},
        "session": {
            "id": session_id, "generation": 1, "reseeded_at": now,
            "established": False, "directives_since_reseed": 0, "estimated_tokens": 0,
        },
        "ignored_streak": 0,
        "off_charter_streak": 0,
        "last_request_sha256": None,
    }


def script_command(project: Path, mission_id: str, command: str) -> str:
    python = str(Path(sys.executable).resolve()).replace("'", "''")
    bridge = str(Path(__file__).resolve().with_name("fable_audit.py")).replace("'", "''")
    cwd = str(project.resolve()).replace("'", "''")
    mission = mission_id.replace("'", "''")
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"Set-Location -LiteralPath '{cwd}'\n"
        f"& '{python}' -X utf8 '{bridge}' mission {command} --mission '{mission}'"
        + (" --auditor-profile supervisor --audit-depth standard" if command == "serve" else "")
        + " @args\n"
        "exit $LASTEXITCODE\n"
    )


def init_mission(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    mission_id = require_mission_id(project, args.mission)
    root = mission_root(project)
    target = root / mission_id
    if target.exists() and project.resolve() not in target.resolve().parents:
        raise MissionError("Mission path resolves outside the project root.")
    if target.exists():
        if args.force:
            raise MissionError(
                "In-place force reinitialization is disabled because it can mix old requests, cost records, and directives. "
                "Close the mission and initialize a new mission id instead."
            )
        raise MissionError(f"Mission already exists: {target}")
    charter = Path(args.charter).resolve().read_text(encoding="utf-8-sig") if args.charter else default_charter(mission_id, args.goal or "")
    validate_charter(charter)
    for child in ("inbox", "outbox", "archive", "runs", "lock"):
        (target / child).mkdir(parents=True, exist_ok=True)
    state = initial_state(mission_id, charter)
    atomic_text(target / "charter.md", charter.rstrip() + "\n")
    atomic_json(target / "mission-state.json", state)
    atomic_json(target / "session.json", state["session"])
    atomic_text(target / "journal.jsonl", "")
    atomic_text(target / "mission-serve.ps1", script_command(project, mission_id, "serve"), "utf-8-sig")
    atomic_text(target / "mission-talk.ps1", script_command(project, mission_id, "talk"), "utf-8-sig")
    atomic_text(root / "active.txt", mission_id + "\n")
    result = {"ok": True, "mission_id": mission_id, "mission_dir": str(target), "charter_path": str(target / "charter.md")}
    return result


def validate_request(item: dict[str, Any]) -> None:
    validate_schema_value(item, REQUEST_SCHEMA, "request")


def validate_schema_value(value: Any, schema: dict[str, Any], location: str) -> None:
    if "const" in schema and value != schema["const"]:
        raise MissionError(f"{location} must equal {schema['const']!r}.")
    if "enum" in schema and value not in schema["enum"]:
        raise MissionError(f"{location} is not an allowed value.")
    expected = schema.get("type")
    expected_types = expected if isinstance(expected, list) else [expected] if expected else []
    type_checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "boolean": lambda item: isinstance(item, bool),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if expected_types and not any(type_checks[kind](value) for kind in expected_types):
        raise MissionError(f"{location} has the wrong type; expected {' or '.join(expected_types)}.")
    if isinstance(value, str) and "maxLength" in schema and len(value) > int(schema["maxLength"]):
        raise MissionError(f"{location} exceeds maxLength {schema['maxLength']}.")
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise MissionError(f"{location} exceeds maxItems {schema['maxItems']}.")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                validate_schema_value(item, item_schema, f"{location}[{index}]")
    if isinstance(value, dict):
        missing = [key for key in schema.get("required", []) if key not in value]
        if missing:
            raise MissionError(f"{location} is missing fields: {', '.join(missing)}")
        properties = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                raise MissionError(f"{location} has unsupported fields: {', '.join(extra)}")
        for key, item in value.items():
            if key in properties:
                validate_schema_value(item, properties[key], f"{location}.{key}")


def latest_directive(target: Path) -> dict[str, Any] | None:
    files = sorted((target / "outbox").glob("dir-*.json"))
    return read_json(files[-1]) if files else None


def directive_for_request(target: Path, request_id: str) -> dict[str, Any] | None:
    for candidate in sorted((target / "outbox").glob("dir-*.json"), reverse=True):
        directive = read_json(candidate)
        if request_id in directive.get("request_ids", []):
            return directive
    return None


def serve_status(target: Path) -> tuple[bool, int | None]:
    lock = target / "lock" / "serve.json"
    if not lock.exists():
        return False, None
    try:
        with file_lock(target / "lock" / "serve.lock", timeout_sec=0):
            return False, None
    except MissionError:
        pass
    try:
        pid = int(read_json(lock).get("pid", 0))
        return True, pid if pid > 0 else None
    except (OSError, ValueError, MissionError):
        return True, None


def request_mission(args: argparse.Namespace, project: Path, note: bool = False) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    with file_lock(target / "lock" / "request.lock"):
        return _request_mission_locked(args, project, note, target)


def _request_mission_locked(args: argparse.Namespace, project: Path, note: bool, target: Path) -> dict[str, Any]:
    recover_request_transaction(target)
    state = read_json(target / "mission-state.json")
    if state["status"] in {"closing", "closed"}:
        raise MissionError(f"Mission is {state['status']}.")
    seq = int(state.get("request_seq", 0)) + 1
    kind = "user_note" if note else args.kind
    progress = args.text if note else args.progress
    previous = latest_directive(target)
    item: dict[str, Any] = {
        "schema_version": 1,
        "request_id": f"req-{seq:04d}",
        "mission_id": state["mission_id"],
        "created_at": utc_now(),
        "kind": kind,
        "blocking": True if note else bool(args.blocking),
        "since_directive": state.get("last_directive_id"),
        "progress": progress or "",
        "evidence_anchors": list(args.evidence_anchor or []),
        "files_touched": list(args.file_touched or []),
        "decision_question": args.decision_question or "",
        "options": list(args.option or []),
        "preferred_option": args.preferred_option or "",
        "agent_self_assessment": args.agent_self_assessment or ("Direct user note." if note else "No drift identified."),
        "agent": {"name": args.agent_name, "model": args.agent_model} if args.agent_name or args.agent_model else {},
        "budget_hint": args.budget_hint,
        "previous_directive": previous,
    }
    digest_input = json.dumps({key: value for key, value in item.items() if key not in {"request_id", "created_at"}}, ensure_ascii=False, sort_keys=True)
    item["content_sha256"] = sha256_text(digest_input)
    validate_request(item)
    if not args.allow_duplicate:
        duplicate = item["content_sha256"] == state.get("last_request_sha256")
        for directory in (target / "inbox", target / "archive"):
            if duplicate:
                break
            for existing in directory.glob("req-*.json"):
                try:
                    if read_json(existing).get("content_sha256") == item["content_sha256"]:
                        duplicate = True
                        break
                except MissionError:
                    continue
        if duplicate:
            raise MissionError("Duplicate request content. Add new evidence or pass --allow-duplicate.")
    filename = f"{item['request_id']}-{slug(progress or kind)}.json"
    resumed = bool(note and state.get("status") == "paused")
    journal_events = [{
        "ts": item["created_at"], "type": "note" if note else "request", "seq": seq,
        "summary": (progress or kind)[:500], "sha256": item["content_sha256"],
    }]
    if resumed:
        journal_events.append({
            "ts": item["created_at"], "type": "mission_resumed", "seq": seq,
            "summary": "Mission resumed by a direct user note.", "sha256": sha256_text(f"resume:{item['request_id']}"),
        })
    transaction = {
        "schema_version": 1, "created_at": item["created_at"], "item": item,
        "filename": filename, "resumed": resumed, "journal_events": journal_events,
    }
    atomic_json(target / "lock" / "request-transaction.json", transaction)
    finish_request_transaction(target, transaction)
    result: dict[str, Any] = {
        "ok": True, "request_id": item["request_id"],
        "request_path": str(target / "inbox" / filename), "mission_resumed": resumed,
    }
    if args.wait:
        running, _ = serve_status(target)
        if not running:
            result.update({"wait_status": "serve_not_running", "directive": None})
            return result
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            directive = directive_for_request(target, item["request_id"])
            if directive:
                result.update({"wait_status": "directive_ready", "directive": directive})
                return result
            time.sleep(1)
        result.update({"wait_status": "timeout", "directive": None})
    return result


def finish_request_transaction(target: Path, transaction: dict[str, Any]) -> None:
    item = transaction["item"]
    destination = target / "inbox" / str(transaction["filename"])
    if destination.exists():
        existing = read_json(destination)
        if existing.get("content_sha256") != item.get("content_sha256"):
            raise MissionError(f"Request transaction conflicts with existing file: {destination}")
    else:
        atomic_json(destination, item)
    state = read_json(target / "mission-state.json")
    state["request_seq"] = max(int(state.get("request_seq", 0)), int(str(item["request_id"]).split("-")[-1]))
    state["last_request_sha256"] = item["content_sha256"]
    if transaction.get("resumed") and state.get("status") == "paused":
        state["status"] = "active"
        state["open_questions"] = []
        state["resumed_at"] = item["created_at"]
    atomic_json(target / "mission-state.json", state)
    for event in transaction.get("journal_events", []):
        if not journal_has_sha(target / "journal.jsonl", event["sha256"]):
            append_journal(target / "journal.jsonl", event)
    (target / "lock" / "request-transaction.json").unlink(missing_ok=True)


def recover_request_transaction(target: Path) -> dict[str, Any] | None:
    path = target / "lock" / "request-transaction.json"
    if not path.exists():
        return None
    transaction = read_json(path)
    finish_request_transaction(target, transaction)
    return transaction


def mission_status(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    if args.all:
        missions = []
        root = mission_root(project)
        if root.exists():
            for child in sorted(root.iterdir()):
                if (child / "mission-state.json").exists():
                    state = read_json(child / "mission-state.json")
                    running, pid = serve_status(child)
                    missions.append({"mission_id": child.name, "status": state["status"], "serve_running": running, "serve_pid": pid})
        return {"ok": True, "missions": missions}
    target = mission_dir(project, args.mission)
    state = read_json(target / "mission-state.json")
    running, pid = serve_status(target)
    pending = len(list((target / "inbox").glob("req-*.json")))
    ledger = load_cost_ledger(target)
    if ledger.get("runs"):
        state["cost"] = {"live_calls": len(ledger["runs"]), "usd_spent": str(ledger_spend(target))}
    state.update({"ok": True, "mission_dir": str(target), "serve_running": running, "serve_pid": pid, "pending_requests": pending})
    return state


def read_mission(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    state = read_json(target / "mission-state.json")
    directive = latest_directive(target)
    if args.directive and not directive:
        raise MissionError("No directive has been produced yet.")
    return {"ok": True, "mission_id": state["mission_id"], "state": state, "directive": directive, "charter_path": str(target / "charter.md")}


def should_check(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    state = read_json(target / "mission-state.json")
    pending = list((target / "inbox").glob("req-*.json"))
    if pending:
        return {"should_check": True, "reason": "pending_request", "suggested_kind": "checkpoint"}
    if not state.get("last_directive_at"):
        return {"should_check": True, "reason": "no_directive_yet", "suggested_kind": "plan"}
    try:
        last = datetime.fromisoformat(state["last_directive_at"].replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        last = 0
    if time.time() - last >= 3600:
        return {"should_check": True, "reason": "60_minutes_since_directive", "suggested_kind": "checkpoint"}
    changed = 0
    for path in project.rglob("*"):
        if path.is_file() and ".git" not in path.parts and ".ai" not in path.parts:
            try:
                changed += int(path.stat().st_mtime > last)
            except OSError:
                pass
            if changed >= 30:
                return {"should_check": True, "reason": "30_files_changed", "suggested_kind": "checkpoint"}
    return {"should_check": False, "reason": "no_trigger", "suggested_kind": None}


def validate_directive(item: dict[str, Any], directive_id: str) -> None:
    validate_schema_value(item, DIRECTIVE_SCHEMA, "directive")
    if item["directive_id"] != directive_id:
        raise MissionError(f"Directive id must be {directive_id}.")


def journal_tail(target: Path, count: int = 20) -> list[dict[str, Any]]:
    if not (target / "journal.jsonl").exists():
        return []
    rows = []
    for line in (target / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-count:]:
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                rows.append(value)
        except json.JSONDecodeError:
            pass
    return rows


def journal_directive_count(target: Path, utc_date: str) -> int:
    path = target / "journal.jsonl"
    if not path.exists():
        return 0
    count = 0
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MissionError(f"Cannot enforce daily directive limit because journal line {line_number} is invalid JSON.") from exc
        if isinstance(row, dict) and row.get("type") == "directive" and str(row.get("ts", "")).startswith(utc_date):
            count += 1
    return count


def supervisor_prompt(target: Path, state: dict[str, Any], requests: list[dict[str, Any]], directive_id: str, reseed: bool) -> str:
    charter = (target / "charter.md").read_text(encoding="utf-8-sig")
    dossier = {
        "state": state,
        "last_20_journal_events": journal_tail(target),
        "open_questions": state.get("open_questions", []),
        "requests": requests,
    }
    continuity = "This is a reseeded session; reconstruct context from the dossier." if reseed else "Continue this mission using the persistent session and dossier."
    return (
        "You are the mission supervisor. You plan and correct direction; you never implement, edit files, or write code.\n"
        "The charter is authoritative. Quote its user-goal wording rather than paraphrasing it.\n"
        "Authority order is charter, then direct user_note requests, then primary-agent requests.\n"
        "Find the smallest observable completion. Limit do_now to real blockers, and actively stop scope expansion.\n"
        "Inspect the repository only when needed to verify claims. Return only JSON matching the supplied schema.\n"
        "Do not inspect credential files, authentication tokens, private keys, or paths outside the project root.\n"
        f"Required directive_id: {directive_id}\n{continuity}\n\n"
        "# Charter\n" + charter + "\n# Mission dossier\n" + json.dumps(dossier, ensure_ascii=False, indent=2)
    )


def mock_directive(requests: list[dict[str, Any]], directive_id: str, charter: str) -> dict[str, Any]:
    combined = " ".join(str(item.get("progress", "")) for item in requests)
    lower = combined.lower()
    closeout = any(item.get("kind") == "closeout" for item in requests)
    drifting = any(word in lower for word in ("drift", "off charter", "脱線", "scope expansion"))
    first = all(not item.get("previous_directive") for item in requests)
    goal_line = next((line.strip() for line in charter.splitlines() if line.strip() and not line.startswith("#")), "Complete the charter goal.")
    return {
        "directive_id": directive_id,
        "charter_restatement": goal_line[:300],
        "alignment": "drifting" if drifting else "on_track",
        "drift_evidence": ["The request self-reports possible drift."] if drifting else [],
        "goal_satisfied": "met" if closeout else "not_met",
        "minimum_completion": "Produce the smallest verified result required by the charter.",
        "do_now": [] if closeout else ["Complete the next charter-defined observable result."],
        "stop_doing": ["Stop work outside the charter."] if drifting else [],
        "not_now": ["Optional generalization and future-proofing."],
        "phase_update": "closeout" if closeout else "execution",
        "milestone_updates": [],
        "next_checkpoint_trigger": "At the next milestone, decision fork, repeated failure, or closeout.",
        "ask_user": {"required": False, "question": ""},
        "charter_amendment_proposal": "",
        "confidence": "medium",
        "directive_compliance": {"assessment": "first_directive" if first else "followed", "ignored_items": []},
    }


def parse_claude_result(stdout: str) -> tuple[dict[str, Any], dict[str, Any]]:
    envelope = json.loads(stdout)
    if not isinstance(envelope, dict):
        raise MissionError("Claude output envelope is not a JSON object.")
    result = envelope.get("result")
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(result, dict):
        structured = envelope.get("structured_output")
        result = structured if isinstance(structured, dict) else None
    if not isinstance(result, dict):
        raise MissionError("Claude output did not contain a structured directive.")
    return result, envelope


def choose_session(state: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    session = dict(state.get("session") or {})
    reseed = (
        int(session.get("directives_since_reseed", 0)) >= int(config["session_reseed_every"])
        or int(session.get("estimated_tokens", 0)) >= int(config["session_token_reseed_threshold"])
        or int(state.get("off_charter_streak", 0)) >= 2
    )
    if reseed or not session.get("id"):
        session = {
            "id": str(uuid.uuid4()), "generation": int(session.get("generation", 0)) + 1,
            "reseeded_at": utc_now(), "established": False,
            "directives_since_reseed": 0, "estimated_tokens": 0,
        }
    return session, reseed


def supervisor_runtime(args: argparse.Namespace, project: Path, depth: str) -> dict[str, Any]:
    config = load_bridge_config(project)
    profile_name = args.auditor_profile or "supervisor"
    profile = (config.get("profiles") or {}).get(profile_name, {})
    settings = dict(SUPERVISOR_DEPTHS[depth])
    override = (profile.get("depth_overrides") or {}).get(depth, {})
    settings.update({
        "budget": str(override.get("max_budget_usd", settings["budget"])),
        "effort": override.get("effort", settings["effort"]),
        "turns": int(override.get("max_turns", settings["turns"])),
        "timeout": int(override.get("timeout_sec", settings["timeout"])),
    })
    model = args.model or profile.get("model") or "claude-opus-5"
    if "fable" in str(model).lower() and not args.allow_paid_fable:
        raise MissionError("Fable live use requires explicit per-run --allow-paid-fable approval.")
    budget = parse_money(getattr(args, "max_budget_usd", None) or settings["budget"], "max_budget_usd", allow_zero=False)
    return {
        "model": str(model),
        "budget": str(budget),
        "effort": str(getattr(args, "effort", None) or settings["effort"]),
        "turns": int(getattr(args, "max_turns", None) or settings["turns"]),
        "timeout": int(getattr(args, "timeout_sec", None) or settings["timeout"]),
    }


def supervisor_settings(project: Path) -> dict[str, Any]:
    deny = [
        "Read(//**/.env)", "Read(//**/.env.*)", "Read(//**/*.pem)", "Read(//**/*.key)",
        "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(~/.claude/.credentials.json)",
    ]
    settings: dict[str, Any] = {"permissions": {"deny": deny}}
    if os.name != "nt":
        settings["sandbox"] = {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyRead": ["/"], "allowRead": [str(project.resolve())]},
        }
    return settings


def claude_command(args: argparse.Namespace, project: Path, state: dict[str, Any], session: dict[str, Any], depth: str, schema_path: Path, settings_path: Path | None = None) -> list[str]:
    runtime = supervisor_runtime(args, project, depth)
    command = [
        args.claude_bin, "-p", "--output-format", "json", "--json-schema", schema_path.read_text(encoding="utf-8"),
        "--system-prompt", "You are a read-only mission supervisor. Never implement or edit; return the smallest direction needed to satisfy the charter.",
        "--permission-mode", "plan", "--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob",
        "--disallowedTools", "Write,Edit,Bash,NotebookEdit", "--add-dir", str(project.resolve()),
        "--safe-mode",
        "--model", runtime["model"], "--effort", runtime["effort"],
        "--max-turns", str(runtime["turns"]), "--max-budget-usd", runtime["budget"],
    ]
    if settings_path:
        command.extend(["--settings", str(settings_path)])
    if session.get("established"):
        command.extend(["--resume", session["id"]])
    else:
        command.extend(["--session-id", session["id"]])
    return command


def pending_requests(target: Path, config: dict[str, Any]) -> list[tuple[Path, dict[str, Any]]]:
    pending = [(path, read_json(path)) for path in sorted((target / "inbox").glob("req-*.json"))]
    if not pending:
        return []
    blocking = [item for item in pending if item[1].get("blocking")]
    if blocking:
        return blocking + [item for item in pending if item not in blocking]
    return pending if config.get("batch_non_blocking", True) else pending[:1]


def directive_markdown(item: dict[str, Any]) -> str:
    def bullets(values: list[str]) -> str:
        return "\n".join(f"- {value}" for value in values) or "- None"
    return (
        f"# Directive {item['directive_id']}\n\n"
        f"**Alignment:** {item['alignment']}  \n**Goal:** {item['goal_satisfied']}  \n"
        f"**Confidence:** {item['confidence']}\n\n"
        f"## Charter\n{item['charter_restatement']}\n\n"
        f"## Minimum Completion\n{item['minimum_completion']}\n\n"
        f"## Do Now\n{bullets(item['do_now'])}\n\n"
        f"## Stop Doing\n{bullets(item['stop_doing'])}\n\n"
        f"## Not Now\n{bullets(item['not_now'])}\n\n"
        f"## Next Checkpoint\n{item['next_checkpoint_trigger']}\n"
    )


def write_run_artifacts(run: Path, prompt: str, command: list[str], stdout: str, stderr: str, metadata: dict[str, Any]) -> None:
    run.mkdir(parents=True, exist_ok=True)
    atomic_text(run / "prompt.md", prompt + "\n")
    atomic_json(run / "command.json", {"argv": command, "cwd": metadata["cwd"]})
    atomic_text(run / "claude_stdout.txt", stdout)
    atomic_text(run / "claude_stderr.txt", stderr)
    atomic_json(run / "run.json", metadata)
    atomic_json(run / "stats.json", metadata.get("stats", {}))
    atomic_json(run / "summary.json", metadata)
    directive_section = ""
    if isinstance(metadata.get("directive"), dict):
        directive_section = "\n" + directive_markdown(metadata["directive"])
    atomic_text(run / "report.md", (
        f"# Mission Supervisor Run\n\n- Status: `{metadata['terminal_reason']}`\n"
        f"- Mission: `{metadata['mission_id']}`\n- Directive: `{metadata['directive_id']}`\n"
        f"- Cost: `${metadata['cost_usd']}`\n- Session generation: `{metadata['session_generation']}`\n"
        f"- Requests: `{', '.join(metadata.get('request_ids', [])) or 'n/a'}`\n"
        + directive_section
    ))


def append_mission_indexes(project: Path, metadata: dict[str, Any]) -> None:
    entry = {
        "created_at": metadata["created_at"],
        "run_dir": metadata.get("run_dir", ""),
        "report_path": metadata.get("report_path", ""),
        "cwd": str(project),
        "goal": f"mission:{metadata['mission_id']}",
        "audit_kind": "mission_supervisor",
        "audit_depth": metadata.get("audit_depth", ""),
        "terminal_reason": metadata["terminal_reason"],
        "total_cost_usd": metadata["cost_usd"],
        "directive_id": metadata["directive_id"],
    }
    local = project / ".ai" / "audits" / "index.jsonl"
    append_journal(local, entry)
    global_dir = Path(os.environ.get("FRONTIER_AUDITOR_GLOBAL_DIR", str(Path(__file__).resolve().parents[2] / ".ai" / "frontier-auditor")))
    try:
        append_journal(global_dir / "global-index.jsonl", entry)
    except OSError:
        pass


def load_cost_ledger(target: Path) -> dict[str, Any]:
    path = target / "cost-ledger.json"
    return read_json(path) if path.exists() else {"schema_version": 1, "runs": {}}


def ledger_spend(target: Path) -> Decimal:
    total = Decimal("0")
    runs = load_cost_ledger(target).get("runs", {})
    if not isinstance(runs, dict):
        raise MissionError("Cost ledger runs must be an object.")
    for run_key, item in runs.items():
        if not isinstance(item, dict):
            raise MissionError(f"Cost ledger entry must be an object: {run_key}")
        finalized = bool(item.get("finalized"))
        field = "actual_cost_usd" if finalized else "reserved_budget_usd"
        total += parse_money(item.get(field), f"cost ledger {run_key}.{field}", allow_zero=finalized)
    return total


def reserve_run_budget(target: Path, run_key: str, budget: str, model: str) -> None:
    normalized_budget = parse_money(budget, "reserved_budget_usd", allow_zero=False)
    with file_lock(target / "lock" / "cost-ledger.lock"):
        ledger = load_cost_ledger(target)
        runs = ledger.setdefault("runs", {})
        if run_key in runs:
            raise MissionError(f"Run budget is already reserved: {run_key}")
        runs[run_key] = {
            "reserved_at": utc_now(), "reserved_budget_usd": str(normalized_budget), "model": model,
            "finalized": False, "actual_cost_usd": None, "terminal_reason": "reserved",
        }
        atomic_json(target / "cost-ledger.json", ledger)


def finalize_run_budget(target: Path, run_key: str, actual_cost: str | None, terminal_reason: str) -> None:
    normalized_cost = parse_money(actual_cost, "actual_cost_usd") if actual_cost is not None else None
    with file_lock(target / "lock" / "cost-ledger.lock"):
        ledger = load_cost_ledger(target)
        item = ledger.setdefault("runs", {}).setdefault(run_key, {"reserved_budget_usd": str(normalized_cost or "0")})
        item.update({
            "finalized": normalized_cost is not None, "actual_cost_usd": str(normalized_cost) if normalized_cost is not None else None,
            "terminal_reason": terminal_reason, "finalized_at": utc_now(),
        })
        atomic_json(target / "cost-ledger.json", ledger)


def envelope_telemetry(stdout: str) -> tuple[dict[str, Any], Decimal | None, dict[str, Any]]:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return {}, None, {}
    if not isinstance(envelope, dict):
        return {}, None, {}
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    if "total_cost_usd" not in envelope:
        return envelope, None, usage
    try:
        return envelope, parse_money(envelope["total_cost_usd"], "total_cost_usd"), usage
    except MissionError:
        return envelope, None, usage


def session_loss_message(stdout: str, stderr: str) -> bool:
    text = (stdout + "\n" + stderr).lower()
    return any(token in text for token in ("session not found", "conversation not found", "invalid session", "no session found"))


def reseed_session_state(state_path: Path, state: dict[str, Any]) -> dict[str, Any]:
    old = state.get("session") or {}
    session = {
        "id": str(uuid.uuid4()), "generation": int(old.get("generation", 0)) + 1,
        "reseeded_at": utc_now(), "established": False,
        "directives_since_reseed": 0, "estimated_tokens": 0,
    }
    state["session"] = session
    atomic_json(state_path, state)
    atomic_json(state_path.with_name("session.json"), session)
    return session


def journal_has_sha(path: Path, digest: str) -> bool:
    if not path.exists():
        return False
    return any(f'"sha256":"{digest}"' in line.replace(" ", "") for line in path.read_text(encoding="utf-8").splitlines())


def finish_commit_transaction(target: Path, transaction: dict[str, Any]) -> None:
    budget = transaction.get("budget_finalization")
    if isinstance(budget, dict):
        finalize_run_budget(
            target, str(budget["run_key"]), str(budget["actual_cost_usd"]), str(budget["terminal_reason"]),
        )
    directive = transaction["directive"]
    state = transaction["state"]
    current_state = read_json(target / "mission-state.json")
    state["request_seq"] = max(int(state.get("request_seq", 0)), int(current_state.get("request_seq", 0)))
    if current_state.get("last_request_sha256"):
        state["last_request_sha256"] = current_state["last_request_sha256"]
    if current_state.get("status") in {"closing", "closed"}:
        state["status"] = current_state["status"]
        state["open_questions"] = list(current_state.get("open_questions", []))
        for field in ("close_requested_at", "closed_at"):
            if current_state.get(field):
                state[field] = current_state[field]
    elif current_state.get("resumed_at") and current_state.get("resumed_at") != state.get("resumed_at"):
        state["status"] = current_state["status"]
        state["open_questions"] = list(current_state.get("open_questions", []))
        state["resumed_at"] = current_state["resumed_at"]
    out_name = transaction["out_name"]
    atomic_json(target / "mission-state.json", state)
    atomic_json(target / "session.json", state["session"])
    atomic_json(target / "outbox" / out_name, directive)
    atomic_text(target / "outbox" / out_name.replace(".json", ".md"), directive_markdown(directive))
    for event in transaction.get("journal_events", []):
        if not journal_has_sha(target / "journal.jsonl", event["sha256"]):
            append_journal(target / "journal.jsonl", event)
    for filename in transaction.get("request_files", []):
        source = target / "inbox" / filename
        destination = target / "archive" / filename
        if source.exists() and not destination.exists():
            shutil.move(str(source), str(destination))
    (target / "lock" / "commit-transaction.json").unlink(missing_ok=True)


def recover_commit_transaction(target: Path) -> dict[str, Any] | None:
    path = target / "lock" / "commit-transaction.json"
    if not path.exists():
        return None
    transaction = read_json(path)
    finish_commit_transaction(target, transaction)
    return transaction


def run_once(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    with file_lock(target / "lock" / "run-once.lock", timeout_sec=1.0):
        return _run_once_locked(args, project, target)


def _run_once_locked(args: argparse.Namespace, project: Path, target: Path) -> dict[str, Any]:
    state_path = target / "mission-state.json"
    with file_lock(target / "lock" / "request.lock"):
        recover_request_transaction(target)
        recovered = recover_commit_transaction(target)
    if recovered:
        return {
            "ok": True, "terminal_reason": "recovered_pending_commit",
            "mission_id": recovered["state"]["mission_id"],
            "directive_id": recovered["directive"]["directive_id"],
        }
    state = read_json(state_path)
    config = mission_config(project)
    if state["status"] != "active":
        return {"ok": False, "terminal_reason": f"mission_{state['status']}", "mission_id": state["mission_id"]}
    selected = pending_requests(target, config)
    if not selected:
        return {"ok": True, "terminal_reason": "no_pending_requests", "mission_id": state["mission_id"]}
    depth = args.audit_depth or max((item[1].get("budget_hint", "quick") for item in selected), key=DEPTHS.index)
    runtime = supervisor_runtime(args, project, depth) if not args.mock else None
    today = utc_now()[:10]
    today_count = journal_directive_count(target, today)
    if today_count >= int(config["max_directives_per_day"]):
        return {"ok": False, "terminal_reason": "daily_directive_limit", "mission_id": state["mission_id"]}
    spent = ledger_spend(target) if not args.mock else Decimal(str((state.get("cost") or {}).get("usd_spent", "0")))
    ceiling = parse_money(config["max_mission_cost_usd"], "max_mission_cost_usd")
    requested_budget = parse_money(runtime["budget"], "max_budget_usd", allow_zero=False) if runtime else Decimal("0")
    if spent + requested_budget > ceiling:
        return {"ok": False, "terminal_reason": "mission_cost_limit", "mission_id": state["mission_id"]}
    if not any(item[1].get("blocking") for item in selected) and state.get("last_directive_at") and not args.mock:
        last = datetime.fromisoformat(state["last_directive_at"].replace("Z", "+00:00")).timestamp()
        if time.time() - last < int(config["min_interval_sec"]):
            return {"ok": True, "terminal_reason": "nonblocking_interval", "mission_id": state["mission_id"]}
    directive_seq = int(state.get("seq", 0)) + 1
    directive_id = f"dir-{directive_seq:04d}"
    request_values = [item for _, item in selected]
    charter = (target / "charter.md").read_text(encoding="utf-8-sig")
    current_charter_hash = sha256_text(charter)
    charter_changed = current_charter_hash != state.get("charter_sha256")
    if args.mock:
        session, reseed = dict(state.get("session") or {}), False
    else:
        session, reseed = choose_session(state, config)
    prompt = supervisor_prompt(target, state, request_values, directive_id, reseed)
    run_base = target / "runs" / f"{directive_seq:04d}"
    run = run_base
    attempt = 1
    while run.exists():
        attempt += 1
        run = target / "runs" / f"{directive_seq:04d}-attempt-{attempt:02d}"
    if not args.mock and attempt > 1 and not getattr(args, "retry_failed", False):
        return {
            "ok": False,
            "terminal_reason": "previous_live_attempt_requires_reconciliation",
            "mission_id": state["mission_id"],
            "directive_id": directive_id,
            "previous_run_dir": str(run_base),
        }
    if attempt > 1 and not session.get("established"):
        session = {
            "id": str(uuid.uuid4()), "generation": int(session.get("generation", 0)) + 1,
            "reseeded_at": utc_now(), "established": False,
            "directives_since_reseed": 0, "estimated_tokens": 0,
        }
        prompt = supervisor_prompt(target, state, request_values, directive_id, True)
    stdout = ""
    stderr = ""
    envelope: dict[str, Any] = {}
    command: list[str] = ["mock"]
    started = time.monotonic()
    if args.mock:
        directive = mock_directive(request_values, directive_id, charter)
        stdout = json.dumps({"result": directive}, ensure_ascii=False)
    else:
        schema_path = run / "directive-schema.json"
        schema_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(schema_path, DIRECTIVE_SCHEMA)
        settings_path = run / "supervisor-settings.json"
        atomic_json(settings_path, supervisor_settings(project))
        command = claude_command(args, project, state, session, depth, schema_path, settings_path)
        run_key = directive_id if attempt == 1 else run.name
        reserve_run_budget(target, run_key, runtime["budget"], runtime["model"])
        try:
            completed = subprocess.run(command, input=prompt, cwd=project, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=runtime["timeout"])
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            timeout_envelope, timeout_cost, timeout_usage = envelope_telemetry(stdout)
            finalize_run_budget(target, run_key, str(timeout_cost) if timeout_cost is not None else None, "timeout")
            metadata = {
                "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
                "created_at": utc_now(), "cwd": str(project), "terminal_reason": "timeout",
                "returncode": None, "cost_usd": str(timeout_cost) if timeout_cost is not None else "unknown", "session_generation": session["generation"], "stats": timeout_usage,
            }
            write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
            return {"ok": False, **metadata, "run_dir": str(run)}
        stdout, stderr = completed.stdout, completed.stderr
        if completed.returncode != 0:
            error_envelope, error_cost, error_usage = envelope_telemetry(stdout)
            finalize_run_budget(target, run_key, str(error_cost) if error_cost is not None else None, "claude_error")
            if session.get("established") and session_loss_message(stdout, stderr):
                with file_lock(target / "lock" / "request.lock"):
                    latest_state = read_json(state_path)
                    session = reseed_session_state(state_path, latest_state)
                terminal_reason = "session_lost_reseeded"
            else:
                terminal_reason = "claude_error"
            metadata = {
                "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
                "created_at": utc_now(), "cwd": str(project), "terminal_reason": terminal_reason,
                "returncode": completed.returncode, "cost_usd": str(error_cost) if error_cost is not None else "unknown", "session_generation": session["generation"], "stats": error_usage,
            }
            write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
            return {"ok": False, **metadata, "run_dir": str(run)}
        try:
            directive, envelope = parse_claude_result(stdout)
        except (json.JSONDecodeError, MissionError) as exc:
            parsed_envelope, parsed_cost, parsed_usage = envelope_telemetry(stdout)
            finalize_run_budget(target, run_key, str(parsed_cost) if parsed_cost is not None else None, "invalid_structured_output")
            metadata = {
                "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
                "created_at": utc_now(), "cwd": str(project), "terminal_reason": "invalid_structured_output",
                "error": str(exc), "cost_usd": str(parsed_cost) if parsed_cost is not None else "unknown",
                "session_generation": session["generation"], "stats": parsed_usage,
            }
            write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
            return {"ok": False, **metadata, "run_dir": str(run)}
    try:
        validate_directive(directive, directive_id)
    except MissionError as exc:
        if not args.mock:
            parsed_envelope, parsed_cost, parsed_usage = envelope_telemetry(stdout)
            finalize_run_budget(target, run_key, str(parsed_cost) if parsed_cost is not None else None, "invalid_directive")
        metadata = {
            "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
            "created_at": utc_now(), "cwd": str(project), "terminal_reason": "invalid_directive",
            "error": str(exc), "cost_usd": "0.00" if args.mock else (str(parsed_cost) if parsed_cost is not None else "unknown"),
            "session_generation": session["generation"], "stats": {} if args.mock else parsed_usage,
        }
        write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
        return {"ok": False, **metadata, "run_dir": str(run)}

    # Validation is complete. The following writes are the atomic state transition.
    now = utc_now()
    compliance = directive["directive_compliance"]["assessment"]
    ignored_streak = int(state.get("ignored_streak", 0)) + 1 if compliance == "ignored" else 0
    if ignored_streak >= 2:
        directive["ask_user"] = {
            "required": True,
            "question": "Two consecutive supervisor directives were ignored. Should this mission continue or should the charter change?",
        }
    latest_state = read_json(state_path)
    state["request_seq"] = max(int(state.get("request_seq", 0)), int(latest_state.get("request_seq", 0)))
    if latest_state.get("last_request_sha256"):
        state["last_request_sha256"] = latest_state["last_request_sha256"]
    if latest_state.get("status") != "active":
        state["status"] = latest_state["status"]
        state["open_questions"] = list(latest_state.get("open_questions", []))
    state.update({
        "seq": directive_seq,
        "last_directive_id": directive_id,
        "last_directive_at": now,
        "phase": directive["phase_update"],
        "alignment": directive["alignment"],
        "drift_flags": directive["drift_evidence"],
        "ignored_streak": ignored_streak,
        "off_charter_streak": int(state.get("off_charter_streak", 0)) + 1 if directive["alignment"] == "off_charter" else 0,
        "charter_sha256": current_charter_hash,
    })
    if directive["ask_user"]["required"] and state.get("status") not in {"closing", "closed"}:
        state["status"] = "paused"
        state["open_questions"] = [directive["ask_user"]["question"]]
    if directive["goal_satisfied"] == "met":
        state["phase"] = "complete"
    milestones = {item["id"]: item for item in state.get("milestones", [])}
    for update in directive["milestone_updates"]:
        previous = milestones.get(update["id"], {"id": update["id"], "title": update.get("title", update["id"])})
        previous.update(update)
        milestones[update["id"]] = previous
    state["milestones"] = list(milestones.values())
    cost_known = "total_cost_usd" in envelope
    cost: Decimal | None = Decimal("0") if args.mock else None
    if cost_known:
        try:
            cost = parse_money(envelope["total_cost_usd"], "total_cost_usd")
        except MissionError as exc:
            metadata = {
                "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
                "created_at": utc_now(), "cwd": str(project), "terminal_reason": "invalid_cost_telemetry",
                "error": str(exc), "cost_usd": "unknown", "session_generation": session["generation"], "stats": {},
            }
            write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
            return {"ok": False, **metadata, "run_dir": str(run)}
    accounted_cost = cost if cost is not None else requested_budget
    state["cost"] = {
        "live_calls": int((state.get("cost") or {}).get("live_calls", 0)) + int(not args.mock),
        "usd_spent": str(spent + accounted_cost),
    }
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    if not args.mock:
        session["established"] = True
        session["directives_since_reseed"] = int(session.get("directives_since_reseed", 0)) + 1
        session["estimated_tokens"] = int(session.get("estimated_tokens", 0)) + int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
    state["session"] = session
    request_ids = [item["request_id"] for item in request_values]
    directive["request_ids"] = request_ids
    out_name = f"{directive_id}-{request_ids[0]}.json"
    journal_events = []
    if charter_changed:
        journal_events.append({"ts": now, "type": "charter_change", "seq": directive_seq, "summary": "Charter hash changed.", "sha256": current_charter_hash})
    journal_events.append({
        "ts": now, "type": "directive", "seq": directive_seq,
        "summary": directive["minimum_completion"][:500], "sha256": sha256_text(json.dumps(directive, ensure_ascii=False, sort_keys=True)),
    })
    transaction = {
        "schema_version": 1, "created_at": now, "state": state, "directive": directive,
        "out_name": out_name, "request_files": [path.name for path, _ in selected],
        "journal_events": journal_events,
    }
    if not args.mock and cost is not None:
        transaction["budget_finalization"] = {
            "run_key": run_key,
            "actual_cost_usd": str(cost),
            "terminal_reason": "completed",
        }
    atomic_json(target / "lock" / "commit-transaction.json", transaction)
    with file_lock(target / "lock" / "request.lock"):
        finish_commit_transaction(target, transaction)
    metadata = {
        "schema_version": 1, "mission_id": state["mission_id"], "directive_id": directive_id,
        "created_at": now, "cwd": str(project), "terminal_reason": "completed",
        "cost_usd": str(cost) if cost is not None else "unknown", "session_generation": session["generation"], "duration_sec": round(time.monotonic() - started, 3),
        "stats": usage, "directive_path": str(target / "outbox" / out_name),
        "audit_depth": depth,
        "request_ids": request_ids, "directive": directive,
    }
    metadata["run_dir"] = str(run)
    metadata["report_path"] = str(run / "report.md")
    write_run_artifacts(run, prompt, command, stdout, stderr, metadata)
    append_mission_indexes(project, metadata)
    return {"ok": True, **metadata, "directive": directive}


@contextmanager
def acquire_lock(target: Path):
    metadata = target / "lock" / "serve.json"
    token = uuid.uuid4().hex
    with file_lock(target / "lock" / "serve.lock", timeout_sec=0.2):
        atomic_json(metadata, {"pid": os.getpid(), "started_at": utc_now(), "owner_token": token})
        try:
            yield metadata
        finally:
            try:
                current = read_json(metadata)
            except MissionError:
                current = {}
            if current.get("owner_token") == token:
                metadata.unlink(missing_ok=True)


def serve(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    state = read_json(target / "mission-state.json")
    config = mission_config(project)
    bridge_config = load_bridge_config(project)
    profile = (bridge_config.get("profiles") or {}).get(args.auditor_profile or "supervisor", {})
    selected_model = args.model or profile.get("model") or "claude-opus-5"
    if "fable" in str(selected_model).lower():
        raise MissionError("Fable cannot run in persistent serve mode; use one explicitly approved run-once call.")
    stopping = False

    def stop_handler(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_handler)
    cycles = 0
    processed = 0
    last_result: dict[str, Any] | None = None
    with acquire_lock(target):
        print(f"Charter: {target / 'charter.md'}", flush=True)
        print(f"Read scope: {project.resolve()}", flush=True)
        print(f"Mission cost ceiling: ${config['max_mission_cost_usd']}", flush=True)
        while not stopping:
            state = read_json(target / "mission-state.json")
            if state["status"] != "active":
                break
            last_result = run_once(args, project)
            processed += int(last_result.get("terminal_reason") == "completed")
            if not last_result.get("ok", True):
                break
            if last_result.get("terminal_reason") == "completed" and last_result.get("directive", {}).get("ask_user", {}).get("required"):
                break
            cycles += 1
            if args.max_cycles and cycles >= args.max_cycles:
                break
            time.sleep(max(1, args.interval))
    return {
        "ok": bool(last_result.get("ok", True)) if last_result else True,
        "mission_id": state["mission_id"], "processed": processed, "stopped": True,
        "terminal_reason": last_result.get("terminal_reason", "stopped") if last_result else "stopped",
    }


def talk(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    running, pid = serve_status(target)
    if running:
        raise MissionError(f"Mission talk cannot run while serve is active with PID {pid}.")
    with file_lock(target / "lock" / "run-once.lock"):
        with file_lock(target / "lock" / "request.lock"):
            recover_request_transaction(target)
            state = read_json(target / "mission-state.json")
        if state["status"] in {"closing", "closed"}:
            raise MissionError(f"Mission is {state['status']}.")
        session = state.get("session") or read_json(target / "session.json")
        charter_path = target / "charter.md"
        original = charter_path.read_text(encoding="utf-8-sig")
        prompt = "Review the mission charter and current state, then discuss direction with the user. Do not implement."
        if args.brief:
            prompt += " Be brief and focus on the smallest useful decision. Open questions: " + json.dumps(state.get("open_questions", []), ensure_ascii=False)
        command = [args.claude_bin]
        command.extend(["--resume", session["id"]] if session.get("established") else ["--session-id", session["id"]])
        command.extend(["--add-dir", str(project.resolve())])
        if args.allow_repo_write:
            command.extend(["--permission-mode", "acceptEdits"])
        else:
            scoped = str(charter_path.resolve()).replace("\\", "/")
            command.extend([
                "--permission-mode", "dontAsk", "--tools", "Read,Grep,Glob,Edit",
                "--allowedTools", f"Read,Grep,Glob,Edit({scoped})", "--safe-mode",
                "--disallowedTools", "Write,Bash,NotebookEdit",
            ])
        command.append(prompt)
        completed = subprocess.run(command, cwd=project)
        current = charter_path.read_text(encoding="utf-8-sig")
        if completed.returncode != 0:
            if current != original:
                atomic_text(charter_path, original)
            with file_lock(target / "lock" / "request.lock"):
                latest_state = read_json(target / "mission-state.json")
                reseed_session_state(target / "mission-state.json", latest_state)
            return {"ok": False, "returncode": completed.returncode, "allow_repo_write": args.allow_repo_write}
        try:
            validate_charter(current)
        except MissionError:
            atomic_text(charter_path, original)
            with file_lock(target / "lock" / "request.lock"):
                latest_state = read_json(target / "mission-state.json")
                reseed_session_state(target / "mission-state.json", latest_state)
            raise
        with file_lock(target / "lock" / "request.lock"):
            latest_state = read_json(target / "mission-state.json")
            if latest_state.get("status") == "closed":
                atomic_text(charter_path, original)
                raise MissionError("Mission was closed while talk was running.")
            if not session.get("established"):
                session["established"] = True
            latest_state["session"] = session
            new_hash = sha256_text(current)
            if new_hash != latest_state.get("charter_sha256"):
                old_hash = latest_state.get("charter_sha256")
                event = {
                    "ts": utc_now(), "type": "charter_change", "seq": latest_state.get("seq", 0),
                    "summary": "Charter changed during mission talk.", "sha256": new_hash,
                    "old_sha256": old_hash, "new_sha256": new_hash, "changed_by": "user_via_mission_talk",
                }
                if not journal_has_sha(target / "journal.jsonl", new_hash):
                    append_journal(target / "journal.jsonl", event)
                latest_state["charter_sha256"] = new_hash
            atomic_json(target / "mission-state.json", latest_state)
            atomic_json(target / "session.json", session)
        return {"ok": True, "returncode": 0, "allow_repo_write": args.allow_repo_write}


def close_mission(args: argparse.Namespace, project: Path) -> dict[str, Any]:
    target = mission_dir(project, args.mission)
    with file_lock(target / "lock" / "request.lock"):
        recover_request_transaction(target)
        state = read_json(target / "mission-state.json")
        if state["status"] == "closed":
            return {"ok": True, "mission_id": state["mission_id"], "status": "closed"}
        state["status"] = "closing"
        state["open_questions"] = []
        state.setdefault("close_requested_at", utc_now())
        atomic_json(target / "mission-state.json", state)
    with file_lock(target / "lock" / "run-once.lock", timeout_sec=None):
        with file_lock(target / "lock" / "request.lock"):
            recover_request_transaction(target)
            recover_commit_transaction(target)
            state = read_json(target / "mission-state.json")
            state["status"] = "closed"
            state["closed_at"] = utc_now()
            atomic_json(target / "mission-state.json", state)
            append_journal(target / "journal.jsonl", {"ts": state["closed_at"], "type": "note", "seq": state.get("seq", 0), "summary": "Mission closed.", "sha256": sha256_text("closed")})
    return {"ok": True, "mission_id": state["mission_id"], "status": "closed"}


def add_shared(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mission")
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="frontier-audit mission", description="Persistent mission supervision.")
    sub = parser.add_subparsers(dest="mission_command", required=True)
    init = sub.add_parser("init")
    add_shared(init)
    init.add_argument("--charter")
    init.add_argument("--goal", default="")
    init.add_argument("--force", action="store_true")

    request = sub.add_parser("request")
    add_shared(request)
    request.add_argument("--kind", choices=MISSION_KINDS[:-1], default="checkpoint")
    request.add_argument("--blocking", action="store_true")
    request.add_argument("--wait", type=int, default=0)
    request.add_argument("--progress", default="")
    request.add_argument("--evidence-anchor", action="append", default=[])
    request.add_argument("--file-touched", action="append", default=[])
    request.add_argument("--decision-question", default="")
    request.add_argument("--option", action="append", default=[])
    request.add_argument("--preferred-option", default="")
    request.add_argument("--agent-self-assessment", default="")
    request.add_argument("--agent-name", default="codex")
    request.add_argument("--agent-model", default="")
    request.add_argument("--budget-hint", choices=DEPTHS, default="standard")
    request.add_argument("--allow-duplicate", action="store_true")

    note = sub.add_parser("note")
    add_shared(note)
    note.add_argument("--text", required=True)
    note.add_argument("--blocking", action="store_true")
    note.add_argument("--budget-hint", choices=DEPTHS, default="quick")
    note.add_argument("--allow-duplicate", action="store_true")
    note.set_defaults(wait=0, evidence_anchor=[], file_touched=[], decision_question="", option=[], preferred_option="", agent_self_assessment="", agent_name="user", agent_model="")

    status = sub.add_parser("status")
    add_shared(status)
    status.add_argument("--all", action="store_true")
    read = sub.add_parser("read")
    add_shared(read)
    read.add_argument("--directive", action="store_true")
    check = sub.add_parser("should-check")
    add_shared(check)

    for name in ("run-once", "serve"):
        run = sub.add_parser(name)
        add_shared(run)
        run.add_argument("--mock", action="store_true")
        run.add_argument("--audit-depth", choices=DEPTHS)
        run.add_argument("--auditor-profile", default="supervisor")
        run.add_argument("--model")
        run.add_argument("--effort")
        run.add_argument("--max-turns", type=int)
        run.add_argument("--max-budget-usd")
        run.add_argument("--timeout-sec", type=int)
        run.add_argument("--claude-bin", default=os.environ.get("CLAUDE_BIN", "claude"))
        run.add_argument("--allow-paid-fable", action="store_true")
        if name == "run-once":
            run.add_argument("--retry-failed", action="store_true", help="Authorize one new paid attempt after inspecting the previous run artifacts.")
        run.add_argument("--interval", type=int, default=10)
        run.add_argument("--max-cycles", type=int, default=0, help=argparse.SUPPRESS)

    talk_parser = sub.add_parser("talk")
    add_shared(talk_parser)
    talk_parser.add_argument("--allow-repo-write", action="store_true")
    talk_parser.add_argument("--brief", action="store_true")
    talk_parser.add_argument("--claude-bin", default=os.environ.get("CLAUDE_BIN", "claude"))
    close = sub.add_parser("close")
    add_shared(close)
    return parser


def mission_main(argv: list[str], project: Path | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project = (project or Path.cwd()).resolve()
    try:
        handlers = {
            "init": lambda: init_mission(args, project),
            "request": lambda: request_mission(args, project),
            "note": lambda: request_mission(args, project, note=True),
            "status": lambda: mission_status(args, project),
            "read": lambda: read_mission(args, project),
            "should-check": lambda: should_check(args, project),
            "run-once": lambda: run_once(args, project),
            "serve": lambda: serve(args, project),
            "talk": lambda: talk(args, project),
            "close": lambda: close_mission(args, project),
        }
        result = handlers[args.mission_command]()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) else 2
    except (MissionError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc), "command": args.mission_command}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(mission_main(sys.argv[1:]))
