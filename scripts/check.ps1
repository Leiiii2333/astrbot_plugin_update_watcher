param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = Join-Path (Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $RepoRoot))) ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    throw "Dev venv python not found: $Py"
}

Push-Location $RepoRoot
try {
    Write-Output "[1/4] ruff check"
    & $Py -m ruff check .
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Output "[2/4] basedpyright"
    & $Py -m basedpyright --pythonpath $Py --project pyproject.toml
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $Guardrail = Join-Path $PSScriptRoot "lint_guardrails.py"
    if (Test-Path $Guardrail) {
        Write-Output "[3/4] lint_guardrails"
        & $Py $Guardrail
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Write-Output "[3/4] lint_guardrails (skipped - not installed)"
    }

    if (-not $SkipTests) {
        Write-Output "[4/4] pytest"
        & $Py -m pytest -q
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    Write-Output "ALL CHECKS PASSED"
} finally {
    Pop-Location
}
