# -*- coding: utf-8 -*-
"""
Karma progress JSON hooks for Houdini USD Render ROP (usdrender_rop).

- Always reads frame range from the ROP's own parms (f1, f2, f3).
- Safe to run headless (Deadline) – never uses the playbar/UI.
- Atomic JSON writes to avoid partial/corrupt files.
- Clears/initializes JSON at prerender for a fresh run.
- Appends START/DONE events and tracks frames completed.
- Optionally records "current" frame each preframe (percent left 0
  unless you inject a percent source).

Expected JSON shape (read by the desktop/web watcher):
{
  "hip": "V:/project/file.hiplc",
  "rop": "/stage/usdrender_rop1",
  "file": "D:/karma_progress/local.json",
  "frames": {"start": 1, "end": 100, "step": 1, "done": [1,2,...]},
  "current": {"number": 42, "percent": 0},
  "events": [{"ts":"2025-09-18 21:44:13","msg":"START 1"}, ...]
}
"""

from __future__ import annotations
import json, os, tempfile, time
import hou  # provided by Houdini

# ---- Configuration ---------------------------------------------------------

WATCH_DIR = r"D:\karma_progress"                      # folder the watcher points to
JOB_FILE  = os.path.join(WATCH_DIR, "local.json")     # single active job file
MAX_EVENTS = 500                                      # cap event history in JSON

# ---- Utilities -------------------------------------------------------------

def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")

def _ensure_dir(path):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)

def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def _write_atomic(path, payload: dict):
    _ensure_dir(path)
    # atomic-ish write: write temp then replace
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix="._karma_", dir=folder, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass

def _append_event(doc: dict, msg: str):
    ev = doc.setdefault("events", [])
    ev.append({"ts": _now(), "msg": msg})
    if len(ev) > MAX_EVENTS:
        del ev[:len(ev) - MAX_EVENTS]

def _frame_range_from_node(node: hou.RopNode):
    """Read start/end/step strictly from the ROP's own parms (f1/f2/f3)."""
    def _parm_int(name, default):
        p = node.parm(name)
        return int(p.eval()) if p is not None else default

    # Robust defaults if parms are missing
    f1 = _parm_int("f1", 1)
    f2 = _parm_int("f2", 1)
    f3 = _parm_int("f3", 1)
    if f3 == 0:
        f3 = 1
    # Normalize if someone swapped accidentally
    if f2 < f1 and f3 > 0:
        f1, f2 = f2, f1
    return f1, f2, f3

def _blank_doc(node: hou.RopNode):
    f1, f2, f3 = _frame_range_from_node(node)
    doc = {
        "hip": hou.hipFile.path(),
        "rop": node.path(),
        "file": JOB_FILE.replace("\\", "/"),
        "frames": {
            "start": f1,
            "end":   f2,
            "step":  f3,
            "done":  []
        },
        "current": {"number": f1, "percent": 0},
        "events": []
    }
    return doc

def _current_frame():
    # Works headless; returns int frame
    try:
        return int(round(hou.frame()))
    except Exception:
        return None

# ---- Hook functions --------------------------------------------------------

def prerender():
    """Called once before the first frame renders."""
    # Discover the calling ROP via python expression context
    try:
        node = hou.pwd()
    except Exception:
        node = None

    if not isinstance(node, hou.RopNode):
        return

    doc = _blank_doc(node)
    _append_event(doc, f"START {doc['frames']['start']}")
    _write_atomic(JOB_FILE, doc)

def preframe():
    """Called before every frame."""
    try:
        node = hou.pwd()
    except Exception:
        node = None

    if not isinstance(node, hou.RopNode):
        return

    fr = _current_frame()
    # Load existing doc (or create a fresh one if missing)
    doc = _read(JOB_FILE) or _blank_doc(node)

    # If HIP/ROP changed (new job), re-init to avoid stale totals
    if doc.get("hip") != hou.hipFile.path() or doc.get("rop") != node.path():
        doc = _blank_doc(node)
        _append_event(doc, f"START {doc['frames']['start']}")

    # Update "current" frame (we don't have % without husk feed)
    if fr is not None:
        doc["current"] = {"number": int(fr), "percent": doc.get("current", {}).get("percent", 0)}

        # Log START only the first time we see this frame in sequence of events
        # (optional; safe even if repeated)
        _append_event(doc, f"START {int(fr)}")

    _write_atomic(JOB_FILE, doc)

def postframe():
    """Called after every frame is finished."""
    try:
        node = hou.pwd()
    except Exception:
        node = None

    if not isinstance(node, hou.RopNode):
        return

    fr = _current_frame()
    doc = _read(JOB_FILE) or _blank_doc(node)

    # Keep HIP/ROP in sync (job switch protection)
    doc["hip"] = hou.hipFile.path()
    doc["rop"] = node.path()
        
    # Record done frames (unique, sorted)
    if fr is not None:
        done = set(doc.get("frames", {}).get("done", []))
        if int(fr) not in done:
            done.add(int(fr))
            doc["frames"]["done"] = sorted(done)
        _append_event(doc, f"DONE {int(fr)}")

        # Also reflect "current" as completed frame
        doc["current"] = {"number": int(fr), "percent": 100}

    _write_atomic(JOB_FILE, doc)

# ---- End of file -----------------------------------------------------------
