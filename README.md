# Fable Auditor Bridge

Fable Auditor Bridge lets a primary coding agent stay in control while invoking
Claude Code/Fable, and future frontier peers, as sparse high-cost auditors at
important checkpoints.

The intended workflow is:

1. Codex or another local agent gathers evidence locally.
2. This bridge builds a capped audit packet.
3. `preflight` or `mock` verifies what would be sent without spending tokens.
4. A live `call` sends the packet to Claude Code only after explicit approval.
5. The result is saved as local artifacts and summarized for humans and MCP
   callers.

The bridge is designed for design audits, PR-before-merge checks, stuck/pivot
decisions, autonomous-work checkpoints, and model-council handoffs where one
frontier model asks another frontier model for a focused second opinion. It is
not a replacement for local tests or human review.

## Features

- CLI and MCP server entrypoints.
- Dry-run, mock, and live-call modes.
- Capped git diff, selected file snippets, notes, and test/error anchors.
- Redaction/blocking for common credential shapes.
- Model telemetry parsing with Fable/Opus fallback detection.
- Per-run `report.md`, `summary.json`, `packet.json`, `prompt.md`, `stats.json`,
  `preflight.json`, and `run.json`.
- Project-local history plus a global index.
- Role guidance for frontier-model councils: Fable for project direction,
  planning, and risk; future implementation/math specialists such as
  `gpt-5.6-sol` for algorithms, code feasibility, tests, and numerical detail.
- Autonomous checkpoint schema with `autonomy_decision`:
  `continue`, `pivot`, `stop`, `ask_user`, or `escalate_budget`.
- Per-goal live-call caps, packet-hash dedupe, and output-token budget reserve.

## Requirements

- Python 3.10 or newer.
- Node.js 18 or newer for MCP usage.
- PowerShell for `fable_audit.ps1` convenience wrapper.
- Claude Code CLI available as `claude` for live calls.

No Python package dependencies are required.

## Install

Clone this repository, then run the CLI directly:

```powershell
python .\fable_audit.py --help
```

Optional editable Python install:

```powershell
python -m pip install -e .
fable-audit --help
```

Optional Node/MCP check:

```powershell
node --check .\mcp-server.js
```

## MCP Configuration

Add an MCP server entry that points to the cloned checkout:

Windows:

```toml
[mcp_servers.fable_auditor]
command = "node"
args = ["C:\\path\\to\\fable-auditor\\mcp-server.js"]

[mcp_servers.fable_auditor.env]
FABLE_AUDITOR_DEFAULT_CWD = "C:\\path\\to\\your\\project"
FABLE_AUDITOR_SCRIPT = "C:\\path\\to\\fable-auditor\\fable_audit.ps1"
```

macOS / Linux:

```toml
[mcp_servers.fable_auditor]
command = "node"
args = ["/path/to/fable-auditor/mcp-server.js"]

[mcp_servers.fable_auditor.env]
FABLE_AUDITOR_DEFAULT_CWD = "/path/to/your/project"
FABLE_AUDITOR_SCRIPT = "/path/to/fable-auditor/fable_audit.ps1"
FABLE_AUDITOR_POWERSHELL = "pwsh"
```

If `FABLE_AUDITOR_DEFAULT_CWD` is omitted, the MCP server uses its process
working directory. For multi-project use, pass `cwd` in each `fable_audit_run`
call.

On macOS, install PowerShell Core if `pwsh` is not already available:

```bash
brew install powershell
```

On Linux, install PowerShell Core using the package instructions for your
distribution. The MCP server defaults to `powershell.exe` on Windows and `pwsh`
elsewhere. Set `FABLE_AUDITOR_POWERSHELL` if your executable has a custom path.

## Basic CLI Usage

Build artifacts without calling Claude Code:

```powershell
python .\fable_audit.py `
  --preset minimal `
  --goal "Review the plan before implementation" `
  --notes "Dry run only." `
  --preflight
```

Mock parser and artifact handling without network/model cost:

```powershell
python .\fable_audit.py `
  --goal "Mock-test the bridge" `
  --mock
```

Live call after reviewing `packet.json` and `prompt.md`:

```powershell
python .\fable_audit.py `
  --preset diff `
  --goal "Audit the current diff before merge" `
  --model fable `
  --allow-external-send `
  --allow-git-metadata-send `
  --call
```

