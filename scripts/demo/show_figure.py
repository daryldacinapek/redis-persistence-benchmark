"""Show one report figure full screen for a few seconds (used by the demo video).

    python scripts/demo/show_figure.py figures/fig2_scalability.png 12 "Fig. 2  Scalability"
"""
import sys
import tkinter as tk

from PIL import Image, ImageTk

path = sys.argv[1]
seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 10
caption = sys.argv[3] if len(sys.argv) > 3 else path

root = tk.Tk()
root.configure(bg="white")
root.attributes("-fullscreen", True)
root.attributes("-topmost", True)
w, h = root.winfo_screenwidth(), root.winfo_screenheight()

tk.Label(root, text=caption, font=("Times New Roman", 22, "bold"), bg="white").pack(pady=(18, 6))
img = Image.open(path)
scale = min((w - 60) / img.width, (h - 110) / img.height)
img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
photo = ImageTk.PhotoImage(img)
tk.Label(root, image=photo, bg="white").pack()

root.after(int(seconds * 1000), root.destroy)
root.mainloop()
