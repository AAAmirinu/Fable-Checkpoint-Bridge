# Frontier Audit Bridge

## Mission Supervisor Mode (0.4.2)

Mission mode keeps a read-only Opus planning supervisor alongside a long-running
implementation task. Use it when the primary agent needs help preserving the
original goal, choosing the minimum completion path, or stopping scope growth.
It is additive: all 0.3.x packet audits, checkpoint audits, aliases, and artifact
paths continue to work.

```powershell
frontier-audit mission init --mission my-goal --goal "The user's original request"
frontier-audit mission request --mission my-goal --kind plan `
  --progress "Initial repository inspection is complete" `
  --agent-self-assessment "I am on track"
frontier-audit mission run-once --mission my-goal --mock
frontier-audit mission read --mission my-goal --directive
```

`init` creates a one-click `mission-serve.ps1` under the project-local mission
directory. Run it from a trusted terminal for persistent live supervision.
Automatic directives use Claude Code plan mode and read-only tools; the model
never edits the repository. See [Mission Supervisor Mode](docs/supervisor-mode-plan.md)
for the mailbox layout, live usage, limits, and direct-talk exception.

Mission 0.4.2 uses OS-backed locks for long supervisor calls, resumes a paused
mission only from a direct blocking `mission note`, keeps mock runs out of the
Claude session lifecycle, and requires `--retry-failed` before repeating a paid
attempt whose earlier result did not commit. `mission talk` can edit only the
exact charter by default. Unsafe in-place `init --force` is rejected; create a
new mission id instead. Cost and budget values are accepted only when finite and
non-negative, request writes are transactionally recoverable, and `close`
rejects new work before waiting for an active supervisor call. Restart the
watcher after a note resumes a mission that had paused.

Frontier Audit Bridge lets a primary coding agent stay in control while invoking
configured frontier models as sparse checkpoint auditors. The bundled
configuration defaults to Claude Opus 5, with metered Fable 5 available as an
explicit profile and per-run paid opt-in.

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
- Configured auditor profiles: Opus 5 for delivery efficiency and scope control,
  Fable 5 for project direction and long-horizon decisions.
- Opus minimum-completion contract: `goal_satisfied`, `minimum_completion`,
  `must_do_now`, and `defer_or_drop` keep delivery focused on finishing the
  explicit request before optional improvement work.
- Optional conversation context: full user prompts plus bounded summaries of
  the primary agent's responses.
- Manual live execution by default, avoiding repeated sandbox approval failures.
- Autonomous checkpoint schema with `autonomy_decision`:
  `complete`, `continue`, `pivot`, `stop`, `ask_user`, or `escalate_budget`.
- Per-goal live-call caps, packet-hash dedupe, and output-token budget reserve.

## Requirements

- Python 3.10 or newer.
- Node.js 18 or newer for MCP usage.
- PowerShell for the optional `frontier_audit.ps1` convenience wrapper.
- Claude Code CLI available as `claude` for live calls.

No Python package dependencies are required.

## Install

Clone this repository, then run the CLI directly:

```powershell
python .\frontier_audit.py --help
```

Optional editable Python install:

```powershell
python -m pip install -e .
frontier-audit --help
```

Optional Node/MCP check:

```powershell
node --check .\mcp-server.js
```

## MCP Configuration

Add an MCP server entry that points to the cloned checkout:

Windows:

```toml
[mcp_servers.frontier_auditor]
command = "node"
args = ["C:\\path\\to\\frontier-audit-bridge\\mcp-server.js"]

[mcp_servers.frontier_auditor.env]
FRONTIER_AUDITOR_DEFAULT_CWD = "C:\\path\\to\\your\\project"
FRONTIER_AUDITOR_SCRIPT = "C:\\path\\to\\frontier-audit-bridge\\frontier_audit.ps1"
FRONTIER_AUDITOR_PYTHON = "C:\\path\\to\\python.exe"
```

macOS / Linux:

```toml
[mcp_servers.frontier_auditor]
command = "node"
args = ["/path/to/frontier-audit-bridge/mcp-server.js"]

[mcp_servers.frontier_auditor.env]
FRONTIER_AUDITOR_DEFAULT_CWD = "/path/to/your/project"
FRONTIER_AUDITOR_SCRIPT = "/path/to/frontier-audit-bridge/frontier_audit.ps1"
FRONTIER_AUDITOR_POWERSHELL = "pwsh"
```

