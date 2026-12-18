"""Tool schemas and dispatch for the macOS CUA client.

Desktop GUI tools use CoreGraphics events through ctypes (no third-party
dependency) and therefore require macOS Accessibility permission; screenshots
use `screencapture` / Pillow and require Screen Recording permission.
"""

import ctypes
import json
import os
import subprocess
import threading
import time

from PIL import Image, ImageGrab

from .sandbox import SandboxError


# --------------------------------------------------------------------------
# CoreGraphics bindings (mouse / keyboard / display)
# --------------------------------------------------------------------------
class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("w", ctypes.c_double), ("h", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


_cg = None
_cf = None
_cg_load_error = ""
try:
    _cg = ctypes.CDLL(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    )
    _cf = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )

    _cg.CGMainDisplayID.restype = ctypes.c_uint32
    _cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    _cg.CGDisplayBounds.restype = _CGRect
    _cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    _cg.CGEventCreate.restype = ctypes.c_void_p
    _cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    _cg.CGEventGetLocation.restype = _CGPoint
    _cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        _CGPoint,
        ctypes.c_uint32,
    ]
    _cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    _cg.CGEventCreateKeyboardEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_bool,
    ]
    _cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    _cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    _cg.CGEventPost.restype = None
    _cg.CGEventSetIntegerValueField.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int64,
    ]
    _cg.CGEventSetIntegerValueField.restype = None
    _cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    _cg.CGEventSetFlags.restype = None
    _cg.CGEventSetLocation.argtypes = [ctypes.c_void_p, _CGPoint]
    _cg.CGEventSetLocation.restype = None
    _cg.CGEventCreateScrollWheelEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_int32,
    ]
    _cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
    _cg.CGWarpMouseCursorPosition.argtypes = [_CGPoint]
    _cg.CGWarpMouseCursorPosition.restype = ctypes.c_int32
    _cg.CGAssociateMouseAndMouseCursorPosition.argtypes = [ctypes.c_bool]
    _cg.CGAssociateMouseAndMouseCursorPosition.restype = ctypes.c_int32
    _cf.CFRelease.argtypes = [ctypes.c_void_p]
    _cf.CFRelease.restype = None
except Exception as _e:  # pragma: no cover - only on non-macOS environments
    _cg_load_error = str(_e)


def _require_cg():
    if _cg is None:
        raise RuntimeError(f"CoreGraphics 不可用：{_cg_load_error}")


_K_CG_HID_EVENT_TAP = 0
_EV_MOUSE_MOVED = 5
_EV_LEFT_DOWN = 1
_EV_LEFT_UP = 2
_EV_RIGHT_DOWN = 3
_EV_RIGHT_UP = 4
_EV_LEFT_DRAGGED = 6
_EV_RIGHT_DRAGGED = 7
_EV_OTHER_DOWN = 25
_EV_OTHER_UP = 26
_EV_OTHER_DRAGGED = 27

_MOUSE_BUTTONS = {
    "left": (0, _EV_LEFT_DOWN, _EV_LEFT_UP, _EV_LEFT_DRAGGED),
    "right": (1, _EV_RIGHT_DOWN, _EV_RIGHT_UP, _EV_RIGHT_DRAGGED),
    "middle": (2, _EV_OTHER_DOWN, _EV_OTHER_UP, _EV_OTHER_DRAGGED),
    "center": (2, _EV_OTHER_DOWN, _EV_OTHER_UP, _EV_OTHER_DRAGGED),
}
_CG_MOUSE_EVENT_CLICK_STATE = 1
_MOD_FLAGS = {
    "shift": 1 << 17,
    "ctrl": 1 << 18,
    "control": 1 << 18,
    "alt": 1 << 19,
    "option": 1 << 19,
    "opt": 1 << 19,
    "cmd": 1 << 20,
    "command": 1 << 20,
    "meta": 1 << 20,
}
_MOD_KEYS = {
    "cmd": 55,
    "command": 55,
    "meta": 55,
    "ctrl": 59,
    "control": 59,
    "alt": 58,
    "option": 58,
    "opt": 58,
    "shift": 56,
}
_MOD_CANON = {
    "cmd": "cmd",
    "command": "cmd",
    "meta": "cmd",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "shift": "shift",
}

