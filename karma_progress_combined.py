# -*- coding: utf-8 -*-
# Karma Progress HUD (PySide6)
# Viewer + ETA + Stall detection + Settings + Robust scanning + Debug Rescan

import os, sys, json, re, time, bisect

# === JSON writer hooks (call from Houdini pre/post scripts) ===
from pathlib import Path
import json as _json, time as _time

# --- JSON path (robust for Houdini GUI + Deadline) ---
def _choose_json_path():
    import tempfile, os
    # 1. If Deadline passes an env var, respect it
    env = os.getenv("KP_JSON_PATH")
    if env: return Path(env)

    # 2. Normal user path
    dflt = Path(r"D:\karma_progress\local.json")
    try:
        dflt.parent.mkdir(parents=True, exist_ok=True)
        return dflt
    except Exception:
        pass

    # 3. ProgramData fallback (service-safe)
    try:
        pd = Path(r"C:\ProgramData\karma_progress\local.json")
        pd.parent.mkdir(parents=True, exist_ok=True)
        return pd
    except Exception:
        pass

    # 4. Final fallback: system temp
    return Path(tempfile.gettempdir()) / "karma_progress_local.json"

JSON_PATH = _choose_json_path()

def _kp_try_lop_output(node):
    """Return (output_path, folder) by reading USD Render Product on /stage."""
    try:
        import os, hou
        from pxr import Usd, UsdRender  # available inside Houdini
        if not node or node.type().category().name() != "Lop":
            return "", ""
        # Get the composed stage from this LOP (usdrender_rop1 is a LOP context node)
        stage = node.stage() if hasattr(node, "stage") else None
        if not stage:
            return "", ""
        # Collect RenderProduct prims and fetch render:productName
        for prim in stage.Traverse():
            if prim.IsA(UsdRender.Product):
                prod = UsdRender.Product(prim)
                attr = prod.GetProductNameAttr()
                if attr and attr.HasAuthoredValue():
                    val = attr.Get() or ""
                    try:
                        val = hou.expandString(val)
                    except Exception:
                        pass
                    folder = os.path.dirname(val) if val else ""
                    return val, folder
    except Exception:
        pass
    return "", ""

def _kp_header_missing(data: dict) -> bool:
    return not data or not any(k in data for k in ("hip","fps","frames","output_path"))

def _debug_log(msg):
    try:
        dbg = Path(os.getenv("TEMP", r"C:\Temp")) / "karma_progress_debug.log"
        dbg.parent.mkdir(parents=True, exist_ok=True)
        with open(dbg, "a", encoding="utf-8") as f:
            from datetime import datetime
            f.write(datetime.now().strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
    except Exception:
        pass

def _kp_safe_iso():
    from datetime import datetime, timezone
    try:
        return datetime.now(timezone.utc).isoformat()
    except Exception:
        return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())

def _kp_ensure_json():
    if not JSON_PATH.exists():
        JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        JSON_PATH.write_text(_json.dumps({"events": []}, indent=2), encoding="utf-8")

def _kp_append(msg: str):
    _kp_ensure_json()
    try:
        data = _json.loads(JSON_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {"events": []}
    data.setdefault("events", []).append({"ts": _kp_safe_iso(), "msg": msg})
    JSON_PATH.write_text(_json.dumps(data, indent=2), encoding="utf-8")

def _kp_write_header_from_hou():
    """
    Record HIP/ROP/FPS/output_path and frame range as robustly as possible.
    Works when called from the ROP hooks and when running under Deadline.
    """
    try:
        import hou, os, json as _j

        # --- basics ---
        hip = hou.hipFile.path()
        fps = float(hou.fps())

        # --- find an active render node (ROP/LOP) ---
        node = None
        try:
            node = hou.pwd()
        except Exception:
            node = None
        if node is None:
            try:
                n = hou.node(hou.expandString("$RENDER_NODE"))
                if n:
                    node = n
            except Exception:
                pass
        if node is None:
            try:
                sel = hou.selectedNodes()
                if sel:
                    node = sel[0]
            except Exception:
                pass

       # --- resolve output path (robust) ---
        picture = ""
        guessed_folder = ""
        if node:
            picture, guessed_folder = _kp_resolve_output_from_node(node)


        # 1) try common parms on the node itself
        cand = (
            "picture","vm_picture","savetodirectory","outputImage","outputimage",
            "filepath","output","renderoutput","copoutput","sopoutput",
            "vm_imagefilename","arnold_output_picture"
        )
        if node:
            for pname in cand:
                p = node.parm(pname)
                if p:
                    try:
                        val = p.evalAsString()
                    except Exception:
                        try:
                            val = p.eval()
                        except Exception:
                            val = ""
                    if val:
                        picture = (val or "").strip()
                        break

        # 2) if still empty, hop to the LOP and read USD Render Product
        if not picture and node:
            # if node is a LOP we can read directly; otherwise follow lopoutput/loppath
            lopnode = None
            try:
                if node.type().category().name() == "Lop":
                    lopnode = node
                else:
                    for refparm in ("lopoutput", "loppath"):
                        lp = node.parm(refparm)
                        if lp:
                            try:
                                lopnode = hou.node(lp.evalAsString())
                            except Exception:
                                lopnode = None
                            if lopnode:
                                break
            except Exception:
                lopnode = None

            # read render:productName from USD
            if lopnode:
                try:
                    from pxr import Usd, UsdRender  # available inside Houdini
                    stage = lopnode.stage() if hasattr(lopnode, "stage") else None
                    if stage:
                        for prim in stage.Traverse():
                            if prim.IsA(UsdRender.Product):
                                prod = UsdRender.Product(prim)
                                attr = prod.GetProductNameAttr()
                                if attr and attr.HasAuthoredValue():
                                    outp = attr.Get() or ""
                                    try:
                                        outp = hou.expandString(outp)
                                    except Exception:
                                        pass
                                    outp = (outp or "").strip()
                                    if outp:
                                        picture = outp
                                        guessed_folder = os.path.dirname(outp)
                                        break
                except Exception:
                    pass

        # 3) derive folder from picture if needed
        if picture and not guessed_folder:
            try:
                exp = hou.expandString(picture)
            except Exception:
                exp = picture
            guessed_folder = os.path.dirname(exp or picture)

        # --- frame range (prefer node parms, else playbar) ---
        try:
            start = int(node.evalParm("f1")) if node and node.parm("f1") else int(hou.playbar.playbackRange()[0])
            end   = int(node.evalParm("f2")) if node and node.parm("f2") else int(hou.playbar.playbackRange()[1])
        except Exception:
            start, end = 1, 1

        # --- write JSON ---
        _kp_ensure_json()
        try:
            data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}

        # always record a hint to the JSON path for smart folder guessing
        data["_json_path_hint"] = data.get("_json_path_hint") or str(JSON_PATH)

        data["hip"] = hip
        if node:
            data["rop"] = node.path()
        data["fps"] = fps
        if picture:
            data["output_path"] = picture
        if guessed_folder:
            data["guessed_folder"] = guessed_folder

        frames = data.setdefault("frames", {})
        frames["start"] = int(start)
        frames["end"]   = int(end)
        frames.setdefault("step", 1)

        JSON_PATH.write_text(_j.dumps(data, indent=2), encoding="utf-8")

    except Exception:
        # best-effort: never break renders
        pass



def _kp__find_node():
    """Best-effort: return the active render node inside Houdini."""
    try:
        import hou
        # 1) If running from ROP callback, pwd() is the node
        n = hou.pwd()
        if n: 
            return n
        # 2) User-defined env var to point to a node
        try:
            n = hou.node(hou.expandString("$RENDER_NODE"))
            if n: 
                return n
        except Exception:
            pass
        # 3) Selected node
        sel = hou.selectedNodes()
        if sel:
            return sel[0]
        # 4) Try common render driver types by name
        for path in ("/out/karma", "/out/mantra1", "/stage/usdrender_rop1", "/stage/rendersettings"):
            n = hou.node(path)
            if n:
                return n
    except Exception:
        pass
    return None

def _kp__guess_output_from_node(node):
    """
    Try a wide set of parameter names used by Mantra/Karma/Arnold/ROP USD.
    Returns (output_path_string, folder_string)
    """
    if node is None:
        return "", ""

    import os
    import hou

    def _eval_string(p):
        try:
            return p.evalAsString()
        except Exception:
            try:
                return p.eval()
            except Exception:
                return ""

    # Ordered by likelihood; cover most render drivers
    cand_parms = (
        "picture", "vm_picture",                 # Mantra/Karma classic
        "outputImage", "outputimage",            # Karma LOPs / USD Render
        "filepath", "output", "renderoutput",    # Generic USD/Redshift/3rd-party
        "savetodirectory", "copoutput", "sopoutput", "outputFile",
        "vm_imagefilename", "arnold_output_picture"
    )

    # Some nodes use a directory parm + filename pattern; grab either
    raw = ""
    for pname in cand_parms:
        p = node.parm(pname)
        if p:
            raw = _eval_string(p)
            if raw:
                break

    # Expand $VARS and normalize slashes
    try:
        raw = hou.expandString(raw) if raw else raw
    except Exception:
        pass

    raw = (raw or "").strip()
    norm = os.path.normpath(raw) if raw else ""

    # Derive folder: if parm is a file → dirname; if parm is a dir → itself
    folder = ""
    if norm:
        # Heuristic: if it has an extension OR frame pattern (# or $F)
        has_ext = os.path.splitext(norm)[1] != ""
        has_seq = ("#" in norm) or ("$F" in norm.upper()) or ("<UDIM>" in norm.upper())
        if has_ext or has_seq:
            folder = os.path.dirname(norm)
        else:
            folder = norm if os.path.isdir(norm) else os.path.dirname(norm)

    return norm, folder

