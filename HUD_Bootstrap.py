# HUD_Bootstrap.py — launches the HUD and shows/logs any startup errors
import sys, traceback, importlib.util, runpy, os
HUD = r"D:\karma_progress\karma_progress_qt.py"
LOG = r"D:\karma_progress\hud_crash.log"

def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(msg + "\n")

print("\n=== Karma HUD Bootstrap ===")
print("Python:", sys.executable)
print("Version:", sys.version)

for m in ("PySide6", "OpenImageIO", "imageio", "cv2"):
    spec = importlib.util.find_spec(m)
    print(f"{m}: {'OK' if spec else 'NOT FOUND'}")

try:
    # IMPORTANT: run as __main__ so your "if __name__ == '__main__': main()" executes
    runpy.run_path(HUD, run_name="__main__")
except SystemExit:
    pass
except Exception:
    err = traceback.format_exc()
    print("\n[HUD STARTUP ERROR]\n" + err)
    try: log("\n[HUD STARTUP ERROR]\n" + err)
    finally:
        input("\nPress Enter to close this window...")
else:
    input("\nHUD exited. Press Enter to close this window...")
