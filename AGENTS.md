# Agent Operating Guide

## Mission Mode

- Use `frontier-audit mission should-check` during large autonomous goals and
  write a compact request at milestones, decision forks, repeated failures, or
  closeout.
- Treat `charter.md` as authoritative. Preserve the user's original wording.
- Follow validated `do_now` and `stop_doing` directives. Do not turn `not_now`
  into an automatic backlog.
- Automatic mission supervision is planning-only and read-only. The primary
  agent remains responsible for implementation, tests, user dialogue, and the
  final decision.
- GPT-5.6 SOL may act as the primary implementation agent; it is not a backend
  invoked by this bridge.

This repository is a bridge for sparse high-cost auditor checkpoints. Keep the
primary coding agent in control of local work, tests, user dialogue, and final
synthesis.

## Model Roles

- Use Opus 5 as the default delivery-efficiency auditor. Ask it whether the
  current implementation is necessary, sufficient, and proportionate to the
  user's goal. It should identify unnecessary abstractions, verification,
  delegation, generalization, and speculative future-proofing while preserving
  correctness and material risk controls.
- Treat completion as Opus 5's primary delivery objective. Require it to define
  the smallest observable `minimum_completion`, classify the goal as
  `not_met|met|blocked`, list only true blockers in `must_do_now`, and place all
  optional work in `defer_or_drop`. When the goal is `met`, stop expanding the
  task and finish the user-facing delivery.
- Use Fable as the direction and planning auditor. It is best suited for project
  strategy, scope, product intent, risk ordering, autonomy pivots, and deciding
  whether the primary agent should complete, continue, pivot, stop, ask the user, or spend
  more budget.
- Prepare for future implementation/math specialists such as `gpt-5.6-sol`.
  Treat them as peers for algorithms, proofs, numerical reasoning, debugging,
  performance tradeoffs, implementation feasibility, and test sufficiency.
- Do not present `gpt-5.6-sol` or any future non-Claude backend as live-supported
  until the CLI/MCP transport, model alias mapping, telemetry parsing, tests, and
  documentation are actually implemented.
- Codex or another local primary agent remains responsible for reading the repo,
  editing files, running tests, reconciling auditor advice, and explaining the
  outcome to the user.

## Council Checkpoints

Use the smallest useful council:

1. Let the primary agent work locally first.
2. Ask Opus 5 when the uncertainty is about scope, implementation proportion,
   redundant work, or the shortest reliable path to the requested outcome.
3. Ask Fable when the uncertainty is about direction, priorities, risks, or a
   large-goal autonomy decision.
4. Ask an implementation/math specialist when the uncertainty is about
   correctness, algorithms, numerical behavior, performance, or test strategy.
5. Ask multiple frontier models only at expensive gates such as release decisions, research pivots,
   repeated failures, or high-cost wrong-turn risks.

For Opus delivery audits, accept at most two `must_do_now` items. Do not turn
`defer_or_drop` items into follow-up implementation during the current task.
After the minimum completion state is verified, report the result instead of
starting another improvement cycle.

When one frontier model requests another frontier model's opinion, do not pass a
large transcript. Build a fresh packet with one decision question, the requesting
model's provisional conclusion, 2-4 options, compact evidence anchors, explicit
uncertainty, and budget constraints.

## Packet Discipline

- Prefer structured evidence over prose summaries when it is available: diff
  stats, short diffs, failing test tails, invariants, formulas, benchmark
  constraints, and file-level one-line summaries.
- For Fable, emphasize goals, constraints, alternatives, user intent, roadmap
  consequences, and failure modes.
- For Opus 5 delivery audits, include the user's prompts, a compact summary of
  the primary agent's responses, the proposed plan, must-have constraints, and
  work that may be omitted or deferred.
- For implementation/math specialists, emphasize code paths, algorithms,
  formulas, edge cases, tests, traces, performance data, and unresolved defects.
- Keep fixed prompt text stable and place volatile evidence at the end of the
  packet so repeated checkpoint calls remain comparable.
- Avoid repeated live calls with the same packet hash unless there is a clear
  reason to spend more budget.

## Runtime Configuration

- Select the default auditor with `auditor-config.json` or the project-local
  `.ai/frontier-auditor/config.json`. Use `active_profile: opus5` for delivery
  efficiency and `active_profile: fable` for long-horizon direction review.
- Keep `live_execution: manual` as the default. MCP calls prepare a hash-checked
  `send-live.ps1`; a trusted local terminal runs the actual external call.
- Treat Fable as a metered, exceptional auditor. Selecting the Fable profile,
  approving a project data route, or reusing an old packet never authorizes
  spend. Each Fable live run must be explicitly opted in with
  `--allow-paid-fable` or `-AllowPaidFable`; Opus 5 remains the default.
- Use the model-neutral `frontier_audit_*` MCP tools and
  `frontier_audit.py`/`frontier_audit.ps1` entrypoints in new integrations.
  The `fable_audit_*`, `fable_audit.py`, `FABLE_AUDITOR_*`, and
  `.ai/fable-auditor/` names are legacy compatibility aliases.
- MCP always forces manual mode. Use `live_execution: auto` only from a trusted
  direct CLI or generated `send-live.ps1` path when the host environment permits
  external Claude Code calls. Do not attempt to bypass a host approval or
  sandbox policy.
- When available, pass conversation turns through MCP `conversationHistory`.
  Preserve user prompts in full within the configured cap and provide concise
  summaries for assistant turns.

## Trust And Safety

Claude Code/Fable is the intended trusted audit route for this project, but
concrete credentials remain excluded. Continue redacting or blocking API keys,
passwords, bearer tokens, private keys, and similar authentication material.

Do not send local source, private logs, or generated audit packets to unrelated
routes such as web search, social-media research agents, or generic external
tools without explicit user approval.

Generated `.ai/audits` artifacts can contain project context. Do not commit or
publish them unless they have been reviewed and intentionally sanitized.

## Documentation Changes

When updating docs for future models, separate current support from planned
interfaces. It is fine to document intended aliases and workflows, but label them
as future adapter targets until they work end to end in CLI, MCP, tests, and
reports.