def _kp_resolve_output_from_node(node):
    """
    Return (picture, guessed_folder) by checking:
    1) Common output parms on the node,
    2) If node is a USD Render ROP, follow 'lopoutput'/'loppath' to its LOP
       and read the USD Render Product (render:productName).
    """
    import os
    import hou
    picture = ""
    guessed_folder = ""

    # 1) Try common parms on the node itself
    cand = (
        "picture","vm_picture","savetodirectory","outputImage","outputimage",
        "filepath","output","renderoutput","copoutput","sopoutput",
        "vm_imagefilename","arnold_output_picture"
    )
    if node:
        for pname in cand:
            p = node.parm(pname)
            if p:
                try:
                    val = p.evalAsString()
                except Exception:
                    try: val = p.eval()
                    except Exception: val = ""
                if val:
                    picture = val.strip()
                    break

    # 2) If still nothing, and node is not a LOP, try to hop to its target LOP
    if not picture and node and node.type().category().name() != "Lop":
        for refparm in ("lopoutput", "loppath"):
            lp = node.parm(refparm)
            if lp:
                try:
                    lopnode = hou.node(lp.evalAsString())
                except Exception:
                    lopnode = None
                if lopnode:
                    outp, fol = _kp_try_lop_output(lopnode)
                    if outp: picture = outp
                    if fol:  guessed_folder = fol
                    break

    # 3) If we still don't have folder, derive from picture
    if picture and not guessed_folder:
        try:
            exp = hou.expandString(picture)
        except Exception:
            exp = picture
        guessed_folder = os.path.dirname(exp or picture)

    return picture, guessed_folder

def _kp_follow_usd_driver_to_lop(node):
    """If node is a USD Render ROP (Driver), follow its parm to the target LOP."""
    try:
        import hou
        if not node:
            return None
        for refparm in ("lopoutput", "loppath", "lop_path", "lopnode"):
            p = node.parm(refparm)
            if not p:
                continue
            try:
                target = hou.node(p.evalAsString())
            except Exception:
                target = None
            if target:
                return target
    except Exception:
        pass
    return None

def _kp_follow_usd_driver_to_lop(node):
    """If node is a USD Render ROP (Driver), follow its parm to the target LOP."""
    try:
        import hou
        if not node:
            return None
        for refparm in ("lopoutput", "loppath", "lop_path", "lopnode"):
            p = node.parm(refparm)
            if not p:
                continue
            try:
                t = hou.node(p.evalAsString())
            except Exception:
                t = None
            if t:
                return t
    except Exception:
        pass
    return None


def _kp_graph_scan_for_output(from_lop=None):
    """
    Graph scan (no USD stage) for best output path.
    - Prefer productName on Render Product under/near from_lop
    - Then picture on Karma Render Settings
    - Then any node with a known output parm
    Returns (picture, guessed_folder, source)
    """
    import os, hou
    picture = ""
    folder = ""
    source = ""

    # Candidate parms (LOP + generic)
    cand = (
        "productName","productname",      # Render Product LOP
        "picture","vm_picture","outputImage","outputimage",  # Karma RS / generic
        "filepath","output","renderoutput","copoutput","sopoutput",
        "vm_imagefilename","arnold_output_picture"
    )

    def read_parm(n, names):
        for pname in names:
            p = n.parm(pname)
            if not p:
                continue
            try:
                val = p.evalAsString()
            except Exception:
                try:
                    val = p.eval()
                except Exception:
                    val = ""
            val = (val or "").strip()
            if val:
                return val, pname
        return "", ""

    # Build search list: start with from_lop subtree, then whole /stage
    stage = hou.node("/stage")
    nodes = []
    if isinstance(from_lop, hou.Node):
        nodes.extend([from_lop] + list(from_lop.allSubChildren()))
    if stage:
        nodes += [n for n in stage.allSubChildren() if n not in nodes]

    # 1) Strict: Render Product first
    for n in nodes:
        try:
            if n.type().category().name() != "Lop":
                continue
            # prefer nodes whose type name contains "renderproduct"
            if "renderproduct" in n.type().name().lower():
                val, pname = read_parm(n, ("productName","productname"))
                if val:
                    try:
                        exp = hou.expandString(val)
                    except Exception:
                        exp = val
                    picture = exp or val
                    folder = os.path.dirname(picture)
                    source = f"{n.path()}:{pname}"
                    return picture, folder, source
        except Exception:
            pass

    # 2) Then Karma Render Settings 'picture'
    for n in nodes:
        try:
            if n.type().category().name() != "Lop":
                continue
            if "karmarendersettings" in n.type().name().lower() or "rendersettings" in n.type().name().lower():
                val, pname = read_parm(n, ("picture",))
                if val:
                    try:
                        exp = hou.expandString(val)
                    except Exception:
                        exp = val
                    picture = exp or val
                    folder = os.path.dirname(picture)
                    source = f"{n.path()}:{pname}"
                    return picture, folder, source
        except Exception:
            pass

    # 3) Finally: any LOP with any known output parm
    for n in nodes:
        try:
            if n.type().category().name() != "Lop":
                continue
            val, pname = read_parm(n, cand)
            if val:
                try:
                    exp = hou.expandString(val)
                except Exception:
                    exp = val
                picture = exp or val
                folder = os.path.dirname(picture)
                source = f"{n.path()}:{pname}"
                return picture, folder, source
        except Exception:
            pass

    return "", "", source


def _kp_resolve_output_from_node(node):
    """
    Robust resolver:
      - Try parms on node,
      - If USD Render ROP, follow to LOP,
      - GRAPH SCAN (no USD stage) starting from that LOP,
      - If still nothing, try USD Render Product attribute,
      - Return (picture, guessed_folder)
    """
    import os, hou
    picture = ""
    guessed_folder = ""

    # 1) Immediate parms on the current node
    def _read_any(node_obj):
        if not node_obj:
            return ""
        for pname in (
            "picture","vm_picture","savetodirectory","outputImage","outputimage",
            "filepath","output","renderoutput","copoutput","sopoutput",
            "vm_imagefilename","arnold_output_picture","productName","productname"
        ):
            p = node_obj.parm(pname)
            if p:
                try:
                    v = p.evalAsString()
                except Exception:
                    try: v = p.eval()
                    except Exception: v = ""
                v = (v or "").strip()
                if v:
                    return v
        return ""

    if node:
        picture = _read_any(node)

    # 2) Decide LOP target
    lopnode = None
    try:
        cat = node.type().category().name() if node else ""
    except Exception:
        cat = ""
    if not picture:
        if cat == "Lop":
            lopnode = node
        else:
            lopnode = _kp_follow_usd_driver_to_lop(node)

    # 3) GRAPH SCAN from that LOP (bullet-proof under Deadline)
    if not picture:
        pic, fol, src = _kp_graph_scan_for_output(lopnode)
        if pic:
            picture, guessed_folder = pic, fol
            _debug_log(f"OUTPUT via graph-scan: {src} -> {picture}")

    # 4) As a last resort, use USD stage traversal (may fail under some hython sessions)
    if (not picture) and lopnode:
        try:
            from pxr import Usd, UsdRender
            stage = lopnode.stage() if hasattr(lopnode, "stage") else None
            if stage:
                for prim in stage.Traverse():
                    if prim.IsA(UsdRender.Product):
                        prod = UsdRender.Product(prim)
                        attr = prod.GetProductNameAttr()
                        if attr and attr.HasAuthoredValue():
                            outp = attr.Get() or ""
                            try:
                                outp = hou.expandString(outp)
                            except Exception:
                                pass
                            if outp:
                                picture = outp
                                guessed_folder = os.path.dirname(outp)
                                _debug_log(f"OUTPUT via USD stage: {prod.GetPath()} -> {picture}")
                                break
        except Exception:
            pass

    # 5) Derive folder from picture if needed
    if picture and not guessed_folder:
        try:
            exp = hou.expandString(picture)
        except Exception:
            exp = picture
        guessed_folder = os.path.dirname(exp or picture)

    return picture, guessed_folder


    def _read_any_path_from(node_obj):
        if not node_obj:
            return ""
        for pname in parm_candidates:
            p = node_obj.parm(pname)
            if p:
                try:
                    val = p.evalAsString()
                except Exception:
                    try:
                        val = p.eval()
                    except Exception:
                        val = ""
                val = (val or "").strip()
                if val:
                    return val
        return ""

    # 1) Try parms on the current node
    if node:
        picture = _read_any_path_from(node)

    # 2) If empty, decide which LOP to query
    lopnode = None
    try:
        cat = node.type().category().name() if node else ""
    except Exception:
        cat = ""
    if not picture:
        if cat == "Lop":
            lopnode = node
        else:
            lopnode = _kp_follow_usd_driver_to_lop(node)

    # 3) Try parms on the LOP itself (Render Product/Karma RS)
    if (not picture) and lopnode:
        picture = _read_any_path_from(lopnode)

    # 4) If still empty, read USD Render Product attribute
    if (not picture) and lopnode:
        try:
            from pxr import Usd, UsdRender
            stage = lopnode.stage() if hasattr(lopnode, "stage") else None
            if stage:
                for prim in stage.Traverse():
                    if prim.IsA(UsdRender.Product):
                        prod = UsdRender.Product(prim)
                        attr = prod.GetProductNameAttr()
                        if attr and attr.HasAuthoredValue():
                            outp = attr.Get() or ""
                            try:
                                outp = hou.expandString(outp)
                            except Exception:
                                pass
                            outp = (outp or "").strip()
                            if outp:
                                picture = outp
                                break
        except Exception:
            pass

    # 5) Derive folder from picture
    if picture:
        try:
            exp = hou.expandString(picture)
        except Exception:
            exp = picture
        guessed_folder = os.path.dirname(exp or picture)

    return picture, guessed_folder


def preframe():
    # Optional: mark the start of a frame; harmless if you don’t want it
    _debug_log("ENTER preframe → " + str(JSON_PATH))
    try:
        import hou
        fr = int(round(hou.frame()))
        _kp_append(f"START {fr}")
    except Exception:
        pass

def prerender():   # Pre-Render Script
    _debug_log("ENTER prerender → " + str(JSON_PATH))
    _kp_write_header_from_hou()
    _kp_append("START RENDER")