_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8,
    "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33,
    "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50, " ": 49,
    "return": 36, "enter": 36, "tab": 48, "space": 49, "backspace": 51,
    "delete": 117, "del": 117, "forwarddelete": 117, "esc": 53, "escape": 53,
    "left": 123, "right": 124, "down": 125, "up": 126, "arrowleft": 123,
    "arrowright": 124, "arrowdown": 125, "arrowup": 126, "home": 115,
    "end": 119, "pageup": 116, "pagedown": 121, "insert": 114,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "capslock": 57, "caps_lock": 57, "minus": 27, "equal": 24,
    "comma": 43, "period": 47, "slash": 44, "semicolon": 41,
    "quote": 39, "backslash": 42, "backtick": 50,
}

_COORD_LOCK = threading.Lock()
_COORD = {"shot_w": 0, "shot_h": 0, "screen_w": 0, "screen_h": 0}


def _display_size():
    _require_cg()
    try:
        display = _cg.CGMainDisplayID()
        bounds = _cg.CGDisplayBounds(display)
        w, h = float(bounds.size.w), float(bounds.size.h)
        if w > 0 and h > 0:
            return int(round(w)), int(round(h))
    except Exception:
        pass
    raise RuntimeError("无法获取主屏幕尺寸")


def _current_mouse():
    _require_cg()
    ev = _cg.CGEventCreate(None)
    if not ev:
        return _CGPoint(0, 0)
    try:
        pt = _cg.CGEventGetLocation(ev)
        return pt
    finally:
        _cf.CFRelease(ev)


def _coord_space():
    with _COORD_LOCK:
        sw = _COORD["shot_w"] or _COORD["screen_w"] or 0
        sh = _COORD["shot_h"] or _COORD["screen_h"] or 0
        rw = _COORD["screen_w"] or sw
        rh = _COORD["screen_h"] or sh
    if not sw or not sh:
        sw, sh = _display_size()
        rw, rh = sw, sh
    return float(sw), float(sh), float(rw), float(rh)


def _scale_point(x, y):
    sw, sh, rw, rh = _coord_space()
    try:
        x = float(x)
        y = float(y)
    except Exception:
        raise ValueError("坐标必须是数字")
    if x < 0 or y < 0 or x >= sw or y >= sh:
        raise ValueError(
            f"坐标超出屏幕范围 ({x:g}, {y:g})，屏幕尺寸 {int(sw)}x{int(sh)}"
        )
    return _CGPoint(x * rw / sw, y * rh / sh)


def _post_mouse(ev_type, pt, button=0, click_state=None):
    ev = _cg.CGEventCreateMouseEvent(None, ev_type, pt, button)
    if not ev:
        raise RuntimeError("创建鼠标事件失败")
    try:
        if click_state is not None:
            _cg.CGEventSetIntegerValueField(
                ev, _CG_MOUSE_EVENT_CLICK_STATE, int(click_state)
            )
        _cg.CGEventPost(_K_CG_HID_EVENT_TAP, ev)
    finally:
        _cf.CFRelease(ev)


def _post_key(keycode, down, flags=0):
    ev = _cg.CGEventCreateKeyboardEvent(None, int(keycode), bool(down))
    if not ev:
        raise RuntimeError("创建键盘事件失败")
    try:
        if flags:
            _cg.CGEventSetFlags(ev, int(flags))
        _cg.CGEventPost(_K_CG_HID_EVENT_TAP, ev)
    finally:
        _cf.CFRelease(ev)


def _interp_move(x1, y1, x2, y2, duration, ev_type=None, button=0):
    try:
        duration = max(0.0, min(5.0, float(duration)))
    except Exception:
        duration = 0.2
    steps = max(1, int(duration / 0.02))
    for i in range(1, steps + 1):
        t = i / steps
        x = x1 + (x2 - x1) * t
        y = y1 + (y2 - y1) * t
        pt = _CGPoint(x, y)
        if ev_type is None:
            _post_mouse(_EV_MOUSE_MOVED, pt)
        else:
            _post_mouse(ev_type, pt, button=button)
        time.sleep(duration / steps if steps else 0)