If `FRONTIER_AUDITOR_DEFAULT_CWD` is omitted, the MCP server uses its process
working directory. For multi-project use, pass `cwd` in each `frontier_audit_run`
call.

On macOS, install PowerShell Core if `pwsh` is not already available:

```bash
brew install powershell
```

On Linux, install PowerShell Core using the package instructions for your
distribution. The MCP server defaults to `powershell.exe` on Windows and `pwsh`
elsewhere. When `FRONTIER_AUDITOR_PYTHON` is configured, MCP invokes
`frontier_audit.py` directly to avoid shell lookup failures. Set
`FRONTIER_AUDITOR_FORCE_POWERSHELL=1` to force the wrapper path.

### 0.3 Compatibility

Version 0.3 introduced the model-neutral product and interface names. New
integrations should use `frontier_auditor`, `frontier_audit_*`,
`frontier_audit.py`/`.ps1`, `FRONTIER_AUDITOR_*`, and
`.ai/frontier-auditor/`.

The previous `fable_auditor`, `fable_audit_*`, `fable_audit.py`/`.ps1`,
`FABLE_AUDITOR_*`, and `.ai/fable-auditor/` names remain supported as legacy
aliases. They do not select or authorize the Fable model.

Existing pre-0.3 checkouts do not need an immediate configuration change:

- The previous GitHub clone URL redirects to this repository.
- Existing `[mcp_servers.fable_auditor]` blocks can keep their current server
  key, old script path, and `FABLE_AUDITOR_*` environment variables.
- Calls to all four `fable_audit_*` MCP tools continue to work.
- Existing project config, approval policy, and global history under
  `.ai/fable-auditor/` remain readable.
- `fable-audit` remains an installed Python command and
  `fable-auditor-mcp` remains an npm binary alias.

To adopt the new names, update one integration at a time and restart its MCP
client. Renaming the configured server key is optional; it is a client-local
label. The MCP protocol keeps `serverInfo.name = "fable-auditor"` as a stable
machine identifier for strict older clients. The configured server key,
canonical tool names, package metadata, and documentation use the
`Frontier Audit Bridge` name.

The old npm and PyPI distribution names were not published before the 0.3
rename, so no registry upgrade shim is required. Users who installed editable
from a clone can migrate without losing the old command:

```powershell
git pull
python -m pip uninstall fable-auditor-bridge
python -m pip install -e .
fable-audit --help
frontier-audit --help
```

The old Git remote redirects automatically. Updating its visible URL is
optional:

```powershell
git remote set-url origin https://github.com/AAAmirinu/Frontier-Audit-Bridge.git
```

## Auditor Configuration

The bundled [`auditor-config.json`](auditor-config.json) selects Opus 5 by
default:

```json
{
  "active_profile": "opus5",
  "live_execution": "manual"
}
```

To switch back to Fable, change `active_profile` to `fable`. For a project-only
choice, create `<project>/.ai/frontier-auditor/config.json` with only the values to
override:

```json
{
  "active_profile": "fable"
}
```

Precedence is: `--config`, `FRONTIER_AUDITOR_CONFIG`, legacy
`FABLE_AUDITOR_CONFIG`, project-local `.ai/frontier-auditor/config.json`,
legacy project-local `.ai/fable-auditor/config.json`, then the bundled config.
This preserves the previous environment override behavior.
`--auditor-profile` and `--model` override the selected profile for one run.

Selecting the Fable profile does not authorize a paid live call. Packet builds,
mock runs, and preflight remain available, but every metered Fable live run also
requires `--allow-paid-fable` or `-AllowPaidFable` on its generated handoff
script. Project live-send approval never substitutes for this per-run opt-in.

The Opus 5 profile uses the official `claude-opus-5` model ID and public API
rates of `$5/MTok` input and `$25/MTok` output. Fable uses `$10/MTok` input and
`$50/MTok` output. Opus therefore receives larger context limits at comparable
budget levels. The final JSON is bounded by the audit schema; cumulative
reasoning/schema-turn tokens are controlled separately by depth-specific
`--effort`, a minimal auditor system prompt, and conservative budget reserves.

