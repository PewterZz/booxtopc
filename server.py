"""
Boox Tab X to PC — Graphics Tablet Server

Screen : PC primary monitor → MJPEG → ADB USB tunnel → Tab X browser
Input  : Tab X Wacom digitizer → adb getevent → Python → Windows SendInput
         (completely bypasses the browser; works at the kernel input level)
"""

import io, os, re, subprocess, sys, time, ctypes, threading
from ctypes import Structure, Union, c_long, c_ulong, POINTER
from pathlib import Path

from flask import Flask, render_template, Response
import mss
from PIL import Image

app = Flask(__name__)

# ── Settings ───────────────────────────────────────────────────────────────────
STREAM_FPS     = 15
STREAM_QUALITY = 65
STREAM_SCALE   = 0.75
SERVER_PORT    = 8765

# Wacom digitizer constants (from getevent -p /dev/input/event3)
WACOM_DEV   = '/dev/input/event3'
WACOM_X_MAX = 27060
WACOM_Y_MAX = 20295

# ── Windows SendInput ──────────────────────────────────────────────────────────

class MOUSEINPUT(Structure):
    _fields_ = [
        ("dx",          c_long),
        ("dy",          c_long),
        ("mouseData",   c_ulong),
        ("dwFlags",     c_ulong),
        ("time",        c_ulong),
        ("dwExtraInfo", POINTER(c_ulong)),
    ]

class _INPUTunion(Union):
    _fields_ = [("mi", MOUSEINPUT)]

class INPUT(Structure):
    _fields_ = [("type", c_ulong), ("_input", _INPUTunion)]

INPUT_MOUSE          = 0
MOUSEEVENTF_MOVE     = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP   = 0x0004
MOUSEEVENTF_RDOWN    = 0x0008
MOUSEEVENTF_RUP      = 0x0010
MOUSEEVENTF_WHEEL    = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

_extra = c_ulong(0)
_inp   = INPUT()

def _send(flags, dx=0, dy=0, data=0):
    _inp.type                = INPUT_MOUSE
    _inp._input.mi.dx        = dx
    _inp._input.mi.dy        = dy
    _inp._input.mi.mouseData = data
    _inp._input.mi.dwFlags   = flags
    _inp._input.mi.time      = 0
    _inp._input.mi.dwExtraInfo = ctypes.pointer(_extra)
    ctypes.windll.user32.SendInput(1, ctypes.byref(_inp), ctypes.sizeof(_inp))

def mouse_move(x_norm, y_norm):
    _send(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE,
          int(x_norm * 65535), int(y_norm * 65535))

def mouse_down(right=False):
    _send(MOUSEEVENTF_RDOWN if right else MOUSEEVENTF_LEFTDOWN)

def mouse_up(right=False):
    _send(MOUSEEVENTF_RUP if right else MOUSEEVENTF_LEFTUP)

def mouse_scroll(dy):
    ticks = int(-dy * 2)
    if ticks == 0:
        return
    wheel = max(-480, min(480, ticks * 30))
    _send(MOUSEEVENTF_WHEEL, data=ctypes.c_ulong(wheel & 0xFFFFFFFF).value)

# ── Wacom getevent input reader ────────────────────────────────────────────────

# Matches labeled getevent lines:  "EV_ABS  ABS_X  0000516e"
_EV_RE = re.compile(r'EV_(\w+)\s+(\w+)\s+(\S+)')

_button_lock = threading.Lock()
_left_down   = False

# ── Exponential moving average smoother ───────────────────────────────────────
# SMOOTH_FACTOR controls the trade-off between smoothness and responsiveness.
#   1.0 = raw (no smoothing)     0.0 = never moves (maximum lag)
#   0.5 = balanced               0.2 = very smooth, slightly sluggish
SMOOTH_FACTOR = 0.4

_sx = 0.0   # smoothed X (normalised 0–1)
_sy = 0.0   # smoothed Y (normalised 0–1)
_smoother_ready = False

class _State:
    x        = 0
    y        = 0
    pressure = 0
    touching = False
    has_pos  = False

_st = _State()

def _move_to_current():
    """EMA-smooth the current raw position and inject a mouse move."""
    global _sx, _sy, _smoother_ready
    if not _st.has_pos:
        return
    rx = _st.x / WACOM_X_MAX
    ry = _st.y / WACOM_Y_MAX
    if not _smoother_ready:
        # First sample — seed the smoother so there's no initial jump
        _sx, _sy = rx, ry
        _smoother_ready = True
    else:
        _sx = SMOOTH_FACTOR * rx + (1.0 - SMOOTH_FACTOR) * _sx
        _sy = SMOOTH_FACTOR * ry + (1.0 - SMOOTH_FACTOR) * _sy
    mouse_move(max(0.0, min(1.0, _sx)), max(0.0, min(1.0, _sy)))

def _snap_to_current():
    """Bypass smoothing and jump straight to the raw position.
    Called on pen-down so the click lands exactly where the stylus is."""
    global _sx, _sy, _smoother_ready
    if not _st.has_pos:
        return
    _sx = _st.x / WACOM_X_MAX
    _sy = _st.y / WACOM_Y_MAX
    _smoother_ready = True
    mouse_move(max(0.0, min(1.0, _sx)), max(0.0, min(1.0, _sy)))

