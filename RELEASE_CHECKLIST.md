# Release Checklist

Publish from the reviewed root of the public `Frontier-Audit-Bridge`
repository. Treat `tools/frontier-auditor` and `tools/fable-auditor` as
deployment mirrors only; never copy them back over reviewed repository source
or publish from them.

## Before Release

- [ ] Confirm the current directory is the public repository root.
- [ ] Confirm the intended commit is on the release branch and the worktree is clean.
- [ ] Confirm `.ai/`, audit reports, project policies, and local logs are absent.
- [ ] Run:

```powershell
python -m py_compile .\frontier_audit.py .\fable_audit.py .\mission_mode.py
node --check .\mcp-server.js
python -m unittest discover -s tests
npm pack --dry-run
python -m pip wheel . --no-deps --wheel-dir .\dist
```

- [ ] Search for local paths and secrets:

```powershell
rg -n "C:\\Users|F:\\|OneDrive|api[_-]?key|password|secret|token|BEGIN .*PRIVATE" .
```

Expected matches are only documentation examples or redaction tests.

## Compatibility

- [ ] Verify the old and new Git remote URLs resolve to the same default-branch SHA.
- [ ] Verify `fable-audit` and `frontier-audit` are both present in wheel entry points.
- [ ] Verify `fable-auditor-mcp` and `frontier-auditor-mcp` are both present in npm metadata.
- [ ] Verify all four `fable_audit_*` MCP aliases behave like their `frontier_audit_*` counterparts.
- [ ] Verify success, timeout, cleanup failure, and local/global index denial
  leave consistent `summary.json`, `report.md`, and `live-run-state.json`.
- [ ] Verify generated `send-live.ps1` runs without Python environment variables
  and does not fall back to a different `PATH` runtime.
- [ ] Verify quick/compact uses low effort, the minimal auditor system prompt,
  estimator v4, and an 8,000-token output reserve.
- [ ] Verify the checked-in 0.3.3 quick-budget failure fixture rejects `$0.30`
  and accepts the current recommended budget.
- [ ] For output-budget releases, run the same quick/compact packet three times
  and require `completed`, parsed structured output, and cost within each ceiling.
- [ ] Confirm Opus output includes the minimum-completion contract, permits
  `autonomy_decision=complete`, and preserves those fields in report/summary.
- [ ] Verify `mission init -> request -> run-once --mock -> read --directive`
  completes without a model call and preserves the original charter wording.
- [ ] Verify mission live commands use plan mode, read-only tools, persistent
  sessions, and do not archive requests after malformed or timed-out output.
- [ ] Verify the four `frontier_audit_mission_*` MCP tools are model-free and
  the existing eight tools and aliases remain unchanged.
- [ ] Verify `mission serve` rejects Fable and enforces daily/mission cost caps.
- [ ] Verify paused -> direct user note -> active, and that the note is blocking.
- [ ] Verify mock never establishes a Claude session; first live uses
  `--session-id`, successful later live calls use `--resume`.
- [ ] Verify long OS-backed run/serve locks cannot be stolen by age and that
  close recovers pending commit state before remaining closed.
- [ ] Verify failed paid calls do not resend unless `--retry-failed` is explicit.
- [ ] Verify MCP request/read are model-free and a requested wait cannot outlive
  the Node child-process timeout.
- [ ] Verify mission talk defaults to exact-charter edit scope and restores an
  invalid or failed charter change.
- [ ] Check npm and PyPI for any previously published old distribution name.
- [ ] If an old distribution name was ever published, release a deprecated compatibility shim instead of abandoning its upgrade path.

## Versioning

The model-neutral rename starts at `0.3.0`. Before tagging a release, verify
behavior with a tiny `--preset minimal --preflight`, then a mock. A paid live
call is optional and must retain the normal per-run approval requirement.

Do not include generated `.ai/audits/` artifacts in releases.