# --------------------------------------------------------------------------
# Tool result helpers
# --------------------------------------------------------------------------
def _ok(result):
    return {"ok": True, "result": result}


def _err(message):
    return {"ok": False, "error": str(message)}


def _require_gui(allow_gui):
    if not allow_gui:
        raise SandboxError("GUI 工具未启用（请在客户端勾选“允许 GUI 工具”）")


def grab_screenshot(sandbox):
    """Capture the main display, normalise to the coordinate space, return (abs, rel)."""
    shots_dir = os.path.join(sandbox.root, "screenshots")
    os.makedirs(shots_dir, exist_ok=True)
    now = time.time()
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
    millis = int((now - int(now)) * 1000)
    filename = f"shot_{stamp}_{millis:03d}.png"
    abs_path = os.path.join(shots_dir, filename)
    rel_path = os.path.join("screenshots", filename)

    ok_capture = False
    try:
        proc = subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-t", "png", abs_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        ok_capture = proc.returncode == 0 and os.path.isfile(abs_path) and os.path.getsize(abs_path) > 0
    except Exception:
        ok_capture = False
    img = None
    if ok_capture:
        try:
            img = Image.open(abs_path)
            img.load()
        except Exception:
            img = None
    if img is None:
        img = ImageGrab.grab()
    if img.mode != "RGB":
        img = img.convert("RGB")

    screen_w, screen_h = _display_size()
    # Keep screenshots at the logical screen size, capped at 1600 px on the long
    # side, so model-visible pixel coordinates are deterministic and mappable
    # back to CoreGraphics point coordinates.
    max_side = 1600.0
    scale = min(1.0, max_side / max(screen_w, screen_h))
    target = (max(1, int(round(screen_w * scale))), max(1, int(round(screen_h * scale))))
    if img.size != target:
        resample = getattr(Image, "Resampling", Image).LANCZOS
        img = img.resize(target, resample)
    img.save(abs_path, format="PNG")
    with _COORD_LOCK:
        _COORD.update(
            shot_w=target[0], shot_h=target[1], screen_w=screen_w, screen_h=screen_h
        )
    return abs_path, rel_path


# --------------------------------------------------------------------------
# AppleScript helpers (window management)
# --------------------------------------------------------------------------
_LIST_WINDOWS_SCRIPT = r'''
tell application "System Events"
    set out to {}
    repeat with p in (every application process whose visible is true)
        set pname to name of p
        try
            set ws to every window of p
            if (count of ws) is 0 then
                set end of out to pname
            else
                repeat with w in ws
                    set wt to ""
                    try
                        set raw to name of w
                        if raw is not missing value then set wt to raw as text
                    end try
                    set end of out to (pname as text) & " | " & wt
                end repeat
            end if
        on error
            set end of out to pname
        end try
    end repeat
    set AppleScript's text item delimiters to linefeed
    return out as text
end tell
'''

_ACTIVATE_WINDOW_SCRIPT = r'''
on run argv
    set target to item 1 of argv
    tell application "System Events"
        set procs to (every application process whose visible is true)
        repeat with p in procs
            set pname to name of p
            if pname is target then
                set frontmost of p to true
                return "activated"
            end if
        end repeat
        repeat with p in procs
            set pname to name of p
            try
                repeat with w in (every window of p)
                    set wt to ""
                    try
                        set raw to name of w
                        if raw is not missing value then set wt to raw as text
                    end try
                    if wt contains target or pname contains target then
                        set frontmost of p to true
                        try
                            perform action "AXRaise" of w
                        end try
                        return "activated"
                    end if
                end repeat
            end try
        end repeat
    end tell
    error "未找到窗口: " & target
end run
'''