def _process(ev_type, code, raw):
    """Handle one parsed input event."""
    global _left_down

    if ev_type == 'ABS':
        try:
            val = int(raw, 16)
        except ValueError:
            return
        if code == 'ABS_X':
            _st.x = val
            _st.has_pos = True
        elif code == 'ABS_Y':
            _st.y = val
            _st.has_pos = True
        elif code == 'ABS_PRESSURE':
            _st.pressure = val

    elif ev_type == 'KEY':
        down = raw in ('DOWN', '00000001', '1')
        if code == 'BTN_TOUCH':
            was = _st.touching
            _st.touching = down
            if down and not was:
                # Snap (no smoothing) so the click lands exactly on the stylus
                _snap_to_current()
                with _button_lock:
                    mouse_down()
                    _left_down = True
            elif not down and was:
                with _button_lock:
                    if _left_down:
                        mouse_up()
                        _left_down = False

        elif code == 'BTN_STYLUS':
            if down:  mouse_down(right=True)
            else:     mouse_up(right=True)

    elif ev_type == 'SYN' and code == 'SYN_REPORT':
        _move_to_current()

def _input_loop(adb_path):
    """Background thread: stream raw Wacom events via adb getevent."""
    while True:
        try:
            print(f"[input] Connecting to {WACOM_DEV} …", flush=True)
            proc = subprocess.Popen(
                [adb_path, 'shell', 'getevent', '-l', WACOM_DEV],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            print("[input] Stream open — stylus active", flush=True)
            for line in proc.stdout:
                m = _EV_RE.search(line)
                if m:
                    _process(m.group(1), m.group(2), m.group(3))
            proc.wait()
        except Exception as exc:
            print(f"[input] Error: {exc}", flush=True)
        finally:
            with _button_lock:
                if _left_down:
                    mouse_up()
            # _left_down reset inside mouse_up path above
        print("[input] Stream ended — retrying in 1 s …", flush=True)
        time.sleep(1)

# ── Screen capture ─────────────────────────────────────────────────────────────

def _capture_frame():
    with mss.mss() as sct:
        mon  = sct.monitors[1]
        shot = sct.grab(mon)
        img  = Image.frombytes("RGB", shot.size, shot.rgb)
        if STREAM_SCALE != 1.0:
            img = img.resize(
                (int(img.width * STREAM_SCALE), int(img.height * STREAM_SCALE)),
                Image.BILINEAR,
            )
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=STREAM_QUALITY)
        return buf.getvalue()

def _stream_gen():
    while True:
        try:
            frame = _capture_frame()
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
            time.sleep(1.0 / STREAM_FPS)
        except Exception as exc:
            print(f"[stream] {exc}", flush=True)
            time.sleep(0.5)

# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/stream")
def stream():
    return Response(_stream_gen(),
                    mimetype="multipart/x-mixed-replace; boundary=frame")

# ── ADB helpers ────────────────────────────────────────────────────────────────

_ADB_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Android/Sdk/platform-tools/adb.exe",
    Path("C:/Program Files/Android/platform-tools/adb.exe"),
]

def _find_adb():
    import shutil
    found = shutil.which("adb")
    if found:
        return found
    for p in _ADB_CANDIDATES:
        if p.exists():
            return str(p)
    return None

def _adb(*args, adb_path, timeout=8):
    try:
        r = subprocess.run([adb_path, *args],
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except Exception as exc:
        return -1, str(exc)

def setup_adb(port):
    adb = _find_adb()
    if not adb:
        print("[ADB] adb.exe not found.")
        return None

    _adb("start-server", adb_path=adb, timeout=10)

    rc, out = _adb("devices", adb_path=adb)
    lines   = [l for l in out.splitlines() if "\t" in l and "offline" not in l]
    devices = [l.split("\t")[0] for l in lines if "device" in l.split("\t")[1]]

    if not devices:
        print("[ADB] No authorized device. Enable USB Debugging and tap Allow.")
        return None

    serial = devices[0]
    print(f"[ADB] Device: {serial}")

    rc, _ = _adb("-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}", adb_path=adb)
    if rc == 0:
        print(f"[ADB] USB tunnel: Tab X localhost:{port} → PC:{port}")

    return adb

# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print()
    print("=" * 52)
    print("  Boox Tab X to PC — Graphics Tablet Server")
    print("=" * 52)

    adb = setup_adb(SERVER_PORT)
    if not adb:
        sys.exit(1)

    # Start Wacom input reader in background thread
    t = threading.Thread(target=_input_loop, args=(adb,), daemon=True)
    t.start()

    print()
    print("  On the Tab X, open the browser and go to:")
    print(f"  http://localhost:{SERVER_PORT}")
    print()
    print(f"  {STREAM_SCALE*100:.0f}% scale | {STREAM_FPS} FPS | Q{STREAM_QUALITY}")
    print("  Ctrl+C to stop.")
    print("=" * 52)
    print()

    app.run(host="127.0.0.1", port=SERVER_PORT, debug=False, threaded=True)