def postframe():   # Post-Frame Script
    """
    Append DONE <frame>, keep output_path/guessed_folder fresh,
    and (if prerender didn't run) backfill the header (Houdini/LOPs/Deadline-safe).
    """
    _debug_log("ENTER postframe → " + str(JSON_PATH))
    try:
        import hou, os, json as _j

        # ---- Header backfill (runs once if needed) ----
        try:
            data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if (not data) or (not any(k in data for k in ("hip","fps","frames","output_path"))):
            _debug_log("Header missing → calling _kp_write_header_from_hou() from postframe")
            _kp_write_header_from_hou()
            try:
                data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
            except Exception:
                data = {}

        # ---- Log DONE <frame> ----
        try:
            fr = int(round(hou.frame()))
            _kp_append(f"DONE {fr}")
        except Exception:
            _kp_append("DONE ?")

        # ---- Refresh output info (non-fatal) ----
        try:
            # Find a reasonable node context
            node = None
            try:
                node = hou.pwd()
            except Exception:
                node = None
            if node is None:
                sel = hou.selectedNodes()
                if sel:
                    node = sel[0]

            # Resolve from node (parms → follow lopoutput/loppath → USD Render Product)
            picture = ""
            guessed_folder = ""
            if node:
                picture, guessed_folder = _kp_resolve_output_from_node(node)

            if picture or guessed_folder:
                try:
                    data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
                except Exception:
                    data = {}

                # keep a hint to JSON path for fallback logic elsewhere
                data["_json_path_hint"] = data.get("_json_path_hint") or str(JSON_PATH)

                if picture:
                    data["output_path"] = picture
                if picture and not guessed_folder:
                    # derive folder from expanded picture
                    try:
                        exp = hou.expandString(picture)
                    except Exception:
                        exp = picture
                    guessed_folder = os.path.dirname(exp or picture)
                if guessed_folder:
                    data["guessed_folder"] = guessed_folder

                JSON_PATH.write_text(_j.dumps(data, indent=2), encoding="utf-8")

            else:
                # Last-resort guesses (HIP/JSON proximity + smart scan)
                try:
                    data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
                except Exception:
                    data = {}

                wrote = False
                hip = data.get("hip", "")
                hint = data.get("_json_path_hint", "") or ""
                fallback = os.path.dirname(hip) or os.path.dirname(hint)
                if fallback and os.path.isdir(fallback):
                    data["_json_path_hint"] = data.get("_json_path_hint") or str(JSON_PATH)
                    data["guessed_folder"] = fallback
                    JSON_PATH.write_text(_j.dumps(data, indent=2), encoding="utf-8")
                    wrote = True

                if not wrote:
                    guessed = _kp_guess_folder_smart(data if isinstance(data, dict) else {})
                    if guessed:
                        try:
                            data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
                        except Exception:
                            data = {}
                        data["_json_path_hint"] = data.get("_json_path_hint") or str(JSON_PATH)
                        data["guessed_folder"] = guessed
                        JSON_PATH.write_text(_j.dumps(data, indent=2), encoding="utf-8")

        except Exception:
            # never fail the render because of bookkeeping
            pass

    except Exception:
        # never break the render because of bookkeeping
        try:
            _kp_append("DONE ?")
        except Exception:
            pass


