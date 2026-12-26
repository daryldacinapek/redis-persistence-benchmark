# Paced, narrated-style code demonstration for the SEG2102 video.
# Each segment matches one chapter of the video. Commands are typed on screen
# and then really executed, so every number shown is genuine output.
#
#   powershell -ExecutionPolicy Bypass -File scripts\demo\run_demo.ps1 -Segment 1
#
# Live experiments use the --quick profile and write to results\quick\ only;
# the full-run results behind the report (results\*.csv) are never modified.
param([Parameter(Mandatory)][int]$Segment, [string]$GoFile = "", [string]$DoneFile = "")

$ErrorActionPreference = "Continue"
$root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $root
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
# Lab-only ACL passwords (same as config/users.acl), kept in variables so they are never shown.
$env:ADMIN_PASS = "AdminPass2026"; $env:BACKUP_PASS = "BackupPass2026"; $env:APP_PASS = "AppClientPass2026"
function rc { docker exec redis-hybrid redis-cli --no-auth-warning @args }
$hashFile = Join-Path $env:TEMP "seg2102_demo_csv_hashes.txt"

$segments = @{
  1 = @{ title = "Experimental environment and Docker testbed"; items = @(
      '# Host machine used for every experiment (Section III of the report)'
      '(Get-CimInstance Win32_Processor).Name; "{0} logical CPUs, {1:N1} GB RAM" -f (Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors, ((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB); (Get-CimInstance Win32_OperatingSystem).Caption'
      'docker --version; docker compose version; python --version'
      '# Fingerprint of the committed result CSVs, re-checked at the end of the video'
      'Get-FileHash results\*.csv | ForEach-Object { "{0}  {1}" -f $_.Hash.Substring(0,16), (Split-Path $_.Path -Leaf) } | Tee-Object -FilePath $hashFile'
      '# Five Redis 7.2 containers, one per persistence mode, ports 6381 to 6385'
      'docker compose ps --format "table {{.Name}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"'
      '# Identical resource limits for a fair comparison: 2 GB memory and 2 CPUs each'
      'docker inspect -f "{{.Name}}  memory={{.HostConfig.Memory}} bytes  cpus={{.HostConfig.NanoCpus}} nano" redis-none redis-rdb redis-aof-everysec redis-aof-always redis-hybrid'
      '# Live persistence settings read back from each running server'
      'python scripts\show_persistence_config.py'
      '# Three ACL roles loaded from config\users.acl (passwords stored only as SHA-256 hashes)'
      'rc --user admin_user --pass $env:ADMIN_PASS ACL LIST'
  )}
  2 = @{ title = "Deterministic dataset generation (seed 42)"; items = @(
      '# STRING JSON sessions and HASH ledger accounts under the app: prefix, at 100k, 500k and 1M records'
      'python generate_dataset.py'
      '# Run it a second time: the SHA-256 digests must be identical'
      '$d1 = (Get-Content datasets\dataset_manifest.json | ConvertFrom-Json).scales.PSObject.Properties.Value.sha256; python generate_dataset.py > $null; $d2 = (Get-Content datasets\dataset_manifest.json | ConvertFrom-Json).scales.PSObject.Properties.Value.sha256; "digests identical across runs: " + (($d1 -join ",") -eq ($d2 -join ","))'
      '# Two sample records: a STRING and a HASH'
      '(Get-Content datasets\sample_records.json -Raw | ConvertFrom-Json)[0..1] | ForEach-Object { "{0,-22} {1,-7} {2}" -f $_.key, $_.type, ($_.value | ConvertTo-Json -Compress) }'
  )}
  3 = @{ title = "Experiment 1: scalability, throughput and tail latency"; items = @(
      '# Live run, quick profile (10k, 50k and 100k keys, 1 s per workload), output to results\quick\'
      'python benchmark.py --quick --experiments 1 --duration 1'
      '# The full run behind the report: 100k, 500k and 1M keys, 3 repeats (Table II)'
      'python scripts\print_report_tables.py --only 2'
  )}
  4 = @{ title = "Experiment 2: fork copy-on-write during BGSAVE and BGREWRITEAOF"; items = @(
      '# Live run, quick profile: background save under concurrent write load'
      'python benchmark.py --quick --experiments 2'
      '# The full run behind the report: 500,000 records (fork columns of Table III)'
      'python scripts\print_report_tables.py --only 3'
  )}
  5 = @{ title = "Experiment 3: crash recovery with docker kill (SIGKILL)"; items = @(
      '# Live run, quick profile: tracked writes, docker kill, file check, restart, RTO, RPO and SHA-256'
      'python benchmark.py --quick --experiments 3'
      '# The full run behind the report: 200,000 keys, 10,000 tracked writes, 3 repeats (Table III)'
      'python scripts\print_report_tables.py --only 3'
  )}
  6 = @{ title = "Experiment 4: Redis ACL role-based access control"; items = @(
      '# Live redis-cli on redis-hybrid. Clear the ACL log first'
      'rc --user admin_user --pass $env:ADMIN_PASS ACL LOG RESET'
      '# app_client: may read and write app:* keys only'
      'rc --user app_client --pass $env:APP_PASS SET app:demo:order:1 paid'
      'rc --user app_client --pass $env:APP_PASS GET app:demo:order:1'
      'rc --user app_client --pass $env:APP_PASS GET payroll:secret'
      'rc --user app_client --pass $env:APP_PASS BGSAVE'
      'rc --user app_client --pass $env:APP_PASS CONFIG GET appendonly'
      'rc --user app_client --pass $env:APP_PASS FLUSHALL'
      '# backup_operator: may run backups but cannot touch data or raise its own rights'
      'rc --user backup_operator --pass $env:BACKUP_PASS BGSAVE'
      'rc --user backup_operator --pass $env:BACKUP_PASS GET app:demo:order:1'
      'rc --user backup_operator --pass $env:BACKUP_PASS CONFIG SET appendonly no'
      'rc --user backup_operator --pass $env:BACKUP_PASS ACL SETUSER backup_operator +@all'
      '# Every denial is recorded in the ACL log'
      '$log = rc --user admin_user --pass $env:ADMIN_PASS ACL LOG 50; "denials recorded in ACL LOG: " + ($log | Select-String "^entry-id$").Count'
      'rc --user admin_user --pass $env:ADMIN_PASS DEL app:demo:order:1'
      '# Automated policy matrix and ACL overhead, quick profile'
      'python benchmark.py --quick --experiments 4'
      '# The full run behind the report (Table IV)'
      'python scripts\print_report_tables.py --only 4'
  )}
  7 = @{ title = "Figures: the GraphDB notebook and the report figures"; items = @(
      '# Execute the figure notebook top to bottom and compare its output with the report figures'
      'python scripts\demo\run_notebook.py'
      '# Fig. 2: throughput and P99 latency across 100k, 500k and 1M keys'
      'python scripts\demo\show_figure.py figures\fig2_scalability.png 12 "Fig. 2  Scalability: throughput and P99 tail latency"'
      '# Fig. 3: recovery time, lost writes and files on disk after SIGKILL'
      'python scripts\demo\show_figure.py figures\fig3_crash_recovery.png 12 "Fig. 3  Crash recovery after SIGKILL"'
      '# Fig. 4: fork copy-on-write memory and tail latency during the fork'
      'python scripts\demo\show_figure.py figures\fig4_fork_cow.png 10 "Fig. 4  Fork copy-on-write overhead"'
      '# Fig. 5: throughput and latency by ACL identity'
      'python scripts\demo\show_figure.py figures\fig5_acl_overhead.png 10 "Fig. 5  ACL RBAC overhead"'
  )}
  8 = @{ title = "Stored results behind the report"; items = @(
      '# Raw result files from the full run (15 Dec 2026)'
      'Get-ChildItem results -File | Format-Table Name, @{n="KB";e={[math]::Round($_.Length/1KB,1)}}, LastWriteTime -AutoSize'
      '# How long each experiment took in the full run'
      'Select-String -Path results\benchmark_log_*.txt -Pattern "experiment \d finished" | ForEach-Object { $_.Line.Trim() }'
      '# Integrity checker output kept for every crash test'
      '"{0} files in results\integrity_checks" -f (Get-ChildItem results\integrity_checks).Count; Select-String -Path results\integrity_checks\* -Pattern "RDB looks OK|All AOF files and manifest are valid" | Group-Object { $_.Matches[0].Value } | Format-Table Count, Name -AutoSize'
      '# The committed CSVs are unchanged by everything shown in this video'
      '$now = Get-FileHash results\*.csv | ForEach-Object { "{0}  {1}" -f $_.Hash.Substring(0,16), (Split-Path $_.Path -Leaf) }; "result CSVs unchanged since segment 1: " + (($now -join "`n") -eq ((Get-Content $hashFile) -join "`n"))'
      '# Code, data, demo scripts and figures are in our public repository'
      '"https://github.com/daryldacinapek/redis-persistence-benchmark"'
  )}
}

