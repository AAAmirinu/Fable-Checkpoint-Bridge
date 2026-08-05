# Mission Supervisor Mode

Status: implemented and reliability-hardened for Frontier Audit Bridge 0.4.2.

Mission mode adds a persistent, planning-only supervisor beside the existing
packet/checkpoint audit workflow. It does not replace flat CLI commands,
`fable_audit_*` aliases, `.ai/audits`, manual live handoff, or existing model
profiles.

## Goal

Long implementation sessions can bury the original user goal under tool logs
and local details. Mission mode stores that goal in an authoritative charter
and asks a separate Opus supervisor to decide the smallest next step, identify
drift, and stop unnecessary scope expansion. The primary agent still owns all
editing, testing, user interaction, and final decisions.

## Mailbox Layout

Each mission lives at:

```text
<project>/.ai/frontier-auditor/mission/<mission-id>/
  charter.md
  mission-state.json
  journal.jsonl
  inbox/
  outbox/
  archive/
  runs/
  session.json
  lock/
  mission-serve.ps1
  mission-talk.ps1
```

`active.txt` in the mission root selects the default mission. Requests are
written to `inbox`; only validated directives are written to `outbox`. Invalid,
timed-out, or incomplete model output cannot advance mission state or archive a
request.

## Safety Contract

Automatic supervision uses Claude Code plan mode with only `Read`, `Grep`, and
`Glob`. `Write`, `Edit`, `Bash`, and `NotebookEdit` are explicitly denied. The
model returns structured JSON; the bridge validates it before writing state.

On macOS/Linux, the generated run settings enable Claude Code filesystem
sandboxing, deny reads outside the filesystem root, and re-allow only the
project directory. Native Windows Claude Code does not currently provide that
OS-level read sandbox. There the bridge denies common credential paths and
patterns and instructs the supervisor to remain in the project, but the project
read boundary is best-effort rather than a hard filesystem boundary. See the
[Claude Code sandbox documentation](https://code.claude.com/docs/en/sandboxing).

The supervisor may read the project root but cannot directly implement. The
authority order is charter, direct `user_note` requests, then primary-agent
requests.

`mission talk` is an explicit interactive exception. It may edit only the exact
mission `charter.md` by default; state, directives, ledgers, and locks remain
outside its tool scope. `--allow-repo-write` must be supplied explicitly to
permit repository edits during that interactive session. Automatic supervision
returns to read-only mode afterward.

Fable is never allowed in persistent `serve` mode. A paid Fable mission review
must be a separately approved `run-once --allow-paid-fable` call.

## Commands

```powershell
frontier-audit mission init --mission release --goal "Ship the requested change"
frontier-audit mission request --mission release --kind plan `
  --progress "Repository inspected" `
  --agent-self-assessment "No drift identified"
frontier-audit mission run-once --mission release --mock
frontier-audit mission read --mission release --directive
```

For live supervision, start the generated `mission-serve.ps1` from a trusted
terminal, or run `mission run-once` manually. Other local commands are
`status`, `status --all`, `should-check`, `note`, `talk`, and `close`.
`request --wait` returns immediately when no watcher is alive.

Request and note writes use a recoverable transaction so a process interruption
cannot reuse a request sequence or leave state behind the inbox. `close` first
persists `closing`, rejects new requests and notes, then waits for the current
OS-backed run lock without imposing a second, shorter timeout. If close is
interrupted, rerunning it completes the durable close request.

When a validated directive pauses for user input, a direct
`mission note --text "..."` is persisted as a blocking `user_note` and resumes
the mission. A watcher that exited when the mission paused must be started again
after the note. MCP intentionally does not expose user-note authority. In-place
`init --force` is rejected; use a new mission id so old requests, directives,
and cost records cannot mix with a new charter.

## Sessions And Limits

The first live directive uses a mission UUID; later live directives resume it.
Mock directives never establish or advance a Claude session. After any failed
or indeterminate paid attempt, automatic resend fails closed; a new paid call
requires inspection of the prior artifacts and explicit `--retry-failed`.
Runtime budgets, mission ceilings, reported costs, and persisted ledger values
must be finite and non-negative; malformed telemetry leaves the positive budget
reservation in place rather than weakening the mission ceiling.
Sessions are reseeded from the charter, state, recent journal, and open
questions after 12 directives, a token threshold, or repeated off-charter
judgments. Defaults are ten minutes between non-blocking calls, 24 directives
per day, and a $20 mission ceiling.

Quick, standard, and deep supervisor depths default to $0.60/$1.20/$3.00 with
8/12/20 turns. Configuration lives under the `supervisor` profile and
top-level `mission` object in `auditor-config.json`.

## Host Integration

The request schema uses host-neutral `agent_self_assessment` and optional
`agent.name`/`agent.model` fields. GPT-5.6 SOL can be the primary implementer,
but it is not a bridge backend. Claude Opus remains the mission supervisor.

MCP exposes model-free request, status, read, and should-check operations. Live
execution remains a trusted-terminal operation, preserving the existing MCP
manual-live boundary.
