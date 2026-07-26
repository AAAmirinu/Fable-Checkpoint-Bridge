# Release Checklist

Use `tools/frontier-auditor` as the repository root when publishing this tool.
Do not publish the parent workspace wholesale.

## Before First Push

- [ ] Create a fresh repository directory.
- [ ] Copy the contents of `tools/frontier-auditor/` into that repository root.
- [ ] Confirm `.ai/`, audit reports, project policies, and local logs are absent.
- [ ] Run:

```powershell
python -m py_compile .\frontier_audit.py .\fable_audit.py
node --check .\mcp-server.js
python -m unittest discover -s tests
```

- [ ] Search for local paths and secrets:

```powershell
rg -n "C:\\Users|F:\\|OneDrive|api[_-]?key|password|secret|token|BEGIN .*PRIVATE" .
```

Expected matches are only documentation examples or redaction tests.

## Recommended First Commit

Include:

- `README.md`
- `SECURITY.md`
- `LICENSE`
- `pyproject.toml`
- `package.json`
- `.gitignore`
- `.github/workflows/test.yml`
- `frontier_audit.py`
- `frontier_audit.ps1`
- `fable_audit.py` (legacy alias)
- `fable_audit.ps1` (legacy alias)
- `mcp-server.js`
- `tests/`

## Versioning

The model-neutral rename starts at `0.3.0`. Before tagging a release, verify live behavior manually with
a tiny `--preset minimal --preflight`, then a deliberate low-budget mock or
live call if you are comfortable spending Claude Code tokens.

Do not include generated `.ai/audits/` artifacts in releases.
