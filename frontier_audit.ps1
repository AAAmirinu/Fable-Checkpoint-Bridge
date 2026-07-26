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
    $LegacyWrapper = Join-Path $PSScriptRoot "fable_audit.ps1"
    if (-not (Test-Path -LiteralPath $LegacyWrapper -PathType Leaf)) {
        Write-Error "Frontier Audit Bridge compatibility module is incomplete: fable_audit.ps1 is missing."
        exit 127
    }

    if ($PassthroughArgs -contains "--stdin-notes") {
        ($PipelineLines -join [Environment]::NewLine) | & $LegacyWrapper @PassthroughArgs
        exit $LASTEXITCODE
    }

    & $LegacyWrapper @PassthroughArgs
    exit $LASTEXITCODE
}