def _osascript(script, args=None, timeout=10):
    cmd = ["/usr/bin/osascript", "-e", script]
    if args:
        cmd.append("--")
        cmd.extend(str(a) for a in args)
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def list_windows():
    rc, out, err = _osascript(_LIST_WINDOWS_SCRIPT, timeout=10)
    if rc != 0:
        raise RuntimeError(err or "列出窗口失败（请检查辅助功能权限）")
    items = [line.strip() for line in out.splitlines() if line.strip()]
    return items[:50]


def activate_window(title):
    title = str(title or "").strip()
    if not title:
        raise ValueError("title 不能为空")
    rc, out, err = _osascript(_ACTIVATE_WINDOW_SCRIPT, args=[title], timeout=10)
    if rc != 0:
        if "未找到窗口" in err:
            raise RuntimeError(f"未找到窗口: {title}")
        raise RuntimeError(err or f"无法激活窗口: {title}")
    return {"activated": title}


def _pbpaste():
    proc = subprocess.run(
        ["/usr/bin/pbpaste"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5
    )
    return (proc.stdout or b"").decode("utf-8", errors="replace")


def _pbcopy(text):
    proc = subprocess.run(
        ["/usr/bin/pbcopy"],
        input=str(text).encode("utf-8"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=5,
    )
    if proc.returncode != 0:
        raise RuntimeError("写入剪贴板失败")


def _normalize_key(key):
    k = str(key).strip().lower()
    aliases = {
        "cmd": "cmd", "command": "cmd", "meta": "cmd", "super": "cmd",
        "ctrl": "ctrl", "control": "ctrl",
        "alt": "alt", "option": "alt", "opt": "alt",
        "shift": "shift",
        "return": "enter", "esc": "escape", "esc.": "escape",
        "del": "delete", "backspace": "backspace",
        "space": "space", "spacebar": "space",
    }
    if k in _MOD_CANON:
        return _MOD_CANON[k]
    if k in aliases:
        k = aliases[k]
    if k in _KEYCODES:
        return k
    raise ValueError(f"未知按键: {key}")


def _press_keycode(k, flags=0):
    code = _MOD_KEYS[k] if k in _MOD_KEYS else _KEYCODES[k]
    _post_key(code, True, flags)
    time.sleep(0.02)
    _post_key(code, False, flags)


def _hotkey(keys):
    if isinstance(keys, str):
        parts = [p for p in keys.replace(" ", "+").split("+") if p]
    else:
        parts = [str(p) for p in (keys or [])]
    if not parts:
        raise ValueError("keys 不能为空")
    norm = [_normalize_key(p) for p in parts]
    mods = []
    main_keys = []
    for k in norm:
        if k in _MOD_CANON.values():
            if k not in mods:
                mods.append(k)
        else:
            main_keys.append(k)
    flags = 0
    for m in mods:
        flags |= _MOD_FLAGS[m]
    # Press modifiers down.
    for m in mods:
        _post_key(_MOD_KEYS[m], True, flags)
        time.sleep(0.01)
    try:
        if not main_keys:
            time.sleep(0.03)
        else:
            for i, k in enumerate(main_keys):
                _press_keycode(k, flags)
                if i < len(main_keys) - 1:
                    time.sleep(0.03)
    finally:
        for m in reversed(mods):
            _post_key(_MOD_KEYS[m], False, 0)
            time.sleep(0.01)
    return {"hotkey": "+".join(norm)}


# --------------------------------------------------------------------------
# Tool dispatch
# --------------------------------------------------------------------------
def dispatch(name, args, sandbox, allow_gui, stop_event):
    args = args if isinstance(args, dict) else {}
    try:
        if name == "run_shell":
            command = str(args.get("command") or "")
            if not command.strip():
                return _err("command 不能为空")
            timeout = args.get("timeout", 60)
            res = sandbox.run_shell(command, timeout=timeout, stop_event=stop_event)
            return _ok(res)

        if name == "list_dir":
            return _ok(sandbox.list_dir(args.get("path", ".")))
        if name == "read_file":
            return _ok(
                sandbox.read_file(
                    args.get("path", "."), max_chars=args.get("max_chars", 20000)
                )
            )
        if name == "write_file":
            rel = sandbox.write_file(
                args.get("path", "."),
                args.get("content", ""),
                append=bool(args.get("append", False)),
            )
            return _ok({"path": rel, "written_chars": len(str(args.get("content", "")))})
        if name == "make_dir":
            return _ok({"path": sandbox.make_dir(args.get("path", "."))})
        if name == "delete_path":
            return _ok({"path": sandbox.delete_path(args.get("path", "."))})

        if name == "screenshot":
            _require_gui(allow_gui)
            abs_path, rel_path = grab_screenshot(sandbox)
            with Image.open(abs_path) as im:
                w, h = im.size
            return _ok({"path": rel_path, "width": w, "height": h})

        if name == "click":
            _require_gui(allow_gui)
            _require_cg()
            x, y = args.get("x"), args.get("y")
            if x is None or y is None:
                raise ValueError("click 需要 x 和 y")
            button = str(args.get("button") or "left").strip().lower()
            if button not in _MOUSE_BUTTONS:
                raise ValueError(f"不支持的鼠标按键: {button}")
            double = bool(args.get("double", False))
            bcode, down_t, up_t, _drag_t = _MOUSE_BUTTONS[button]
            pt = _scale_point(x, y)
            _post_mouse(_EV_MOUSE_MOVED, pt)
            time.sleep(0.03)
            clicks = 2 if double else 1
            for i in range(clicks):
                state = i + 1
                _post_mouse(down_t, pt, button=bcode, click_state=state)
                time.sleep(0.02)
                _post_mouse(up_t, pt, button=bcode, click_state=state)
                if i < clicks - 1:
                    time.sleep(0.08)
            return _ok(
                {
                    "clicked": [x, y],
                    "button": button,
                    "clicks": clicks,
                }
            )

        if name == "move_mouse":
            _require_gui(allow_gui)
            _require_cg()
            x, y = args.get("x"), args.get("y")
            if x is None or y is None:
                raise ValueError("move_mouse 需要 x 和 y")
            start = _current_mouse()
            target = _scale_point(x, y)
            _interp_move(start.x, start.y, target.x, target.y, args.get("duration", 0.2))
            return _ok({"moved_to": [x, y]})

        if name == "drag":
            _require_gui(allow_gui)
            _require_cg()
            for k in ("x1", "y1", "x2", "y2"):
                if args.get(k) is None:
                    raise ValueError(f"drag 需要 {k}")
            button = str(args.get("button") or "left").strip().lower()
            if button not in _MOUSE_BUTTONS:
                raise ValueError(f"不支持的鼠标按键: {button}")
            bcode, down_t, up_t, drag_t = _MOUSE_BUTTONS[button]
            p1 = _scale_point(args.get("x1"), args.get("y1"))
            p2 = _scale_point(args.get("x2"), args.get("y2"))
            duration = args.get("duration", 0.5)
            _post_mouse(_EV_MOUSE_MOVED, p1)
            time.sleep(0.05)
            _post_mouse(down_t, p1, button=bcode)
            time.sleep(0.05)
            try:
                _interp_move(p1.x, p1.y, p2.x, p2.y, duration, ev_type=drag_t, button=bcode)
            finally:
                _post_mouse(up_t, p2, button=bcode)
            return _ok(
                {
                    "dragged": [[args.get("x1"), args.get("y1")], [args.get("x2"), args.get("y2")]],
                    "button": button,
                }
            )

        if name == "type_text":
            _require_gui(allow_gui)
            _require_cg()
            text = str(args.get("text") or "")
            if not text:
                return _ok({"typed_chars": 0})
            _pbcopy(text)
            _hotkey(["command", "v"])
            time.sleep(0.05)
            return _ok({"typed_chars": len(text)})

        if name == "press_key":
            _require_gui(allow_gui)
            _require_cg()
            key = str(args.get("key") or "").strip()
            if not key:
                raise ValueError("key 不能为空")
            if "+" in key:
                res = _hotkey(key.split("+"))
                return _ok({"pressed": key, "hotkey": res["hotkey"]})
            k = _normalize_key(key)
            _press_keycode(k)
            return _ok({"pressed": key})

        if name == "hotkey":
            _require_gui(allow_gui)
            _require_cg()
            keys = args.get("keys")
            if not keys:
                raise ValueError("keys 不能为空")
            res = _hotkey(keys)
            return _ok(res)

        if name == "scroll":
            _require_gui(allow_gui)
            _require_cg()
            amount = int(round(float(args.get("amount", 0))))
            if amount == 0:
                return _ok({"scrolled": 0})
            ev = _cg.CGEventCreateScrollWheelEvent(None, 1, 1, int(amount))
            if not ev:
                raise RuntimeError("创建滚轮事件失败")
            try:
                _cg.CGEventSetLocation(ev, _current_mouse())
                _cg.CGEventPost(_K_CG_HID_EVENT_TAP, ev)
            finally:
                _cf.CFRelease(ev)
            return _ok({"scrolled": amount})

        if name == "open_app":
            target = str(args.get("target") or "").strip()
            if not target:
                raise ValueError("target 不能为空")
            if "://" in target or target.startswith(("mailto:", "tel:")):
                cmd = ["/usr/bin/open", target]
            else:
                resolved = None
                try:
                    cand = sandbox.resolve(target) if not os.path.isabs(target) else target
                    if os.path.exists(cand):
                        resolved = cand
                except Exception:
                    resolved = None
                cmd = ["/usr/bin/open", resolved] if resolved else ["/usr/bin/open", "-a", target]
            subprocess.Popen(
                cmd,
                cwd=sandbox.root,
                env=sandbox.env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return _ok({"launched": target})

        if name == "list_windows":
            _require_gui(allow_gui)
            return _ok({"windows": list_windows()})

        if name == "activate_window":
            _require_gui(allow_gui)
            return _ok(activate_window(args.get("title") or ""))

        if name == "clipboard_get":
            _require_gui(allow_gui)
            return _ok({"text": _pbpaste()[:5000]})

        if name == "clipboard_set":
            _require_gui(allow_gui)
            text = str(args.get("text") or "")
            _pbcopy(text)
            return _ok({"copied_chars": len(text)})

        if name == "wait":
            try:
                seconds = float(args.get("seconds", 1))
            except Exception:
                seconds = 1.0
            seconds = max(0.0, min(30.0, seconds))
            time.sleep(seconds)
            return _ok({"waited": seconds})

        if name == "screen_info":
            _require_cg()
            sw, sh, rw, rh = _coord_space()
            pos = _current_mouse()
            return _ok(
                {
                    "width": int(round(sw)),
                    "height": int(round(sh)),
                    "mouse_x": round(pos.x * sw / rw, 1),
                    "mouse_y": round(pos.y * sh / rh, 1),
                }
            )

        if name == "finished":
            return _ok({"answer": str(args.get("answer") or "")})

        return _err(f"未知工具: {name}")
    except SandboxError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")


# --------------------------------------------------------------------------
# OpenAI tool schemas
# --------------------------------------------------------------------------
def _schema(name, description, properties=None, required=None):
    params = {"type": "object", "properties": properties or {}}
    if required:
        params["required"] = list(required)
    return {"type": "function", "function": {"name": name, "description": description, "parameters": params}}


TOOL_SCHEMAS = [
    _schema(
        "run_shell",
        "在沙箱目录中用 zsh 执行命令，返回 exit_code / output / timed_out / elapsed 等。默认 60 秒超时，超时或停止时会终止整个进程组。",
        {
            "command": {"type": "string", "description": "要执行的 zsh 命令"},
            "timeout": {"type": "integer", "description": "超时秒数（1-300，默认 60）"},
        },
        ["command"],
    ),
    _schema(
        "list_dir",
        "列出沙箱内目录内容。",
        {"path": {"type": "string", "description": "目录相对路径，默认 '.'"}},
        [],
    ),
    _schema(
        "read_file",
        "读取沙箱内文本文件。",
        {
            "path": {"type": "string", "description": "文件相对路径"},
            "max_chars": {"type": "integer", "description": "最多读取字符数，默认 20000"},
        },
        ["path"],
    ),
    _schema(
        "write_file",
        "写入（或追加）沙箱内文本文件。",
        {
            "path": {"type": "string", "description": "文件相对路径"},
            "content": {"type": "string", "description": "写入内容"},
            "append": {"type": "boolean", "description": "是否追加，默认 false"},
        },
        ["path", "content"],
    ),
    _schema(
        "make_dir",
        "创建目录（可为多级）。",
        {"path": {"type": "string", "description": "目录相对路径"}},
        ["path"],
    ),
    _schema(
        "delete_path",
        "删除沙箱内的文件或目录（不允许删除沙箱根目录）。",
        {"path": {"type": "string", "description": "路径"}},
        ["path"],
    ),
    _schema("screenshot", "截取当前主屏幕并保存到沙箱 screenshots 目录，返回路径和宽高。", {}, []),
    _schema(
        "click",
        "在屏幕坐标 (x, y) 处点击鼠标（坐标为截图像素，原点左上角）。",
        {
            "x": {"type": "number"},
            "y": {"type": "number"},
            "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "按键，默认 left"},
            "double": {"type": "boolean", "description": "是否双击，默认 false"},
        },
        ["x", "y"],
    ),
    _schema("type_text", "在当前焦点位置输入文本（通过剪贴板粘贴）。", {"text": {"type": "string"}}, ["text"]),
    _schema(
        "press_key",
        "按下一个按键，如 enter、tab、esc、backspace、left、right、up、down、f5、a 或组合键 command+v。",
        {"key": {"type": "string"}},
        ["key"],
    ),
    _schema(
        "hotkey",
        "按下组合键，如 ['command','c'] 或 ['command','shift','t']。",
        {"keys": {"type": "array", "items": {"type": "string"}}},
        ["keys"],
    ),
    _schema(
        "scroll",
        "在当前鼠标位置滚动滚轮，正数向上、负数向下。",
        {"amount": {"type": "integer"}},
        ["amount"],
    ),
    _schema(
        "move_mouse",
        "把鼠标移动到 (x, y)。",
        {
            "x": {"type": "number"},
            "y": {"type": "number"},
            "duration": {"type": "number", "description": "移动时长秒，默认 0.2"},
        },
        ["x", "y"],
    ),
    _schema(
        "drag",
        "从 (x1, y1) 拖拽到 (x2, y2)。",
        {
            "x1": {"type": "number"},
            "y1": {"type": "number"},
            "x2": {"type": "number"},
            "y2": {"type": "number"},
            "duration": {"type": "number", "description": "默认 0.5"},
        },
        ["x1", "y1", "x2", "y2"],
    ),
    _schema(
        "open_app",
        "打开应用、文件或 URL，例如 'Safari'、'https://example.com' 或沙箱内文件路径。",
        {"target": {"type": "string"}},
        ["target"],
    ),
    _schema("list_windows", "列出当前桌面上的可见窗口（应用名与窗口标题）。", {}, []),
    _schema(
        "activate_window",
        "激活标题或应用名匹配的窗口。",
        {"title": {"type": "string"}},
        ["title"],
    ),
    _schema("clipboard_get", "读取剪贴板文本（最多 5000 字符）。", {}, []),
    _schema("clipboard_set", "把文本写入剪贴板。", {"text": {"type": "string"}}, ["text"]),
    _schema("wait", "等待若干秒（最多 30 秒）。", {"seconds": {"type": "number"}}, ["seconds"]),
    _schema("screen_info", "返回屏幕尺寸和当前鼠标位置信息。", {}, []),
    _schema("finished", "提交任务最终答案并结束任务。", {"answer": {"type": "string"}}, ["answer"]),
]

TOOL_NAMES = frozenset(s["function"]["name"] for s in TOOL_SCHEMAS)
GUI_TOOL_NAMES = frozenset(
    {
        "screenshot",
        "click",
        "type_text",
        "press_key",
        "hotkey",
        "scroll",
        "move_mouse",
        "drag",
        "open_app",
        "list_windows",
        "activate_window",
        "clipboard_get",
        "clipboard_set",
    }
)
