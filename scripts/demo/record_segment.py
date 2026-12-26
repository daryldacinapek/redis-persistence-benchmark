"""Screen-record one demo segment to videos/segNN.mp4 with ffmpeg.

    python scripts/demo/record_segment.py 1 [zoom_steps]

Opens a maximized Windows Terminal running run_demo.ps1 for that segment,
records the screen (taskbar cropped off) while it runs, and stops when the
segment prints its last line.
"""
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
seg = int(sys.argv[1])
zoom = int(sys.argv[2]) if len(sys.argv) > 2 else 0
out_dir = ROOT / "videos"
out_dir.mkdir(exist_ok=True)
out = out_dir / f"seg{seg:02d}.mp4"

ctypes.windll.shcore.SetProcessDpiAwareness(2)          # real pixels, not scaled ones
user32 = ctypes.windll.user32
W, H = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


wa = RECT()
user32.SystemParametersInfoW(0x30, 0, ctypes.byref(wa), 0)  # SPI_GETWORKAREA: screen minus taskbar
cap_h = (wa.b - wa.t) // 2 * 2

ffmpeg = shutil.which("ffmpeg") or str(next(Path(os.environ["LOCALAPPDATA"], "Microsoft", "WinGet", "Packages").glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe")))
tmp = Path(tempfile.gettempdir())
go, done = tmp / f"seg2102_demo_go_{seg}", tmp / f"seg2102_demo_done_{seg}"
for f in (go, done):
    f.unlink(missing_ok=True)

title = f"SEG2102 Demo {seg}"
demo = ROOT / "scripts" / "demo" / "run_demo.ps1"
subprocess.Popen(["wt", "-w", "new", "--maximized", "--title", title, "powershell", "-NoProfile",
                  "-ExecutionPolicy", "Bypass", "-File", str(demo), "-Segment", str(seg),
                  "-GoFile", str(go), "-DoneFile", str(done)])
time.sleep(4)
hwnd = 0
for _ in range(20):
    hwnd = user32.FindWindowW(None, title)
    if hwnd:
        break
    time.sleep(0.5)
if hwnd:
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.5)
    for _ in range(zoom):                              # Ctrl + '-' shrinks the terminal font
        user32.keybd_event(0x11, 0, 0, 0); user32.keybd_event(0xBD, 0, 0, 0)
        user32.keybd_event(0xBD, 0, 2, 0); user32.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.3)
time.sleep(1)

rec = subprocess.Popen([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "gdigrab", "-framerate", "30",
                        "-draw_mouse", "0", "-offset_x", "0", "-offset_y", "0", "-video_size", f"{W // 2 * 2}x{cap_h}",
                        "-i", "desktop", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-pix_fmt", "yuv420p", str(out)], stdin=subprocess.PIPE)
time.sleep(1.5)
go.touch()
t0 = time.time()
while not done.exists() and time.time() - t0 < 1200:
    time.sleep(0.5)
time.sleep(1)
rec.communicate(b"q", timeout=60)
done.unlink(missing_ok=True)                           # lets the terminal close
print(f"segment {seg}: {out} ({time.time() - t0:.0f} s, {W}x{cap_h})")
