# Security Policy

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
