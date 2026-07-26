[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(ValueFromPipeline = $true)]
    [AllowNull()]
    [object] $PipelineInput,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $PassthroughArgs
)

begin {
    $ErrorActionPreference = "Stop"
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $OutputEncoding = $Utf8NoBom
    try {
        [Console]::InputEncoding = $Utf8NoBom
        [Console]::OutputEncoding = $Utf8NoBom
    } catch {
        # Some non-interactive hosts do not expose console encoding setters.
    }
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUTF8 = "1"
    $PipelineLines = New-Object System.Collections.Generic.List[string]
}

process {
    if ($null -ne $PipelineInput) {
        [void] $PipelineLines.Add([string] $PipelineInput)
    }
}

end {
    $ScriptPath = Join-Path $PSScriptRoot "fable_audit.py"
    $Candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($Candidate in @($env:FRONTIER_AUDITOR_PYTHON, $env:FABLE_AUDITOR_PYTHON, $env:PYTHON, "python", "python3")) {
        if ($Candidate -and $Candidate.Trim().Length -gt 0) {
            $Candidates.Add($Candidate)
        }
    }

    $LocalPythonRoot = if ($env:LOCALAPPDATA) {
        Join-Path $env:LOCALAPPDATA "Programs\Python"
    } else {
        $null
    }
    if ($LocalPythonRoot -and (Test-Path -LiteralPath $LocalPythonRoot -PathType Container)) {
        Get-ChildItem -LiteralPath $LocalPythonRoot -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object {
                $LocalPython = Join-Path $_.FullName "python.exe"
                if (Test-Path -LiteralPath $LocalPython -PathType Leaf) {
                    $Candidates.Add($LocalPython)
                }
            }
    }
    $Candidates.Add("py")

    $Python = $null
    foreach ($Candidate in $Candidates) {
        $Executable = if (Test-Path -LiteralPath $Candidate -PathType Leaf) {
            $Candidate
        } else {
            $Resolved = Get-Command $Candidate -ErrorAction SilentlyContinue
            if ($Resolved) { $Resolved.Source } else { $null }
        }
        if (-not $Executable) {
            continue
        }
        try {
            & $Executable -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 3)" *> $null
            if ($LASTEXITCODE -eq 0) {
                $Python = $Executable
                break
            }
        } catch {
            continue
        }
    }

    if (-not $Python) {
        Write-Error "Python executable not found. Set FRONTIER_AUDITOR_PYTHON (or legacy FABLE_AUDITOR_PYTHON) to a Python 3 path."
        exit 127
    }

    $ShouldForwardStdin = $PassthroughArgs -contains "--stdin-notes"
    if ($ShouldForwardStdin) {
        $InputText = $PipelineLines -join [Environment]::NewLine
        $InputText | & $Python $ScriptPath @PassthroughArgs
        exit $LASTEXITCODE
    }

    & $Python $ScriptPath @PassthroughArgs
    exit $LASTEXITCODE
}