function Show-Typed([string]$text) {
  foreach ($ch in $text.ToCharArray()) { Write-Host $ch -NoNewline -ForegroundColor White; Start-Sleep -Milliseconds 12 }
  Write-Host ""
}

$s = $segments[$Segment]
$Host.UI.RawUI.WindowTitle = "SEG2102 Demo $Segment"
if ($GoFile) { $t = 0; while (-not (Test-Path $GoFile) -and $t -lt 240) { Start-Sleep -Milliseconds 250; $t++ } }
Clear-Host
$bar = "=" * 96
Write-Host $bar -ForegroundColor Green
Write-Host " SEG2102 Redis Persistence and Access Control | Segment ${Segment}: $($s.title)" -ForegroundColor Green
Write-Host (" automated demo script: scripts\demo\run_demo.ps1 -Segment {0}   [{1}]" -f $Segment, (Get-Date -Format "yyyy-MM-dd HH:mm:ss")) -ForegroundColor DarkGreen
Write-Host $bar -ForegroundColor Green
Start-Sleep 2
foreach ($c in $s.items) {
  if ($c.StartsWith("#")) { Write-Host ""; Write-Host $c -ForegroundColor Yellow; Start-Sleep -Milliseconds 1200; continue }
  Write-Host "PS $root> " -NoNewline -ForegroundColor DarkCyan
  Show-Typed $c
  Start-Sleep -Milliseconds 600
  Invoke-Expression $c | Out-Host
  Start-Sleep -Milliseconds 2500
}
Write-Host ""
Write-Host "# end of segment $Segment" -ForegroundColor Green
Start-Sleep 3
if ($DoneFile) { New-Item -ItemType File -Force $DoneFile | Out-Null; while (Test-Path $DoneFile) { Start-Sleep -Milliseconds 300 } }
