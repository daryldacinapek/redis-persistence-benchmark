# Runs the commands for one execution-evidence screenshot in a visible terminal.
# Each command is echoed after a PowerShell-style prompt and then really executed,
# so the window shows the command and its genuine output.
#
#   powershell -ExecutionPolicy Bypass -File scripts\evidence\run_evidence.ps1 -Step 1
#
# Steps 1-6 match screenshots/01_... to 06_... in the README.
param([Parameter(Mandatory)][int]$Step, [string]$GoFile = "", [string]$DoneFile = "")

$ErrorActionPreference = "Continue"
$root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $root
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [Text.Encoding]::UTF8

# Lab-only ACL passwords (same values as config/users.acl and bench_config.py),
# kept in variables so they never appear in the screenshots.
$env:ADMIN_PASS = "AdminPass2026"; $env:BACKUP_PASS = "BackupPass2026"; $env:APP_PASS = "AppClientPass2026"

$cli = 'docker exec redis-hybrid redis-cli --no-auth-warning'
$steps = @{
  1 = @{ title = "Evidence 1: Docker Compose testbed, five Redis 7.2 persistence modes, resource limits and ACL users"; cmds = @(
      'Get-Date -Format "ddd dd MMM yyyy HH:mm:ss"; Get-FileHash results\*.csv | Select-Object Hash, @{n="File";e={Split-Path $_.Path -Leaf}} | Out-File $env:TEMP\seg2102_csv_before.txt; "committed result CSVs fingerprinted: " + (Get-ChildItem results\*.csv).Count'
      'docker --version; docker compose version'
      'docker compose ps --format "table {{.Name}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"'
      'docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.PIDs}}"'
      'python scripts\show_persistence_config.py'
      "$cli --user admin_user --pass `$env:ADMIN_PASS ACL LIST"
  )}
  2 = @{ title = "Evidence 2: deterministic dataset generation (seed 42) and SHA-256 reference digests"; cmds = @(
      'python generate_dataset.py'
      '$d1 = (Get-Content datasets\dataset_manifest.json | ConvertFrom-Json).scales.PSObject.Properties.Value.sha256; python generate_dataset.py > $null; $d2 = (Get-Content datasets\dataset_manifest.json | ConvertFrom-Json).scales.PSObject.Properties.Value.sha256; "regenerated: SHA-256 digests identical for all 3 scales = $($null -eq (Compare-Object $d1 $d2))"'
      '(Get-Content datasets\sample_records.json -Raw | ConvertFrom-Json)[0..1] | ForEach-Object { "{0,-22} {1,-7} {2}" -f $_.key, $_.type, ($_.value | ConvertTo-Json -Compress) }'
  )}
  3 = @{ title = "Evidence 3: Redis ACL RBAC enforced live with redis-cli on redis-hybrid (least privilege for app and backup roles)"; cmds = @(
      'function rc { docker exec redis-hybrid redis-cli --no-auth-warning @args }   # shorthand: redis-cli inside the hybrid container'
      'rc --user admin_user --pass $env:ADMIN_PASS ACL LOG RESET'
      'rc --user app_client --pass $env:APP_PASS SET app:demo:order:1 paid'
      'rc --user app_client --pass $env:APP_PASS GET app:demo:order:1'
      'rc --user app_client --pass $env:APP_PASS GET payroll:secret'
      'rc --user app_client --pass $env:APP_PASS BGSAVE'
      'rc --user app_client --pass $env:APP_PASS CONFIG GET appendonly'
      'rc --user app_client --pass $env:APP_PASS FLUSHALL'
      'rc --user backup_operator --pass $env:BACKUP_PASS BGSAVE'
      'rc --user backup_operator --pass $env:BACKUP_PASS LASTSAVE'
      'rc --user backup_operator --pass $env:BACKUP_PASS GET app:demo:order:1'
      'rc --user backup_operator --pass $env:BACKUP_PASS CONFIG SET appendonly no'
      'rc --user backup_operator --pass $env:BACKUP_PASS ACL SETUSER backup_operator +@all'
      'rc AUTH app_client wrong-password'
      '$log = rc --user admin_user --pass $env:ADMIN_PASS ACL LOG 50; "denials recorded in ACL LOG since reset: " + ($log | Select-String "^entry-id$").Count'
      'rc --user admin_user --pass $env:ADMIN_PASS DEL app:demo:order:1'
  )}
  4 = @{ title = "Evidence 4: crash recovery - SIGKILL (docker kill), redis-check-rdb / redis-check-aof, RTO, RPO and SHA-256 (quick profile, scratch output)"; cmds = @(
      'python benchmark.py --quick --experiments 3'
  )}
  5 = @{ title = "Evidence 5: fork copy-on-write under write load during BGSAVE / BGREWRITEAOF (quick profile, scratch output)"; cmds = @(
      'python benchmark.py --quick --experiments 2'
  )}
  6 = @{ title = "Evidence 6: report Tables II-IV and Fig. 2-5 regenerated from the committed result CSVs (results\ unchanged)"; cmds = @(
      'python scripts\print_report_tables.py'
      'python generate_ieee_figures.py | Select-String "wrote"'
      'Get-FileHash results\*.csv | Select-Object Hash, @{n="File";e={Split-Path $_.Path -Leaf}} | Out-File $env:TEMP\seg2102_csv_after.txt; if ((Get-Content $env:TEMP\seg2102_csv_before.txt -Raw) -eq (Get-Content $env:TEMP\seg2102_csv_after.txt -Raw)) { "results\*.csv byte-identical before and after all evidence runs" } else { "results CSVs CHANGED" }'
  )}
}

$s = $steps[$Step]
$Host.UI.RawUI.WindowTitle = "SEG2102 Evidence $Step"
if ($GoFile) { $t = 0; while (-not (Test-Path $GoFile) -and $t -lt 120) { Start-Sleep -Milliseconds 250; $t++ } }
Clear-Host
Write-Host "# SEG2102 Redis Persistence and Access Control | $($s.title)" -ForegroundColor Green
foreach ($c in $s.cmds) {
  Write-Host "PS $root> " -NoNewline -ForegroundColor DarkCyan
  Write-Host $c -ForegroundColor White
  Invoke-Expression $c | Out-Host
}
Write-Host "PS $root> " -NoNewline -ForegroundColor DarkCyan
if ($DoneFile) { New-Item -ItemType File -Force $DoneFile | Out-Null; while (Test-Path $DoneFile) { Start-Sleep -Milliseconds 300 } }
else { Read-Host }

