# Frontier Audit Bridge

Frontier Audit Bridge lets a coding agent prepare a small evidence packet and
ask Claude Opus or Fable for a focused second opinion. The coding agent remains
responsible for edits, tests, and the final decision.

The default workflow is deliberately safe:

1. Build and inspect a packet locally.
2. Run a zero-cost preflight or mock.
3. Start a live audit only from the generated, hash-checked handoff script.
4. Read the saved report.

## Requirements

- Python 3.10 or newer.
- Claude Code CLI for live audits.
- Node.js 18 or newer only when using the MCP server.
- PowerShell when using the optional `.ps1` wrapper or manual handoff script.

The Python package has no third-party runtime dependencies.

## Install

Install the cloned bridge in editable mode:

```powershell
python -m pip install -e "C:\path\to\Frontier-Audit-Bridge"
frontier-audit --help
```

You can also skip installation and call `frontier_audit.py` by absolute path.
Run audit commands from the project you want to inspect.

## Quick Start

From the target project, prepare a compact review of the current diff:

```powershell
Set-Location C:\path\to\your-project

frontier-audit `
  --preset diff `
  --audit-depth quick `
  --goal "Check whether this change is correct and no broader than necessary" `
  --preflight
```

This does not call a model or spend money. It writes a run directory under
`.ai/audits/` and prints the paths to:

- `packet.json`: evidence collected for the auditor.
- `prompt.md`: exact prepared prompt.
- `report.md`: human-readable result or preflight status.
- `summary.json`: machine-readable status.
- `send-live.ps1`: reviewed packet handoff for a live audit.

Review `packet.json` and `prompt.md`. To perform the live audit, use the command
printed by preflight to run the generated script. This is the step that sends
the reviewed packet to Anthropic and may incur cost. For example:

```powershell
& '.ai\audits\20260809-120000-check-this-change\send-live.ps1'
```

Then show the latest result:

```powershell
frontier-audit --latest-report
```

### Zero-cost mock

Use mock mode to exercise packet generation, structured-output parsing, and
artifact finalization without contacting Claude Code:

```powershell
frontier-audit `
  --goal "Smoke-test Frontier Audit Bridge" `
  --mock
```

Mock verdict text is synthetic. Use it to test the bridge, not to judge the
project.

## Which Preset Should I Use?

| Preset | Use it for |
| --- | --- |
| `minimal` | Connectivity checks and advice that needs no repository content. |
| `checkpoint` | A continue, pivot, stop, or scope decision with 2-4 options. |
| `diff` | Normal implementation review of the current Git diff. |
| `final` | A broader pre-release review. |

Audit depth is separate from the preset. Start with `quick` or `standard`; use
`deep` or `max` only for decisions that justify more time and cost.

The bundled configuration uses Opus 5 and manual live execution:

```json
{
  "active_profile": "opus5",
  "live_execution": "manual"
}
```

Place project-specific overrides in
`.ai/frontier-auditor/config.json`. Selecting the `fable` profile does not
authorize a paid Fable call. Each live Fable handoff also requires the explicit
`-AllowPaidFable` switch.

## Mission Supervisor

Mission mode is optional. Use it for long-running work where the coding agent
needs occasional planning checkpoints without giving the auditor edit access.

```powershell
frontier-audit mission init `
  --mission my-goal `
  --goal "The user's original request"

frontier-audit mission request `
  --mission my-goal `
  --kind checkpoint `
  --progress "Implementation and local tests are complete" `
  --agent-self-assessment "The goal appears satisfied"

# Zero-cost supervisor smoke test:
frontier-audit mission run-once --mission my-goal --mock

frontier-audit mission read --mission my-goal --directive
```

Use `frontier-audit mission should-check --mission my-goal` at milestones,
decision forks, repeated failures, or closeout. For persistent supervision and
mailbox details, see [Mission Supervisor Mode](docs/supervisor-mode-plan.md).

## MCP Setup

Point an MCP client at `mcp-server.js`:

```toml
[mcp_servers.frontier_auditor]
command = "node"
args = ["C:\\path\\to\\Frontier-Audit-Bridge\\mcp-server.js"]

[mcp_servers.frontier_auditor.env]
FRONTIER_AUDITOR_DEFAULT_CWD = "C:\\path\\to\\your-project"
FRONTIER_AUDITOR_SCRIPT = "C:\\path\\to\\Frontier-Audit-Bridge\\frontier_audit.ps1"
FRONTIER_AUDITOR_PYTHON = "C:\\path\\to\\python.exe"
```

Use absolute paths. On macOS or Linux, use POSIX paths and set
`FRONTIER_AUDITOR_POWERSHELL=pwsh` when using the PowerShell wrapper. If
`FRONTIER_AUDITOR_DEFAULT_CWD` is omitted, pass the real project `cwd` in every
MCP call.

The normal MCP entrypoint is `frontier_audit_run`. A minimal request looks like:

```json
{
  "cwd": "C:\\path\\to\\your-project",
  "goal": "Audit the current diff",
  "mode": "preflight",
  "preset": "diff",
  "auditDepth": "quick"
}
```

MCP always prepares manual handoff for live audits. Restart the MCP client and
start a fresh task after changing the server configuration or upgrading the
bridge.

## Safety Notes

- Preflight and mock do not call a model.
- Live calls require explicit external-send approval and are manual by default.
- Fable live calls require a separate per-run paid opt-in.
- The bridge blocks common credential patterns, but it is not a complete secret
  scanner. Inspect the packet before sending it.
- Generated `.ai/audits/` files can contain project context. Do not publish or
  commit them without review.
- An audit complements local tests and human review; it does not replace them.

## Verify the Installation

From the bridge repository:

```powershell
python -m py_compile .\frontier_audit.py .\fable_audit.py .\mission_mode.py
node --check .\mcp-server.js
python -m unittest discover -s tests
```

The test suite does not perform live Claude or Fable calls.

## Compatibility and Reference

New integrations should use the `frontier_audit_*` tools, `frontier-audit`
command, and `.ai/frontier-auditor/` paths. The older `fable_audit_*` names and
paths remain compatibility aliases; they do not select or authorize Fable.

- Run `frontier-audit --help` for every CLI option.
- Run `frontier-audit mission --help` for mission subcommands.
- See [Mission Supervisor Mode](docs/supervisor-mode-plan.md) for persistent
  supervision and recovery behavior.
- See [Security Policy](SECURITY.md) for trust boundaries and reporting.
- See [Release Checklist](RELEASE_CHECKLIST.md) for package and MCP acceptance.
- See [Agent Operating Guide](AGENTS.md) for contributor and model-role policy.

Frontier Audit Bridge is early-stage tooling. Review budgets, packet contents,
and model telemetry before relying on a live result.
