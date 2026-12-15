# Opens a maximized Windows Terminal, runs one evidence step in it, and saves a
# screenshot of the window once the step has finished.
#   powershell -ExecutionPolicy Bypass -File scripts\evidence\capture_step.ps1 -Step 3 -Out screenshots\03_acl.png -Zoom 2
param([Parameter(Mandatory)][int]$Step, [Parameter(Mandatory)][string]$Out, [int]$Zoom = 2, [int]$TimeoutS = 900)

$here = $PSScriptRoot
$go = Join-Path $env:TEMP "seg2102_go_$Step"; $done = Join-Path $env:TEMP "seg2102_done_$Step"
Remove-Item $go, $done -ErrorAction SilentlyContinue
$title = "SEG2102 Evidence $Step"
Start-Process wt -ArgumentList "-w new --maximized --title `"$title`" powershell -NoProfile -ExecutionPolicy Bypass -File `"$here\run_evidence.ps1`" -Step $Step -GoFile `"$go`" -DoneFile `"$done`""
Start-Sleep 4
# smaller font (Ctrl+minus, session only) so wide benchmark tables fit on one screen
Add-Type @'
using System; using System.Runtime.InteropServices;
public static class Kb { [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra); }
'@
$ws = New-Object -ComObject WScript.Shell
$ok = $false; for ($k = 0; $k -lt 20 -and -not $ok; $k++) { $ok = $ws.AppActivate($title); if (-not $ok) { Start-Sleep -Milliseconds 500 } }
if ($ok) {
  Start-Sleep -Milliseconds 500
  for ($i = 0; $i -lt $Zoom; $i++) {   # Ctrl + '-' (VK_OEM_MINUS)
    [Kb]::keybd_event(0x11, 0, 0, [UIntPtr]::Zero); [Kb]::keybd_event(0xBD, 0, 0, [UIntPtr]::Zero)
    [Kb]::keybd_event(0xBD, 0, 2, [UIntPtr]::Zero); [Kb]::keybd_event(0x11, 0, 2, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 300 }
}
Start-Sleep 1
New-Item -ItemType File -Force $go | Out-Null
$t = 0; while (-not (Test-Path $done) -and $t -lt $TimeoutS) { Start-Sleep 1; $t++ }
if (-not (Test-Path $done)) { throw "step $Step did not finish within $TimeoutS s" }
Start-Sleep 1
& "$here\capture_window.ps1" -Title $title -Out $Out
Remove-Item $done, $go -ErrorAction SilentlyContinue   # lets the terminal script exit and the window close
