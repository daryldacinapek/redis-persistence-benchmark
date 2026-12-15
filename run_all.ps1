# One-shot runner for Windows PowerShell.
#   .\run_all.ps1            full run (about 40-90 min, depends on disk speed)
#   .\run_all.ps1 -Quick     smoke test (about 5-10 min)
param([switch]$Quick)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

docker compose up -d
if (-not $?) { throw "docker compose up failed - is Docker Desktop running?" }

python generate_dataset.py
if ($Quick) {
    python benchmark.py --quick
    python generate_ieee_figures.py --results-dir results/quick --out-dir figures/quick
} else {
    python benchmark.py
    python generate_ieee_figures.py
}