def postrender():  # Post-Render Script
        _debug_log("ENTER postrender → " + str(JSON_PATH))
        try:
            import json as _j
            try:
                data = _j.loads(JSON_PATH.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            if _kp_header_missing(data):
                _debug_log("Header missing at postrender → calling _kp_write_header_from_hou()")
                _kp_write_header_from_hou()
        except Exception:
            pass
        _kp_append("END RENDER")

# ==============================================================
def _append_debug(self, msg: str):
    from datetime import datetime
    try:
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        ts = '-- -- -- --:--:--'

    # compact status
    try:
        self._status_lines.append((ts, msg))
        self._status_lines = self._status_lines[-5:]
        self.lbl_status.setText(f"{ts}  {msg}")
    except Exception:
        pass

    # debug dock
    try:
        self.debug_view.append(f"{ts}  {msg}")
        if self.chk_pin.isChecked():
            c = self.debug_view.textCursor()
            c.movePosition(c.End)
            self.debug_view.setTextCursor(c)
    except Exception:
        pass

# --- Loose image scanner (used when render_folder_override is set) ---
def _scan_folder_for_images_loose(folder: str):
    import os, re
    if not folder or not os.path.isdir(folder):
        return []
    valid = {'.exr', '.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp'}
    try:
        names = [e.name for e in os.scandir(folder) if e.is_file() and os.path.splitext(e.name)[1].lower() in valid]
    except Exception:
        return []
    if not names:
        return []
    names.sort()
    rx_lastint = re.compile(r'(\d+)(?!.*\d)')  # last integer anywhere in name
    pairs = []
    fallback = 1
    for nm in names:
        m = rx_lastint.search(nm)
        num = int(m.group(1)) if m else fallback
        if not m:
            fallback += 1
        pairs.append((num, os.path.join(folder, nm)))
    pairs.sort(key=lambda t: t[0])
    return pairs
from datetime import datetime
from pathlib import Path
from PySide6 import QtCore, QtGui, QtWidgets

# ---------- optional backends ----------
try:
    import OpenImageIO as oiio
    HAVE_OIIO = True
except Exception:
    HAVE_OIIO = False

try:
    import imageio.v3 as iio
    HAVE_IMAGEIO = True
except Exception:
    HAVE_IMAGEIO = False

try:
    import cv2 as cv
    HAVE_OPENCV = True
except Exception:
    HAVE_OPENCV = False


# ---------- utils ----------
def _sequence_glob_from_template(p: str) -> str:
    dirname = os.path.dirname(p) or "."
    ext = os.path.splitext(p)[1] or ".*"
    return os.path.join(dirname, f"*{ext}")

def _last_number_in_text(t: str):
    m = re.findall(r"(\\d+)", t)
    return int(m[-1]) if m else None

def _tonemap_to_u8(arr):
    import numpy as np
    a = np.asarray(arr)
    if a.dtype.kind in "fc":
        a = (a.clip(0, 1) ** (1/2.2) * 255.0 + 0.5).astype("uint8")
    elif a.dtype == np.uint16:
        a = (a / 257.0).astype("uint8")
    elif a.dtype != np.uint8:
        a = a.astype("uint8", copy=False)
    if a.ndim == 3 and a.shape[2] > 4:
        a = a[:, :, :4]
    return a.copy(order="C")

def _qimage_from_u8_bytes(a):
    h, w = a.shape[:2]
    if a.ndim == 2 or (a.ndim == 3 and a.shape[2] == 1):
        if a.ndim == 3: a = a.reshape(h, w)
        bpl = w
        buf = bytearray(a.tobytes(order="C"))
        qimg = QtGui.QImage(memoryview(buf), w, h, bpl, QtGui.QImage.Format_Grayscale8)
        qimg._buf = buf
        return qimg
    a = a[:, :, :3]
    bpl = w * 3
    buf = bytearray(a.tobytes(order="C"))
    qimg = QtGui.QImage(memoryview(buf), w, h, bpl, QtGui.QImage.Format_RGB888)
    qimg._buf = buf
    return qimg

def _format_eta(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds <= 0: return "now"
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s" if h else (f"{m}m {s}s" if m else f"{s}s")

def _parse_dt(ts):
    if not ts: return None
    if isinstance(ts, datetime): return ts
    try:
        return datetime.fromisoformat(str(ts))
    except Exception:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                return datetime.strptime(str(ts), fmt)
            except Exception:
                pass
    return None

def _range_from_json(doc):
    """Return (start,end) using multiple conventions:
    - start_frame / end_frame at top level
    - frames.start / frames.end
    - fallback handled by caller
    """
    s = doc.get('start_frame')
    e = doc.get('end_frame')
    fr = doc.get('frames') or {}
    if s is None: s = fr.get('start')
    if e is None: e = fr.get('end')
    try:
        if s is not None: s = int(s)
        if e is not None: e = int(e)
    except Exception:
        s, e = None, None
    return s, e

def _scan_folder_for_images(folder, exts=(".exr",".dpx",".png",".jpg",".jpeg",".tif",".tiff")):
    if not folder: return []
    p = os.path.normpath(os.path.expandvars(folder))
    if not os.path.isdir(p): return []
    files = []
    # primary: extension glob
    for ext in exts:
        files.extend(Path(p).glob(f"*{ext}"))
    # fallback: manual scandir with case-insensitive ext
    if not files:
        low_exts = {e.lower() for e in exts}
        for entry in os.scandir(p):
            if not entry.is_file(): continue
            if os.path.splitext(entry.name)[1].lower() in low_exts:
                files.append(Path(entry.path))
    out = []
    for fp in sorted(files):
        m = re.findall(r"(\\d+)", fp.stem)
        if not m: continue
        out.append((int(m[-1]), fp))
    return out

def _paths_from_output_path(outp, doc):
    # Always scan the folder of output_path regardless of filename
    base = os.path.dirname(outp) or "."
    files = _scan_folder_for_images(base)

    # If nothing found, try also guessed_folder
    if not files:
        guessed = doc.get("guessed_folder", "")
        if guessed and os.path.isdir(guessed):
            files = _scan_folder_for_images(guessed)
    return files


def _candidate_image_paths_from_doc(doc):
    """Yield (frame_number:int, Path) from fallback folders when output_path is missing/empty or empty dir."""
    exts = (".exr",".dpx",".png",".jpg",".jpeg",".tif",".tiff")
    def scan_folder(folder):
        if not folder: return []
        p = os.path.normpath(os.path.expandvars(folder))
        if "$HIP" in p:
            p = p.replace("$HIP", os.path.dirname(doc.get("hip","")))
        return _scan_folder_for_images(p, exts)

    # try explicit hints
    for key in ("guessed_folder","frames_dir","output_dir"):
        out = scan_folder(doc.get(key,""))
        if out: return out

    # beside JSON
    json_path = doc.get("_json_path_hint","") or ""
    base = os.path.dirname(json_path) if json_path else ""
    candidates = [base, os.path.join(base,"img"), os.path.join(base,"images"),
                  os.path.join(base,"render"), os.path.join(base,"renders"), os.path.join(base,"output")]
    for c in candidates:
        out = scan_folder(c)
        if out: return out

    # HIP folder
    hip = doc.get("hip","")
    if hip:
        hip_dir = os.path.dirname(hip)
        for c in (hip_dir, os.path.join(hip_dir,"img"), os.path.join(hip_dir,"render"), os.path.join(hip_dir,"renders")):
            out = scan_folder(c)
            if out: return out

    return []

def _kp_guess_folder_smart(doc):
    """If output path is unknown, try a shallow scan in likely places for recent frames."""
    import os, time
    roots = []
    hip = doc.get("hip","")
    if hip:
        hipd = os.path.dirname(hip)
        roots += [hipd, os.path.join(hipd,"render"), os.path.join(hipd,"renders"),
                  os.path.join(hipd,"images"), os.path.join(hipd,"img")]
    json_hint = doc.get("_json_path_hint","") or ""
    if json_hint:
        jd = os.path.dirname(json_hint)
        roots += [jd, os.path.join(jd,"render"), os.path.join(jd,"renders"),
                  os.path.join(jd,"images"), os.path.join(jd,"img")]
    seen = []
    exts = {".exr",".dpx",".png",".jpg",".jpeg",".tif",".tiff"}
    now = time.time()
    for r in roots:
        if not os.path.isdir(r): continue
        # shallow scan one level for newest image file within last 24h
        try:
            for entry in os.scandir(r):
                if entry.is_file() and os.path.splitext(entry.name)[1].lower() in exts:
                    seen.append((entry.stat().st_mtime, r))
                elif entry.is_dir():
                    for e2 in os.scandir(entry.path):
                        if e2.is_file() and os.path.splitext(e2.name)[1].lower() in exts:
                            seen.append((e2.stat().st_mtime, entry.path))
                            break
        except Exception:
            pass
    if not seen: return ""
    seen.sort(reverse=True)
    # pick most recent
    return seen[0][1]

# ---------- fullscreen viewer ----------
class FullscreenViewer(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent, QtCore.Qt.Window | QtCore.Qt.FramelessWindowHint)
        self.setAttribute(QtCore.Qt.WA_DeleteOnClose, True)
        self.label = QtWidgets.QLabel("", self)
        self.label.setAlignment(QtCore.Qt.AlignCenter)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0); lay.addWidget(self.label)

    def set_pixmap(self, pix: QtGui.QPixmap):
        if pix:
            self.label.setPixmap(pix.scaled(self.size(), QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation))
        else:
            self.label.clear()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        p = self.label.pixmap()
        if p: self.set_pixmap(p)

    def keyPressEvent(self, e):
        if e.key() in (QtCore.Qt.Key_Escape, QtCore.Qt.Key_F11): self.close()

    def mouseDoubleClickEvent(self, e): self.close()


# ---------- preview/player ----------
class PreviewPlayer(QtWidgets.QWidget):
    fileOpened = QtCore.Signal(str)
    frameShown = QtCore.Signal(int, int)  # (current_frame_number, total_expected_frames)

    def __init__(self, get_json_callable, get_settings_callable, parent=None):
        super().__init__(parent)
        self.get_json = get_json_callable
        self.get_settings = get_settings_callable
        self._paths = []
        self._frame_nums = []
        self._frame_to_index = {}
        self._frame = None
        self._fps = 24.0
        self._scan_interval = 1.0
        self._last_scan = 0.0
        self._last_err = "No error"
        self._last_pixmap = None
        self._fs_win = None
        self._playing = False
        self._direction = 1
        self._loop_mode = "loop"   # once | loop | pingpong
        self._zoom_mode = "fit"    # fit | 50 | 100 | 200
        self._range = (1, 1)

        root = QtWidgets.QVBoxLayout(self)

        # viewer
        self.view = QtWidgets.QLabel("No preview")
        self.view.setAlignment(QtCore.Qt.AlignCenter)
        self.view.setMinimumSize(320, 180)
        self.view.mouseDoubleClickEvent = lambda e: self.toggle_fullscreen()
        root.addWidget(self.view, 1)

        # timeline slider above transport
        self.timeline = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.timeline.setObjectName("timelineSlider")
        self.timeline.setSingleStep(1)
        self.timeline.setPageStep(1)
        self.timeline.valueChanged.connect(self._on_slider_changed)
        self.timeline.setToolTip("Scrub timeline")
        root.addWidget(self.timeline)

        # controls
        bar = QtWidgets.QHBoxLayout()
        def mk(text, cb, w=36):
            b = QtWidgets.QPushButton(text); b.setFixedWidth(w); b.clicked.connect(cb); return b
        self.btn_first = mk("⏮", self.go_first)
        self.btn_prev  = mk("◀",  self.step_prev)
        self.btn_play  = mk("▶",  self.toggle_play)
        self.btn_next  = mk("▶︎", self.step_next)
        self.btn_last  = mk("⏭", self.go_last)
        for b in (self.btn_first, self.btn_prev, self.btn_play, self.btn_next, self.btn_last):
            bar.addWidget(b)

        bar.addSpacing(8)
        bar.addWidget(QtWidgets.QLabel("Loop"))
        self.loop_combo = QtWidgets.QComboBox()
        self.loop_combo.addItems(["once", "loop", "pingpong"])
        self.loop_combo.setCurrentText("loop")
        self.loop_combo.currentTextChanged.connect(lambda t: setattr(self, "_loop_mode", t))
        bar.addWidget(self.loop_combo)

        bar.addSpacing(8)
        bar.addWidget(QtWidgets.QLabel("Frame"))
        self.frame_spin = QtWidgets.QSpinBox()
        self.frame_spin.setRange(1, 1)
        self.frame_spin.setFixedWidth(90)
        self.frame_spin.valueChanged.connect(self._on_frame_spin)
        bar.addWidget(self.frame_spin)

        self.slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.slider.setMaximumHeight(12)
        self.slider.setToolTip("Mini scrub (duplicate of timeline)")
        self.slider.valueChanged.connect(self._on_slider_changed)
        bar.addWidget(self.slider, 1)

        bar.addSpacing(8)
        bar.addWidget(QtWidgets.QLabel("Zoom"))
        self.zoom_combo = QtWidgets.QComboBox()
        self.zoom_combo.addItems(["Fit", "50%", "100%", "200%"])
        self.zoom_combo.setCurrentText("Fit")
        self.zoom_combo.currentTextChanged.connect(self._on_zoom_changed)
        bar.addWidget(self.zoom_combo)

        bar.addSpacing(8)
        self.lbl_info = QtWidgets.QLabel("— / — @ 24 fps")
        bar.addWidget(self.lbl_info)
        bar.addSpacing(6)
        self.btn_full = mk("⛶", self.toggle_fullscreen, w=44)
        root.addLayout(bar)

        self.timer = QtCore.QTimer(self); self.timer.timeout.connect(self._advance)
        self.scan_timer = QtCore.QTimer(self); self.scan_timer.timeout.connect(self._refresh_sequence)
        self.scan_timer.start(1000)

        self._refresh_sequence()

    def _find_main_window(self):
        w = self.parent()
        # climb up until we find an object with 'path_edit'
        # (QDockWidget -> KarmaHUD)
        seen = 0
        while w is not None and not hasattr(w, "path_edit") and seen < 10:
            w = w.parent()
            seen += 1
        return w

    # public
    def total_expected(self):
        s, e = self._range
        return max(0, e - s + 1)

    def current_frame(self):
        return self._frame if self._frame is not None else (self._range[0])

    def fps(self): return self._fps

    # sequence mgmt
    def _refresh_sequence(self):
        sets = self.get_settings() or {}
        self._scan_interval = float(sets.get("scan_interval_s", 1.0))
        fps_pref = float(sets.get("viewer_fps", 24.0))

        doc = self.get_json() or {}
        # propagate a JSON path hint if provided by the JSON itself
        if doc and not doc.get("_json_path_hint"):
            if doc.get("file"):
                doc["_json_path_hint"] = doc.get("file")
            else:
                # last resort: settings json path
                mw = self._find_main_window()
                if mw:
                    doc["_json_path_hint"] = mw.path_edit.text().strip()

        override = (sets.get('render_folder_override','') or '').strip()
        outp = (doc.get("output_path") or "").strip()
        try:
            mw = self._find_main_window()
            if mw:
                mw._debug(f"SCANNER DEBUG: override={'ON' if override else 'OFF'}; out_dir='{override or os.path.dirname(outp) or ''}'")
        except Exception:
            pass

        # DEBUG: log output_path and base dir
        try:
            mw = self._find_main_window()
            if mw:
                mw._debug(f"SCANNER DEBUG: output_path='{outp}'")
        except Exception:
            pass
        fps = float(doc.get("fps") or fps_pref)
        self._fps = max(1.0, min(120.0, fps))

        # Build file list and extract frame numbers
        paths, fnums = [], []
        found = []
        if override:
            # user picked a folder → always do a loose folder scan
            found = _scan_folder_for_images_loose(override)

        if not found and outp:
            # 1) try strict scan driven by the exact file name
            found = _paths_from_output_path(outp, doc)

            # 2) if strict scan fails, do the same loose folder scan we do for override
            if not found:
                try:
                    base = os.path.dirname(outp)
                    if base:
                        found = _scan_folder_for_images_loose(base)
                except Exception:
                    pass

        if not found:
            # 3) last resort: look near HIP / JSON / guessed_folder
            found = _candidate_image_paths_from_doc({
                **doc,
                **{"_json_path_hint": (self._find_main_window().path_edit.text().strip()
                                       if self._find_main_window() else '')}})
        pre_count = len(found) if found else 0
        if found:
            fnums, paths = zip(*found)
            fnums, paths = list(fnums), list(paths)
        else:
            try:
                mw = self._find_main_window()
                hint = (doc.get('guessed_folder','') or doc.get('_json_path_hint',''))
                if mw:
                    mw._debug(f"SCANNER DEBUG: no frames found in primary dir; hint='{hint}'")
            except Exception:
                pass

        # Determine start/end frame from JSON or infer from filenames
        s, e = _range_from_json(doc)
        if s is None or e is None:
            if fnums:
                s = min(fnums) if s is None else s
                e = max(fnums) if e is None else e
            else:
                s = 1 if s is None else s
                e = s if e is None else e
        self._range = (int(s), int(e))

        # Filter files to the chosen range, sort by frame num
        filtered = [(n, p) for n, p in sorted(zip(fnums, paths)) if (s is None or n >= s) and (e is None or n <= e)] if fnums else []
        if not filtered and pre_count:
            # Fallback: don't drop everything; keep all discovered frames
            filtered = [(n, p) for n, p in sorted(zip(fnums, paths))]
            try:
                mw = self._find_main_window()
                if mw:
                    mw._debug(f"SCANNER DEBUG: filter removed all ({pre_count} -> 0); keeping all discovered frames.")
            except Exception:
                pass
        self._frame_nums = [n for n, _ in filtered]
        from pathlib import Path as _P
        self._paths = [_P(p) for _, p in filtered]
        self._frame_to_index = {n: i for i, n in enumerate(self._frame_nums)}
        try:
            mw = self._find_main_window()
            if mw:
                mw._debug(f"SCANNER DEBUG: pre={pre_count}, post={len(self._paths)}, range=({s},{e})")
        except Exception:
            pass

        # Log a debug line about scanning
        try:
            count = len(self._paths)
            src_dir = os.path.dirname(outp) if outp else (doc.get("guessed_folder","") or doc.get("_json_path_hint",""))
            mw = self._find_main_window()
            if mw:
                mw._append_debug(f"SCANNER: found {count} frame(s) in {src_dir or '<unknown>'}")
        except Exception:
            pass

        # Initialize current frame value
        if self._frame is None:
            self._frame = self._frame_nums[0] if self._frame_nums else s

        # Set the UI ranges in actual frame numbers
        for sl in (self.slider, self.timeline):
            sl.blockSignals(True); sl.setRange(int(s), int(e)); sl.setValue(int(self._frame)); sl.blockSignals(False)
        self.frame_spin.blockSignals(True); self.frame_spin.setRange(int(s), int(e)); self.frame_spin.setValue(int(self._frame)); self.frame_spin.blockSignals(False)

        # Loop/zoom defaults
        loop_default = sets.get("default_loop_mode", "loop")
        self.loop_combo.setCurrentText(loop_default)
        self._loop_mode = loop_default
        zoom_default = sets.get("default_zoom", "Fit")
        self.zoom_combo.setCurrentText(zoom_default)
        self._zoom_mode = "fit" if "fit" in zoom_default.lower() else zoom_default.strip("%")

        # Show something
        self._show_nearest(self._frame)
        self.lbl_info.setText(f"{self.current_frame()} / {self._range[1]} @ {self._fps:.2f} fps")
        self.frameShown.emit(self.current_frame(), self.total_expected())

        # adjust timers according to settings
        self.scan_timer.setInterval(int(max(0.2, self._scan_interval) * 1000))
        if self._playing:
            self.timer.setInterval(int(1000.0 / max(1e-3, self._fps)))

    # playback
    def toggle_play(self):
        if not self._frame_nums: return
        self._playing = not self._playing
        self.btn_play.setText("⏸" if self._playing else "▶")
        if self._playing: self.timer.start(int(1000.0 / max(1e-3, self._fps)))
        else: self.timer.stop()

    def step_next(self): self._step(+1)
    def step_prev(self): self._step(-1)
    def go_first(self): self._goto_frame(self._range[0])
    def go_last(self):  self._goto_frame(self._range[1])

    def _step(self, delta):
        if not self._frame_nums: return
        idx = self._frame_to_index.get(self._frame, None)
        if idx is None:
            idx = bisect.bisect_left(self._frame_nums, self._frame)
            idx = min(max(0, idx), len(self._frame_nums)-1)
        i = idx + delta
        n = len(self._frame_nums)
        if self._loop_mode == "loop":
            i %= n
        elif self._loop_mode == "once":
            i = max(0, min(n-1, i))
            if i in (0, n-1): self._playing = False; self.btn_play.setText("▶"); self.timer.stop()
        elif self._loop_mode == "pingpong":
            if i < 0: self._direction = +1; i = 1
            elif i >= n: self._direction = -1; i = n-2
        self._goto_existing_index(i)

        now = time.time()
        # periodic rescan
        if now - self._last_scan > self._scan_interval:
            self._last_scan = now; self._refresh_sequence()

    def _advance(self):
        if not self._frame_nums:
            self.timer.stop()
            return

        if self._loop_mode == "pingpong":
            idx = self._frame_to_index.get(self._frame)
            if idx is None:
                idx = bisect.bisect_left(self._frame_nums, self._frame)
                idx = min(max(0, idx), len(self._frame_nums) - 1)
            if idx <= 0:
                self._direction = +1
            elif idx >= len(self._frame_nums) - 1:
                self._direction = -1

        self._step(self._direction)

        now = time.time()
        if now - self._last_scan > self._scan_interval:
            self._last_scan = now
            self._refresh_sequence()

    def _find_main_window(self):
        w = self.parent()
        # climb up until we find an object with 'path_edit'
        # (QDockWidget -> KarmaHUD)
        seen = 0
        while w is not None and not hasattr(w, "path_edit") and seen < 10:
            w = w.parent()
            seen += 1
        return w

    def _goto_existing_index(self, i):
        i = max(0, min(len(self._frame_nums)-1, i))
        f = self._frame_nums[i]
        self._goto_frame(f)

    def _goto_frame(self, f):
        self._frame = int(f)
        for sl in (self.slider, self.timeline):
            sl.blockSignals(True); sl.setValue(self._frame); sl.blockSignals(False)
        self.frame_spin.blockSignals(True); self.frame_spin.setValue(self._frame); self.frame_spin.blockSignals(False)
        self._show_nearest(self._frame)
        self.lbl_info.setText(f"{self.current_frame()} / {self._range[1]} @ {self._fps:.2f} fps")
        self.frameShown.emit(self.current_frame(), self.total_expected())

    def _on_slider_changed(self, v): self._goto_frame(int(v))
    def _on_frame_spin(self, v):   self._goto_frame(int(v))

    def _on_zoom_changed(self, text):
        t = text.lower()
        self._zoom_mode = "fit" if "fit" in t else t.strip("%")
        self._rescale_last()

    # image loading
    def _load_qimage(self, path):
        from pathlib import Path as _P
        path = _P(path)
        if path.suffix.lower() == ".exr":
            if not HAVE_OIIO: self._last_err = "OpenImageIO not installed"; return None
            try:
                buf = oiio.ImageBuf(str(path))
                if not buf.initialized: buf.read()
                arr = buf.get_pixels(oiio.FLOAT)
                a8 = _tonemap_to_u8(arr)
                return _qimage_from_u8_bytes(a8)
            except Exception as e:
                self._last_err = f"OpenImageIO EXR: {e}"; return None
        if HAVE_IMAGEIO:
            try:
                arr = iio.imread(str(path))
                a8 = _tonemap_to_u8(arr)
                return _qimage_from_u8_bytes(a8)
            except Exception as e:
                self._last_err = f"imageio: {e}"
        if HAVE_OPENCV:
            try:
                arr = cv.imread(str(path), cv.IMREAD_UNCHANGED)
                if arr is None: raise RuntimeError("OpenCV imread returned None")
                import numpy as np
                arr = arr.astype("float32")
                if arr.ndim == 3 and arr.shape[2] >= 3:
                    arr = arr[:, :, :3][:, :, ::-1]
                a8 = _tonemap_to_u8(arr)
                return _qimage_from_u8_bytes(a8)
            except Exception as e:
                self._last_err = f"OpenCV: {e}"
        return None

    def _show_nearest(self, frame_number: int):
        if not self._paths:
            self.view.setText("No frames found. Check Settings → JSON path or ensure images exist in the folder.")
            self._last_pixmap = None; return
        i = self._frame_to_index.get(frame_number)
        if i is None:
            i = bisect.bisect_left(self._frame_nums, frame_number)
            if i >= len(self._frame_nums): i = len(self._frame_nums) - 1
            if i > 0:
                left = self._frame_nums[i-1]
                right = self._frame_nums[i]
                i = i-1 if abs(frame_number-left) <= abs(right-frame_number) else i
        img = self._load_qimage(self._paths[i])
        if img:
            pix = QtGui.QPixmap.fromImage(img)
            self._last_pixmap = pix
            self._rescale_last()
            self.fileOpened.emit(str(self._paths[i]))
        else:
            self._last_pixmap = None
            hint = getattr(self, "_last_err", "Unknown error")
            self.view.setText(f"Cannot read image.\\n{hint}\\n\\nTried:\\n - OpenImageIO (EXR)\\n - imageio\\n - OpenCV")

    def _rescale_last(self):
        if not self._last_pixmap: return
        if self._zoom_mode == "fit":
            pm = self._last_pixmap.scaled(self.view.size(), QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
        else:
            try: factor = float(self._zoom_mode) / 100.0
            except Exception: factor = 1.0
            w = max(1, int(self._last_pixmap.width() * factor))
            h = max(1, int(self._last_pixmap.height() * factor))
            pm = self._last_pixmap.scaled(w, h, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
        self.view.setPixmap(pm)
        if self._fs_win and self._fs_win.isVisible(): self._fs_win.set_pixmap(pm)

    def resizeEvent(self, e):
        super().resizeEvent(e); self._rescale_last()

    def toggle_fullscreen(self):
        if self._fs_win and self._fs_win.isVisible():
            self._fs_win.close(); return
        self._fs_win = FullscreenViewer(self.window())
        self._fs_win.destroyed.connect(lambda _: setattr(self, "_fs_win", None))
        self._fs_win.showFullScreen()
        if self._last_pixmap:
            pm = self.view.pixmap() or self._last_pixmap
            self._fs_win.set_pixmap(pm)


# ---------- diagnostics ----------
def show_diagnostics(parent=None):
    ok_oiio = False; oiio_path = "n/a"
    try:
        import OpenImageIO as _oiio  # noqa
        ok_oiio = True; oiio_path = getattr(_oiio, "__file__", "unknown")
    except Exception: pass
    try:
        import imageio as _i  # noqa
        ok_img = True
    except Exception:
        ok_img = False
    msg = (f"Python: {sys.executable}\\nVersion: {sys.version}\\n\\n"
           f"OpenImageIO import: {'OK' if ok_oiio else 'NOT FOUND'}\\n"
           f"OpenImageIO path: {oiio_path}\\n"
           f"imageio import: {'OK' if ok_img else 'NOT FOUND'}\\n")
    QtWidgets.QMessageBox.information(parent, "Karma HUD Diagnostics", msg)


# ---------- settings dialog ----------
class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Karma HUD Settings")
        self.setModal(True)
        self._settings = dict(settings)  # copy

        v = QtWidgets.QVBoxLayout(self)

        # General group
        gen = QtWidgets.QGroupBox("General")
        gl = QtWidgets.QFormLayout(gen)
        self.ed_json = QtWidgets.QLineEdit(self._settings.get("json_path",""))
        btn_browse = QtWidgets.QPushButton("Browse…")
        hb = QtWidgets.QHBoxLayout(); hb.addWidget(self.ed_json, 1); hb.addWidget(btn_browse)
        w_json = QtWidgets.QWidget(); w_json.setLayout(hb)
        gl.addRow("JSON path", w_json)

        self.spn_scan = QtWidgets.QDoubleSpinBox(); self.spn_scan.setRange(0.2, 30.0); self.spn_scan.setSingleStep(0.1)
        self.spn_scan.setValue(float(self._settings.get("scan_interval_s", 1.0)))
        gl.addRow("Scan interval (s)", self.spn_scan)

        self.spn_fps = QtWidgets.QDoubleSpinBox(); self.spn_fps.setRange(1.0, 120.0); self.spn_fps.setValue(float(self._settings.get("viewer_fps", 24.0)))
        gl.addRow("Viewer FPS (fallback)", self.spn_fps)

        self.cmb_loop = QtWidgets.QComboBox(); self.cmb_loop.addItems(["once","loop","pingpong"])
        self.cmb_loop.setCurrentText(self._settings.get("default_loop_mode","loop"))
        gl.addRow("Default loop mode", self.cmb_loop)

        self.cmb_zoom = QtWidgets.QComboBox(); self.cmb_zoom.addItems(["Fit","50%","100%","200%"])
        self.cmb_zoom.setCurrentText(self._settings.get("default_zoom","Fit"))
        gl.addRow("Default zoom", self.cmb_zoom)

        
        # Render folder override
        self.ed_render_override = QtWidgets.QLineEdit(self._settings.get("render_folder_override",""))
        btn_rbrowse = QtWidgets.QPushButton("Browse…")
        hb2 = QtWidgets.QHBoxLayout(); hb2.addWidget(self.ed_render_override, 1); hb2.addWidget(btn_rbrowse)
        w_r = QtWidgets.QWidget(); w_r.setLayout(hb2)
        gl.addRow("Render folder override", w_r)
        v.addWidget(gen)

        # ETA & Stall group
        st = QtWidgets.QGroupBox("ETA & Possible Error Detection")
        sl = QtWidgets.QFormLayout(st)

        self.spn_window = QtWidgets.QSpinBox(); self.spn_window.setRange(2, 200); self.spn_window.setValue(int(self._settings.get("eta_window_frames", 8)))
        sl.addRow("ETA window (frames)", self.spn_window)

        self.chk_stall = QtWidgets.QCheckBox("Enable stall detection")
        self.chk_stall.setChecked(bool(self._settings.get("stall_enable", True)))
        sl.addRow("", self.chk_stall)

        self.dspn_mult = QtWidgets.QDoubleSpinBox(); self.dspn_mult.setRange(1.0, 10.0); self.dspn_mult.setSingleStep(0.1)
        self.dspn_mult.setValue(float(self._settings.get("stall_mult", 2.5)))
        sl.addRow("Stall threshold: SPF ×", self.dspn_mult)

        self.spn_extra = QtWidgets.QSpinBox(); self.spn_extra.setRange(0, 600); self.spn_extra.setValue(int(self._settings.get("stall_extra_s", 15)))
        sl.addRow("Additional seconds", self.spn_extra)

        self.spn_min = QtWidgets.QSpinBox(); self.spn_min.setRange(0, 600); self.spn_min.setValue(int(self._settings.get("stall_min_s", 30)))
        sl.addRow("Minimum seconds", self.spn_min)

        v.addWidget(st)

        # Buttons
        btns = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel | QtWidgets.QDialogButtonBox.Apply)
        v.addWidget(btns)

        # Connections
        def browse():
            p = QtWidgets.QFileDialog.getOpenFileName(self, "Choose JSON", os.path.dirname(self.ed_json.text()) or ".", "JSON (*.json);;All (*.*)")[0]
            if p: self.ed_json.setText(p)
        btn_browse.clicked.connect(browse)
        btn_rbrowse.clicked.connect(lambda: self._browse_dir(self.ed_render_override))
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        btns.button(QtWidgets.QDialogButtonBox.Apply).clicked.connect(self.apply)


    def _browse_dir(self, lineedit):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose render folder", os.path.dirname(lineedit.text()) or ".")
        if d: lineedit.setText(d)

    def values(self) -> dict:
        out = dict(self._settings)
        out.update({
            "json_path": self.ed_json.text().strip(),
            "scan_interval_s": float(self.spn_scan.value()),
            "viewer_fps": float(self.spn_fps.value()),
            "default_loop_mode": self.cmb_loop.currentText(),
            "default_zoom": self.cmb_zoom.currentText(),
            "eta_window_frames": int(self.spn_window.value()),
            "stall_enable": bool(self.chk_stall.isChecked()),
            "stall_mult": float(self.dspn_mult.value()),
            "stall_extra_s": int(self.spn_extra.value()),
            "stall_min_s": int(self.spn_min.value()),
            "render_folder_override": self.ed_render_override.text().strip(),
        })
        return out

    def apply(self):
        self._settings = self.values()
        self.parent().apply_settings(self._settings)

    def accept(self):
        self.apply()
        super().accept()


# ---------- main HUD ----------
class KarmaHUD(QtWidgets.QMainWindow):
    ORG = "NadavZohar"
    APP = "KarmaProgressHUD"

    def __init__(self, watch_dir=r"D:\\karma_progress"):
        super().__init__()
        self.setWindowTitle("Karma Progress HUD")
        self.resize(1200, 780)

        self.watch_dir = watch_dir
        self.json_path = os.path.join(self.watch_dir, "local.json")
        self.doc = {}

        # settings (QSettings-backed)
        self._settings = {
            "json_path": self.json_path,
            "scan_interval_s": 1.0,
            "viewer_fps": 24.0,
            "default_loop_mode": "loop",
            "default_zoom": "Fit",
            "eta_window_frames": 8,
            "stall_enable": True,
            "stall_mult": 2.5,
            "stall_extra_s": 15,
            "stall_min_s": 30,
            "render_folder_override": "",
        }
        self._load_qsettings()

        central = QtWidgets.QWidget(self); self.setCentralWidget(central)
        lay = QtWidgets.QVBoxLayout(central)

        # top bar
        top = QtWidgets.QHBoxLayout(); lay.addLayout(top)
        top.addWidget(QtWidgets.QLabel("JSON:"))
        self.path_edit = QtWidgets.QLineEdit(self._settings.get("json_path", self.json_path)); top.addWidget(self.path_edit, 1)
        b = lambda t, cb: (lambda btn: (btn.clicked.connect(cb), btn)[1])(QtWidgets.QPushButton(t))
        top.addWidget(b("Browse…", self._browse_json))
        top.addWidget(b("Open JSON", self._open_json))
        top.addWidget(b("Open Folder", self._open_watch_folder))
        top.addWidget(b("Open Render Folder", self._open_render_folder))
        top.addWidget(b("Diagnostics", lambda: show_diagnostics(self)))
        top.addWidget(b("Rescan", lambda: self.preview._refresh_sequence()))
        top.addWidget(b("Test Access", self._test_access))
        top.addWidget(b("Settings", self._open_settings))

        # info grid
        grid = QtWidgets.QGridLayout(); lay.addLayout(grid)
        grid.addWidget(QtWidgets.QLabel("HIP:"), 0, 0)
        self.lbl_hip = QtWidgets.QLabel("—"); self.lbl_hip.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        grid.addWidget(self.lbl_hip, 0, 1)
        grid.addWidget(QtWidgets.QLabel("ROP:"), 1, 0)
        self.lbl_rop = QtWidgets.QLabel("—"); self.lbl_rop.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        grid.addWidget(self.lbl_rop, 1, 1)
        grid.addWidget(QtWidgets.QLabel("FPS:"), 2, 0)
        self.lbl_fps = QtWidgets.QLabel("—"); grid.addWidget(self.lbl_fps, 2, 1)

        # events
        self.events = QtWidgets.QTableWidget(0, 2)
        self.events.setHorizontalHeaderLabels(["Time", "Message"])
        self.events.horizontalHeader().setStretchLastSection(True)
        self.events.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        lay.addWidget(self.events, 1)

        # persistent status line
        self._status_lines = []  # ring buffer of debug lines
        self.lbl_status = QtWidgets.QLabel("")
        self.lbl_status.setStyleSheet("QLabel { color: #666; font-family: Consolas, monospace; }")
        lay.addWidget(self.lbl_status)

        self._last_event_count = 0
        # progress + ETA + STALL WARNING
        prog_row = QtWidgets.QHBoxLayout()
        self.pb = QtWidgets.QProgressBar(); self.pb.setRange(0, 1000)
        self.lbl_eta = QtWidgets.QLabel("ETA: —")
        self.lbl_warn = QtWidgets.QLabel("")
        self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")
        prog_row.addWidget(self.pb, 1)
        prog_row.addWidget(self.lbl_eta)
        prog_row.addSpacing(8)
        prog_row.addWidget(self.lbl_warn)
        lay.addLayout(prog_row)

        # preview dock
        self.preview = PreviewPlayer(get_json_callable=lambda: self.doc,
                                     get_settings_callable=lambda: self._settings,
                                     parent=self)
        dock = QtWidgets.QDockWidget("Preview", self); dock.setObjectName("dock_preview")
        dock.setWidget(self.preview); self.addDockWidget(QtCore.Qt.RightDockWidgetArea, dock)
        self.preview.frameShown.connect(lambda cur, tot: self._recompute_progress_eta(self.doc))

        # Debug dock (persistent log)
        self.debug_dock = QtWidgets.QDockWidget("Debug Log", self); self.debug_dock.setObjectName("dock_debug")
        dbg_widget = QtWidgets.QWidget(); dbg_layout = QtWidgets.QVBoxLayout(dbg_widget)
        ctl = QtWidgets.QHBoxLayout()
        self.chk_pin = QtWidgets.QCheckBox("Pin scroll"); self.chk_pin.setChecked(True)
        self.btn_clear_dbg = QtWidgets.QPushButton("Clear")
        ctl.addWidget(self.chk_pin); ctl.addStretch(1); ctl.addWidget(self.btn_clear_dbg)
        dbg_layout.addLayout(ctl)
        self.debug_view = QtWidgets.QTextEdit(); self.debug_view.setReadOnly(True)
        self.debug_view.setLineWrapMode(QtWidgets.QTextEdit.NoWrap)
        self.debug_view.setStyleSheet("QTextEdit { font-family: Consolas, monospace; }")
        dbg_layout.addWidget(self.debug_view, 1)
        self.debug_dock.setWidget(dbg_widget)
        self.addDockWidget(QtCore.Qt.BottomDockWidgetArea, self.debug_dock)
        self.btn_clear_dbg.clicked.connect(lambda: self.debug_view.clear())
        self._last_event_count = 0
    def _debug(self, msg:str):
        from datetime import datetime as _dt
        ts = _dt.now().strftime('%Y-%m-%d %H:%M:%S')
        try:
            self.lbl_status.setText(f"{ts}  {msg}")
            self.debug_view.append(f"{ts}  {msg}")
            if self.chk_pin.isChecked():
                c = self.debug_view.textCursor(); c.movePosition(c.End); self.debug_view.setTextCursor(c)
        except Exception:
            pass

        # tick timer
        self.timer = QtCore.QTimer(self); self.timer.timeout.connect(self._tick)
        self.timer.start(1500); self._tick()

    # ---------- settings helpers ----------
    def _open_settings(self):
        dlg = SettingsDialog(self._settings, parent=self)
        dlg.exec()

    def apply_settings(self, new_settings: dict):
        self._settings.update(new_settings or {})
        # persist to QSettings
        qs = QtCore.QSettings(self.ORG, self.APP)
        for k, v in self._settings.items():
            qs.setValue(k, v)
        qs.sync()
        # apply live
        if self._settings.get("json_path"):
            self.json_path = self._settings["json_path"]
            self.path_edit.setText(self.json_path)
        self.preview._refresh_sequence()
        self._recompute_progress_eta(self.doc)

    def _load_qsettings(self):
        qs = QtCore.QSettings(self.ORG, self.APP)
        for k in list(self._settings.keys()):
            val = qs.value(k, None)
            if val is not None:
                # QSettings returns strings; cast where needed
                if k in ("scan_interval_s","viewer_fps","stall_mult"):
                    try: self._settings[k] = float(val)
                    except Exception: pass
                elif k in ("eta_window_frames","stall_extra_s","stall_min_s"):
                    try: self._settings[k] = int(val)
                    except Exception: pass
                elif k in ("stall_enable",):
                    self._settings[k] = (str(val).lower() != "false")
                else:
                    self._settings[k] = val
                    
    # file ops
    def _browse_json(self):
        p = QtWidgets.QFileDialog.getOpenFileName(self, "Choose JSON", os.path.dirname(self.path_edit.text().strip()) or self.watch_dir,
                                                  "JSON (*.json);;All (*.*)")[0]
        if p:
            self.path_edit.setText(p); self.json_path = p
            self._settings["json_path"] = p; self.apply_settings(self._settings)

    def _open_watch_folder(self):
        d = os.path.dirname(self.path_edit.text().strip()) or self.watch_dir
        if sys.platform.startswith("win"): os.startfile(d)
        elif sys.platform == "darwin": os.system(f'open "{d}"')
        else: os.system(f'xdg-open "{d}"')

    def _open_json(self):
        p = self.path_edit.text().strip()
        if os.path.isfile(p):
            if sys.platform.startswith("win"): os.startfile(p)
            elif sys.platform == "darwin": os.system(f'open "{p}"')
            else: os.system(f'xdg-open "{p}"')


    def _test_access(self):
        # Try to list files from (override > output_path dir > hint)
        doc = self.doc or {}
        override = self._settings.get("render_folder_override","") or ""
        src_dir = override or (os.path.dirname((doc.get("output_path") or "").strip()) or "")
        if not src_dir:
            src_dir = (doc.get("guessed_folder","") or doc.get("file","") or os.path.dirname(self.path_edit.text().strip()))
        try:
            if src_dir and os.path.isdir(src_dir):
                names = [e.name for i, e in enumerate(os.scandir(src_dir)) if i < 50]
                self._append_event_line(f"TEST ACCESS ok: {src_dir} -> {len(names)} items (showing up to 50)")
                # dump first few names
                for nm in names[:10]:
                    self._append_event_line(f"  - {nm}")
            else:
                self._append_event_line(f"TEST ACCESS fail: not a dir -> {src_dir}")
        except Exception as e:
            self._append_event_line(f"TEST ACCESS error: {e}")

    def _open_render_folder(self):
        """Open the best-known render folder (watch_dir > output_path dir > guessed_folder > HIP dir)."""
        import os, sys, subprocess
        try:
            doc = self.doc if isinstance(self.doc, dict) else {}

            def _dir_of(p: str) -> str:
                if not p:
                    return ""
                p = p.strip().strip('"')
                # if it's a file (or looks like one), use its parent folder
                _, ext = os.path.splitext(p)
                if os.path.isfile(p) or ext.lower() in (".exr",".dpx",".tif",".tiff",".png",".jpg",".jpeg",".bmp"):
                    p = os.path.dirname(p)
                return p

            # 1) prefer the active watch_dir (what the preview is using)
            out_dir = getattr(self, "watch_dir", "") or ""

            # 2) then the folder of output_path
            if not out_dir:
                out_dir = _dir_of(doc.get("output_path", ""))

            # 3) then guessed_folder
            if not out_dir:
                out_dir = (doc.get("guessed_folder") or "").strip()

            # 4) then HIP’s folder
            if not out_dir and doc.get("hip"):
                out_dir = os.path.dirname(doc["hip"])

            # 5) finally JSON file’s folder hint
            if not out_dir and doc.get("_json_path_hint"):
                out_dir = os.path.dirname(doc["_json_path_hint"])

            # Walk up until we hit an existing dir (in case the file subfolder doesn’t exist yet)
            cur = out_dir
            while cur and not os.path.isdir(cur):
                parent = os.path.dirname(cur)
                if parent == cur:
                    cur = ""
                    break
                cur = parent
            out_dir = cur

            if not out_dir:
                try: self._append_debug("Open Render Folder: no valid directory to open")
                except Exception: pass
                from PySide2 import QtWidgets
                QtWidgets.QMessageBox.information(
                    self, "Open Render Folder",
                    "Could not find a valid folder to open.\n"
                    "Check output_path / guessed_folder in the JSON."
                )
                return

            # Open in OS file manager
            if sys.platform.startswith("win"):
                os.startfile(out_dir)                      # Windows
            elif sys.platform == "darwin":
                subprocess.Popen(["open", out_dir])        # macOS
            else:
                subprocess.Popen(["xdg-open", out_dir])    # Linux

            try: self._append_debug(f"Opened render folder: {out_dir}")
            except Exception: pass

        except Exception as e:
            try: self._append_debug(f"Open Render Folder error: {e}")
            except Exception: pass
            try:
                from PySide2 import QtWidgets
                QtWidgets.QMessageBox.warning(self, "Open Render Folder", f"Error: {e}")
            except Exception:
                pass

    def _recompute_progress_eta(self, doc: dict):
        try:
            events = doc.get('events') or []

            # ---- frame range / total ----
            if isinstance(doc.get('frames'), dict):
                s = int(doc['frames'].get('start') or doc.get('start_frame') or 1)
                e = int(doc['frames'].get('end')   or doc.get('end_frame')   or s or 1)
            else:
                s = int(doc.get('start_frame') or doc.get('start') or 1)
                e = int(doc.get('end_frame')   or doc.get('end')   or s or 1)
            total = max(0, e - s + 1)

            # ---- collect DONE frames (with timestamps) ----
            import re, datetime, os
            rx = re.compile(r'DONE\s+(\d+)', re.IGNORECASE)
            frames_time = {}
            for ev in events:
                m = rx.search(str(ev.get('msg', '')))
                if not m: 
                    continue
                f = int(m.group(1))
                if f < s or f > e:
                    continue
                ts = ev.get('ts') or ev.get('time')
                t = None
                try:
                    if isinstance(ts, str):
                        t = datetime.datetime.fromisoformat(ts.replace('Z', '').replace('/', '-'))
                    elif isinstance(ts, (int, float)):
                        t = datetime.datetime.fromtimestamp(ts)
                except Exception:
                    t = None
                frames_time[f] = t

            done = len(frames_time)
            pct = max(0, min(100, int((done / total) * 100))) if total else 0

            # ---- progress bar (use self.pb) ----
            if hasattr(self, 'pb') and self.pb is not None:
                # make sure it's determinate (Qt shows "busy" if max==0)
                try:
                    # setRange is cheap; calling every tick is fine
                    self.pb.setRange(0, 100)
                except Exception:
                    pass
                self.pb.setValue(pct)

            if hasattr(self, 'lbl_pct'):
                self.lbl_pct.setText(f"{pct}%")

            # ---- ETA (median of last N frame times) ----
            eta_text = '—'
            if done >= 2:
                seq = sorted((f, t) for f, t in frames_time.items() if t is not None)
                deltas = []
                for (f0, t0), (f1, t1) in zip(seq[:-1], seq[1:]):
                    df = f1 - f0
                    dt = (t1 - t0).total_seconds() if t0 and t1 else 0
                    if df > 0 and dt > 0:
                        deltas.append(dt / df)
                if deltas:
                    N = int(self._settings.get('eta_window_frames', 8)) if hasattr(self, '_settings') else 8
                    window = sorted(deltas[-max(2, N - 1):])
                    mid = len(window) // 2
                    sec_per = window[mid] if len(window) % 2 == 1 else (window[mid - 1] + window[mid]) / 2.0
                    remaining = max(0, total - done)
                    secs = int(remaining * sec_per)
                    h = secs // 3600
                    m = (secs % 3600) // 60
                    s_rem = secs % 60
                    eta_text = f"{h}h {m:02d}m" if h > 0 else (f"{m}m {s_rem:02d}s" if m > 0 else f"{s_rem}s")
                else:
                    eta_text = 'now' if (done >= total and total > 0) else '—'
            else:
                eta_text = '—' if done < total else 'now'

            if hasattr(self, 'lbl_eta'):
                self.lbl_eta.setText(f"ETA: {eta_text}")

            # ---- Auto-pick watch folder from JSON (output_path > guessed_folder > HIP > JSON hint) ----
            out_dir = ""
            hint = ""

            op = (doc or {}).get("output_path", "") or ""
            if op:
                try:
                    out_dir = os.path.dirname(op)
                except Exception:
                    out_dir = ""

            hint = (doc or {}).get("guessed_folder", "") or ""
            if not hint:
                hip = (doc or {}).get("hip", "") or ""
                if hip:
                    hint = os.path.dirname(hip)
            if not hint:
                jhint = (doc or {}).get("_json_path_hint", "") or ""
                if jhint:
                    hint = os.path.dirname(jhint)

            for cand in (out_dir, hint):
                if cand and os.path.isdir(cand):
                    if getattr(self, "watch_dir", "") != cand:
                        self.watch_dir = cand
                        self._append_debug(f"SCANNER: auto-set watch_dir → '{self.watch_dir}'")
                    break

        except Exception as e:
            try:
                self._append_debug(f"ETA/Progress update error: {e}")
            except Exception:
                pass

    def _append_event_line(self, msg:str):
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        r = self.events.rowCount()
        self.events.insertRow(r)
        self.events.setItem(r,0,QtWidgets.QTableWidgetItem(ts))
        self.events.setItem(r,1,QtWidgets.QTableWidgetItem(msg))

    def _safe_read_json(self, p):
        try:
            with open(p, "r", encoding="utf-8") as f: return json.load(f)
        except Exception: return None

    # ------- helpers to parse events -------
    @staticmethod
    def _collect_done_pairs(doc):
        """Return list of (frame_number, datetime) for DONE events, sorted by time."""
        evs = (doc.get("events") or [])
        pairs = []
        for eobj in evs:
            msg = str(eobj.get("msg",""))
            if "DONE" in msg:
                m = re.search(r'\\bDONE\\s+(\\d+)\\b', msg)
                if not m: continue
                fnum = int(m.group(1))
                ts = eobj.get("ts","") or eobj.get("time","")
                t = _parse_dt(ts)
                if t: pairs.append((fnum, t))
        pairs.sort(key=lambda x: x[1])
        return pairs

    @staticmethod
    def _collect_start_times(doc):
        """Map frame_number -> datetime for START events if present."""
        evs = (doc.get("events") or [])
        starts = {}
        for eobj in evs:
            msg = str(eobj.get("msg",""))
            if "START" in msg:
                m = re.search(r'\\bSTART\\s+(\\d+)\\b', msg)
                if not m: continue
                fnum = int(m.group(1))
                ts = eobj.get("ts","") or eobj.get("time","")
                t = _parse_dt(ts)
                if t: starts[fnum] = t
        return starts

    def _spf_from_pairs(self, pairs):
        """Return a robust seconds-per-frame using consecutive DONE deltas (median)."""
        if len(pairs) < 2: return None
        # sort by time to be safe
        pairs = sorted(pairs, key=lambda x: x[1])
        deltas = []
        for (f0, t0), (f1, t1) in zip(pairs[:-1], pairs[1:]):
            df = (f1 - f0)
            dt = (t1 - t0).total_seconds()
            if df <= 0 or dt <= 0: continue
            deltas.append(dt / df)
        if not deltas: return None
        # Use last N but compute median for robustness
        N = int(self._settings.get('eta_window_frames', 8))
        sub = deltas[-max(2, N-1):]
        sub = sorted(sub)
        mid = len(sub) // 2
        return sub[mid] if len(sub) % 2 == 1 else (sub[mid-1] + sub[mid]) / 2.0

    def _avg_seconds_per_frame_from_done(self, pairs) -> float | None:
        """Compute moving average seconds per frame from the last 'window' DONE pairs."""
        window = int(self._settings.get("eta_window_frames", 8))
        if len(pairs) < 2: return None
        window = max(2, window)
        pairs = pairs[-window:]
        dt = (pairs[-1][1] - pairs[0][1]).total_seconds()
        df = (pairs[-1][0] - pairs[0][0])
        if df <= 0 or dt <= 0: return None
        return dt / float(df)

    # progress + ETA using start/end frames
    def _update_progress_from_doc(self):
        doc = self.doc or {}

        # Prefer explicit range from JSON
        s, e = _range_from_json(doc)

        # Fallback: infer from filenames seen by preview
        if s is None or e is None:
            if self.preview._frame_nums:
                s = min(self.preview._frame_nums) if s is None else s
                e = max(self.preview._frame_nums) if e is None else e
            else:
                s = s if s is not None else 1
                e = e if e is not None else s

        s = int(s); e = int(e)
        total = max(0, e - s + 1)

        frames = doc.get("frames") or {}
        done_list = frames.get("done") or []

        max_done = max((int(x) for x in done_list), default=None)
        if max_done is None:
            for eobj in (doc.get("events") or []):
                m = re.search(r'\\bDONE\\s+(\\d+)\\b', str(eobj.get("msg","")))
                if m:
                    v = int(m.group(1))
                    max_done = v if (max_done is None or v > max_done) else max_done
        if max_done is None and self.preview._frame_nums:
            max_done = max(self.preview._frame_nums)

        if max_done is None:
            done_count = len(self.preview._frame_nums)
        else:
            done_count = max(0, min(total, max_done - s + 1))

        percent = 0.0 if total <= 0 else min(1.0, done_count / float(total))
        self.pb.setValue(int(percent * 1000))

        eta_txt = self._eta_from_events(doc, s, e, max_done, total, done_count)
        self.lbl_eta.setText(f"ETA: {eta_txt}")

        self._update_stall_warning(doc, s, e, max_done)

    def _eta_from_events(self, doc, s, e, max_done, total, done_count):
        if total <= 0 or done_count <= 0:
            return "—"
        pairs = self._collect_done_pairs(doc)
        spf = self._avg_seconds_per_frame_from_done(pairs)
        if spf is None:
            spf = self._spf_from_pairs(pairs)
        if max_done is None:
            return "—"
        remaining = max(0, e - max_done)
        if remaining <= 0:
            return "now"
        if spf is None:
            return "—"
        return _format_eta(remaining * spf)

    # --------- stall / possible-error detection ---------
    def _update_stall_warning(self, doc, s, e, max_done):
        if not bool(self._settings.get("stall_enable", True)):
            self.lbl_warn.setText("")
            self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")
            return

        pairs = self._collect_done_pairs(doc)
        spf = self._avg_seconds_per_frame_from_done(pairs)
        if spf is None:
            spf = self._spf_from_pairs(pairs)
        if spf is None or max_done is None:
            self.lbl_warn.setText("")
            self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")
            return

        target = max_done + 1 if max_done is not None else None
        if target is None or target > e:
            self.lbl_warn.setText("")
            self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")
            return

        starts = self._collect_start_times(doc)
        start_ts = starts.get(target, None)
        if start_ts is None and pairs:
            start_ts = pairs[-1][1]

        if start_ts is None:
            self.lbl_warn.setText("")
            self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")
            return

        elapsed = (datetime.now() - start_ts).total_seconds()

        mult = float(self._settings.get("stall_mult", 2.5))
        extra = int(self._settings.get("stall_extra_s", 15))
        min_s = int(self._settings.get("stall_min_s", 30))
        threshold = max(min_s, spf * mult, spf + extra)

        if elapsed > threshold:
            self.lbl_warn.setText(f"⚠ Possible error: frame {target} running {int(elapsed)}s (> {int(threshold)}s)")
            self.lbl_warn.setStyleSheet("QLabel { color: #d22; font-weight: 700; }")
        else:
            self.lbl_warn.setText("")
            self.lbl_warn.setStyleSheet("QLabel { color: #888; font-weight: 600; }")

    # tick
    def _tick(self):
        p = self.path_edit.text().strip()
        doc = self._safe_read_json(p)
        if not doc: return
        self.doc = doc
        self.lbl_hip.setText(doc.get("hip","—"))
        self.lbl_rop.setText(doc.get("rop","—"))
        self.lbl_fps.setText(str(doc.get("fps","—")))
        evs = (doc.get("events") or [])
        # Append only new events since last tick
        new_evs = evs[self._last_event_count:]
        for eobj in new_evs:
            t = str(eobj.get("ts","") or eobj.get("time",""))
            m = str(eobj.get("msg",""))
            r = self.events.rowCount()
            self.events.insertRow(r)
            self.events.setItem(r,0,QtWidgets.QTableWidgetItem(t))
            self.events.setItem(r,1,QtWidgets.QTableWidgetItem(m))
        self._last_event_count = len(evs)
        self._recompute_progress_eta(doc)


# ---------- main ----------
def main():
    import argparse
    ap = argparse.ArgumentParser(description="Karma Progress HUD")
    ap.add_argument("-j", "--json", default=r"D:\\karma_progress\\local.json",
                    help="Path to the job JSON to watch (default D:\\\\karma_progress\\\\local.json)")
    ap.add_argument("--watch-dir", default=None, help="Optional watch directory")
    args = ap.parse_args()

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    hud = KarmaHUD(watch_dir=args.watch_dir or os.path.dirname(args.json))
    # seed settings json path from CLI (does not overwrite stored setting unless different)
    if hud._settings.get("json_path","") != args.json:
        hud._settings["json_path"] = os.path.abspath(args.json)
        hud.apply_settings(hud._settings)
    hud.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
