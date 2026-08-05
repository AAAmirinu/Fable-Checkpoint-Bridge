# Security Policy

## Mission Supervisor Boundary

Automatic mission supervision runs Claude Code in `plan` permission mode with
`Read`, `Grep`, and `Glob`; `Write`, `Edit`, `Bash`, and `NotebookEdit` are
explicitly denied. Claude returns JSON to the bridge and never writes directive
artifacts itself. The bridge validates the complete directive before updating
outbox, state, journal, or archived requests.

Mission cost ceilings fail closed. Runtime budgets must be finite and positive;
reported and persisted costs must be finite and non-negative. Missing or
malformed cost telemetry cannot reduce a reservation or mission spend.

The supervisor may inspect the selected project root. Keep credentials, auth
tokens, and private keys out of repository files and mission messages. Mission
talk is interactive and exact-`charter.md`-only by default; mission state,
directives, ledgers, and locks remain outside its edit scope. Repository write
access requires explicit `--allow-repo-write`.

On macOS/Linux, mission runs request Claude Code's filesystem sandbox with a
project-only read allowlist and fail closed when the sandbox is unavailable.
Native Windows currently lacks this OS-level read confinement. The bridge still
denies common credential paths and file patterns, but other out-of-project reads
are prevented by the supervisor contract rather than an OS boundary. Use WSL2
or an isolated environment when a hard read boundary is required.

Paid Fable use is prohibited in persistent serve mode. It remains available
only through a separately approved `run-once --allow-paid-fable` invocation.
Request and note commits are recoverable, and a durable `closing` state rejects
new mailbox work before waiting for an in-flight supervisor call.

Frontier Audit Bridge creates audit packets that may be sent to Claude Code and
Anthropic-hosted models when automatic live execution is explicitly enabled or
the generated manual handoff script is run.

## Data handling model

- `preflight` and `mock` do not send data to Claude Code.
- With the default `live_execution: manual`, `call` prepares artifacts and
  `send-live.ps1` without contacting Anthropic.
- `send-live.ps1`, or `call` with `--live-execution auto
  --allow-external-send`, sends the generated prompt through Claude Code stdin.
- Audit artifacts are written under the target project's `.ai/audits/`
  directory.
- When conversation context is enabled, `packet.json`, `prompt.md`, and
  `report.md` can contain full user prompts and summaries of agent responses.
- The global index defaults to `~/.ai/frontier-auditor/global-index.jsonl` and
  can be overridden with `FRONTIER_AUDITOR_GLOBAL_DIR`. The legacy
  `~/.ai/fable-auditor/` path and `FABLE_AUDITOR_GLOBAL_DIR` remain supported.

## Secrets

The bridge redacts and blocks common credential patterns, including API keys,
authorization headers, bearer tokens, private key blocks, AWS access keys,
GitHub tokens, and Google API keys. This is a guardrail, not a formal secret
scanner.

Do not intentionally include credentials, private keys, long production logs, or
unreviewed environment dumps in audit packets.

## Public issue reports

Do not paste `packet.json`, `prompt.md`, `run.json`, `claude_stdout.txt`, or
project-specific `report.md` content into public issues unless you have already
reviewed and sanitized it.

For security-sensitive reports, provide:

- the bridge version or commit,
- the command shape without secrets,
- the terminal reason,
- the relevant redacted report section,
- the platform and Claude Code version.