The bridge refuses live calls unless `--allow-external-send` is present or a
project policy is explicitly required and approved.

## Manual Live Handoff

Some agent sandboxes or approval reviewers may reject live external calls even
when the user has explicitly approved the audit. In that case, use the bridge as
a handoff generator:

1. Run `preflight` or a non-live packet build from the agent.
2. Review `packet.json` and `prompt.md`.
3. Run the generated `send-live.ps1` from a trusted local terminal or Claude
   Code session.
4. Give the updated `report.md` or `summary.json` path back to the agent.

Every run prints and records:

- `send_live_script`
- `send_live_command`
- `manual_handoff_supported`

The same fields are present in `summary.json` and MCP `structuredContent`.
`report.md` also includes a `Manual Live Handoff` section.

Example:

```powershell
python .\fable_audit.py `
  --preset diff `
  --goal "Audit this PR" `
  --model fable `
  --preflight `
  --emit-json-summary

# Then run the printed command, for example:
& '.ai\audits\20260707-120000-audit-this-pr\send-live.ps1' -Model 'fable' -Budget '0.25'
```

## Presets and Depth

Presets decide what kind of context is included:

- `minimal`: no git metadata or file content. Use for connectivity and compact
  strategy checks.
- `checkpoint`: one decision question, 2-4 options, Codex's preferred option,
  and small evidence anchors.
- `diff`: capped git status, diff stat, and diff.
- `final`: broader pre-release packet with capped diff and selected snippets.

Audit depth controls budget, limits, timeout, and output profile:

- `quick`: recurring lightweight advice.
- `standard`: normal implementation/design audit.
- `deep`: important decisions with broader context.
- `max`: high-cost design or research turning points.

Use `--context-profile summary-only` or `--context-profile no-file` when a deep
or max audit should avoid file content and rely on a Codex-prepared summary.

## Autonomous Checkpoints

Use checkpoint audits when the primary agent needs a decision at a large-goal
gate, not a second implementation thread.

```powershell
"pytest: 38 passed; changed files: fable_audit.py, mcp-server.js, tests" |
python .\fable_audit.py `
  --preset checkpoint `
  --audit-depth standard `
  --model fable `
  --goal "Improve autonomous behavior with Fable checkpoints" `
  --goal-id "fable-autonomy" `
  --decision-question "Should the agent continue the current implementation path or pivot?" `
  --decision-option "continue current checkpoint design" `
  --decision-option "pivot to a heavier Fable-planning workflow" `
  --preferred-option "continue current checkpoint design" `
  --stdin-notes `
  --preflight
```

Checkpoint output keeps normal review status separate from the autonomy decision:

- `verdict`: `approve`, `request_changes`, `blocked`, or `needs_more_evidence`.
- `autonomy_decision`: `continue`, `pivot`, `stop`, `ask_user`, or
  `escalate_budget`.
- `grounding`: `anchored`, `self_report_only`, or `insufficient`.

## Model Council Workflow

The current implementation calls Claude Code models, with `fable` as the main
high-cost auditor alias. The same packet discipline also prepares the project
for future frontier peers such as `gpt-5.6-sol`. Treat those future aliases as
adapter targets until a provider and transport are implemented.

Recommended roles:

| Role | Best model | Use when | Packet should emphasize |
| --- | --- | --- | --- |
| Primary implementer | Codex or another local coding agent | Normal user dialogue, local file edits, tests, synthesis | Local evidence, commands run, final decision |
| Direction auditor | Fable | Product/project direction, planning, risk, prioritization, autonomy pivots | Goal, constraints, alternatives, roadmap, user intent, failure modes |
| Implementation/math auditor | `gpt-5.6-sol` or equivalent future specialist | Algorithms, proofs, numerical reasoning, debugging, performance, test strategy | Diff, invariants, formulas, failing tests, traces, benchmark constraints |
| Human owner | User/maintainer | Budget, trust boundary, release decision, ambiguous product intent | Plain-language tradeoffs and recommended next action |

Use the cheapest useful council:

1. Start with the primary agent and local tests.
2. Ask Fable when the next step depends on direction, scope, product intent, or
   whether to continue/pivot/stop.
3. Ask an implementation/math specialist when the next step depends on
   algorithmic correctness, numerical detail, performance risk, or hard-to-debug
   implementation behavior.
