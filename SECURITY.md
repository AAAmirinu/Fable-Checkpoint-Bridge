# Security Policy

Fable Auditor Bridge creates audit packets that may be sent to Claude Code and
Anthropic-hosted models when `--call --allow-external-send` is used.

## Data handling model

- `preflight` and `mock` do not send data to Claude Code.
- `call` sends the generated prompt through Claude Code stdin.
- Audit artifacts are written under the target project's `.ai/audits/`
  directory.
- The global index defaults to `~/.ai/fable-auditor/global-index.jsonl` and can
  be overridden with `FABLE_AUDITOR_GLOBAL_DIR`.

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