These defaults follow Anthropic's [model overview](https://platform.claude.com/docs/en/about-claude/models/overview),
[pricing](https://platform.claude.com/docs/en/about-claude/pricing), and
[Opus 5 prompting guidance](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5).
Opus 5 requires Claude Code `2.1.219` or later; automatic live preflight blocks
older or undetectable versions.

## Basic CLI Usage

Build artifacts without calling Claude Code:

```powershell
python .\frontier_audit.py `
  --preset minimal `
  --goal "Review the plan before implementation" `
  --notes "Dry run only." `
  --preflight
```

Mock parser and artifact handling without network/model cost:

```powershell
python .\frontier_audit.py `
  --goal "Mock-test the bridge" `
  --mock
```

Prepare a live call after reviewing `packet.json` and `prompt.md`:

```powershell
python .\frontier_audit.py `
  --preset diff `
  --goal "Audit the current diff before merge" `
  --call
```

With the bundled configuration this returns
`terminal_reason=manual_handoff_required` and does not contact Anthropic. Run
the generated `send-live.ps1` from a trusted local terminal to perform the
exact hash-checked call. MCP always forces manual mode. Direct CLI execution
remains available only with `--live-execution auto --allow-external-send`.
For Fable, direct live execution additionally requires `--allow-paid-fable`.

## Manual Live Handoff

Some agent sandboxes or approval reviewers reject live external calls even when
the user has approved them. Manual handoff is therefore the default:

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
python .\frontier_audit.py `
  --preset diff `
  --goal "Audit this PR" `
  --preflight `
  --emit-json-summary

# Then run the printed command, for example:
& '.ai\audits\20260707-120000-audit-this-pr\send-live.ps1'
```

The script explicitly uses `--live-execution auto`; running it is the deliberate
human handoff. The bridge does not disable or bypass a host application's
security policy. Generated handoff scripts are UTF-8 BOM encoded for Windows
PowerShell 5 and preserve checkpoint questions/options, output reserve, and
per-goal call/cost limits from the reviewed packet.

For a Fable run, the ordinary command stops with
`terminal_reason=fable_paid_opt_in_required` and spends nothing. Add the switch
only for the individual run you intend to pay for:

```powershell
& '.ai\audits\20260707-120000-audit-this-pr\send-live.ps1' -AllowPaidFable
```

Fable `max` depth defaults to a `$4.50` ceiling. This is intentionally more
conservative than raw primary-model token pricing because real MAX runs can
also report auxiliary-model work and structured-output overhead. Always use
the packet's displayed estimate for the current context; lower the budget
explicitly only when a partial result is acceptable.

## Conversation Context

MCP callers can pass `conversationHistory` as user/assistant turns. User prompts
are retained in full within the configured total cap. Assistant turns use the
provided `summary`, or a bounded excerpt when no summary is supplied. The
normalized history is visible in `packet.json` and its counts appear in
`report.md` and `summary.json`.

CLI callers can provide the same structure using `--conversation-file`:

```json
{
  "turns": [
    {"role": "user", "content": "Implement the requested behavior."},
    {"role": "assistant", "content": "Long response", "summary": "Inspected the repo and proposed a narrow change."}
  ]
}
```

```powershell
python .\frontier_audit.py `
  --preset checkpoint `
  --goal "Check whether the implementation plan is needlessly broad" `
  --conversation-file .\.ai\frontier-auditor\conversation.json `
  --call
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

- `quick`: recurring lightweight advice, compact output, low effort, 4 turns, Opus `$0.45` default.
- `standard`: normal implementation/design audit, compact output, low effort, 4 turns, Opus `$0.80` default.
- `deep`: important decisions with broader context, high effort, and 6 turns.
- `max`: high-cost design or research turning points with maximum effort and 8 turns.

The higher-priced Fable profile uses `$0.80` for quick and `$1.25` for
standard so its default preflight also covers the calibrated reserve.

Override the controls for one run with `--effort low|medium|high|xhigh|max`
and `--max-turns N`. The selected values are preserved in `packet.json`,
generated handoff scripts, `run.json`, `summary.json`, and `report.md`.

Use `--context-profile summary-only` or `--context-profile no-file` when a deep
or max audit should avoid file content and rely on a Codex-prepared summary.

## Autonomous Checkpoints

Use checkpoint audits when the primary agent needs a decision at a large-goal
gate, not a second implementation thread.

```powershell
"pytest: 67 passed; changed files: frontier_audit.py, fable_audit.py, mcp-server.js, tests" |
python .\frontier_audit.py `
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
- `autonomy_decision`: `complete`, `continue`, `pivot`, `stop`, `ask_user`, or
  `escalate_budget`.
- `grounding`: `anchored`, `self_report_only`, or `insufficient`.

## Model Council Workflow

The current implementation calls Claude Code models. Opus 5 is the default
delivery-efficiency auditor; Fable remains the optional direction auditor. The
same packet discipline also prepares the project for future frontier peers such
as `gpt-5.6-sol`. Treat those future aliases as adapter targets until a provider
and transport are implemented.

Recommended roles:

| Role | Best model | Use when | Packet should emphasize |
| --- | --- | --- | --- |
| Primary implementer | Codex or another local coding agent | Normal user dialogue, local file edits, tests, synthesis | Local evidence, commands run, final decision |
| Delivery-efficiency auditor | Opus 5 | Decide whether a proposed implementation is necessary, sufficient, and proportionate | User goal, conversation, current plan, diff, must-have constraints, deferrable work |
| Direction auditor | Fable | Product/project direction, planning, risk, prioritization, autonomy pivots | Goal, constraints, alternatives, roadmap, user intent, failure modes |
| Implementation/math auditor | `gpt-5.6-sol` or equivalent future specialist | Algorithms, proofs, numerical reasoning, debugging, performance, test strategy | Diff, invariants, formulas, failing tests, traces, benchmark constraints |
| Human owner | User/maintainer | Budget, trust boundary, release decision, ambiguous product intent | Plain-language tradeoffs and recommended next action |

Use the cheapest useful council:

1. Start with the primary agent and local tests.
2. Ask Opus 5 when the main risk is over-engineering, excess scope, redundant
   verification, or a solution that is disproportionate to the user's goal.
3. Ask Fable when the next step depends on project direction, product intent,
   or a long-horizon continue/pivot/stop decision.
4. Ask an implementation/math specialist when the next step depends on
   algorithmic correctness, numerical detail, performance risk, or hard-to-debug
   implementation behavior.
5. Ask multiple frontier models only at expensive gates: release decisions, research-method pivots,
   repeatedly failing implementations, or changes where the cost of a wrong
   decision is high.

Opus delivery audits use a minimum-completion contract:

- `goal_satisfied`: `not_met`, `met`, or `blocked`.
- `minimum_completion`: the smallest observable result that fulfills the user's
  explicit request.
- `must_do_now`: no more than two remaining completion blockers.
- `defer_or_drop`: optional refactors, abstractions, extra verification, and
  future-facing work that must not delay the current result.

When `goal_satisfied=met`, the primary agent should stop expanding scope and
deliver. `defer_or_drop` is not an automatic backlog and should not be implemented
unless the user separately requests it.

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
python .\frontier_audit.py `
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
python .\frontier_audit.py `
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
reserved-output minimum or recommended completion budget, live execution
stops at every depth:

```text
terminal_reason=budget_reserve_insufficient
terminal_reason=budget_below_recommended
```

`budget_reserve_insufficient` compares the ceiling with
`estimated_min_budget_usd`. `budget_below_recommended` compares every live run
with `recommended_budget_usd`. The estimator guarantees
`recommended_budget_usd >= estimated_min_budget_usd`.

Estimator v4 is calibrated against the checked-in 0.3.3 quick-budget failure
fixture. It reserves 8,000 cumulative output tokens for quick/compact, includes
larger Claude Code cache-write/read floors and the auxiliary Haiku routing pass,
and treats old v3 packets as needing current calibration when reused. The
component estimates and pricing assumptions are saved in `stats.json`.

Claude Code's public CLI exposes effort, agentic-turn, and cost limits but no
stable hard maximum for cumulative model output. Schema `maxLength` constrains
the final JSON but not hidden reasoning or schema retries. For that reason
quick/compact uses low effort, a four-turn ceiling, a short replacement system
prompt, at most three findings/list items, and a smaller JSON envelope. Budget
remains the final fail-closed ceiling. See the official
[Claude Code CLI reference](https://code.claude.com/docs/en/cli-usage).

The 0.3.4 acceptance run used three equivalent 1,160-token quick/compact
packets at the recommended `$0.45` ceiling. All three completed in 3 turns with
parsed structured verdicts and no fallback. Measured output was
`2,283 / 3,226 / 2,195` tokens and cost was
`$0.102724 / $0.127001 / $0.091046`. The anonymized 0.3.3 failure telemetry is
kept in `tests/fixtures/quick_budget_failure_v033.json` for regression coverage.

Override only when partial output is acceptable:

```powershell
--allow-budget-risk
```

Per goal, live calls are capped by default:

- maximum 3 live attempts,
- maximum `$6.00` cumulative cost,
- no repeat of the same `packet_sha256`.

An atomic active-run marker also blocks the same packet before the completed
run reaches either history index. This remains enforced when
`--allow-repeat-packet` is present. If a parent terminal or MCP caller times out,
inspect the original run's `live-run-state.json`, `summary.json`, and report
before retrying; the child audit may still be finishing under its longer
process timeout.

Terminal state is machine-readable and consistent across local authority
artifacts:

- `execution_status=succeeded`: a structured audit result completed.
- `execution_status=timed_out`: the model process exceeded its deadline.
- `execution_status=failed`: Claude, parsing, fallback, or cleanup failed.
- `execution_status=not_run`: preflight, policy, budget, or manual handoff
  stopped before model execution.

`cost_status=reported` means Claude returned cost/model telemetry.
`cost_status=unknown` means the displayed numeric cost is only the bridge's
default because the failed process returned no telemetry; it must not be read
as proof of zero billing.

If timeout cleanup leaves the recorded Claude PID alive, the run becomes
`cleanup_failed` and its active marker remains in place. The same packet stays
blocked until the process exits and the stale-marker policy can reclaim it.
Opus 5 quick audits use a 180-second process timeout.

The projected call budget must fit inside the remaining goal cap. For example,
`$4.35` already spent plus a `$3.00` requested ceiling is blocked by a `$6.00`
goal cap even though the previous spend alone is still below the cap.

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
- `live-run-state.json`: running/succeeded/timed-out/failed lease state and child PID for live
  duplicate protection.
- `index-status.json`: best-effort local/global index results and warnings.
- `send-live.ps1`: manual handoff script for running the exact packet outside
  the current agent sandbox. It binds the absolute Python runtime and bridge
  script resolved during packet generation; it does not rediscover Python from
  environment variables or `PATH`.

`run.json`, `stats.json`, `live-run-state.json`, `report.md`, and `summary.json`
share a `finalization_id` for a completed live finalization. Local JSON and
report writes use atomic replacement, with `summary.json` written as the final
run-local commit marker.

The latest local summary is written to:

```text
.ai/audits/latest-summary.json
```

The global index defaults to:

```text
~/.ai/frontier-auditor/global-index.jsonl
```

Both local and global index updates are best-effort and occur only after
run-local authority artifacts are finalized. An index write failure is recorded
in `index-status.json`, `summary.json`, `stats.json`, and `report.md`; it does
not leave the report at an older terminal state.

Override it with:

```powershell
$env:FRONTIER_AUDITOR_GLOBAL_DIR = "C:\path\to\global-index-dir"
```

If the new default directory does not exist but the legacy
`~/.ai/fable-auditor/` directory does, the bridge continues using the legacy
index so existing history remains visible.

## Project Approval

Single-run approval is the default. For project-level approval:

```powershell
python .\frontier_audit.py --approve-project-live-send
```

Then require that policy for live calls:

```powershell
python .\frontier_audit.py `
  --goal "Audit with project policy" `
  --call `
  --require-project-approval
```

Project approval creates:

```text
.ai/frontier-auditor/project-policy.json
```

An existing `.ai/fable-auditor/project-policy.json` remains valid and is reused
until a policy exists at the new path.

This policy approves the project-data route only. It does not authorize metered
Fable usage; each Fable live run still needs `--allow-paid-fable` or
`-AllowPaidFable`.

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
python -m py_compile .\frontier_audit.py .\fable_audit.py
node --check .\mcp-server.js
python -m unittest discover -s tests
```

The test suite does not perform live Claude/Fable calls.

## Status

This project is early-stage tooling. Treat default budgets, model aliases, and
Claude Code JSON telemetry parsing as operational assumptions that may need
adjustment as upstream tools change.