4. Ask both only at expensive gates: release decisions, research-method pivots,
   repeatedly failing implementations, or changes where the cost of a wrong
   decision is high.

When one frontier model asks another frontier model for advice, do not forward a
large transcript. Build a fresh council packet:

- one decision question,
- the requesting model's provisional conclusion,
- 2-4 concrete options,
- the smallest evidence anchors that can falsify the provisional conclusion,
- explicit uncertainty or disagreement to resolve,
- cost and token budget constraints.

Example Fable-first planning checkpoint:

```powershell
python .\fable_audit.py `
  --preset checkpoint `
  --audit-depth deep `
  --model fable `
  --goal "Choose the next architecture direction" `
  --decision-question "Should the project keep the current plan or pivot?" `
  --decision-option "continue current plan" `
  --decision-option "pivot to implementation-first validation" `
  --preferred-option "continue current plan" `
  --notes "Primary concern: project direction and risk ordering." `
  --preflight
```

Example future implementation/math checkpoint:

```powershell
python .\fable_audit.py `
  --preset diff `
  --audit-depth deep `
  --model gpt-5.6-sol `
  --goal "Audit algorithmic correctness and test sufficiency" `
  --notes "Focus on invariants, numerical edge cases, performance, and failing tests." `
  --preflight
```

Until `gpt-5.6-sol` or another non-Claude backend is wired in, this second
example is documentation for the intended interface rather than a guaranteed
live call path.

## Cost Controls

Before live calls, the bridge estimates prompt tokens and reserves output tokens
needed to complete structured JSON. If the maximum budget is below the
reserved-output minimum, live execution stops with:

```text
terminal_reason=budget_reserve_insufficient
```

Override only when partial output is acceptable:

```powershell
--allow-budget-risk
```

Per goal, live calls are capped by default:

- maximum 3 live attempts,
- maximum `$2.00` cumulative cost,
- no repeat of the same `packet_sha256`.

Override intentionally with:

```powershell
--allow-repeat-packet
--max-live-calls-per-goal 0
--max-live-cost-per-goal-usd 0
```

## Artifacts

Each run writes artifacts under the target project:

```text
.ai/audits/<timestamp-tag>/
```

Important files:

- `packet.json`: exact evidence packet.
- `prompt.md`: exact prompt sent or prepared.
- `report.md`: human-readable audit report.
- `summary.json`: machine-readable result for MCP callers.
- `stats.json`: hashes, token estimates, model telemetry, and terminal reason.
- `preflight.json`: issues and warnings before live send.
- `run.json`: raw Claude/mock metadata.
- `send-live.ps1`: manual handoff script for running the exact packet outside
  the current agent sandbox.

The latest local summary is written to:

```text
.ai/audits/latest-summary.json
```

The global index defaults to:

```text
~/.ai/fable-auditor/global-index.jsonl
```

Override it with:

```powershell
$env:FABLE_AUDITOR_GLOBAL_DIR = "C:\path\to\global-index-dir"
```

## Project Approval

Single-run approval is the default. For project-level approval:

```powershell
python .\fable_audit.py --approve-project-live-send
```

Then require that policy for live calls:

```powershell
python .\fable_audit.py `
  --goal "Audit with project policy" `
  --call `
  --require-project-approval
```

Project approval creates:

```text
.ai/fable-auditor/project-policy.json
```

This is an operational convenience. It does not bypass Claude Code, UI, network,
or organization-level policy controls.

## Security Model

Claude Code/Fable is treated as the intended trusted audit route for this tool,
but concrete credentials remain excluded.

The bridge redacts and blocks common secrets including API keys, authorization
headers, bearer tokens, private key blocks, AWS access keys, GitHub tokens, and
Google API keys. This is not a complete secret scanner.

Do not publish generated audit artifacts without reviewing them. In particular,
avoid committing `.ai/audits/`, `packet.json`, `prompt.md`, `run.json`,
`claude_stdout.txt`, or `claude_stderr.txt`.

## Tests

```powershell
python -m py_compile .\fable_audit.py
node --check .\mcp-server.js
python -m unittest discover -s tests
```

The test suite does not perform live Claude/Fable calls.

## Status

This project is early-stage tooling. Treat default budgets, model aliases, and
Claude Code JSON telemetry parsing as operational assumptions that may need
adjustment as upstream tools change.
