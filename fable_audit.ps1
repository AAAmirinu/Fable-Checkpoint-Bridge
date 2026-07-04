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
    $PipelineLines = New-Object System.Collections.Generic.List[string]
}

process {
    if ($null -ne $PipelineInput) {
        [void] $PipelineLines.Add([string] $PipelineInput)
    }
}

end {
    $ScriptPath = Join-Path $PSScriptRoot "fable_audit.py"
    $Candidates = @(
        $env:FABLE_AUDITOR_PYTHON,
        $env:PYTHON,
        "python",
        "py"
    ) | Where-Object { $_ -and $_.Trim().Length -gt 0 }

    $Python = $null
    foreach ($Candidate in $Candidates) {
        if (Test-Path -LiteralPath $Candidate) {
            $Python = $Candidate
            break
        }
        $Resolved = Get-Command $Candidate -ErrorAction SilentlyContinue
        if ($Resolved) {
            $Python = $Resolved.Source
            break
        }
    }

    if (-not $Python) {
        Write-Error "Python executable not found. Set FABLE_AUDITOR_PYTHON to a Python 3 path."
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
