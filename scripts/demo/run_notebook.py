"""Execute notebooks/GraphDB.ipynb from top to bottom in a scratch folder and check
that the five figures it draws are pixel-identical to the ones in figures/ (the
figures used in the report).

    python scripts/demo/run_notebook.py
"""
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

import nbformat
import numpy as np
from nbclient import NotebookClient
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
NB = ROOT / "notebooks" / "GraphDB.ipynb"
FIGS = ["fig1_architecture", "fig2_scalability", "fig3_crash_recovery", "fig4_fork_cow", "fig5_acl_overhead"]

# Quiet the Jupyter kernel's start-up warnings (Windows event loop, local TCP) on screen.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
sys.stdout.flush()
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)

work = Path(tempfile.mkdtemp(prefix="graphdb_run_"))
shutil.copy(NB, work / NB.name)
nb = nbformat.read(work / NB.name, as_version=4)
print(f"executing {NB.relative_to(ROOT)} ({len(nb.cells)} cells) in a scratch folder ...")
NotebookClient(nb, timeout=600, kernel_name="python3", resources={"metadata": {"path": str(work)}}).execute()
for c in nb.cells:
    outs = [o.get("output_type") for o in c.get("outputs", [])]
    print(f"  cell [{c.get('execution_count')}] ran OK, outputs: {', '.join(outs) or 'none'}")

print("\ncomparing the notebook's figures with figures/ used in the report:")
same = 0
for f in FIGS:
    a = np.asarray(Image.open(work / f"{f}.png").convert("RGB"), dtype=int)
    b = np.asarray(Image.open(ROOT / "figures" / f"{f}.png").convert("RGB"), dtype=int)
    ok = a.shape == b.shape and int(np.abs(a - b).max()) == 0
    same += ok
    print(f"  {f + '.png':<26} {a.shape[1]}x{a.shape[0]} px, 300 DPI   {'pixel-identical' if ok else 'DIFFERENT'}")
print(f"\n{same}/{len(FIGS)} figures identical to the report figures")
shutil.rmtree(work, ignore_errors=True)
