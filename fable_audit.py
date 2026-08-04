#!/usr/bin/env python3
"""Build an audit packet and optionally ask a configured Claude auditor to review it.

Codex remains the main implementation agent. The configured auditor is a
read-only checkpoint reviewer selected from ``auditor-config.json``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
from typing import Any
import uuid


DEFAULT_MAX_INPUT_CHARS = 60_000
DEFAULT_MAX_DIFF_CHARS = 40_000
DEFAULT_MAX_FILE_CHARS = 16_000
DEFAULT_MAX_LIVE_PROMPT_TOKENS = 8_000
DEFAULT_OPUS_FABLE_MIN_BUDGET_USD = 0.08
TOKEN_CHAR_RATIO = 4
DEFAULT_CONFIG_FILENAME = "auditor-config.json"
FRONTIER_AUDITOR_DIRNAME = "frontier-auditor"
LEGACY_AUDITOR_DIRNAME = "fable-auditor"


def env_with_legacy(primary: str, legacy: str, default: str | None = None) -> str | None:
    return os.environ.get(primary) or os.environ.get(legacy) or default


def default_global_auditor_dir() -> Path:
    configured = env_with_legacy("FRONTIER_AUDITOR_GLOBAL_DIR", "FABLE_AUDITOR_GLOBAL_DIR")
    if configured:
        return Path(configured)
    current = Path.home() / ".ai" / FRONTIER_AUDITOR_DIRNAME
    legacy = Path.home() / ".ai" / LEGACY_AUDITOR_DIRNAME
    return legacy if legacy.exists() and not current.exists() else current


GLOBAL_AUDITOR_DIR = default_global_auditor_dir()
NOISY_UNTRACKED_PREFIXES = (
    ".ai/audits/",
    ".antigravity-reports/",
    ".antigravity-returns/",
    ".antigravity-safe-cwd/",
)
NOISY_UNTRACKED_PARTS = ("/__pycache__/",)

AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "verdict",
        "confidence",
        "summary",
        "findings",
        "missing_evidence",
        "next_actions",
        "cost_control_notes",
    ],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["approve", "request_changes", "blocked", "needs_more_evidence"],
        },
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "summary": {"type": "string", "maxLength": 500},
        "findings": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "title", "evidence", "recommendation"],
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "high", "medium", "low"],
                    },
                    "title": {"type": "string", "maxLength": 100},
                    "evidence": {"type": "string", "maxLength": 200},
                    "recommendation": {"type": "string", "maxLength": 240},
                },
            },
        },
        "missing_evidence": {
            "type": "array",
            "items": {"type": "string", "maxLength": 180},
            "maxItems": 3,
        },
        "next_actions": {
            "type": "array",
            "items": {"type": "string", "maxLength": 180},
            "maxItems": 3,
        },
        "cost_control_notes": {
            "type": "array",
            "items": {"type": "string", "maxLength": 180},
            "maxItems": 3,
        },
    },
}

EXPECTED_PRIMARY_MODELS = {
    "fable": "claude-fable-5",
    "claude-fable-5": "claude-fable-5",
    "opus5": "claude-opus-5",
    "opus-5": "claude-opus-5",
    "claude-opus-5": "claude-opus-5",
    "opus": "claude-opus-5",
    "claude-opus-4-8": "claude-opus-4-8",
}

AUDIT_DEPTH_DEFAULTS: dict[str, dict[str, Any]] = {
    "quick": {
        "max_input_chars": 6_000,
        "max_diff_chars": 3_000,
        "max_file_chars": 1_500,
        "max_live_prompt_tokens": 2_000,
        "max_budget_usd": "0.45",
        "output_profile": "compact",
        "effort": "low",
        "max_turns": 4,
        "timeout_sec": 180,
    },
    "standard": {
        "max_input_chars": 24_000,
        "max_diff_chars": 14_000,
        "max_file_chars": 5_000,
        "max_live_prompt_tokens": 8_000,
        "max_budget_usd": "0.80",
        "output_profile": "compact",
        "effort": "low",
        "max_turns": 4,
        "timeout_sec": 180,
    },
    "deep": {
        "max_input_chars": 90_000,
        "max_diff_chars": 45_000,
        "max_file_chars": 14_000,
        "max_live_prompt_tokens": 30_000,
        "max_budget_usd": "2.50",
        "output_profile": "standard",
        "effort": "high",
        "max_turns": 6,
        "timeout_sec": 300,
    },
    "max": {
        "max_input_chars": 180_000,
        "max_diff_chars": 90_000,
        "max_file_chars": 28_000,
        "max_live_prompt_tokens": 60_000,
        "max_budget_usd": "4.50",
        "output_profile": "standard",
        "effort": "max",
        "max_turns": 8,
        "timeout_sec": 600,
    },
}

EXPECTED_OUTPUT_TOKENS_BY_DEPTH_PROFILE = {
    ("quick", "compact"): 6_000,
    ("quick", "standard"): 8_000,
    ("standard", "compact"): 8_000,
    ("standard", "standard"): 12_000,
    ("deep", "compact"): 12_000,
    ("deep", "standard"): 18_000,
    ("max", "compact"): 18_000,
    ("max", "standard"): 30_000,
}

RESERVED_OUTPUT_TOKENS_BY_DEPTH_PROFILE = {
    ("quick", "compact"): 8_000,
    ("quick", "standard"): 10_000,
    ("standard", "compact"): 12_000,
    ("standard", "standard"): 16_000,
    ("deep", "compact"): 16_000,
    ("deep", "standard"): 24_000,
    ("max", "compact"): 24_000,
    ("max", "standard"): 40_000,
}

ACTIVE_RUN_MARKER_DIR = ".active-runs"
ACTIVE_RUN_STATE_FILE = "live-run-state.json"
ACTIVE_RUN_GRACE_SEC = 120
ACTIVE_RUN_MIN_LEASE_SEC = 900

DEFAULT_AUDITOR_CONFIG: dict[str, Any] = {
    "config_version": 1,
    "active_profile": "opus5",
    "live_execution": "manual",
    "conversation": {
        "enabled": True,
        "max_turns": 24,
        "max_user_chars": 48_000,
        "max_assistant_chars": 16_000,
        "assistant_chars_per_turn": 1_200,
    },
    "profiles": {
        "opus5": {
            "model": "claude-opus-5",
            "role": "delivery_efficiency_auditor",
            "input_usd_per_mtok": 5.0,
            "output_usd_per_mtok": 25.0,
            "depth_overrides": {
                "quick": {
                    "max_input_chars": 12_000,
                    "max_diff_chars": 5_000,
                    "max_file_chars": 2_500,
                    "max_live_prompt_tokens": 4_000,
                    "max_budget_usd": "0.45",
                    "output_profile": "compact",
                    "effort": "low",
                },
                "standard": {
                    "max_input_chars": 80_000,
                    "max_diff_chars": 30_000,
                    "max_file_chars": 12_000,
                    "max_live_prompt_tokens": 24_000,
                    "max_budget_usd": "0.80",
                    "output_profile": "compact",
                    "effort": "low",
                },
                "deep": {
                    "max_input_chars": 240_000,
                    "max_diff_chars": 100_000,
                    "max_file_chars": 32_000,
                    "max_live_prompt_tokens": 70_000,
                    "max_budget_usd": "2.25",
                    "output_profile": "standard",
                    "effort": "high",
                },
                "max": {
                    "max_input_chars": 600_000,
                    "max_diff_chars": 250_000,
                    "max_file_chars": 80_000,
                    "max_live_prompt_tokens": 170_000,
                    "max_budget_usd": "6.00",
                    "output_profile": "standard",
                    "effort": "max",
                },
            },
        },
        "fable": {
            "model": "claude-fable-5",
            "role": "direction_and_long_horizon_auditor",
            "input_usd_per_mtok": 10.0,
            "output_usd_per_mtok": 50.0,
            "depth_overrides": {
                "quick": {**AUDIT_DEPTH_DEFAULTS["quick"], "max_budget_usd": "0.80"},
                "standard": {**AUDIT_DEPTH_DEFAULTS["standard"], "max_budget_usd": "1.25"},
                "deep": dict(AUDIT_DEPTH_DEFAULTS["deep"]),
                "max": dict(AUDIT_DEPTH_DEFAULTS["max"]),
            },
        },
    },
}

AUTONOMY_DECISIONS = ("complete", "continue", "pivot", "stop", "ask_user", "escalate_budget")
DELIVERY_GOAL_STATES = ("not_met", "met", "blocked")
NON_LIVE_TERMINAL_REASONS = {
    "preflight_ok",
    "preflight_blocked",
    "skipped",
    "mock_completed",
    "external_send_not_allowed",
    "needs_project_approval",
    "fable_paid_opt_in_required",
    "budget_reserve_insufficient",
    "budget_below_recommended",
    "duplicate_packet",
    "live_call_in_progress",
    "call_cap_exceeded",
    "manual_handoff_required",
}
LIVE_ATTEMPT_TERMINAL_REASONS = {
    "completed",
    "max_budget",
    "fallback",
    "malformed_output",
    "claude_error",
    "timeout",
    "cleanup_failed",
    "policy_blocked",
    "external_review_blocked",
}


AUTHORIZATION_HEADER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\r\n]+")
GENERIC_SECRET_RE = re.compile(r"(?i)(api[_-]?key|secret|token|password)(\s*[:=]\s*)([^\s'\"`]+)")
QUOTED_SECRET_RE = re.compile(
    r'''(?i)(["'](?:api[_-]?key|secret|token|password|authorization)["']\s*:\s*)(["'])(.*?)(\2)'''
)
OPENAI_KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-]{20,}")
BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.=]{20,}")
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")
GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uff00-\uffef]")


def redact(text: str) -> str:
    redacted = PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    redacted = QUOTED_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}", redacted)
    redacted = AUTHORIZATION_HEADER_RE.sub(lambda m: f"{m.group(1)}[REDACTED]", redacted)
    redacted = GENERIC_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", redacted)
    redacted = OPENAI_KEY_RE.sub("[REDACTED]", redacted)
    redacted = AWS_ACCESS_KEY_RE.sub("[REDACTED_AWS_ACCESS_KEY]", redacted)
    redacted = GITHUB_TOKEN_RE.sub("[REDACTED_GITHUB_TOKEN]", redacted)
    redacted = GOOGLE_API_KEY_RE.sub("[REDACTED_GOOGLE_API_KEY]", redacted)
    return BEARER_RE.sub("Bearer [REDACTED]", redacted)


def cap_text(text: str, max_chars: int, label: str) -> str:
    text = redact(text)
    if max_chars <= 0:
        return f"[... omitted {len(text)} chars from {label} ...]"
    if len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head
    return (
        text[:head]
        + f"\n\n[... truncated {len(text) - max_chars} chars from {label} ...]\n\n"
        + text[-tail:]
    )


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be at least 1")
    return parsed


def capped_items(items: list[str], max_items: int, max_total_chars: int, label: str) -> list[str]:
    kept: list[str] = []
    remaining = max_total_chars
    for index, raw in enumerate(items[:max_items]):
        item = cap_text(str(raw), max(0, min(remaining, max_total_chars)), f"{label} {index + 1}")
        kept.append(item)
        remaining -= len(item)
        if remaining <= 0:
            break
    omitted = len(items) - len(kept)
    if omitted > 0:
        kept.append(f"[... omitted {omitted} additional {label} item(s) ...]")
    return kept


def estimate_tokens(text: str) -> int:
    cjk_chars = len(CJK_RE.findall(text))
    non_cjk_chars = len(text) - cjk_chars
    estimate = cjk_chars + ((non_cjk_chars + TOKEN_CHAR_RATIO - 1) // TOKEN_CHAR_RATIO)
    return max(1, estimate)


def run_cmd(args: list[str], cwd: Path, timeout_sec: int = 20, max_chars: int = 20_000) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
        )
        return {
            "args": args,
            "returncode": completed.returncode,
            "stdout": cap_text(completed.stdout, max_chars, "stdout"),
            "stderr": cap_text(completed.stderr, max_chars // 2, "stderr"),
        }
    except Exception as exc:  # noqa: BLE001 - captured into packet for audit evidence.
        return {"args": args, "error": f"{type(exc).__name__}: {exc}"}


def git_args(cwd: Path, extra: list[str]) -> list[str]:
    return ["git", "-c", f"safe.directory={cwd.as_posix()}", *extra]


def read_included_files(paths: list[str], cwd: Path, max_file_chars: int) -> list[dict[str, Any]]:
    included: list[dict[str, Any]] = []
    for raw_path in paths:
        path = (cwd / raw_path).resolve()
        try:
            path.relative_to(cwd.resolve())
        except ValueError:
            included.append({"path": raw_path, "error": "Refusing to read outside cwd"})
            continue
        if not path.is_file():
            included.append({"path": raw_path, "error": "File not found"})
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            included.append(
                {
                    "path": raw_path,
                    "chars": len(text),
                    "content": cap_text(text, max_file_chars, raw_path),
                }
            )
        except Exception as exc:  # noqa: BLE001
            included.append({"path": raw_path, "error": f"{type(exc).__name__}: {exc}"})
    return included


def collect_untracked_files(cwd: Path) -> dict[str, Any]:
    raw = run_cmd(
        git_args(cwd, ["ls-files", "--others", "--exclude-standard"]),
        cwd,
        max_chars=30_000,
    )
    stdout = raw.get("stdout", "")
    if not isinstance(stdout, str):
        return raw
    kept: list[str] = []
    skipped = 0
    for line in stdout.splitlines():
        normalized = line.replace("\\", "/")
        if normalized.startswith(NOISY_UNTRACKED_PREFIXES) or any(part in normalized for part in NOISY_UNTRACKED_PARTS):
            skipped += 1
            continue
        kept.append(line)
    raw["stdout"] = "\n".join(kept[:80])
    if len(kept) > 80:
        raw["stdout"] += f"\n[... omitted {len(kept) - 80} additional untracked files ...]"
    raw["filtered_noise_count"] = skipped
    return raw


def build_packet(args: argparse.Namespace, cwd: Path) -> dict[str, Any]:
    diff_cmd = ["diff", "--unified=3", "--"]
    diff_stat_cmd = ["diff", "--stat", "--"]
    if args.diff_ref:
        diff_cmd = ["diff", "--unified=3", args.diff_ref, "--"]
        diff_stat_cmd = ["diff", "--stat", args.diff_ref, "--"]

    notes = args.notes or ""
    if args.stdin_notes:
        notes = (notes + "\n" + sys.stdin.read()).strip()

    conversation_context = cap_conversation_context(
        read_conversation_history(args, cwd),
        max(2_000, int(args.max_input_chars * 0.45)),
    )
    profile = getattr(args, "auditor_profile_settings", {})
    input_rate, output_rate = model_pricing(args)
    packet: dict[str, Any] = {
        "packet_version": 1,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "cwd": "[hidden]" if args.hide_cwd else str(cwd),
        "goal": args.goal,
        "auditor_role": "Read-only checkpoint auditor. Codex remains the implementer and user-facing agent.",
        "auditor_profile": getattr(args, "auditor_profile", "custom"),
        "auditor_objective": str(profile.get("role") or "general_review") if isinstance(profile, dict) else "general_review",
        "auditor_config_path": getattr(args, "auditor_config_path", "built-in"),
        "live_execution": getattr(args, "live_execution", "manual"),
        "requested_model": args.model,
        "expected_primary_model": expected_primary_model(args.model),
        "output_profile": args.output_profile,
        "audit_kind": args.audit_kind,
        "goal_id": args.goal_id or safe_slug(args.goal or "audit"),
        "audit_depth": args.audit_depth,
        "context_profile": args.context_profile,
        "preset": args.preset or "custom",
        "notes": cap_text(notes, 12_000, "notes") if notes else "",
        "conversation_context": conversation_context,
        "included_files": read_included_files(args.include_file, cwd, args.max_file_chars),
        "limits": {
            "max_input_chars": args.max_input_chars,
            "max_diff_chars": args.max_diff_chars,
            "max_file_chars": args.max_file_chars,
            "max_live_prompt_tokens": args.max_live_prompt_tokens,
            "max_budget_usd": args.max_budget_usd,
            "reserved_output_tokens": args.reserved_output_tokens,
        },
        "execution_policy": {
            "budget_estimator_version": 4,
            "recommended_budget_floor_usd": depth_budget_floor(args),
            "expected_output_tokens": expected_output_tokens(args.audit_depth, args.output_profile),
            "effort": args.effort,
            "max_turns": args.max_turns,
            "input_usd_per_mtok": input_rate,
            "output_usd_per_mtok": output_rate,
            "approval_mode": args.approval_mode,
            "timeout_sec": args.timeout_sec,
            "max_live_calls_per_goal": args.max_live_calls_per_goal,
            "max_live_cost_per_goal_usd": args.max_live_cost_per_goal_usd,
            "allow_repeat_packet": args.allow_repeat_packet,
            "allow_budget_risk": args.allow_budget_risk,
        },
        "review_policy": {
            "do_not_modify_files": True,
            "do_not_request_full_repo_dump": True,
            "prefer_minimal_followup_snippets": True,
            "max_findings": 3 if args.output_profile == "compact" else 6,
        },
    }
    if args.audit_kind == "checkpoint":
        packet["checkpoint"] = {
            "state": cap_text(args.checkpoint_state or "", 2_000, "checkpoint state"),
            "decision_question": cap_text(args.decision_question or args.goal or "", 500, "decision question"),
            "options": capped_items(args.decision_option or [], 4, 1_600, "decision option"),
            "codex_preferred_option": cap_text(args.preferred_option or "", 500, "preferred option"),
            "evidence_anchors": capped_items(args.evidence_anchor or [], 8, 2_000, "evidence anchor"),
            "grounding_policy": (
                "If evidence anchors are absent or only self-reported, do not make a strong stop/ask_user "
                "decision unless the risk is visible in the packet. Ask for the smallest missing anchor instead."
            ),
        }
    if args.no_git:
        packet["git"] = {
            "omitted": True,
            "reason": "Git metadata was omitted to reduce external tokens and avoid sending workspace file names.",
        }
    else:
        packet["git"] = {
            "status_short": run_cmd(git_args(cwd, ["status", "--short"]), cwd),
            "untracked_files_sample": collect_untracked_files(cwd),
            "diff_stat": run_cmd(git_args(cwd, diff_stat_cmd), cwd),
            "diff": run_cmd(git_args(cwd, diff_cmd), cwd, max_chars=args.max_diff_chars),
        }

    encoded = json.dumps(packet, ensure_ascii=False, indent=2)
    if len(encoded) > args.max_input_chars:
        git_section = packet.get("git", {})
        diff_section = git_section.get("diff", {}) if isinstance(git_section, dict) else {}
        if isinstance(diff_section, dict) and "stdout" in diff_section:
            diff_section["stdout"] = cap_text(
                diff_section.get("stdout", ""),
                max(4_000, args.max_input_chars // 3),
                "git diff",
            )
        remaining_file_budget = max(1_000, args.max_input_chars // 4)
        for item in packet.get("included_files", []):
            content = item.get("content")
            if isinstance(content, str):
                item["content"] = cap_text(content, remaining_file_budget, item.get("path", "included file"))
        packet["packet_truncation_note"] = (
            "Packet exceeded max_input_chars; diff and included file content were further compacted before the auditor call."
        )
    return packet


def build_prompt(packet: dict[str, Any]) -> str:
    packet_json = json.dumps(packet, ensure_ascii=False, indent=2)
    lines = [
        "You are a costly frontier-model auditor invoked by Codex only at checkpoints.",
        "Codex is the main user-facing implementer. Your job is to audit the evidence",
        "packet below, not to take over the task.",
        "",
        "Rules:",
        "- Return JSON only, matching the provided schema.",
        "- Base every finding on evidence in the packet. Do not invent files or facts.",
        "- Focus on correctness, security, regressions, tests, missing evidence, and operational risk.",
        "- Be concise. Prefer a small number of high-signal findings.",
        "- Keep auditor output short: return only evidence needed for implementation decisions, not extended explanations.",
        f"- Output profile: {packet.get('output_profile', 'standard')}. Keep every field within the JSON schema limits.",
        "- If the packet is insufficient, use verdict \"needs_more_evidence\" and ask for the smallest extra snippets needed.",
        "- Include cost_control_notes explaining how Codex can avoid another expensive auditor call.",
    ]
    if packet.get("output_profile") == "compact":
        lines.extend(
            [
                "",
                "Hard compact output contract:",
                "- Decide briefly and make one schema-conforming response. Do not restate the packet or narrate analysis.",
                "- Put verdict, confidence, and summary first; preserve the required JSON envelope before optional detail.",
                "- Use at most 3 findings and 3 items in each list.",
                "- Keep summary within 500 characters, evidence within 200, and recommendations within 240.",
                "- Omit low-value observations. If there is no actionable finding, return an empty findings array.",
            ]
        )
    if packet.get("auditor_objective") == "delivery_efficiency_auditor":
        lines.extend(
            [
                "",
                "Opus minimum-completion rules:",
                "- Your primary objective is to get the user's goal completed with the fewest necessary edits, tool calls, and verification steps.",
                "- Define minimum_completion as the smallest observable end state that satisfies the explicit user request.",
                "- Set goal_satisfied=met when packet evidence already proves that state. Then keep must_do_now empty, use verdict=approve unless a material defect is evidenced, and recommend stopping.",
                "- Put only true completion blockers in must_do_now, with at most 2 items. Put every optional improvement in defer_or_drop.",
                "- Do not invent generic next actions. If legacy next_actions is present, it must be empty when the goal is met and must not exceed must_do_now otherwise.",
                "- Prefer finishing the current task over improving architecture, coverage, documentation, generality, or future readiness.",
                "- Do not turn uncertainty about optional quality improvements into a blocker. Defer them unless a material correctness or safety risk is evidenced.",
                "- Optimize for the simplest sufficient path to the user's actual goal.",
                "- Treat Codex's plan as a proposal. Identify unnecessary abstractions, generalization, delegation, verification, or scope expansion.",
                "- Separate must-have work from nice-to-have work and explicitly recommend what to omit or defer.",
                "- Preserve correctness and material risk controls; do not trade them away merely to reduce effort.",
                "- If a better approach exists, state it briefly without silently widening or transforming the task.",
                "- Prefer one concrete next action that closes the goal over a larger framework or speculative future-proofing.",
            ]
        )
    elif packet.get("auditor_objective") == "direction_and_long_horizon_auditor":
        lines.extend(
            [
                "",
                "Fable direction rules:",
                "- Emphasize project direction, strategic risks, sequencing, and long-horizon consequences.",
                "- Challenge the current path only when the evidence supports a materially better direction.",
            ]
        )
    if packet.get("audit_kind") == "checkpoint":
        lines.extend(
            [
                "",
                "Autonomy checkpoint rules:",
                "- Keep the review verdict separate from autonomy_decision.",
                "- Pick exactly one autonomy_decision: complete, continue, pivot, stop, ask_user, or escalate_budget.",
                "- Answer the single decision_question from the packet; do not broaden the task.",
                "- Use complete whenever the explicit user goal's minimum completion is already evidenced. Complete means finish and report to the user, not start another improvement cycle.",
                "- Prefer continue when the current plan is sound and missing evidence is not blocking.",
                "- Use pivot only when a better path is justified by packet evidence.",
                "- Use stop or ask_user only for material risk, missing authority, or unclear user intent.",
                "- Use escalate_budget only when the next Fable call would clearly change the outcome.",
                "- Treat Codex's preferred option as a hypothesis to test, not an instruction to continue.",
                "- If evidence anchors are absent, mark grounding as self_report_only or insufficient.",
            ]
        )
    lines.extend(
        [
            "",
            "AUDIT_PACKET_JSON:",
            "```json",
            packet_json,
            "```",
        ]
    )
    return "\n".join(lines)


def packet_stats(packet: dict[str, Any], prompt: str) -> dict[str, Any]:
    packet_json = json.dumps(packet, ensure_ascii=False, indent=2)
    git_section = packet.get("git", {})
    diff_section = git_section.get("diff", {}) if isinstance(git_section, dict) else {}
    diff_stdout = diff_section.get("stdout", "") if isinstance(diff_section, dict) else ""
    included_chars = 0
    for item in packet.get("included_files", []):
        content = item.get("content", "")
        if isinstance(content, str):
            included_chars += len(content)
    return {
        "packet_chars": len(packet_json),
        "prompt_chars": len(prompt),
        "estimated_prompt_tokens": estimate_tokens(prompt),
        "packet_sha256": hashlib.sha256(packet_json.encode("utf-8")).hexdigest(),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "diff_chars": len(diff_stdout) if isinstance(diff_stdout, str) else 0,
        "included_file_chars": included_chars,
        "max_input_chars": packet.get("limits", {}).get("max_input_chars"),
    }


def claude_version_status(args: argparse.Namespace, cwd: Path) -> dict[str, Any]:
    required = (2, 1, 219)
    claude_bin = shutil.which(args.claude_bin) or args.claude_bin
    result = run_cmd([claude_bin, "--version"], cwd, timeout_sec=10, max_chars=2_000)
    output = "\n".join(str(result.get(key) or "") for key in ("stdout", "stderr"))
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", output)
    if result.get("returncode") != 0 or not match:
        return {
            "ok": False,
            "required": ".".join(map(str, required)),
            "detected": "unknown",
            "message": "Claude Code version could not be determined; Opus 5 requires Claude Code 2.1.219 or later.",
        }
    detected_tuple = tuple(int(match.group(index)) for index in range(1, 4))
    detected = ".".join(map(str, detected_tuple))
    return {
        "ok": detected_tuple >= required,
        "required": ".".join(map(str, required)),
        "detected": detected,
        "message": (
            f"Claude Code {detected} supports Opus 5."
            if detected_tuple >= required
            else f"Claude Code {detected} is too old for Opus 5; update to 2.1.219 or later."
        ),
    }


def preflight_checks(packet: dict[str, Any], prompt: str, args: argparse.Namespace) -> dict[str, Any]:
    stats = packet_stats(packet, prompt)
    issues: list[str] = []
    warnings: list[str] = []
    git_section = packet.get("git", {})
    git_omitted = isinstance(git_section, dict) and git_section.get("omitted") is True
    model_lower = str(args.model).lower()
    budget_usd = parse_usd(args.max_budget_usd)
    estimate = budget_estimate(stats, args)
    stats["budget_estimate"] = estimate
    if is_fable_model(args.model) and not getattr(args, "allow_paid_fable", False):
        warnings.append(
            "Fable is metered. Live execution requires the per-run --allow-paid-fable flag "
            "or -AllowPaidFable on the generated send-live.ps1 script."
        )
    if expected_primary_model(args.model) == "claude-opus-5" and (args.call or args.preflight):
        version_status = claude_version_status(args, Path.cwd().resolve())
        stats["claude_version"] = version_status
        if not version_status["ok"]:
            if args.call and args.live_execution == "auto" and not args.mock:
                issues.append(version_status["message"])
            else:
                warnings.append(version_status["message"])

    if stats["estimated_prompt_tokens"] > args.max_live_prompt_tokens:
        issues.append(
            f"Estimated prompt tokens {stats['estimated_prompt_tokens']} exceed --max-live-prompt-tokens {args.max_live_prompt_tokens}."
        )
    if ("opus" in model_lower or "fable" in model_lower) and budget_usd < DEFAULT_OPUS_FABLE_MIN_BUDGET_USD:
        warnings.append(
            f"Max budget ${budget_usd:.2f} is below the observed Opus/Fable live-call floor; use at least ${DEFAULT_OPUS_FABLE_MIN_BUDGET_USD:.2f}."
        )
    minimum_budget = estimate["estimated_min_budget_usd"]
    if ("opus" in model_lower or "fable" in model_lower) and 0 < budget_usd < minimum_budget:
        warnings.append(
            f"Max budget ${budget_usd:.2f} is below the reserved-output minimum ${minimum_budget:.2f}; live calls will stop unless --allow-budget-risk is passed."
        )
    recommended_budget = estimate["recommended_budget_usd"]
    if ("opus" in model_lower or "fable" in model_lower) and 0 < budget_usd < recommended_budget:
        warnings.append(
            f"Max budget ${budget_usd:.2f} is below the recommended {args.audit_depth} depth budget ${recommended_budget:.2f}; budget exhaustion may leave only partial output."
        )
    if args.audit_kind == "checkpoint":
        if not args.decision_question:
            warnings.append("Checkpoint audit has no explicit --decision-question; Fable will infer the decision question from --goal.")
        if len(args.decision_option or []) < 2:
            warnings.append("Checkpoint audit works best with at least two --decision-option values.")
        if not (args.evidence_anchor or stats["diff_chars"] or stats["included_file_chars"]):
            warnings.append(
                "Checkpoint audit has no ground-truth evidence anchors, diff, or included file content; autonomy decisions should be treated as advisory."
            )
    if not git_omitted and not args.allow_git_metadata_send:
        warnings.append(
            "Packet contains git metadata. Claude/Fable repo-context sending is allowed by project policy; pass --allow-git-metadata-send to silence this warning."
        )
    if stats["included_file_chars"] > 0 and not args.allow_file_content_send:
        warnings.append(
            "Packet contains included file content. Claude/Fable file-context sending is allowed by project policy; pass --allow-file-content-send to silence this warning."
        )
    if packet.get("cwd") != "[hidden]" and not args.allow_cwd_send:
        warnings.append(
            "Packet includes the workspace path. Claude/Fable cwd sending is allowed by project policy; pass --allow-cwd-send to silence this warning."
        )
    if args.tools != "" and not args.allow_claude_tools:
        issues.append("Claude tools are enabled; pass --allow-claude-tools for live external calls.")
    if args.permission_mode != "dontAsk" and not args.allow_claude_permissions:
        issues.append("Claude permission mode is not dontAsk; pass --allow-claude-permissions for live external calls.")
    if args.no_safe_mode and not args.allow_no_safe_mode:
        issues.append("Claude safe-mode is disabled; pass --allow-no-safe-mode for live external calls.")
    if OPENAI_KEY_RE.search(prompt):
        issues.append("Prompt still contains an OpenAI-style secret key.")
    if BEARER_RE.search(prompt):
        issues.append("Prompt still contains a bearer token.")
    if PRIVATE_KEY_BLOCK_RE.search(prompt):
        issues.append("Prompt still contains a private key block.")
    if AWS_ACCESS_KEY_RE.search(prompt):
        issues.append("Prompt still contains an AWS access key.")
    if GITHUB_TOKEN_RE.search(prompt):
        issues.append("Prompt still contains a GitHub token.")
    if GOOGLE_API_KEY_RE.search(prompt):
        issues.append("Prompt still contains a Google API key.")

    return {
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
        "stats": stats,
    }


def safe_slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip().lower())
    slug = slug.strip("-")[:48]
    return slug or "audit"


def flag_present(argv: list[str], flag: str) -> bool:
    prefix = f"{flag}="
    return any(item == flag or item.startswith(prefix) for item in argv)


def min_decimal_string(current: str, cap: str) -> str:
    try:
        return str(min(float(current), float(cap)))
    except ValueError:
        return cap


def parse_usd(raw: Any) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = json.loads(json.dumps(base))
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def resolve_config_path(cwd: Path, explicit: str | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_path = env_with_legacy("FRONTIER_AUDITOR_CONFIG", "FABLE_AUDITOR_CONFIG")
    if env_path and not explicit:
        candidates.append(Path(env_path))
    candidates.extend(
        [
            cwd / ".ai" / FRONTIER_AUDITOR_DIRNAME / "config.json",
            cwd / ".ai" / LEGACY_AUDITOR_DIRNAME / "config.json",
            Path(__file__).resolve().with_name(DEFAULT_CONFIG_FILENAME),
        ]
    )
    for candidate in candidates:
        resolved = candidate if candidate.is_absolute() else (cwd / candidate)
        if resolved.is_file():
            return resolved.resolve()
    if explicit:
        raise SystemExit(f"Auditor config file not found: {explicit}")
    return None


def load_auditor_config(cwd: Path, explicit: str | None = None) -> tuple[dict[str, Any], Path | None]:
    path = resolve_config_path(cwd, explicit)
    config = json.loads(json.dumps(DEFAULT_AUDITOR_CONFIG))
    if path is None:
        return config, None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Invalid auditor config {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise SystemExit(f"Auditor config must be a JSON object: {path}")
    return merge_config(config, loaded), path


def apply_auditor_config(args: argparse.Namespace, argv: list[str], cwd: Path) -> None:
    config, config_path = load_auditor_config(cwd, args.config)
    profiles = config.get("profiles") if isinstance(config.get("profiles"), dict) else {}
    explicit_profile = flag_present(argv, "--auditor-profile")
    explicit_model = flag_present(argv, "--model")
    env_model = env_with_legacy("FRONTIER_AUDITOR_MODEL", "FABLE_AUDITOR_MODEL")
    profile_name = args.auditor_profile or str(config.get("active_profile") or "opus5")
    if explicit_model and not explicit_profile:
        requested_primary = expected_primary_model(args.model)
        for candidate_name, candidate in profiles.items():
            if (
                isinstance(candidate, dict)
                and expected_primary_model(str(candidate.get("model") or "")) == requested_primary
            ):
                profile_name = str(candidate_name)
                break
    elif env_model and not explicit_profile:
        for candidate_name, candidate in profiles.items():
            if isinstance(candidate, dict) and str(candidate.get("model") or "").lower() == env_model.lower():
                profile_name = str(candidate_name)
                break
    profile = profiles.get(profile_name)
    if not isinstance(profile, dict):
        raise SystemExit(f"Unknown auditor profile {profile_name!r} in {config_path or 'built-in config'}")

    if not flag_present(argv, "--model"):
        args.model = str(profile.get("model") or "claude-opus-5") if explicit_profile else (env_model or str(profile.get("model") or "claude-opus-5"))
    if not flag_present(argv, "--live-execution"):
        args.live_execution = str(config.get("live_execution") or "manual")
    if args.live_execution not in {"manual", "auto"}:
        raise SystemExit("live_execution must be manual or auto")

    conversation = config.get("conversation") if isinstance(config.get("conversation"), dict) else {}
    args.conversation_enabled = bool(conversation.get("enabled", True))
    args.conversation_max_turns = int(conversation.get("max_turns", 24))
    args.conversation_max_user_chars = int(conversation.get("max_user_chars", 48_000))
    args.conversation_max_assistant_chars = int(conversation.get("max_assistant_chars", 16_000))
    args.conversation_assistant_chars_per_turn = int(conversation.get("assistant_chars_per_turn", 1_200))
    args.auditor_profile = profile_name
    args.auditor_profile_settings = profile
    args.auditor_config = config
    args.auditor_config_path = str(config_path) if config_path else "built-in"
    args.profile_depth_defaults = profile.get("depth_overrides") if isinstance(profile.get("depth_overrides"), dict) else {}


def read_conversation_history(args: argparse.Namespace, cwd: Path) -> dict[str, Any]:
    if not getattr(args, "conversation_enabled", True):
        return {"enabled": False, "turns": [], "turn_count": 0}
    raw: Any = None
    source = "none"
    if args.conversation_json:
        source = "inline-json"
        try:
            raw = json.loads(args.conversation_json)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Invalid --conversation-json: {exc}") from exc
    elif args.conversation_file:
        source_path = Path(args.conversation_file)
        if not source_path.is_absolute():
            source_path = cwd / source_path
        source_path = source_path.resolve()
        try:
            source_path.relative_to(cwd.resolve())
        except ValueError as exc:
            raise SystemExit("--conversation-file must stay inside the current workspace") from exc
        try:
            raw = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"Invalid conversation file {source_path}: {exc}") from exc
        source = str(source_path)
    if raw is None:
        return {"enabled": True, "source": source, "turns": [], "turn_count": 0}
    turns = raw.get("turns") if isinstance(raw, dict) else raw
    if not isinstance(turns, list):
        raise SystemExit("Conversation history must be an array or an object with a turns array")

    selected = [turn for turn in turns if isinstance(turn, dict)][-max(1, args.conversation_max_turns) :]
    normalized_reversed: list[dict[str, Any]] = []
    user_remaining = max(0, args.conversation_max_user_chars)
    assistant_remaining = max(0, args.conversation_max_assistant_chars)
    omitted = max(0, len(turns) - len(selected))
    for turn in reversed(selected):
        role = str(turn.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            omitted += 1
            continue
        content = str(turn.get("content") or "")
        item: dict[str, Any] = {"role": role}
        if turn.get("timestamp"):
            item["timestamp"] = str(turn.get("timestamp"))
        if role == "user":
            if user_remaining <= 0:
                omitted += 1
                continue
            kept = cap_text(content, user_remaining, "user prompt")
            user_remaining -= len(kept)
            item["content"] = kept
            item["representation"] = "full_prompt"
        else:
            if assistant_remaining <= 0:
                omitted += 1
                continue
            summary = str(turn.get("summary") or content)
            turn_cap = min(assistant_remaining, max(1, args.conversation_assistant_chars_per_turn))
            kept = cap_text(summary, turn_cap, "Codex response summary")
            assistant_remaining -= len(kept)
            item["content"] = kept
            item["representation"] = "summary"
        normalized_reversed.append(item)
    normalized = list(reversed(normalized_reversed))
    return {
        "enabled": True,
        "source": source,
        "turns": normalized,
        "turn_count": len(normalized),
        "omitted_turns": omitted,
        "user_chars": sum(len(item.get("content", "")) for item in normalized if item.get("role") == "user"),
        "assistant_summary_chars": sum(
            len(item.get("content", "")) for item in normalized if item.get("role") == "assistant"
        ),
        "policy": "User prompts are retained in full within the total cap; Codex responses use caller summaries or bounded excerpts.",
    }


def cap_conversation_context(context: dict[str, Any], max_chars: int) -> dict[str, Any]:
    turns = list(context.get("turns") or [])
    removed = 0
    while len(json.dumps(turns, ensure_ascii=False)) > max_chars and len(turns) > 1:
        turns.pop(0)
        removed += 1
    if turns and len(json.dumps(turns, ensure_ascii=False)) > max_chars:
        item = dict(turns[0])
        item["content"] = cap_text(str(item.get("content") or ""), max(1, max_chars // 2), "conversation turn")
        turns[0] = item
    result = dict(context)
    result["turns"] = turns
    result["turn_count"] = len(turns)
    result["omitted_turns"] = int(result.get("omitted_turns") or 0) + removed
    result["packet_char_cap"] = max_chars
    result["user_chars"] = sum(len(item.get("content", "")) for item in turns if item.get("role") == "user")
    result["assistant_summary_chars"] = sum(
        len(item.get("content", "")) for item in turns if item.get("role") == "assistant"
    )
    return result


def project_policy_path(cwd: Path) -> Path:
    current = cwd / ".ai" / FRONTIER_AUDITOR_DIRNAME / "project-policy.json"
    legacy = cwd / ".ai" / LEGACY_AUDITOR_DIRNAME / "project-policy.json"
    return legacy if legacy.is_file() and not current.is_file() else current


def load_project_policy(cwd: Path) -> dict[str, Any] | None:
    path = project_policy_path(cwd)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and data.get("approved") is True:
        return data
    return None


def write_project_policy(cwd: Path, scope: str = "project") -> dict[str, Any]:
    policy = {
        "policy_version": 1,
        "approved": True,
        "approved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "cwd": str(cwd),
        "scope": scope,
        "allowed_routes": ["Claude Code", "Anthropic Claude/Fable"],
        "excluded": ["credentials", "auth tokens", "private keys"],
        "notes": (
            "Claude/Fable is treated as a trusted Codex-equivalent auditor for this project. "
            "Concrete credentials remain excluded and are still redacted/blocked."
        ),
    }
    path = project_policy_path(cwd)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, policy)
    return policy


def apply_project_policy_to_args(args: argparse.Namespace, cwd: Path) -> dict[str, Any] | None:
    policy = load_project_policy(cwd)
    if not policy:
        return None
    args.allow_external_send = True
    args.allow_git_metadata_send = True
    args.allow_file_content_send = True
    args.allow_cwd_send = True
    return policy


def default_audit_depth(args: argparse.Namespace) -> str:
    if args.audit_depth:
        return args.audit_depth
    if args.preset == "minimal":
        return "quick"
    if args.preset == "checkpoint":
        return "standard"
    if args.preset == "final":
        return "deep"
    return "standard"


def apply_audit_depth(args: argparse.Namespace, argv: list[str]) -> None:
    args.audit_depth = default_audit_depth(args)
    defaults = dict(AUDIT_DEPTH_DEFAULTS[args.audit_depth])
    profile_depths = getattr(args, "profile_depth_defaults", {})
    profile_defaults = profile_depths.get(args.audit_depth) if isinstance(profile_depths, dict) else None
    if isinstance(profile_defaults, dict):
        defaults.update(profile_defaults)
    if not flag_present(argv, "--max-input-chars"):
        args.max_input_chars = defaults["max_input_chars"]
    if not flag_present(argv, "--max-diff-chars"):
        args.max_diff_chars = defaults["max_diff_chars"]
    if not flag_present(argv, "--max-file-chars"):
        args.max_file_chars = defaults["max_file_chars"]
    if not flag_present(argv, "--max-live-prompt-tokens"):
        args.max_live_prompt_tokens = defaults["max_live_prompt_tokens"]
    if not flag_present(argv, "--max-budget-usd"):
        args.max_budget_usd = defaults["max_budget_usd"]
    if not flag_present(argv, "--timeout-sec"):
        args.timeout_sec = defaults["timeout_sec"]
    if args.output_profile is None:
        args.output_profile = defaults["output_profile"]
    if args.effort is None:
        args.effort = str(defaults.get("effort") or "medium")
    if not flag_present(argv, "--max-turns"):
        args.max_turns = int(defaults.get("max_turns") or 4)
    if not flag_present(argv, "--reserved-output-tokens"):
        args.reserved_output_tokens = default_reserved_output_tokens(args.audit_depth, args.output_profile)


def apply_context_profile(args: argparse.Namespace, argv: list[str]) -> None:
    if args.context_profile == "summary-only":
        args.no_git = True
        args.hide_cwd = True
        if not flag_present(argv, "--max-diff-chars"):
            args.max_diff_chars = 0
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 0
    elif args.context_profile == "no-file":
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 0


def recommended_budget_for_depth(audit_depth: str) -> float:
    defaults = AUDIT_DEPTH_DEFAULTS.get(audit_depth, AUDIT_DEPTH_DEFAULTS["standard"])
    return parse_usd(defaults["max_budget_usd"])


def model_pricing(args: argparse.Namespace) -> tuple[float, float]:
    restored = getattr(args, "restored_model_pricing", None)
    if (
        isinstance(restored, tuple)
        and len(restored) == 2
        and parse_usd(restored[0]) > 0
        and parse_usd(restored[1]) > 0
    ):
        return parse_usd(restored[0]), parse_usd(restored[1])
    model = str(getattr(args, "model", "")).lower()
    if "fable" in model:
        return 10.0, 50.0
    if "opus" in model:
        return 5.0, 25.0
    profile = getattr(args, "auditor_profile_settings", {})
    if isinstance(profile, dict):
        input_rate = parse_usd(profile.get("input_usd_per_mtok"))
        output_rate = parse_usd(profile.get("output_usd_per_mtok"))
        if input_rate > 0 and output_rate > 0:
            return input_rate, output_rate
    return 5.0, 25.0


def expected_output_tokens(audit_depth: str, output_profile: str) -> int:
    return EXPECTED_OUTPUT_TOKENS_BY_DEPTH_PROFILE.get(
        (audit_depth, output_profile),
        EXPECTED_OUTPUT_TOKENS_BY_DEPTH_PROFILE[("standard", "compact")],
    )


def default_reserved_output_tokens(audit_depth: str, output_profile: str) -> int:
    return RESERVED_OUTPUT_TOKENS_BY_DEPTH_PROFILE.get(
        (audit_depth, output_profile),
        RESERVED_OUTPUT_TOKENS_BY_DEPTH_PROFILE[("standard", "compact")],
    )


def depth_budget_floor(args: argparse.Namespace) -> float:
    restored = parse_usd(getattr(args, "restored_budget_floor_usd", 0))
    if restored > 0:
        return restored
    profile_depths = getattr(args, "profile_depth_defaults", {})
    profile_depth = profile_depths.get(args.audit_depth) if isinstance(profile_depths, dict) else None
    profile_budget = parse_usd(profile_depth.get("max_budget_usd")) if isinstance(profile_depth, dict) else 0.0
    if profile_budget > 0:
        return profile_budget
    return recommended_budget_for_depth(args.audit_depth)


def budget_estimate(stats: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    prompt_tokens = int(stats.get("estimated_prompt_tokens") or 0)
    expected_tokens = int(
        getattr(args, "restored_expected_output_tokens", None)
        or expected_output_tokens(args.audit_depth, getattr(args, "output_profile", "compact"))
    )
    reserved_output_tokens = int(
        getattr(args, "reserved_output_tokens", None)
        or default_reserved_output_tokens(args.audit_depth, getattr(args, "output_profile", "compact"))
    )
    depth_budget = depth_budget_floor(args)
    input_rate, output_rate = model_pricing(args)
    cache_creation_rate = input_rate * 2.0
    cache_read_rate = input_rate * 0.1
    auxiliary_input_rate = 1.0
    minimum_cache_creation_tokens = prompt_tokens + 10_000
    expected_cache_creation_tokens = max(int(prompt_tokens * 2.10), prompt_tokens + 12_000)
    expected_cache_read_tokens = max(prompt_tokens * 2, prompt_tokens + 16_000)
    expected_auxiliary_input_tokens = int(prompt_tokens * 1.5)
    raw_minimum = (
        prompt_tokens * input_rate
        + minimum_cache_creation_tokens * cache_creation_rate
        + reserved_output_tokens * output_rate
        + expected_auxiliary_input_tokens * auxiliary_input_rate
    ) / 1_000_000
    raw_expected = (
        prompt_tokens * input_rate
        + expected_cache_creation_tokens * cache_creation_rate
        + expected_cache_read_tokens * cache_read_rate
        + expected_tokens * output_rate
        + expected_auxiliary_input_tokens * auxiliary_input_rate
    ) / 1_000_000
    cost_components = {
        "primary_input_usd": round(prompt_tokens * input_rate / 1_000_000, 6),
        "cache_creation_usd": round(expected_cache_creation_tokens * cache_creation_rate / 1_000_000, 6),
        "cache_read_usd": round(expected_cache_read_tokens * cache_read_rate / 1_000_000, 6),
        "primary_output_usd": round(expected_tokens * output_rate / 1_000_000, 6),
        "auxiliary_input_usd": round(
            expected_auxiliary_input_tokens * auxiliary_input_rate / 1_000_000,
            6,
        ),
        "raw_expected_total_usd": round(raw_expected, 6),
    }
    # Claude Code bills cumulative reasoning/schema turns, cache traffic, and a
    # small Haiku routing pass. The additive cache floors and output reserve are
    # calibrated from the checked-in 0.3.3 quick-budget failure fixture.
    minimum = 0.03 + raw_minimum * 1.05
    scaled_budget = 0.05 + raw_expected * 1.10
    minimum = max(DEFAULT_OPUS_FABLE_MIN_BUDGET_USD, minimum)
    recommended = max(depth_budget, scaled_budget, minimum)
    max_budget = parse_usd(getattr(args, "max_budget_usd", 0))
    if max_budget <= 0:
        budget_status = "unknown"
    elif max_budget < minimum:
        budget_status = "insufficient"
    elif max_budget < recommended:
        budget_status = "below_recommended"
    else:
        budget_status = "ok"
    return {
        "budget_estimator_version": 4,
        "estimated_min_budget_usd": round(minimum, 3),
        "recommended_budget_usd": round(recommended, 3),
        "expected_output_tokens": expected_tokens,
        "reserved_output_tokens": reserved_output_tokens,
        "estimated_total_tokens_with_reserve": prompt_tokens + reserved_output_tokens,
        "estimated_cache_creation_tokens": expected_cache_creation_tokens,
        "estimated_cache_read_tokens": expected_cache_read_tokens,
        "estimated_auxiliary_input_tokens": expected_auxiliary_input_tokens,
        "max_budget_usd": round(max_budget, 3),
        "budget_status": budget_status,
        "input_usd_per_mtok": input_rate,
        "output_usd_per_mtok": output_rate,
        "cache_creation_usd_per_mtok": cache_creation_rate,
        "cache_read_usd_per_mtok": cache_read_rate,
        "auxiliary_input_usd_per_mtok": auxiliary_input_rate,
        "cache_creation_prompt_multiplier": 2.10,
        "cache_read_prompt_multiplier": 2.0,
        "auxiliary_input_prompt_multiplier": 1.5,
        "calibration_source": "quick_budget_failure_v033",
        "cost_components_usd": cost_components,
    }


def budget_gate_reason(stats: dict[str, Any], args: argparse.Namespace) -> str:
    model_lower = str(args.model).lower()
    if "opus" not in model_lower and "fable" not in model_lower:
        return ""
    if getattr(args, "allow_budget_risk", False):
        return ""
    estimate = stats.get("budget_estimate") or {}
    if estimate.get("budget_status") == "insufficient":
        return "budget_reserve_insufficient"
    if estimate.get("budget_status") == "below_recommended":
        return "budget_below_recommended"
    return ""


def budget_gate_message(reason: str, stats: dict[str, Any], args: argparse.Namespace) -> str:
    estimate = stats.get("budget_estimate") or {}
    if reason == "budget_below_recommended":
        threshold = estimate.get("recommended_budget_usd", 0)
        label = f"recommended {args.audit_depth} depth budget"
    else:
        threshold = estimate.get("estimated_min_budget_usd", 0)
        label = "reserved-output minimum"
    return (
        f"Max budget {format_usd(args.max_budget_usd)} is below the {label} "
        f"({format_usd(args.max_budget_usd)} < {format_usd(threshold)})."
    )


def budget_reserve_insufficient(stats: dict[str, Any], args: argparse.Namespace) -> bool:
    return bool(budget_gate_reason(stats, args))


def is_fable_model(model: str) -> bool:
    return expected_primary_model(model) == "claude-fable-5"


def paid_fable_opt_in_required(args: argparse.Namespace) -> bool:
    return is_fable_model(args.model) and not bool(getattr(args, "allow_paid_fable", False))


def expected_primary_model(model: str) -> str:
    normalized = str(model or "").strip().lower()
    if normalized.startswith("claude-fable-5"):
        return "claude-fable-5"
    if normalized.startswith("claude-opus-5"):
        return "claude-opus-5"
    if normalized.startswith("claude-opus-4-8"):
        return "claude-opus-4-8"
    return EXPECTED_PRIMARY_MODELS.get(normalized, str(model or "").strip())


def model_key_matches(model_key: str, expected: str) -> bool:
    key = str(model_key or "").lower()
    expected_lower = str(expected or "").lower()
    return key == expected_lower or key.startswith(f"{expected_lower}-")


def is_auxiliary_model(model_key: str) -> bool:
    return str(model_key or "").lower().startswith("claude-haiku-")


def usage_number(entry: Any, key: str) -> float:
    if not isinstance(entry, dict):
        return 0.0
    value = entry.get(key, 0)
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def usage_has_activity(entry: Any) -> bool:
    return any(
        usage_number(entry, key) > 0
        for key in (
            "inputTokens",
            "outputTokens",
            "cacheCreationInputTokens",
            "cacheReadInputTokens",
            "costUSD",
        )
    )


def summarize_model_usage(claude_json: Any, requested_model: str) -> dict[str, Any]:
    expected = expected_primary_model(requested_model)
    raw_usage = claude_json.get("modelUsage") if isinstance(claude_json, dict) else None
    if not isinstance(raw_usage, dict) or not raw_usage:
        return {
            "requested_model": requested_model,
            "expected_primary_model": expected,
            "fallback_status": "unknown",
            "actual_primary_models": [],
            "auxiliary_models": [],
            "fallback_models": [],
            "actual_models": [],
            "total_cost_usd": parse_usd(claude_json.get("total_cost_usd") if isinstance(claude_json, dict) else None),
            "output_tokens": 0,
            "model_usage_summary": [],
        }

    rows: list[dict[str, Any]] = []
    actual_primary: list[str] = []
    auxiliary: list[str] = []
    fallback_models: list[str] = []
    expected_present = False
    summed_cost = 0.0
    output_tokens = 0

    for model_key, entry in raw_usage.items():
        active = usage_has_activity(entry)
        input_tokens = int(usage_number(entry, "inputTokens"))
        output = int(usage_number(entry, "outputTokens"))
        cache_creation = int(usage_number(entry, "cacheCreationInputTokens"))
        cache_read = int(usage_number(entry, "cacheReadInputTokens"))
        cost = usage_number(entry, "costUSD")
        summed_cost += cost
        output_tokens += output

        if is_auxiliary_model(model_key):
            role = "auxiliary"
            if active:
                auxiliary.append(model_key)
        elif model_key_matches(model_key, expected):
            role = "expected_primary"
            if active:
                expected_present = True
                actual_primary.append(model_key)
        else:
            role = "fallback"
            if active:
                fallback_models.append(model_key)
                actual_primary.append(model_key)

        rows.append(
            {
                "model": model_key,
                "role": role,
                "inputTokens": input_tokens,
                "outputTokens": output,
                "cacheCreationInputTokens": cache_creation,
                "cacheReadInputTokens": cache_read,
                "costUSD": cost,
                "active": active,
            }
        )

    if expected_present and fallback_models:
        fallback_status = "mixed"
    elif expected_present:
        fallback_status = "none"
    elif fallback_models:
        fallback_status = "fallback"
    else:
        fallback_status = "unknown"

    total_cost = parse_usd(claude_json.get("total_cost_usd") if isinstance(claude_json, dict) else None)
    if total_cost <= 0:
        total_cost = summed_cost

    return {
        "requested_model": requested_model,
        "expected_primary_model": expected,
        "fallback_status": fallback_status,
        "actual_primary_models": actual_primary,
        "auxiliary_models": auxiliary,
        "fallback_models": fallback_models,
        "actual_models": [row["model"] for row in rows if row["active"]],
        "total_cost_usd": total_cost,
        "output_tokens": output_tokens,
        "model_usage_summary": rows,
    }


def audit_schema_for_profile(
    output_profile: str,
    audit_kind: str = "review",
    auditor_objective: str = "general_review",
) -> dict[str, Any]:
    if output_profile == "compact":
        schema = json.loads(json.dumps(AUDIT_SCHEMA))
    else:
        schema = json.loads(json.dumps(AUDIT_SCHEMA))
        schema["properties"]["summary"]["maxLength"] = 1200
        schema["properties"]["findings"]["maxItems"] = 6
        finding_props = schema["properties"]["findings"]["items"]["properties"]
        finding_props["title"]["maxLength"] = 120
        finding_props["evidence"]["maxLength"] = 500
        finding_props["recommendation"]["maxLength"] = 600
        for key in ("missing_evidence", "next_actions", "cost_control_notes"):
            schema["properties"][key]["maxItems"] = 6
            schema["properties"][key]["items"]["maxLength"] = 300
    if audit_kind == "checkpoint":
        rationale_len = 500 if output_profile == "compact" else 800
        schema["required"].extend(
            [
                "autonomy_decision",
                "decision_confidence",
                "decision_rationale",
                "decision_question",
                "chosen_option",
                "grounding",
                "next_checkpoint_trigger",
            ]
        )
        schema["properties"].update(
            {
                "autonomy_decision": {"type": "string", "enum": list(AUTONOMY_DECISIONS)},
                "decision_confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                "decision_rationale": {"type": "string", "maxLength": rationale_len},
                "decision_question": {"type": "string", "maxLength": 300},
                "chosen_option": {"type": "string", "maxLength": 300},
                "grounding": {"type": "string", "enum": ["anchored", "self_report_only", "insufficient"]},
                "next_checkpoint_trigger": {"type": "string", "maxLength": 300},
            }
        )
    if auditor_objective == "delivery_efficiency_auditor":
        for generic_followup in ("missing_evidence", "next_actions", "cost_control_notes"):
            schema["required"].remove(generic_followup)
        schema["required"].extend(
            ["goal_satisfied", "minimum_completion", "must_do_now", "defer_or_drop"]
        )
        schema["properties"].update(
            {
                "goal_satisfied": {"type": "string", "enum": list(DELIVERY_GOAL_STATES)},
                "minimum_completion": {"type": "string", "maxLength": 300},
                "must_do_now": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 180},
                    "maxItems": 2,
                },
                "defer_or_drop": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 180},
                    "maxItems": 3,
                },
            }
        )
    return schema


def apply_preset(args: argparse.Namespace, argv: list[str]) -> None:
    if not args.preset:
        return

    if args.preset == "checkpoint":
        args.hide_cwd = True
        if not flag_present(argv, "--audit-kind"):
            args.audit_kind = "checkpoint"
        if not flag_present(argv, "--max-input-chars"):
            args.max_input_chars = 12_000
        if not flag_present(argv, "--max-diff-chars"):
            args.max_diff_chars = 4_000
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 2_000
        if not flag_present(argv, "--max-live-prompt-tokens"):
            args.max_live_prompt_tokens = 3_500
        if not flag_present(argv, "--max-budget-usd"):
            args.max_budget_usd = min_decimal_string(str(args.max_budget_usd), "0.18")
        return

    if args.preset == "minimal":
        args.no_git = True
        args.hide_cwd = True
        if not flag_present(argv, "--max-input-chars"):
            args.max_input_chars = 4_000
        if not flag_present(argv, "--max-diff-chars"):
            args.max_diff_chars = 0
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 1_000
        if not flag_present(argv, "--max-live-prompt-tokens"):
            args.max_live_prompt_tokens = 1_000
        if not flag_present(argv, "--max-budget-usd"):
            args.max_budget_usd = min_decimal_string(str(args.max_budget_usd), "0.08")
        return

    if args.preset == "diff":
        args.hide_cwd = True
        if not flag_present(argv, "--max-input-chars"):
            args.max_input_chars = 20_000
        if not flag_present(argv, "--max-diff-chars"):
            args.max_diff_chars = 12_000
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 4_000
        if not flag_present(argv, "--max-live-prompt-tokens"):
            args.max_live_prompt_tokens = 6_000
        if not flag_present(argv, "--max-budget-usd"):
            args.max_budget_usd = min_decimal_string(str(args.max_budget_usd), "0.08")
        return

    if args.preset == "final":
        args.hide_cwd = True
        if not flag_present(argv, "--max-input-chars"):
            args.max_input_chars = 60_000
        if not flag_present(argv, "--max-diff-chars"):
            args.max_diff_chars = 40_000
        if not flag_present(argv, "--max-file-chars"):
            args.max_file_chars = 12_000
        if not flag_present(argv, "--max-live-prompt-tokens"):
            args.max_live_prompt_tokens = 15_000
        if not flag_present(argv, "--max-budget-usd"):
            args.max_budget_usd = min_decimal_string(str(args.max_budget_usd), "0.15")


def write_text_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding=encoding)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_json(path: Path, data: Any) -> None:
    write_text_atomic(
        path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def extract_verdict(run_result: dict[str, Any] | None) -> str:
    if not run_result:
        return "not_run"
    auditor = run_result.get("auditor_json")
    if isinstance(auditor, dict):
        return str(auditor.get("verdict") or "unknown")
    if run_result.get("parse_error"):
        return "parse_error"
    if run_result.get("timed_out"):
        return "timed_out"
    if run_result.get("returncode") not in (None, 0):
        return "claude_error"
    return "unknown"


def has_structured_output_failure(run_result: dict[str, Any]) -> bool:
    if run_result.get("parse_error"):
        return True
    claude_json = run_result.get("claude_json")
    if isinstance(claude_json, dict) and claude_json.get("errors"):
        return True
    return not isinstance(run_result.get("auditor_json"), dict)


def model_fallback_is_failure(telemetry: Any) -> bool:
    return isinstance(telemetry, dict) and telemetry.get("fallback_status") in {"fallback", "mixed"}


def format_usd(value: Any) -> str:
    parsed = parse_usd(value)
    if parsed <= 0:
        return "$0.000000"
    return f"${parsed:.6f}"


def fallback_analysis_text(telemetry: dict[str, Any]) -> str:
    status = telemetry.get("fallback_status", "unknown")
    expected = telemetry.get("expected_primary_model", "")
    actual = telemetry.get("actual_primary_models", [])
    fallback_models = telemetry.get("fallback_models", [])
    auxiliary = telemetry.get("auxiliary_models", [])
    if status == "none":
        return f"Configured primary model used as expected: {expected}. Auxiliary models are not counted as fallback: {', '.join(auxiliary) or 'none'}."
    if status == "fallback":
        return f"Expected {expected}, but only fallback primary model(s) appeared: {', '.join(fallback_models or actual) or 'unknown'}."
    if status == "mixed":
        return f"Expected {expected} appeared, but fallback primary model(s) also appeared: {', '.join(fallback_models) or 'unknown'}."
    return "modelUsage was missing or did not contain an active primary model, so fallback status is unknown."


def packet_summary_markdown(packet: dict[str, Any], stats: dict[str, Any]) -> list[str]:
    git_section = packet.get("git", {})
    git_omitted = isinstance(git_section, dict) and git_section.get("omitted") is True
    included_files = packet.get("included_files", [])
    notes = packet.get("notes") or ""
    conversation = packet.get("conversation_context") if isinstance(packet.get("conversation_context"), dict) else {}
    lines = [
        "| Field | Value |",
        "| --- | --- |",
        f"| Goal | {packet.get('goal', '')} |",
        f"| Goal ID | {packet.get('goal_id', '')} |",
        f"| Auditor profile | {packet.get('auditor_profile', 'custom')} |",
        f"| Conversation turns | {conversation.get('turn_count', 0)} included / {conversation.get('omitted_turns', 0)} omitted |",
        f"| Preset | {packet.get('preset', 'custom')} |",
        f"| Audit kind | {packet.get('audit_kind', 'review')} |",
        f"| Audit depth | {packet.get('audit_depth', 'standard')} |",
        f"| Context profile | {packet.get('context_profile', 'full')} |",
        f"| Output profile | {packet.get('output_profile', 'standard')} |",
        f"| Git context | {'omitted' if git_omitted else 'included'} |",
        f"| Diff chars | {stats.get('diff_chars', 0)} |",
        f"| Included files | {len(included_files) if isinstance(included_files, list) else 0} |",
        f"| Notes chars | {len(notes) if isinstance(notes, str) else 0} |",
        f"| Estimated prompt tokens | {stats.get('estimated_prompt_tokens', 0)} |",
    ]
    checkpoint = packet.get("checkpoint")
    if isinstance(checkpoint, dict):
        lines.extend(
            [
                f"| Decision question | {checkpoint.get('decision_question', '')} |",
                f"| Options | {len(checkpoint.get('options') or [])} |",
                f"| Evidence anchors | {len(checkpoint.get('evidence_anchors') or [])} |",
            ]
        )
    return lines


def model_usage_table(telemetry: dict[str, Any]) -> list[str]:
    rows = telemetry.get("model_usage_summary") or []
    lines = [
        "| Model | Role | Input | Output | Cache create | Cache read | Cost |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if not rows:
        lines.append("| n/a | n/a | 0 | 0 | 0 | 0 | $0.000000 |")
        return lines
    for row in rows:
        lines.append(
            "| {model} | {role} | {input} | {output} | {create} | {read} | {cost} |".format(
                model=row.get("model", ""),
                role=row.get("role", ""),
                input=row.get("inputTokens", 0),
                output=row.get("outputTokens", 0),
                create=row.get("cacheCreationInputTokens", 0),
                read=row.get("cacheReadInputTokens", 0),
                cost=format_usd(row.get("costUSD", 0)),
            )
        )
    return lines


def bullet_lines(items: Any) -> list[str]:
    if not isinstance(items, list) or not items:
        return ["- none"]
    return [f"- {item}" for item in items]


def auditor_output_markdown(run_result: dict[str, Any] | None) -> list[str]:
    auditor = (run_result or {}).get("auditor_json")
    if not isinstance(auditor, dict):
        text = (run_result or {}).get("auditor_text")
        if text:
            return ["Structured output was not parsed.", "", "```text", cap_text(str(text), 2_000, "auditor_text"), "```"]
        return ["No structured auditor output is available."]

    lines = [
        f"- Verdict: {auditor.get('verdict', 'unknown')}",
        f"- Confidence: {auditor.get('confidence', 'unknown')}",
        f"- Summary: {auditor.get('summary', '')}",
    ]
    if auditor.get("goal_satisfied"):
        lines.extend(
            [
                f"- Goal satisfied: {auditor.get('goal_satisfied', 'unknown')}",
                f"- Minimum completion: {auditor.get('minimum_completion', '')}",
                "",
                "### Must Do Now",
                *bullet_lines(auditor.get("must_do_now")),
                "",
                "### Defer Or Drop",
                *bullet_lines(auditor.get("defer_or_drop")),
            ]
        )
    if auditor.get("autonomy_decision"):
        lines.extend(
            [
                f"- Autonomy decision: {auditor.get('autonomy_decision', 'unknown')}",
                f"- Decision confidence: {auditor.get('decision_confidence', 'unknown')}",
                f"- Grounding: {auditor.get('grounding', 'unknown')}",
                f"- Decision question: {auditor.get('decision_question', '')}",
                f"- Chosen option: {auditor.get('chosen_option', '')}",
                f"- Decision rationale: {auditor.get('decision_rationale', '')}",
                f"- Next checkpoint trigger: {auditor.get('next_checkpoint_trigger', '')}",
            ]
        )
    lines.extend(["", "### Findings"])
    findings = auditor.get("findings") if isinstance(auditor.get("findings"), list) else []
    if not findings:
        lines.append("- none")
    for item in findings:
        if not isinstance(item, dict):
            lines.append(f"- {item}")
            continue
        lines.extend(
            [
                f"- [{item.get('severity', 'unknown')}] {item.get('title', '')}",
                f"  Evidence: {item.get('evidence', '')}",
                f"  Recommendation: {item.get('recommendation', '')}",
            ]
        )
    lines.extend(["", "### Missing Evidence", *bullet_lines(auditor.get("missing_evidence"))])
    lines.extend(["", "### Next Actions", *bullet_lines(auditor.get("next_actions"))])
    lines.extend(["", "### Cost Control Notes", *bullet_lines(auditor.get("cost_control_notes"))])
    return lines


def detect_terminal_reason(run_result: dict[str, Any] | None, args: argparse.Namespace, preflight: dict[str, Any]) -> str:
    if args.preflight:
        return "preflight_ok" if preflight.get("ok") else "preflight_blocked"
    if not run_result:
        return "skipped"
    stdout_text = ""
    claude_json = run_result.get("claude_json")
    if isinstance(claude_json, dict):
        stdout_text = json.dumps(claude_json, ensure_ascii=False)
    errors = claude_json.get("errors") if isinstance(claude_json, dict) else None
    joined_errors = " ".join(str(error) for error in errors) if isinstance(errors, list) else ""
    if run_result.get("cleanup_failed"):
        return "cleanup_failed"
    if run_result.get("timed_out"):
        return "timeout"
    if "maximum budget" in joined_errors.lower() or "max budget" in joined_errors.lower() or "maximum budget" in stdout_text.lower():
        return "max_budget"
    if run_result.get("returncode") not in (None, 0):
        policy_text = f"{joined_errors}\n{run_result.get('stderr_excerpt', '')}".lower()
        if any(marker in policy_text for marker in ("sandbox", "approval", "escalation", "external review")):
            return "external_review_blocked"
        if any(marker in policy_text for marker in ("policy", "permission", "not allowed", "refus", "safety")):
            return "policy_blocked"
        return "claude_error"
    telemetry = run_result.get("model_telemetry") if isinstance(run_result, dict) else {}
    if model_fallback_is_failure(telemetry):
        return "fallback"
    if has_structured_output_failure(run_result):
        return "malformed_output"
    if run_result.get("mock"):
        return "mock_completed"
    return "completed"


def execution_status_for_terminal_reason(terminal_reason: str) -> str:
    if terminal_reason in {"completed", "mock_completed"}:
        return "succeeded"
    if terminal_reason == "timeout":
        return "timed_out"
    if terminal_reason in NON_LIVE_TERMINAL_REASONS or terminal_reason in {
        "preflight_ok",
        "preflight_blocked",
        "skipped",
        "not_run",
    }:
        return "not_run"
    return "failed"


def structured_output_status(run_result: dict[str, Any] | None) -> str:
    if isinstance((run_result or {}).get("auditor_json"), dict):
        return "parsed"
    if not run_result:
        return "not_run"
    if run_result.get("timed_out"):
        return "missing"
    if has_structured_output_failure(run_result):
        return "malformed"
    return "missing"


def cost_status(run_result: dict[str, Any] | None) -> str:
    if not run_result or run_result.get("mock"):
        return "not_run"
    claude_json = run_result.get("claude_json")
    if isinstance(claude_json, dict) and "total_cost_usd" in claude_json:
        return "reported"
    telemetry = run_result.get("model_telemetry")
    if isinstance(telemetry, dict) and (
        telemetry.get("actual_models")
        or telemetry.get("actual_primary_models")
        or telemetry.get("model_usage_summary")
    ):
        return "reported"
    return "unknown"


def partial_output_excerpt(run_dir: Path, run_result: dict[str, Any] | None) -> str:
    if not run_result or isinstance(run_result.get("auditor_json"), dict):
        return ""
    text_parts: list[str] = []
    auditor_text = run_result.get("auditor_text")
    if auditor_text:
        text_parts.append(str(auditor_text))
    stdout_path = run_dir / "claude_stdout.txt"
    if stdout_path.is_file():
        try:
            text_parts.append(stdout_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    if not text_parts:
        return ""
    return cap_text("\n\n".join(text_parts), 2_000, "partial auditor output")


def build_run_summary(
    cwd: Path,
    run_dir: Path,
    packet: dict[str, Any],
    stats: dict[str, Any],
    preflight: dict[str, Any],
    run_result: dict[str, Any] | None,
    args: argparse.Namespace,
    terminal_reason: str,
) -> dict[str, Any]:
    telemetry = (run_result or {}).get("model_telemetry")
    if not isinstance(telemetry, dict):
        telemetry = {
            "requested_model": args.model,
            "expected_primary_model": expected_primary_model(args.model),
            "fallback_status": "not_run",
            "actual_primary_models": [],
            "actual_models": [],
            "total_cost_usd": 0,
            "output_tokens": 0,
        }
    summary_path = run_dir / "summary.json"
    report_path = run_dir / "report.md"
    policy = load_project_policy(cwd)
    auditor = (run_result or {}).get("auditor_json")
    if not isinstance(auditor, dict):
        auditor = {}
    finalization_id = str(
        (run_result or {}).get("finalization_id")
        or stats.get("finalization_id")
        or uuid.uuid4().hex
    )
    summary = {
        "summary_version": 1,
        "finalization_id": finalization_id,
        "cwd": str(cwd),
        "run_dir": str(run_dir),
        "report_path": str(report_path),
        "summary_path": str(summary_path),
        **manual_handoff_info(run_dir, cwd, args),
        "packet_path": str(run_dir / "packet.json"),
        "prompt_path": str(run_dir / "prompt.md"),
        "live_run_state_path": (
            str(run_dir / ACTIVE_RUN_STATE_FILE)
            if (run_dir / ACTIVE_RUN_STATE_FILE).is_file()
            else None
        ),
        "index_status_path": str(run_dir / "index-status.json"),
        "created_at": packet.get("created_at"),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "goal": packet.get("goal"),
        "goal_id": stats.get("goal_id") or packet.get("goal_id") or goal_id_for(packet, args),
        "preset": packet.get("preset", "custom"),
        "audit_kind": packet.get("audit_kind", getattr(args, "audit_kind", "review")),
        "audit_depth": args.audit_depth,
        "context_profile": args.context_profile,
        "auditor_profile": getattr(args, "auditor_profile", "custom"),
        "auditor_config_path": getattr(args, "auditor_config_path", "built-in"),
        "live_execution": getattr(args, "live_execution", "manual"),
        "conversation_turns": (packet.get("conversation_context") or {}).get("turn_count", 0),
        "conversation_omitted_turns": (packet.get("conversation_context") or {}).get("omitted_turns", 0),
        "approval_mode": args.approval_mode,
        "output_profile": args.output_profile,
        "effort": args.effort,
        "max_turns": args.max_turns,
        "requested_model": telemetry.get("requested_model", args.model),
        "expected_primary_model": telemetry.get("expected_primary_model", expected_primary_model(args.model)),
        "actual_primary_models": telemetry.get("actual_primary_models", []),
        "actual_models": telemetry.get("actual_models", telemetry.get("actual_primary_models", [])),
        "fallback_status": telemetry.get("fallback_status", "unknown"),
        "total_cost_usd": telemetry.get("total_cost_usd", 0),
        "cost_status": cost_status(run_result),
        "prompt_tokens_estimated": stats.get("estimated_prompt_tokens"),
        "budget_estimate": stats.get("budget_estimate", {}),
        "claude_version": stats.get("claude_version", {}),
        "reserved_output_tokens": (stats.get("budget_estimate") or {}).get("reserved_output_tokens"),
        "output_tokens": telemetry.get("output_tokens", 0),
        "verdict": extract_verdict(run_result),
        "goal_satisfied": auditor.get("goal_satisfied"),
        "minimum_completion": auditor.get("minimum_completion"),
        "must_do_now": auditor.get("must_do_now", []),
        "defer_or_drop": auditor.get("defer_or_drop", []),
        "autonomy_decision": auditor.get("autonomy_decision"),
        "decision_confidence": auditor.get("decision_confidence"),
        "decision_rationale": auditor.get("decision_rationale"),
        "decision_question": auditor.get("decision_question"),
        "chosen_option": auditor.get("chosen_option"),
        "grounding": auditor.get("grounding"),
        "next_checkpoint_trigger": auditor.get("next_checkpoint_trigger"),
        "terminal_reason": terminal_reason,
        "execution_status": execution_status_for_terminal_reason(terminal_reason),
        "structured_output_status": structured_output_status(run_result),
        "structured_verdict_available": isinstance((run_result or {}).get("auditor_json"), dict),
        "returncode": (run_result or {}).get("returncode"),
        "timed_out": (run_result or {}).get("timed_out", False),
        "cleanup_status": (run_result or {}).get("cleanup_status", "not_applicable"),
        "cleanup_failed": bool((run_result or {}).get("cleanup_failed", False)),
        "artifact_warnings": [],
        "preflight_ok": preflight.get("ok"),
        "preflight_issues": preflight.get("issues", []),
        "preflight_warnings": preflight.get("warnings", []),
        "prompt_sha256": stats.get("prompt_sha256"),
        "packet_sha256": stats.get("packet_sha256"),
        "history_gate": stats.get("history_gate", {}),
        "project_policy_path": str(project_policy_path(cwd)),
        "project_policy_approved": bool(policy),
        "paid_fable_opt_in_required": is_fable_model(args.model),
        "paid_fable_opt_in_granted": bool(getattr(args, "allow_paid_fable", False)),
    }
    partial_md = run_dir / "partial_output.md"
    partial_json = run_dir / "partial_output.json"
    if partial_md.is_file():
        summary["partial_output_path"] = str(partial_md)
        summary["partial_output_json_path"] = str(partial_json)
    return summary


def append_jsonl(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")


def try_append_jsonl(path: Path, item: dict[str, Any], component: str) -> dict[str, str] | None:
    try:
        append_jsonl(path, item)
    except OSError as exc:
        return {
            "component": component,
            "path": str(path),
            "error_type": type(exc).__name__,
            "message": str(exc),
        }
    return None


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def is_live_history_row(row: dict[str, Any]) -> bool:
    reason = str(row.get("terminal_reason") or "")
    if reason in NON_LIVE_TERMINAL_REASONS:
        return False
    if reason in LIVE_ATTEMPT_TERMINAL_REASONS:
        return True
    return parse_usd(row.get("total_cost_usd")) > 0


def goal_id_for(packet: dict[str, Any], args: argparse.Namespace) -> str:
    return args.goal_id or str(packet.get("goal_id") or safe_slug(str(packet.get("goal") or "audit")))


def active_run_marker_dir(cwd: Path, packet_sha256: str) -> Path:
    return cwd / ".ai" / "audits" / ACTIVE_RUN_MARKER_DIR / packet_sha256


def parse_utc_timestamp(value: Any) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def process_is_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            process_query_limited_information,
            False,
            value,
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(value, 0)
    except (OSError, ProcessLookupError, PermissionError):
        return False
    return True


def read_active_run_marker(
    cwd: Path,
    packet_sha256: str,
    *,
    now: dt.datetime | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    marker_dir = active_run_marker_dir(cwd, packet_sha256)
    marker_path = marker_dir / "marker.json"
    if not marker_dir.is_dir():
        return None, False
    state: dict[str, Any] = {}
    try:
        loaded = json.loads(marker_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state = loaded
    except (OSError, json.JSONDecodeError):
        pass
    if not state:
        state = {
            "status": "running",
            "packet_sha256": packet_sha256,
            "run_dir": "",
            "started_at": dt.datetime.fromtimestamp(
                marker_dir.stat().st_mtime,
                tz=dt.timezone.utc,
            ).isoformat(),
        }
    current = now or dt.datetime.now(dt.timezone.utc)
    stale_after = parse_utc_timestamp(state.get("stale_after"))
    if stale_after is None:
        started = parse_utc_timestamp(state.get("started_at")) or current
        stale_after = started + dt.timedelta(seconds=ACTIVE_RUN_MIN_LEASE_SEC)
    same_host = not state.get("hostname") or state.get("hostname") == socket.gethostname()
    process_alive = same_host and (
        process_is_alive(state.get("owner_pid")) or process_is_alive(state.get("claude_pid"))
    )
    stale = current > stale_after and not process_alive
    state["process_alive"] = process_alive
    state["stale"] = stale
    return state, stale


def acquire_active_run_marker(
    cwd: Path,
    run_dir: Path,
    packet: dict[str, Any],
    stats: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any]:
    packet_sha256 = str(stats.get("packet_sha256") or "")
    marker_dir = active_run_marker_dir(cwd, packet_sha256)
    marker_root = marker_dir.parent
    marker_root.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            marker_dir.mkdir()
            break
        except FileExistsError:
            existing, stale = read_active_run_marker(cwd, packet_sha256)
            if not stale:
                return {"ok": False, "state": existing or {}, "marker_dir": str(marker_dir)}
            stale_name = (
                f"{packet_sha256}.stale-"
                f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-"
                f"{uuid.uuid4().hex[:8]}.json"
            )
            try:
                write_json(marker_root / stale_name, existing or {})
                marker_path = marker_dir / "marker.json"
                if marker_path.is_file():
                    marker_path.unlink()
                marker_dir.rmdir()
            except OSError:
                return {"ok": False, "state": existing or {}, "marker_dir": str(marker_dir)}
    else:
        return {"ok": False, "state": {}, "marker_dir": str(marker_dir)}

    now = dt.datetime.now(dt.timezone.utc)
    lease_seconds = max(int(getattr(args, "timeout_sec", 0) or 0) + ACTIVE_RUN_GRACE_SEC, ACTIVE_RUN_MIN_LEASE_SEC)
    state = {
        "state_version": 1,
        "lease_id": uuid.uuid4().hex,
        "status": "running",
        "packet_sha256": packet_sha256,
        "goal_id": goal_id_for(packet, args),
        "run_dir": str(run_dir),
        "hostname": socket.gethostname(),
        "owner_pid": os.getpid(),
        "claude_pid": None,
        "started_at": now.isoformat(),
        "stale_after": (now + dt.timedelta(seconds=lease_seconds)).isoformat(),
        "timeout_sec": int(getattr(args, "timeout_sec", 0) or 0),
    }
    write_json(marker_dir / "marker.json", state)
    write_json(run_dir / ACTIVE_RUN_STATE_FILE, state)
    return {"ok": True, "state": state, "marker_dir": str(marker_dir)}


def update_active_run_child_pid(lease: dict[str, Any] | None, run_dir: Path, child_pid: int) -> None:
    if not lease or not lease.get("ok"):
        return
    state = dict(lease.get("state") or {})
    state["claude_pid"] = child_pid
    lease["state"] = state
    marker_dir = Path(str(lease["marker_dir"]))
    write_json(marker_dir / "marker.json", state)
    write_json(run_dir / ACTIVE_RUN_STATE_FILE, state)


def release_active_run_marker(
    lease: dict[str, Any] | None,
    run_dir: Path,
    terminal_reason: str,
    run_result: dict[str, Any] | None = None,
) -> str:
    if not lease or not lease.get("ok"):
        return terminal_reason
    state = dict(lease.get("state") or {})
    claude_pid_alive = process_is_alive(state.get("claude_pid"))
    if claude_pid_alive:
        terminal_reason = "cleanup_failed"
        if isinstance(run_result, dict):
            run_result["cleanup_failed"] = True
            run_result["cleanup_status"] = "process_alive"
            run_result["cleanup_error"] = "Claude PID remained alive when the live-run lease was released."
            write_json(run_dir / "run.json", run_result)
    state.update(
        {
            "status": execution_status_for_terminal_reason(terminal_reason),
            "process_status": "running" if claude_pid_alive else "exited",
            "structured_output_status": structured_output_status(run_result),
            "finalization_id": (run_result or {}).get("finalization_id"),
            "terminal_reason": terminal_reason,
            "completed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    )
    write_json(run_dir / ACTIVE_RUN_STATE_FILE, state)
    marker_dir = Path(str(lease["marker_dir"]))
    marker_path = marker_dir / "marker.json"
    if claude_pid_alive:
        write_json(marker_path, state)
        return terminal_reason
    try:
        current = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        current = {}
    if current.get("lease_id") != state.get("lease_id"):
        return terminal_reason
    try:
        marker_path.unlink()
        marker_dir.rmdir()
    except OSError:
        pass
    return terminal_reason


def history_rows_for_cwd(cwd: Path) -> list[dict[str, Any]]:
    rows = [
        *read_jsonl(GLOBAL_AUDITOR_DIR / "global-index.jsonl"),
        *read_jsonl(cwd / ".ai" / "audits" / "index.jsonl"),
    ]
    deduped: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_cwd = row.get("cwd")
        if row_cwd and str(row_cwd) != str(cwd):
            continue
        raw_path = row.get("run_dir") or row.get("report_path")
        if raw_path:
            candidate = Path(str(raw_path))
            if not candidate.is_absolute():
                candidate = cwd / candidate
            if row.get("report_path") and not row.get("run_dir"):
                candidate = candidate.parent
            key = os.path.normcase(str(candidate.resolve()))
        else:
            key = str(row.get("finalization_id") or id(row))
        deduped[key] = row
    return list(deduped.values())


def live_history_gate(cwd: Path, packet: dict[str, Any], stats: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    goal_id = goal_id_for(packet, args)
    max_calls = int(getattr(args, "max_live_calls_per_goal", 3) or 0)
    max_cost = parse_usd(getattr(args, "max_live_cost_per_goal_usd", 0))
    packet_hash = str(stats.get("packet_sha256") or "")
    rows = history_rows_for_cwd(cwd)
    goal_rows = [
        row
        for row in rows
        if str(row.get("goal_id") or safe_slug(str(row.get("goal") or "audit"))) == goal_id and is_live_history_row(row)
    ]
    total_cost = sum(parse_usd(row.get("total_cost_usd")) for row in goal_rows)
    requested_budget = parse_usd(getattr(args, "max_budget_usd", 0))
    remaining_cost_budget = max(0.0, max_cost - total_cost) if max_cost > 0 else 0.0
    projected_max_cost = total_cost + requested_budget
    duplicate: dict[str, Any] | None = None
    if not getattr(args, "allow_repeat_packet", False) and packet_hash:
        for row in goal_rows:
            if row.get("packet_sha256") == packet_hash:
                duplicate = row
                break
    issues: list[str] = []
    warnings: list[str] = []
    terminal_reason = ""
    active_state, active_stale = read_active_run_marker(cwd, packet_hash) if packet_hash else (None, False)
    if active_state and not active_stale:
        terminal_reason = "live_call_in_progress"
        issues.append(
            "An identical packet is already running"
            f" for goal_id={active_state.get('goal_id') or goal_id};"
            f" inspect {active_state.get('run_dir') or 'the active audit directory'} before retrying."
        )
    elif active_state and active_stale:
        warnings.append(
            f"A stale active-run marker exists for packet_sha256={packet_hash}; the next live claim may archive it."
        )
    if duplicate:
        terminal_reason = terminal_reason or "duplicate_packet"
        issues.append(
            f"Identical packet_sha256 was already sent for goal_id={goal_id}; add new evidence or pass --allow-repeat-packet."
        )
    if max_calls > 0 and len(goal_rows) >= max_calls:
        terminal_reason = terminal_reason or "call_cap_exceeded"
        issues.append(
            f"Live call cap reached for goal_id={goal_id}: {len(goal_rows)} prior live attempt(s), max {max_calls}."
        )
    if max_cost > 0 and total_cost >= max_cost:
        terminal_reason = terminal_reason or "call_cap_exceeded"
        issues.append(
            f"Live cost cap reached for goal_id={goal_id}: {format_usd(total_cost)} spent, max {format_usd(max_cost)}."
        )
    elif max_cost > 0 and requested_budget > remaining_cost_budget + 1e-9:
        terminal_reason = terminal_reason or "call_cap_exceeded"
        issues.append(
            f"Requested live budget would exceed the goal cost cap for goal_id={goal_id}: "
            f"{format_usd(total_cost)} spent + {format_usd(requested_budget)} requested > {format_usd(max_cost)} max."
        )
    if goal_rows:
        warnings.append(
            f"History for goal_id={goal_id}: {len(goal_rows)} prior live attempt(s), {format_usd(total_cost)} spent."
        )
    return {
        "ok": not issues,
        "terminal_reason": terminal_reason,
        "goal_id": goal_id,
        "live_calls_for_goal": len(goal_rows),
        "live_cost_for_goal_usd": round(total_cost, 6),
        "requested_budget_usd": round(requested_budget, 6),
        "remaining_cost_budget_usd": round(remaining_cost_budget, 6) if max_cost > 0 else None,
        "projected_max_cost_usd": round(projected_max_cost, 6),
        "max_live_calls_per_goal": max_calls,
        "max_live_cost_per_goal_usd": max_cost,
        "duplicate_packet": bool(duplicate),
        "duplicate_run_dir": duplicate.get("run_dir") if duplicate else "",
        "issues": issues,
        "warnings": warnings,
    }


def finalize_run_artifacts(
    cwd: Path,
    run_dir: Path,
    packet: dict[str, Any],
    prompt: str,
    stats: dict[str, Any],
    preflight: dict[str, Any],
    run_result: dict[str, Any] | None,
    args: argparse.Namespace,
    terminal_reason: str,
    append_indexes: bool = True,
) -> dict[str, Any]:
    finalization_id = str(
        (run_result or {}).get("finalization_id")
        or stats.get("finalization_id")
        or uuid.uuid4().hex
    )
    if isinstance(run_result, dict):
        run_result["finalization_id"] = finalization_id
        write_json(run_dir / "run.json", run_result)
    stats["finalization_id"] = finalization_id
    partial_text = partial_output_excerpt(run_dir, run_result)
    if partial_text:
        write_text_atomic(
            run_dir / "partial_output.md",
            "# Partial Auditor Output\n\n```text\n" + partial_text + "\n```\n",
            encoding="utf-8",
        )
        write_json(
            run_dir / "partial_output.json",
            {
                "terminal_reason": terminal_reason,
                "chars": len(partial_text),
                "text": partial_text,
            },
        )
    summary = build_run_summary(cwd, run_dir, packet, stats, preflight, run_result, args, terminal_reason)
    if run_result is None and not (run_dir / "run.json").is_file():
        write_json(
            run_dir / "run.json",
            {
                "returncode": None,
                "timed_out": False,
                "mock": False,
                "finalization_id": finalization_id,
                "terminal_reason": terminal_reason,
                "claude_json": {},
            },
        )
    stats["terminal_reason"] = terminal_reason
    stats["summary_path"] = summary["summary_path"]
    stats["report_path"] = summary["report_path"]
    latest_path = cwd / ".ai" / "audits" / "latest-summary.json"

    def write_local_authority() -> None:
        write_json(run_dir / "stats.json", stats)
        write_report(run_dir, packet, prompt, stats, preflight, run_result, args, summary)
        write_json(run_dir / "summary.json", summary)
        write_json(latest_path, summary)

    write_local_authority()

    index_status: dict[str, Any] = {
        "finalization_id": finalization_id,
        "local_index": "skipped",
        "global_index": "skipped",
        "warnings": [],
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    if append_indexes:
        artifact_warnings: list[dict[str, str]] = []
        global_warning = try_append_jsonl(
            GLOBAL_AUDITOR_DIR / "global-index.jsonl",
            summary,
            "global_index",
        )
        if global_warning:
            artifact_warnings.append(global_warning)
            summary["artifact_warnings"] = list(artifact_warnings)
            index_status["global_index"] = "failed"
        else:
            index_status["global_index"] = "written"
        local_index_item = dict(summary)
        try:
            local_index_item["run_dir"] = str(Path(summary["run_dir"]).relative_to(cwd)).replace("\\", "/")
        except ValueError:
            pass
        local_warning = try_append_jsonl(
            cwd / ".ai" / "audits" / "index.jsonl",
            local_index_item,
            "local_index",
        )
        if local_warning:
            artifact_warnings.append(local_warning)
            index_status["local_index"] = "failed"
        else:
            index_status["local_index"] = "written"
        index_status["warnings"] = artifact_warnings
        if artifact_warnings:
            summary["artifact_warnings"] = artifact_warnings
            stats["artifact_warnings"] = artifact_warnings
    write_json(run_dir / "index-status.json", index_status)
    summary["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    write_local_authority()
    return summary


def latest_report_summary(cwd: Path) -> dict[str, Any]:
    local_latest = cwd / ".ai" / "audits" / "latest-summary.json"
    if local_latest.is_file():
        try:
            data = json.loads(local_latest.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    global_index = GLOBAL_AUDITOR_DIR / "global-index.jsonl"
    latest: dict[str, Any] | None = None
    if global_index.is_file():
        for line in global_index.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                latest = data
    return latest or {"terminal_reason": "not_found", "message": "No auditor report found."}


def emit_json_summary(summary: dict[str, Any]) -> None:
    print("JSON_SUMMARY: " + json.dumps(summary, ensure_ascii=False, separators=(",", ":")))


def shell_quote_single(text: Any) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def manual_handoff_info(run_dir: Path, cwd: Path, args: argparse.Namespace) -> dict[str, Any]:
    send_live_script = run_dir / "send-live.ps1"
    try:
        relative_script = str(send_live_script.relative_to(cwd))
    except ValueError:
        relative_script = str(send_live_script)
    budget = str(getattr(args, "max_budget_usd", "0.08"))
    model = str(getattr(args, "model", "fable"))
    command = (
        f"& {shell_quote_single(relative_script)} "
        f"-Model {shell_quote_single(model)} "
        f"-Budget {shell_quote_single(budget)}"
    )
    paid_fable = is_fable_model(model)
    note = (
        "Run send-live.ps1 from a trusted local terminal or Claude Code session "
        "when Codex sandbox escalation blocks live calls."
    )
    if paid_fable:
        note += (
            " Fable is metered: add -AllowPaidFable only when this individual live run "
            "is intentionally approved. Project live-send approval does not grant this opt-in."
        )
    return {
        "send_live_script": str(send_live_script),
        "send_live_command": command,
        "manual_handoff_supported": True,
        "manual_handoff_note": note,
        "paid_fable_opt_in_required": paid_fable,
        "paid_fable_opt_in_granted": bool(getattr(args, "allow_paid_fable", False)),
    }


def write_report(
    run_dir: Path,
    packet: dict[str, Any],
    prompt: str,
    stats: dict[str, Any],
    preflight: dict[str, Any],
    run_result: dict[str, Any] | None,
    args: argparse.Namespace,
    summary: dict[str, Any] | None = None,
) -> None:
    telemetry = (run_result or {}).get("model_telemetry")
    if not isinstance(telemetry, dict):
        telemetry = {
            "requested_model": args.model,
            "expected_primary_model": expected_primary_model(args.model),
            "fallback_status": "not_run",
            "actual_primary_models": [],
            "auxiliary_models": [],
            "fallback_models": [],
            "total_cost_usd": 0,
            "output_tokens": 0,
            "model_usage_summary": [],
        }
    actual_primary = ", ".join(telemetry.get("actual_primary_models") or []) or "n/a"
    duration = (run_result or {}).get("duration_sec", "n/a")
    if isinstance(duration, (int, float)):
        duration = f"{duration:.2f}s"
    authority = summary or {}
    report_cwd = Path(str(authority.get("cwd") or Path.cwd())).resolve()
    handoff = manual_handoff_info(run_dir, report_cwd, args)
    artifact_warnings = authority.get("artifact_warnings")
    if not isinstance(artifact_warnings, list):
        artifact_warnings = []
    artifact_warning_lines = [
        f"- `{item.get('component', 'artifact')}`: {item.get('error_type', 'OSError')}: {item.get('message', '')}"
        for item in artifact_warnings
        if isinstance(item, dict)
    ] or ["- none"]
    lines = [
        "# Frontier Auditor Report",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Verdict | {authority.get('verdict', extract_verdict(run_result))} |",
        f"| Terminal reason | {authority.get('terminal_reason', stats.get('terminal_reason', 'not_run'))} |",
        f"| Execution status | {authority.get('execution_status', execution_status_for_terminal_reason(stats.get('terminal_reason', 'not_run')))} |",
        f"| Structured output | {authority.get('structured_output_status', structured_output_status(run_result))} |",
        f"| Cleanup status | {authority.get('cleanup_status', (run_result or {}).get('cleanup_status', 'not_applicable'))} |",
        f"| Finalization ID | {authority.get('finalization_id', stats.get('finalization_id', ''))} |",
        f"| Goal ID | {stats.get('goal_id') or packet.get('goal_id', '')} |",
        f"| Audit kind | {getattr(args, 'audit_kind', 'review')} |",
        f"| Audit depth | {getattr(args, 'audit_depth', 'standard')} |",
        f"| Context profile | {getattr(args, 'context_profile', 'full')} |",
        f"| Auditor profile | {getattr(args, 'auditor_profile', 'custom')} |",
        f"| Config | {getattr(args, 'auditor_config_path', 'built-in')} |",
        f"| Live execution | {getattr(args, 'live_execution', 'manual')} |",
        f"| Paid Fable opt-in required | {is_fable_model(args.model)} |",
        f"| Paid Fable opt-in granted | {bool(getattr(args, 'allow_paid_fable', False))} |",
        f"| Approval mode | {getattr(args, 'approval_mode', 'single')} |",
        f"| Effort | {getattr(args, 'effort', 'medium')} |",
        f"| Max turns | {getattr(args, 'max_turns', 4)} |",
        f"| Fallback status | {telemetry.get('fallback_status', 'unknown')} |",
        f"| Requested model | {telemetry.get('requested_model', args.model)} |",
        f"| Expected primary model | {telemetry.get('expected_primary_model', expected_primary_model(args.model))} |",
        f"| Actual primary model(s) | {actual_primary} |",
        f"| Auxiliary model(s) | {', '.join(telemetry.get('auxiliary_models') or []) or 'none'} |",
        f"| Total cost | {format_usd(telemetry.get('total_cost_usd', 0))} |",
        f"| Cost status | {authority.get('cost_status', cost_status(run_result))} |",
        f"| Budget | {format_usd(args.max_budget_usd)} |",
        f"| Estimated min budget | {format_usd((stats.get('budget_estimate') or {}).get('estimated_min_budget_usd', 0))} |",
        f"| Recommended budget | {format_usd((stats.get('budget_estimate') or {}).get('recommended_budget_usd', 0))} |",
        f"| Budget status | {(stats.get('budget_estimate') or {}).get('budget_status', 'unknown')} |",
        f"| Reserved output tokens | {(stats.get('budget_estimate') or {}).get('reserved_output_tokens', 0)} |",
        f"| Claude Code version | {(stats.get('claude_version') or {}).get('detected', 'not checked')} |",
        f"| Prompt SHA-256 | {stats.get('prompt_sha256', '')} |",
        f"| Created at | {packet.get('created_at', '')} |",
        f"| Duration | {duration} |",
        "",
        "## Sent Context",
        "",
        *packet_summary_markdown(packet, stats),
        "",
        f"- Prompt SHA-256: `{stats.get('prompt_sha256', '')}`",
        f"- Packet SHA-256: `{stats.get('packet_sha256', '')}`",
        f"- Preflight: {'ok' if preflight.get('ok') else 'blocked'}",
        "",
        "### Prompt Excerpt",
        "",
        "```text",
        cap_text(prompt, 1_200, "prompt excerpt"),
        "```",
        "",
        "## Auditor Output",
        "",
        *auditor_output_markdown(run_result),
        "",
        "## Partial Output",
        "",
        "```text",
        partial_output_excerpt(run_dir, run_result) or "No partial output captured.",
        "```",
        "",
        "## Model Usage",
        "",
        *model_usage_table(telemetry),
        "",
        "## Fallback Analysis",
        "",
        fallback_analysis_text(telemetry),
        "",
        "## Artifact Warnings",
        "",
        *artifact_warning_lines,
        "",
        "## Raw Artifact Links",
        "",
        "- [packet.json](packet.json)",
        "- [prompt.md](prompt.md)",
        "- [stats.json](stats.json)",
        "- [preflight.json](preflight.json)",
        "- [summary.json](summary.json)",
        "- [run.json](run.json)",
        f"- [{ACTIVE_RUN_STATE_FILE}]({ACTIVE_RUN_STATE_FILE})",
        "- [index-status.json](index-status.json)",
        "- [claude_stdout.txt](claude_stdout.txt)",
        "- [claude_stderr.txt](claude_stderr.txt)",
        "- [partial_output.md](partial_output.md)",
        "- [partial_output.json](partial_output.json)",
        "",
        "## Manual Live Handoff",
        "",
        "If Codex sandbox or approval review blocks a live call, run the generated script from a trusted local terminal.",
        "",
        "```powershell",
        handoff["send_live_command"],
        "```",
        "",
        f"- Script: [send-live.ps1](send-live.ps1)",
        f"- Absolute script path: `{handoff['send_live_script']}`",
        "- After it completes, give Codex the updated `report.md` or `summary.json` path.",
    ]
    write_text_atomic(run_dir / "report.md", "\n".join(lines) + "\n", encoding="utf-8")


def append_history_index(
    cwd: Path,
    run_dir: Path,
    packet: dict[str, Any],
    stats: dict[str, Any],
    run_result: dict[str, Any],
) -> None:
    telemetry = run_result.get("model_telemetry") if isinstance(run_result, dict) else {}
    if not isinstance(telemetry, dict):
        telemetry = {}
    try:
        relative_run_dir = str(run_dir.relative_to(cwd)).replace("\\", "/")
    except ValueError:
        relative_run_dir = str(run_dir)
    auditor = run_result.get("auditor_json") if isinstance(run_result, dict) else {}
    if not isinstance(auditor, dict):
        auditor = {}
    line = {
        "run_dir": relative_run_dir,
        "created_at": packet.get("created_at"),
        "goal": packet.get("goal"),
        "goal_id": packet.get("goal_id") or safe_slug(str(packet.get("goal") or "audit")),
        "preset": packet.get("preset", "custom"),
        "audit_kind": packet.get("audit_kind", "review"),
        "requested_model": telemetry.get("requested_model", packet.get("requested_model")),
        "expected_primary_model": telemetry.get("expected_primary_model", packet.get("expected_primary_model")),
        "fallback_status": telemetry.get("fallback_status", "unknown"),
        "actual_models": telemetry.get("actual_models", telemetry.get("actual_primary_models", [])),
        "total_cost_usd": telemetry.get("total_cost_usd", 0),
        "prompt_tokens_estimated": stats.get("estimated_prompt_tokens"),
        "output_tokens": telemetry.get("output_tokens", 0),
        "verdict": extract_verdict(run_result),
        "autonomy_decision": auditor.get("autonomy_decision"),
    }
    index_path = cwd / ".ai" / "audits" / "index.jsonl"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with index_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")


def summarize_history(cwd: Path) -> str:
    index_path = cwd / ".ai" / "audits" / "index.jsonl"
    if not index_path.is_file():
        return "# Frontier Audit History\n\nNo audit history found.\n"

    rows: list[dict[str, Any]] = []
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)

    unique_run_keys = {
        str(row.get("run_dir") or row.get("report_path") or f"entry-{index}")
        for index, row in enumerate(rows)
    }
    live_rows = [row for row in rows if is_live_history_row(row)]
    fable_rows = [
        row
        for row in rows
        if row.get("expected_primary_model") == "claude-fable-5"
        or "fable" in str(row.get("requested_model", "")).lower()
    ]
    fallback_rows = [row for row in fable_rows if row.get("fallback_status") in {"fallback", "mixed"}]
    opus_rows = [
        row
        for row in rows
        if row.get("expected_primary_model") == "claude-opus-5"
        or "opus" in str(row.get("requested_model", "")).lower()
    ]
    opus_fallback_rows = [
        row
        for row in fallback_rows
        if any("claude-opus-" in str(model) for model in row.get("actual_models", []))
    ]
    costs = [parse_usd(row.get("total_cost_usd")) for row in fable_rows if parse_usd(row.get("total_cost_usd")) > 0]
    avg_cost = sum(costs) / len(costs) if costs else 0.0
    opus_costs = [parse_usd(row.get("total_cost_usd")) for row in opus_rows if parse_usd(row.get("total_cost_usd")) > 0]
    avg_opus_cost = sum(opus_costs) / len(opus_costs) if opus_costs else 0.0
    opus_rate = (len(opus_fallback_rows) / len(fable_rows) * 100) if fable_rows else 0.0

    by_preset: dict[str, dict[str, int]] = {}
    for row in fable_rows:
        preset = str(row.get("preset") or "custom")
        status = str(row.get("fallback_status") or "unknown")
        by_preset.setdefault(preset, {"total": 0, "fallback": 0, "mixed": 0, "unknown": 0, "none": 0})
        by_preset[preset]["total"] += 1
        by_preset[preset][status] = by_preset[preset].get(status, 0) + 1

    lines = [
        "# Frontier Audit History",
        "",
        f"- Recorded entries: {len(rows)}",
        f"- Unique run directories: {len(unique_run_keys)}",
        f"- Live attempts: {len(live_rows)}",
        f"- Opus 5 requested runs: {len(opus_rows)}",
        f"- Average Opus 5 run cost: {format_usd(avg_opus_cost)}",
        f"- Fable requested runs: {len(fable_rows)}",
        f"- Fable fallback/mixed runs: {len(fallback_rows)}",
        f"- Opus fallback count: {len(opus_fallback_rows)}",
        f"- Opus fallback rate: {opus_rate:.1f}%",
        f"- Average Fable run cost: {format_usd(avg_cost)}",
        "",
        "## Fallback By Preset",
        "",
        "| Preset | Total | None | Fallback | Mixed | Unknown |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for preset in sorted(by_preset):
        item = by_preset[preset]
        lines.append(
            f"| {preset} | {item.get('total', 0)} | {item.get('none', 0)} | {item.get('fallback', 0)} | {item.get('mixed', 0)} | {item.get('unknown', 0)} |"
        )
    return "\n".join(lines) + "\n"


def history_summary_result(cwd: Path) -> dict[str, Any]:
    index_path = cwd / ".ai" / "audits" / "index.jsonl"
    rows = read_jsonl(index_path)
    unique_run_keys = {
        str(row.get("run_dir") or row.get("report_path") or f"entry-{index}")
        for index, row in enumerate(rows)
    }
    live_rows = [row for row in rows if is_live_history_row(row)]
    fable_rows = [
        row
        for row in rows
        if row.get("expected_primary_model") == "claude-fable-5"
        or "fable" in str(row.get("requested_model", "")).lower()
    ]
    opus_rows = [
        row
        for row in rows
        if row.get("expected_primary_model") == "claude-opus-5"
        or "opus" in str(row.get("requested_model", "")).lower()
    ]
    fallback_rows = [row for row in fable_rows if row.get("fallback_status") in {"fallback", "mixed"}]
    return {
        "summary_version": 1,
        "cwd": str(cwd),
        "history_path": str(index_path),
        "terminal_reason": "history_summary",
        "recorded_entries": len(rows),
        "unique_runs": len(unique_run_keys),
        "live_attempts": len(live_rows),
        "recorded_runs": len(rows),
        "fable_requested_runs": len(fable_rows),
        "opus5_requested_runs": len(opus_rows),
        "fable_fallback_or_mixed_runs": len(fallback_rows),
        "markdown": summarize_history(cwd),
    }


def write_send_script(
    run_dir: Path,
    cwd: Path,
    output_profile: str = "compact",
    audit_kind: str = "review",
    audit_depth: str = "quick",
    context_profile: str = "full",
    approval_mode: str = "single",
    max_live_prompt_tokens: int = 4_000,
    model: str = "claude-opus-5",
    budget: str = "0.45",
    timeout_sec: int = 180,
    effort: str = "low",
    max_turns: int = 4,
    reserved_output_tokens: int | None = None,
    max_live_calls_per_goal: int = 3,
    max_live_cost_per_goal_usd: str = "6.00",
    allow_repeat_packet: bool = False,
    allow_budget_risk: bool = False,
    decision_question: str = "",
    decision_options: list[str] | None = None,
    preferred_option: str = "",
    checkpoint_state: str = "",
    evidence_anchors: list[str] | None = None,
) -> None:
    resolved_run_dir = run_dir.resolve()
    resolved_cwd = cwd.resolve()
    try:
        run_dir_arg = str(resolved_run_dir.relative_to(resolved_cwd))
    except ValueError:
        run_dir_arg = str(resolved_run_dir)
    project_root = str(resolved_cwd).replace("'", "''")
    bridge_python = str(Path(sys.executable).resolve()).replace("'", "''")
    bridge_py = str(Path(__file__).resolve()).replace("'", "''")
    run_dir_arg = run_dir_arg.replace("'", "''")
    profile = output_profile.replace("'", "''")
    kind = audit_kind.replace("'", "''")
    depth = audit_depth.replace("'", "''")
    context = context_profile.replace("'", "''")
    approval = approval_mode.replace("'", "''")
    default_model = model.replace("'", "''")
    default_budget = str(budget).replace("'", "''")
    default_effort = effort.replace("'", "''")
    common_args = [
        "  '--from-run-dir', $RunDir,",
        "  '--model', $Model,",
        "  '--output-profile', $OutputProfile,",
        "  '--audit-kind', $AuditKind,",
        "  '--audit-depth', $AuditDepth,",
        "  '--context-profile', $ContextProfile,",
        "  '--approval-mode', $ApprovalMode,",
        "  '--live-execution', 'auto',",
        "  '--max-budget-usd', $Budget,",
        "  '--effort', $Effort,",
        "  '--max-turns', $MaxTurns,",
        f"  '--timeout-sec', '{int(timeout_sec)}',",
        "  '--max-live-prompt-tokens', $MaxLivePromptTokens,",
        f"  '--max-live-calls-per-goal', {shell_quote_single(max_live_calls_per_goal)},",
        f"  '--max-live-cost-per-goal-usd', {shell_quote_single(max_live_cost_per_goal_usd)},",
    ]
    if reserved_output_tokens is not None:
        common_args.append(f"  '--reserved-output-tokens', {shell_quote_single(reserved_output_tokens)},")
    if decision_question:
        common_args.append(f"  '--decision-question', {shell_quote_single(decision_question)},")
    for option in decision_options or []:
        common_args.append(f"  '--decision-option', {shell_quote_single(option)},")
    if preferred_option:
        common_args.append(f"  '--preferred-option', {shell_quote_single(preferred_option)},")
    if checkpoint_state:
        common_args.append(f"  '--checkpoint-state', {shell_quote_single(checkpoint_state)},")
    for anchor in evidence_anchors or []:
        common_args.append(f"  '--evidence-anchor', {shell_quote_single(anchor)},")
    if allow_repeat_packet:
        common_args.append("  '--allow-repeat-packet',")
    if allow_budget_risk:
        common_args.append("  '--allow-budget-risk',")
    common_args.extend(["  '--allow-external-send',", "  '--call'"])
    script = "\n".join(
        [
            f'param([string] $Model = "{default_model}", [string] $Budget = "{default_budget}", [string] $Effort = "{default_effort}", [int] $MaxTurns = {int(max_turns)}, [string] $OutputProfile = "{profile}", [string] $AuditKind = "{kind}", [string] $AuditDepth = "{depth}", [string] $ContextProfile = "{context}", [string] $ApprovalMode = "{approval}", [int] $MaxLivePromptTokens = {max_live_prompt_tokens}, [switch] $AllowPaidFable)',
            "$ErrorActionPreference = \"Stop\"",
            f"$ProjectRoot = '{project_root}'",
            f"$BridgePython = '{bridge_python}'",
            f"$BridgePy = '{bridge_py}'",
            f"$RunDir = '{run_dir_arg}'",
            "$ExitCode = 0",
            f"Write-Host 'Audit process timeout: {int(timeout_sec)}s. Do not apply a shorter parent-shell timeout.'",
            "Write-Host \"If the caller disconnects, inspect $RunDir\\live-run-state.json and summary.json before retrying.\"",
            "$CommonArgs = @(",
            *common_args,
            ")",
            "if ($AllowPaidFable) { $CommonArgs += '--allow-paid-fable' }",
            "Push-Location $ProjectRoot",
            "try {",
            "  if (-not (Test-Path -LiteralPath $BridgePython -PathType Leaf)) { throw \"Bound Python runtime not found: $BridgePython\" }",
            "  if (-not (Test-Path -LiteralPath $BridgePy -PathType Leaf)) { throw \"Bound bridge script not found: $BridgePy\" }",
            "  & $BridgePython -X utf8 $BridgePy @CommonArgs",
            "  $ExitCode = $LASTEXITCODE",
            "} finally {",
            "  Pop-Location",
            "}",
            "exit $ExitCode",
            "",
        ]
    )
    (run_dir / "send-live.ps1").write_text(script, encoding="utf-8-sig")


def terminate_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def process_output_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def auditor_system_prompt(args: argparse.Namespace) -> str:
    contract = (
        "Return exactly one JSON object through the provided schema. Decide briefly, do not restate "
        "the packet, and preserve the required verdict envelope before optional detail."
        if args.output_profile == "compact"
        else "Return exactly one evidence-grounded JSON object through the provided schema."
    )
    profile = getattr(args, "auditor_profile_settings", {})
    objective = str(profile.get("role") or "general_review") if isinstance(profile, dict) else "general_review"
    delivery_contract = (
        " Your primary duty is minimum sufficient completion: identify only work required to finish the explicit "
        "user goal, defer optional improvements, and say stop when the goal is already met."
        if objective == "delivery_efficiency_auditor"
        else ""
    )
    return (
        "You are a read-only structured audit engine. Do not modify files, use tools, or take over implementation. "
        f"{contract}{delivery_contract}"
    )


def run_claude(
    args: argparse.Namespace,
    prompt: str,
    run_dir: Path,
    active_lease: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if args.mock:
        auditor = {
            "verdict": "needs_more_evidence",
            "confidence": "medium",
            "summary": "Mock auditor response: the bridge generated a packet and parsed structured output without sending data externally.",
            "findings": [],
            "missing_evidence": ["Run a live Claude audit only through the configured manual or approved automatic path."],
            "next_actions": ["Review packet.json for sensitive content before enabling --call without --mock."],
            "cost_control_notes": ["Mock mode spent no Claude tokens.", "Keep future live packets evidence-focused and capped."],
        }
        if args.audit_kind == "checkpoint":
            auditor.update(
                {
                    "autonomy_decision": "continue",
                    "decision_confidence": "medium",
                    "decision_rationale": "Mock checkpoint response for wiring tests; no live model judgment was used.",
                    "decision_question": args.decision_question or args.goal or "",
                    "chosen_option": args.preferred_option or (args.decision_option[0] if args.decision_option else "continue"),
                    "grounding": "self_report_only",
                    "next_checkpoint_trigger": "Run a real checkpoint only after new evidence or a stuck/pivot condition appears.",
                }
            )
        profile = getattr(args, "auditor_profile_settings", {})
        if isinstance(profile, dict) and profile.get("role") == "delivery_efficiency_auditor":
            auditor.update(
                {
                    "goal_satisfied": "not_met",
                    "minimum_completion": "Complete the explicit user request with the smallest verified change.",
                    "must_do_now": ["Perform only the next action required to satisfy the user-visible goal."],
                    "defer_or_drop": ["Defer unrelated refactors, extra abstractions, and speculative future work."],
                }
            )
        stdout = json.dumps({"result": json.dumps(auditor, ensure_ascii=False)}, ensure_ascii=False)
        (run_dir / "claude_stdout.txt").write_text(stdout, encoding="utf-8", errors="replace")
        (run_dir / "claude_stderr.txt").write_text("", encoding="utf-8", errors="replace")
        result = {
            "command": ["claude", "-p", "[mocked]"],
            "returncode": 0,
            "timed_out": False,
            "mock": True,
            "stdout_chars": len(stdout),
            "stderr_chars": 0,
            "claude_json": json.loads(stdout),
            "auditor_json": auditor,
            "duration_sec": 0.0,
        }
        result["model_telemetry"] = summarize_model_usage(result["claude_json"], args.model)
        write_json(run_dir / "run.json", result)
        return result

    claude_bin = shutil.which(args.claude_bin) or args.claude_bin
    profile = getattr(args, "auditor_profile_settings", {})
    objective = str(profile.get("role") or "general_review") if isinstance(profile, dict) else "general_review"
    schema = json.dumps(
        audit_schema_for_profile(args.output_profile, args.audit_kind, objective),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    system_prompt = auditor_system_prompt(args)
    cmd = [
        claude_bin,
        "-p",
        "--model",
        args.model,
        "--effort",
        args.effort,
        "--max-turns",
        str(args.max_turns),
        "--system-prompt",
        system_prompt,
        "--max-budget-usd",
        str(args.max_budget_usd),
        "--output-format",
        "json",
        "--json-schema",
        schema,
        "--tools",
        args.tools,
        "--permission-mode",
        args.permission_mode,
        "--no-session-persistence",
    ]
    if not args.no_safe_mode:
        cmd.append("--safe-mode")

    started_at = dt.datetime.now(dt.timezone.utc)
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    preexec_fn = None if os.name == "nt" else os.setsid
    proc = subprocess.Popen(
        cmd,
        cwd=str(run_dir),
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        creationflags=creationflags,
        preexec_fn=preexec_fn,
    )
    update_active_run_child_pid(active_lease, run_dir, proc.pid)
    timed_out = False
    cleanup_status = "not_needed"
    cleanup_failed = False
    cleanup_error = ""
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=args.timeout_sec)
    except subprocess.TimeoutExpired as timeout_exc:
        timed_out = True
        cleanup_status = "termination_requested"
        partial_stdout = process_output_text(timeout_exc.stdout)
        partial_stderr = process_output_text(timeout_exc.stderr)
        terminate_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
            cleanup_status = "terminated"
        except subprocess.TimeoutExpired as cleanup_exc:
            partial_stdout = process_output_text(cleanup_exc.stdout) or partial_stdout
            partial_stderr = process_output_text(cleanup_exc.stderr) or partial_stderr
            terminate_tree(proc)
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
                cleanup_status = "forced_terminated"
            except subprocess.TimeoutExpired:
                cleanup_status = "process_alive"
                cleanup_failed = True
                cleanup_error = "Claude process remained alive after timeout cleanup."
            stdout = partial_stdout
            stderr = "\n".join(
                part
                for part in (
                    partial_stderr,
                    "Claude process required forced termination after timeout.",
                    cleanup_error,
                )
                if part
            )
        if process_is_alive(proc.pid):
            cleanup_status = "process_alive"
            cleanup_failed = True
            cleanup_error = "Claude PID remained alive after timeout cleanup."

    stdout = process_output_text(stdout)
    stderr = process_output_text(stderr)
    completed_at = dt.datetime.now(dt.timezone.utc)
    result: dict[str, Any] = {
        "command": [
            "claude",
            "-p",
            "[prompt supplied via stdin; see prompt.md]",
            "--model",
            args.model,
            "--effort",
            args.effort,
            "--max-turns",
            str(args.max_turns),
            "--system-prompt",
            "[read-only structured auditor prompt]",
            "--max-budget-usd",
            str(args.max_budget_usd),
            "--output-format",
            "json",
            "--json-schema",
            "[schema omitted]",
            "--tools",
            args.tools,
            "--permission-mode",
            args.permission_mode,
            "--no-session-persistence",
            *([] if args.no_safe_mode else ["--safe-mode"]),
        ],
        "returncode": proc.returncode,
        "timed_out": timed_out,
        "cleanup_status": cleanup_status,
        "cleanup_failed": cleanup_failed,
        "cleanup_error": cleanup_error,
        "stdout_chars": len(stdout),
        "stderr_chars": len(stderr),
        "stderr_excerpt": cap_text(stderr, 2_000, "claude stderr"),
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "duration_sec": (completed_at - started_at).total_seconds(),
        "effort": args.effort,
        "max_turns": args.max_turns,
        "system_prompt_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
    }
    (run_dir / "claude_stdout.txt").write_text(stdout, encoding="utf-8", errors="replace")
    (run_dir / "claude_stderr.txt").write_text(stderr, encoding="utf-8", errors="replace")

    try:
        parsed = json.loads(stdout)
        result["claude_json"] = parsed
        maybe_result = parsed.get("result") if isinstance(parsed, dict) else None
        if isinstance(maybe_result, str):
            try:
                result["auditor_json"] = json.loads(maybe_result)
            except json.JSONDecodeError:
                result["auditor_text"] = maybe_result
        elif isinstance(maybe_result, dict):
            result["auditor_json"] = maybe_result
    except json.JSONDecodeError as exc:
        result["parse_error"] = str(exc)

    result["model_telemetry"] = summarize_model_usage(result.get("claude_json", {}), args.model)
    write_json(run_dir / "run.json", result)
    return result


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        help="Auditor config JSON. Defaults to <cwd>/.ai/frontier-auditor/config.json, then legacy .ai/fable-auditor and bundled config.",
    )
    parser.add_argument("--auditor-profile", help="Profile name from the auditor config, such as opus5 or fable.")
    parser.add_argument(
        "--preset",
        choices=["minimal", "checkpoint", "diff", "final"],
        help="Apply token-saving defaults for a common audit workflow.",
    )
    parser.add_argument("--goal", help="What Codex wants audited. Required unless --from-run-dir is used.")
    parser.add_argument(
        "--model",
        help="Claude Code model alias or full model name. Overrides the selected auditor profile.",
    )
    parser.add_argument("--call", action="store_true", help="Actually call Claude Code.")
    parser.add_argument(
        "--live-execution",
        choices=["manual", "auto"],
        default="manual",
        help="manual only prepares send-live.ps1; auto invokes Claude Code from this process.",
    )
    parser.add_argument(
        "--allow-external-send",
        action="store_true",
        help="Required with --call. Confirms packet contents may be sent to Anthropic through Claude Code.",
    )
    parser.add_argument("--mock", action="store_true", help="Exercise output parsing without calling Claude Code.")
    parser.add_argument("--notes", default="", help="Extra compact context for the auditor.")
    parser.add_argument("--stdin-notes", action="store_true", help="Append stdin to notes.")
    parser.add_argument("--conversation-file", help="JSON file containing user/assistant conversation turns.")
    parser.add_argument("--conversation-json", help="Inline JSON containing user/assistant conversation turns.")
    parser.add_argument(
        "--audit-kind",
        choices=["review", "checkpoint"],
        default="review",
        help="review asks for findings; checkpoint also asks for a Codex autonomy decision.",
    )
    parser.add_argument("--goal-id", help="Stable id used for per-goal live-call caps and duplicate detection.")
    parser.add_argument("--decision-question", help="Single decision question for --audit-kind checkpoint.")
    parser.add_argument("--decision-option", action="append", default=[], help="Decision option for checkpoint audits, repeatable.")
    parser.add_argument("--preferred-option", help="Codex's preferred checkpoint option.")
    parser.add_argument("--checkpoint-state", default="", help="Compact current state/progress note for checkpoint audits.")
    parser.add_argument("--evidence-anchor", action="append", default=[], help="Ground-truth anchor text such as exit code, failing error, or diff stat.")
    parser.add_argument("--include-file", action="append", default=[], help="Extra file to include, repeatable.")
    parser.add_argument("--diff-ref", help="Optional git diff ref/range, e.g. main...HEAD.")
    parser.add_argument("--no-git", action="store_true", help="Omit git status/diff metadata from the packet.")
    parser.add_argument("--hide-cwd", action="store_true", help="Hide the workspace path in the packet.")
    parser.add_argument("--out-dir", default=".ai/audits", help="Where audit artifacts are written.")
    parser.add_argument(
        "--from-run-dir",
        help="Reuse an existing dry-run directory containing packet.json and prompt.md for a live call.",
    )
    parser.add_argument("--tag", default="", help="Optional artifact directory tag.")
    parser.add_argument("--max-input-chars", type=int, default=DEFAULT_MAX_INPUT_CHARS)
    parser.add_argument("--max-diff-chars", type=int, default=DEFAULT_MAX_DIFF_CHARS)
    parser.add_argument("--max-file-chars", type=int, default=DEFAULT_MAX_FILE_CHARS)
    parser.add_argument(
        "--max-budget-usd",
        default=env_with_legacy("FRONTIER_AUDITOR_MAX_BUDGET_USD", "FABLE_AUDITOR_MAX_BUDGET_USD", "0.20"),
    )
    parser.add_argument("--reserved-output-tokens", type=int, help="Output-token reserve used for Fable budget fit checks.")
    parser.add_argument("--allow-budget-risk", action="store_true", help="Allow live calls even when budget is below the reserved-output minimum.")
    parser.add_argument(
        "--allow-paid-fable",
        action="store_true",
        help="Permit this individual metered Fable live call. Never restored from project policy or run artifacts.",
    )
    parser.add_argument("--max-live-calls-per-goal", type=int, default=3, help="Per-goal live call cap. Set 0 to disable.")
    parser.add_argument("--max-live-cost-per-goal-usd", default="6.00", help="Per-goal cumulative live cost cap. Set 0 to disable.")
    parser.add_argument("--allow-repeat-packet", action="store_true", help="Allow resending the same packet_sha256 for the same goal_id.")
    parser.add_argument(
        "--max-live-prompt-tokens",
        type=int,
        default=int(
            env_with_legacy(
                "FRONTIER_AUDITOR_MAX_LIVE_TOKENS",
                "FABLE_AUDITOR_MAX_LIVE_TOKENS",
                str(DEFAULT_MAX_LIVE_PROMPT_TOKENS),
            )
        ),
    )
    parser.add_argument("--timeout-sec", type=int, default=180)
    parser.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh", "max"],
        help="Claude reasoning effort. Defaults by audit depth; quick and standard use low.",
    )
    parser.add_argument(
        "--max-turns",
        type=positive_int,
        help="Maximum Claude agentic turns. Defaults by audit depth.",
    )
    parser.add_argument("--claude-bin", default=os.environ.get("CLAUDE_BIN", "claude"))
    parser.add_argument("--permission-mode", default="dontAsk")
    parser.add_argument("--tools", default="", help='Claude tools list. Empty string disables tools.')
    parser.add_argument("--no-safe-mode", action="store_true", help="Do not add Claude Code --safe-mode.")
    parser.add_argument("--print-prompt", action="store_true", help="Print the generated prompt path and preview.")
    parser.add_argument("--preflight", action="store_true", help="Run external-send preflight checks and exit.")
    parser.add_argument(
        "--output-profile",
        choices=["compact", "standard"],
        help="Controls output-length pressure. Defaults to compact for Fable and standard otherwise.",
    )
    parser.add_argument(
        "--audit-depth",
        choices=["quick", "standard", "deep", "max"],
        help="Controls prompt/token/budget defaults independently of what the preset includes.",
    )
    parser.add_argument(
        "--context-profile",
        choices=["full", "no-file", "summary-only"],
        default="full",
        help="Controls how much repository/file context is included. summary-only is useful for policy-sensitive max-depth audits.",
    )
    parser.add_argument(
        "--approval-mode",
        choices=["single", "project"],
        default="single",
        help="single uses per-run external-send approval; project requires a persisted project policy.",
    )
    parser.add_argument(
        "--summarize-history",
        action="store_true",
        help="Print a Markdown summary of .ai/audits/index.jsonl and exit.",
    )
    parser.add_argument("--approve-project-live-send", action="store_true", help="Persist project-level approval for Claude/Fable live audit sending.")
    parser.add_argument(
        "--require-project-approval",
        action="store_true",
        help="Require .ai/frontier-auditor/project-policy.json (or the legacy path) before live calls.",
    )
    parser.add_argument("--emit-json-summary", action="store_true", help="Emit a final JSON_SUMMARY line for MCP/tool callers.")
    parser.add_argument("--latest-report", action="store_true", help="Print the latest known report summary for this cwd or global index.")
    parser.add_argument("--expect-prompt-sha256", help="Expected prompt.md SHA-256 when reusing a dry-run directory.")
    parser.add_argument("--allow-git-metadata-send", action="store_true", help="Allow live calls to include git status/diff metadata.")
    parser.add_argument("--allow-file-content-send", action="store_true", help="Allow live calls to include explicitly requested file content.")
    parser.add_argument("--allow-cwd-send", action="store_true", help="Allow live calls to include the workspace path.")
    parser.add_argument("--allow-claude-tools", action="store_true", help="Allow live calls to enable Claude Code tools.")
    parser.add_argument("--allow-claude-permissions", action="store_true", help="Allow live calls to use a Claude permission mode other than dontAsk.")
    parser.add_argument("--allow-no-safe-mode", action="store_true", help="Allow live calls with Claude Code safe-mode disabled.")
    parsed = parser.parse_args(argv)
    if (
        not parsed.goal
        and not parsed.from_run_dir
        and not parsed.summarize_history
        and not parsed.approve_project_live_send
        and not parsed.latest_report
    ):
        parser.error("--goal is required unless --from-run-dir is used")
    apply_auditor_config(parsed, argv, Path.cwd().resolve())
    apply_preset(parsed, argv)
    apply_audit_depth(parsed, argv)
    apply_context_profile(parsed, argv)
    if parsed.approval_mode == "project":
        parsed.require_project_approval = True
    return parsed


def resolve_run_dir(cwd: Path, raw_path: str) -> Path:
    raw = Path(raw_path)
    if raw.is_absolute():
        run_dir = raw.resolve()
    else:
        run_dir = (cwd / raw).resolve()
        try:
            run_dir.relative_to(cwd.resolve())
        except ValueError:
            raise SystemExit("--from-run-dir relative paths must stay inside the current workspace; use an absolute path for external run dirs.")
    if not (run_dir / "packet.json").is_file() or not (run_dir / "prompt.md").is_file():
        raise SystemExit("--from-run-dir must contain packet.json and prompt.md")
    return run_dir


def restore_args_from_run(
    args: argparse.Namespace,
    packet: dict[str, Any],
    existing_stats: dict[str, Any] | None,
    argv: list[str],
) -> None:
    profile_name = str(packet.get("auditor_profile") or "")
    profiles = args.auditor_config.get("profiles") if isinstance(args.auditor_config.get("profiles"), dict) else {}
    profile = profiles.get(profile_name)
    if profile_name and isinstance(profile, dict) and not flag_present(argv, "--auditor-profile"):
        args.auditor_profile = profile_name
        args.auditor_profile_settings = profile
        args.profile_depth_defaults = profile.get("depth_overrides") if isinstance(profile.get("depth_overrides"), dict) else {}

    packet_execution = packet.get("execution_policy") if isinstance(packet.get("execution_policy"), dict) else {}
    scalar_settings = (
        ("--model", "model", packet.get("requested_model")),
        ("--audit-kind", "audit_kind", packet.get("audit_kind")),
        ("--audit-depth", "audit_depth", packet.get("audit_depth")),
        ("--context-profile", "context_profile", packet.get("context_profile")),
        ("--output-profile", "output_profile", packet.get("output_profile")),
        ("--effort", "effort", packet_execution.get("effort")),
    )
    for flag, attribute, value in scalar_settings:
        if value not in (None, "") and not flag_present(argv, flag):
            setattr(args, attribute, value)
    needs_current_effort = not packet_execution.get("effort") and not flag_present(argv, "--effort")
    needs_current_max_turns = not packet_execution.get("max_turns") and not flag_present(argv, "--max-turns")
    if needs_current_effort or needs_current_max_turns:
        current_depth_defaults = dict(AUDIT_DEPTH_DEFAULTS.get(args.audit_depth, AUDIT_DEPTH_DEFAULTS["standard"]))
        profile_depth_defaults = getattr(args, "profile_depth_defaults", {})
        profile_depth = (
            profile_depth_defaults.get(args.audit_depth)
            if isinstance(profile_depth_defaults, dict)
            else None
        )
        if isinstance(profile_depth, dict):
            current_depth_defaults.update(profile_depth)
    if needs_current_effort:
        args.effort = str(current_depth_defaults.get("effort") or "medium")
    if needs_current_max_turns:
        args.max_turns = int(current_depth_defaults.get("max_turns") or 4)

    if packet.get("goal") and not args.goal:
        args.goal = str(packet.get("goal"))
    if packet.get("goal_id") and not flag_present(argv, "--goal-id"):
        args.goal_id = str(packet.get("goal_id"))

    limits = packet.get("limits") if isinstance(packet.get("limits"), dict) else {}
    packet_estimator_version = int(packet_execution.get("budget_estimator_version") or 0)
    limit_settings = (
        ("--max-input-chars", "max_input_chars", limits.get("max_input_chars")),
        ("--max-diff-chars", "max_diff_chars", limits.get("max_diff_chars")),
        ("--max-file-chars", "max_file_chars", limits.get("max_file_chars")),
        ("--max-live-prompt-tokens", "max_live_prompt_tokens", limits.get("max_live_prompt_tokens")),
        ("--max-budget-usd", "max_budget_usd", limits.get("max_budget_usd")),
        (
            "--reserved-output-tokens",
            "reserved_output_tokens",
            limits.get("reserved_output_tokens") if packet_estimator_version >= 4 else None,
        ),
    )
    for flag, attribute, value in limit_settings:
        if value not in (None, "") and not flag_present(argv, flag):
            setattr(args, attribute, value)
    if packet_estimator_version < 4:
        args.reserved_output_tokens = max(
            int(args.reserved_output_tokens or 0),
            default_reserved_output_tokens(args.audit_depth, args.output_profile),
        )

    execution = packet_execution
    restored_input_rate = parse_usd(execution.get("input_usd_per_mtok"))
    restored_output_rate = parse_usd(execution.get("output_usd_per_mtok"))
    if restored_input_rate > 0 and restored_output_rate > 0:
        args.restored_model_pricing = (restored_input_rate, restored_output_rate)
    if packet_estimator_version >= 4 and parse_usd(execution.get("expected_output_tokens")) > 0:
        args.restored_expected_output_tokens = int(execution["expected_output_tokens"])
    if packet_estimator_version >= 4 and parse_usd(execution.get("recommended_budget_floor_usd")) > 0:
        args.restored_budget_floor_usd = parse_usd(execution["recommended_budget_floor_usd"])
    old_history_gate = (existing_stats or {}).get("history_gate")
    if not isinstance(old_history_gate, dict):
        old_history_gate = {}
    execution_settings = (
        ("--approval-mode", "approval_mode", execution.get("approval_mode")),
        ("--timeout-sec", "timeout_sec", execution.get("timeout_sec")),
        ("--max-turns", "max_turns", execution.get("max_turns")),
        (
            "--max-live-calls-per-goal",
            "max_live_calls_per_goal",
            execution.get("max_live_calls_per_goal", old_history_gate.get("max_live_calls_per_goal")),
        ),
        (
            "--max-live-cost-per-goal-usd",
            "max_live_cost_per_goal_usd",
            execution.get("max_live_cost_per_goal_usd", old_history_gate.get("max_live_cost_per_goal_usd")),
        ),
    )
    for flag, attribute, value in execution_settings:
        if value not in (None, "") and not flag_present(argv, flag):
            setattr(args, attribute, value)
    if execution.get("allow_repeat_packet") and not flag_present(argv, "--allow-repeat-packet"):
        args.allow_repeat_packet = True
    if execution.get("allow_budget_risk") and not flag_present(argv, "--allow-budget-risk"):
        args.allow_budget_risk = True

    checkpoint = packet.get("checkpoint") if isinstance(packet.get("checkpoint"), dict) else {}
    checkpoint_settings = (
        ("--decision-question", "decision_question", checkpoint.get("decision_question")),
        ("--preferred-option", "preferred_option", checkpoint.get("codex_preferred_option")),
        ("--checkpoint-state", "checkpoint_state", checkpoint.get("state")),
    )
    for flag, attribute, value in checkpoint_settings:
        if value not in (None, "") and not flag_present(argv, flag):
            setattr(args, attribute, value)
    if checkpoint.get("options") and not flag_present(argv, "--decision-option"):
        args.decision_option = [str(item) for item in checkpoint.get("options", [])]
    if checkpoint.get("evidence_anchors") and not flag_present(argv, "--evidence-anchor"):
        args.evidence_anchor = [str(item) for item in checkpoint.get("evidence_anchors", [])]


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    cwd = Path.cwd().resolve()
    if args.approve_project_live_send:
        policy = write_project_policy(cwd)
        print(f"Project Fable live-send policy: {project_policy_path(cwd)}")
        if not args.goal and not args.from_run_dir:
            summary = {
                "summary_version": 1,
                "cwd": str(cwd),
                "project_policy_path": str(project_policy_path(cwd)),
                "project_policy_approved": True,
                "terminal_reason": "project_approved",
                "approved_at": policy.get("approved_at"),
            }
            if args.emit_json_summary:
                emit_json_summary(summary)
            return 0

    if args.latest_report:
        summary = latest_report_summary(cwd)
        if args.emit_json_summary:
            emit_json_summary(summary)
        else:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.approve_project_live_send or args.approval_mode == "project" or args.require_project_approval:
        project_policy = apply_project_policy_to_args(args, cwd)
    else:
        project_policy = load_project_policy(cwd)
    if args.summarize_history:
        result = history_summary_result(cwd)
        print(result["markdown"], end="")
        if args.emit_json_summary:
            emit_json_summary(result)
        return 0

    existing_stats: dict[str, Any] | None = None
    if args.from_run_dir:
        run_dir = resolve_run_dir(cwd, args.from_run_dir)
        packet = json.loads((run_dir / "packet.json").read_text(encoding="utf-8"))
        prompt = (run_dir / "prompt.md").read_text(encoding="utf-8").rstrip("\n")
        stats_path = run_dir / "stats.json"
        if stats_path.is_file():
            existing_stats = json.loads(stats_path.read_text(encoding="utf-8"))
        restore_args_from_run(args, packet, existing_stats, argv)
        print(f"Reusing audit packet from: {run_dir}")
    else:
        timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        tag = safe_slug(args.tag or args.goal or "audit")
        run_dir = (cwd / args.out_dir / f"{timestamp}-{tag}").resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        packet = build_packet(args, cwd)
        prompt = build_prompt(packet)
    stats = packet_stats(packet, prompt)
    stats["requested_model"] = args.model
    stats["expected_primary_model"] = expected_primary_model(args.model)
    stats["output_profile"] = args.output_profile
    stats["audit_kind"] = args.audit_kind
    stats["goal_id"] = goal_id_for(packet, args)
    preflight = preflight_checks(packet, prompt, args)
    stats.update(preflight.get("stats", {}))
    stats["goal_id"] = goal_id_for(packet, args)
    stats["audit_kind"] = args.audit_kind
    stats["effort"] = args.effort
    stats["max_turns"] = args.max_turns
    history_gate = live_history_gate(cwd, packet, stats, args)
    stats["history_gate"] = history_gate
    preflight["warnings"].extend(history_gate.get("warnings", []))
    expected_hash = args.expect_prompt_sha256 or (existing_stats or {}).get("prompt_sha256")
    if args.from_run_dir and expected_hash and expected_hash != stats["prompt_sha256"]:
        preflight["issues"].append(
            f"Reused prompt hash mismatch: expected {expected_hash}, got {stats['prompt_sha256']}."
        )
        preflight["ok"] = False
    if args.from_run_dir and args.call and not args.mock and not expected_hash:
        preflight["issues"].append(
            "Reused run directory has no stored prompt_sha256; pass --expect-prompt-sha256 for live external calls."
        )
        preflight["ok"] = False
    budget_reason = budget_gate_reason(stats, args)
    if args.preflight and budget_reason:
        preflight["issues"].append(budget_gate_message(budget_reason, stats, args))
        preflight["ok"] = False
    preflight["stats"] = stats
    write_json(run_dir / "packet.json", packet)
    write_json(run_dir / "stats.json", stats)
    write_json(run_dir / "preflight.json", preflight)
    (run_dir / "prompt.md").write_text(prompt + "\n", encoding="utf-8")
    write_send_script(
        run_dir,
        cwd,
        args.output_profile,
        args.audit_kind,
        args.audit_depth,
        args.context_profile,
        args.approval_mode,
        args.max_live_prompt_tokens,
        args.model,
        str(args.max_budget_usd),
        args.timeout_sec,
        args.effort,
        args.max_turns,
        args.reserved_output_tokens,
        args.max_live_calls_per_goal,
        str(args.max_live_cost_per_goal_usd),
        args.allow_repeat_packet,
        args.allow_budget_risk,
        args.decision_question or "",
        list(args.decision_option or []),
        args.preferred_option or "",
        args.checkpoint_state or "",
        list(args.evidence_anchor or []),
    )
    handoff = manual_handoff_info(run_dir, cwd, args)

    print(f"Audit packet: {run_dir / 'packet.json'}")
    print(f"Report: {run_dir / 'report.md'}")
    print(f"Summary: {run_dir / 'summary.json'}")
    print(f"Send-live script: {handoff['send_live_script']}")
    print(f"Manual live command: {handoff['send_live_command']}")
    print(f"Prompt chars: {stats['prompt_chars']} (~{stats['estimated_prompt_tokens']} tokens)")
    print(f"Prompt sha256: {stats['prompt_sha256']}")
    print(f"Audit depth: {args.audit_depth}")
    print(f"Effort: {args.effort}")
    print(f"Max turns: {args.max_turns}")
    print(f"Context profile: {args.context_profile}")
    print(f"Approval mode: {args.approval_mode}")
    if stats.get("budget_estimate"):
        estimate = stats["budget_estimate"]
        print(
            "Budget estimate: "
            f"min=${estimate.get('estimated_min_budget_usd', 0):.3f} "
            f"recommended=${estimate.get('recommended_budget_usd', 0):.3f} "
            f"reserved_output_tokens={estimate.get('reserved_output_tokens', 0)} "
            f"status={estimate.get('budget_status', 'unknown')}"
        )
    if project_policy:
        print(f"Project policy: approved ({project_policy_path(cwd)})")
    print(f"Preflight: {'ok' if preflight['ok'] else 'blocked'}")
    for warning in preflight["warnings"]:
        print(f"Preflight warning: {warning}")
    for issue in preflight["issues"]:
        print(f"Preflight issue: {issue}")
    if args.print_prompt:
        print("\n--- prompt preview ---")
        print(cap_text(prompt, 4_000, "prompt preview"))

    if args.preflight:
        terminal_reason = budget_reason or detect_terminal_reason(None, args, preflight)
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, None, args, terminal_reason)
        if args.emit_json_summary:
            emit_json_summary(summary)
        if budget_reason:
            return 68
        return 0 if preflight["ok"] else 65

    if not args.call and not args.mock:
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, None, args, "skipped")
        if args.emit_json_summary:
            emit_json_summary(summary)
        print("Claude call: skipped (pass --call to spend tokens)")
        return 0
    if args.call and not args.mock and args.live_execution == "manual":
        summary = finalize_run_artifacts(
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
        print("Claude call: automatic live execution is disabled by configuration.")
        print(f"Run the reviewed handoff script manually: {handoff['send_live_command']}")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 0
    if args.call and not args.mock and args.require_project_approval and not load_project_policy(cwd):
        preflight["warnings"].append(
            f"Project live-send policy is missing. Approve once with --approve-project-live-send or MCP frontier_audit_approve_project. Expected path: {project_policy_path(cwd)}"
        )
        summary = finalize_run_artifacts(
            cwd,
            run_dir,
            packet,
            prompt,
            stats,
            preflight,
            None,
            args,
            "needs_project_approval",
        )
        print("Refusing live Claude call: project approval policy is required for this cwd.")
        print("Approval command: frontier_audit.ps1 --approve-project-live-send")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 66
    if args.call and not args.mock and not args.allow_external_send:
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, None, args, "external_send_not_allowed")
        print("Refusing live Claude call: pass --allow-external-send after reviewing packet/prompt content.")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 64
    if args.call and not args.mock and paid_fable_opt_in_required(args):
        summary = finalize_run_artifacts(
            cwd,
            run_dir,
            packet,
            prompt,
            stats,
            preflight,
            None,
            args,
            "fable_paid_opt_in_required",
        )
        print("Refusing metered Fable live call: this individual run has no paid-Fable opt-in.")
        print("Pass --allow-paid-fable, or run send-live.ps1 with -AllowPaidFable, only after intentional approval.")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 69
    if args.call and not args.mock and not preflight["ok"]:
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, None, args, "preflight_blocked")
        print("Refusing live Claude call: external-send preflight failed.")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 65
    if args.call and not args.mock and budget_reason:
        summary = finalize_run_artifacts(
            cwd,
            run_dir,
            packet,
            prompt,
            stats,
            preflight,
            None,
            args,
            budget_reason,
        )
        print(f"Refusing live Claude call: {budget_gate_message(budget_reason, stats, args)}")
        print("Pass --allow-budget-risk to override, or reduce output/context profile.")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 68
    if args.call and not args.mock and not history_gate.get("ok", True):
        terminal_reason = history_gate.get("terminal_reason") or "call_cap_exceeded"
        preflight["warnings"].extend(history_gate.get("issues", []))
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, None, args, terminal_reason)
        print(f"Refusing live Claude call: {terminal_reason}.")
        for issue in history_gate.get("issues", []):
            print(f"History gate issue: {issue}")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 67

    active_lease = (
        acquire_active_run_marker(cwd, run_dir, packet, stats, args)
        if args.call and not args.mock
        else None
    )
    if active_lease is not None and not active_lease.get("ok"):
        state = active_lease.get("state") or {}
        preflight["warnings"].append(
            "An identical live audit is already in progress"
            f" at {state.get('run_dir') or active_lease.get('marker_dir')}."
        )
        summary = finalize_run_artifacts(
            cwd,
            run_dir,
            packet,
            prompt,
            stats,
            preflight,
            None,
            args,
            "live_call_in_progress",
        )
        print("Refusing live Claude call: an identical packet is already running.")
        if args.emit_json_summary:
            emit_json_summary(summary)
        return 70

    terminal_reason = "bridge_error"
    try:
        result = run_claude(args, prompt, run_dir, active_lease)
        result["finalization_id"] = uuid.uuid4().hex
        write_json(run_dir / "run.json", result)
        telemetry = result.get("model_telemetry") if isinstance(result, dict) else {}
        if isinstance(telemetry, dict):
            stats.update(
                {
                    "requested_model": telemetry.get("requested_model", args.model),
                    "expected_primary_model": telemetry.get("expected_primary_model", expected_primary_model(args.model)),
                    "actual_primary_models": telemetry.get("actual_primary_models", []),
                    "auxiliary_models": telemetry.get("auxiliary_models", []),
                    "fallback_models": telemetry.get("fallback_models", []),
                    "fallback_status": telemetry.get("fallback_status", "unknown"),
                    "total_cost_usd": telemetry.get("total_cost_usd", 0),
                    "output_tokens": telemetry.get("output_tokens", 0),
                    "model_usage_summary": telemetry.get("model_usage_summary", []),
                }
            )
            write_json(run_dir / "stats.json", stats)
        terminal_reason = detect_terminal_reason(result, args, preflight)
        terminal_reason = release_active_run_marker(
            active_lease,
            run_dir,
            terminal_reason,
            result,
        )
        active_lease = None
        summary = finalize_run_artifacts(cwd, run_dir, packet, prompt, stats, preflight, result, args, terminal_reason)
    finally:
        release_active_run_marker(active_lease, run_dir, terminal_reason)

    print(f"Claude call: returncode={result.get('returncode')} timed_out={result.get('timed_out')}")
    print(f"Terminal reason: {terminal_reason}")
    print(f"Summary path: {summary.get('summary_path')}")
    if isinstance(telemetry, dict):
        print(
            "Model telemetry: "
            f"fallback_status={telemetry.get('fallback_status', 'unknown')} "
            f"expected={telemetry.get('expected_primary_model', '')} "
            f"actual={','.join(telemetry.get('actual_primary_models') or []) or 'n/a'} "
            f"cost={format_usd(telemetry.get('total_cost_usd', 0))}"
        )
    if result.get("auditor_json"):
        auditor = result["auditor_json"]
        print(f"Verdict: {auditor.get('verdict')} confidence={auditor.get('confidence')}")
        print(f"Summary: {auditor.get('summary')}")
    elif result.get("parse_error"):
        print(f"Parse error: {result['parse_error']}")
    if result.get("claude_json", {}).get("errors"):
        print(f"Claude errors: {result['claude_json']['errors']}")
    if args.emit_json_summary:
        emit_json_summary(summary)
    if result.get("returncode") != 0 or result.get("timed_out"):
        return 2
    if has_structured_output_failure(result):
        print("Claude call is marked non-success because structured auditor JSON was not parsed cleanly.")
        return 4
    if isinstance(telemetry, dict) and telemetry.get("fallback_status") in {"fallback", "mixed"}:
        print("Auditor call is marked non-success because fallback or mixed primary model usage was detected.")
        return 3
    return 0


def cli() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "mission":
        from mission_mode import mission_main

        return mission_main(argv[1:], Path.cwd().resolve())
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(cli())
