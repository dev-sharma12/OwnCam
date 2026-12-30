#!/usr/bin/env python3
"""
owncam.py - PC receiver, effects rack, and audio-reactive control panel for the
OwnCam Android app.

Pipeline:  phone camera -> H.264 over Wi-Fi or USB -> GPU decode (NVDEC) ->
           live effects (optionally audio-reactive) -> OBS Virtual Camera.

Audio reactivity: reads an input device (default the VB-Audio "CABLE Output"
that FL Studio / Voxengo sends the master to) and drives effects from the
music - level, bass/mid/treble, beat, and a spectrum.

Requirements:
    pip install av opencv-python numpy pyvirtualcam pillow sounddevice

Usage:
    python owncam.py                       # USB cable
    python owncam.py --wifi auto           # find the phone on the network
    python owncam.py --wifi 192.168.1.50   # IP shown in the OwnCam app
    python owncam.py --decoder cuda
    python owncam.py --no-vcam
"""

import argparse
import collections
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import numpy as np


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PACKAGE = "com.owncam"
ACTIVITY = "com.owncam/.CameraStreamActivity"
PORT = 8080                        # main camera stream
PORT2 = 8081                       # second camera (opposite lens) stream
DISCOVERY_PORT = 8079              # UDP "OWNCAM?" discovery
OUT_W, OUT_H = 1920, 1080
BOX_W, BOX_H = 720, 405            # fixed preview box (rotation-safe)
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


# ======================================================================
# Audio engine - reads an input device and exposes reactive features
# ======================================================================
class AudioEngine:
    def __init__(self):
        self.level = self.bass = self.mid = self.treble = self.beat = 0.0
        self.spectrum = np.zeros(48, np.float32)
        self.raw = np.zeros(1024, np.float32)
        self.note_hue = 0.0                # hue (0-179) from the detected pitch
        self.note_name = "-"
        self.onset = 0.0                   # pulse when a new note is struck
        self._prevchroma = -1
        self.device = None
        self.name = "off"
        self._stream = None
        self._decay = 0.999
        self._pk = {"rms": 1e-6, "bass": 1e-6, "mid": 1e-6, "treb": 1e-6}
        self._pk_sp = np.full(48, 1e-6, np.float32)
        self._bavg = 1e-6

    @staticmethod
    def input_devices():
        try:
            import sounddevice as sd
        except Exception:
            return []
        seen, out = set(), []
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and d["name"] not in seen:
                seen.add(d["name"])
                out.append((i, d["name"]))
        return out

    @staticmethod
    def default_device():
        for i, name in AudioEngine.input_devices():
            if "CABLE Output" in name:
                return i, name
        return (None, "off")

    def start(self, device, name="?"):
        import sounddevice as sd
        self.stop()
        if device is None:
            self.name = "off"
            return
        try:
            self._stream = sd.InputStream(device=device, channels=2,
                                          samplerate=44100, blocksize=1024,
                                          callback=self._cb)
            self._stream.start()
            self.device, self.name = device, name
        except Exception as e:
            self.name = f"error: {e}"
            self._stream = None

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop(); self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _cb(self, indata, frames, tinfo, status):
        x = indata.mean(axis=1).astype(np.float32)
        n = len(x)
        if n < 1024:
            x = np.pad(x, (0, 1024 - n))
        self.raw = x
        rms = float(np.sqrt(np.mean(x * x)) + 1e-9)
        mag = np.abs(np.fft.rfft(x * np.hanning(len(x))))

        def band(a, b):
            seg = mag[a:b]
            return float(seg.mean()) if len(seg) else 0.0
        bass, mid, treb = band(1, 7), band(7, 46), band(46, 140)

        d = self._decay
        self._pk["rms"] = max(self._pk["rms"] * d, rms)
        self._pk["bass"] = max(self._pk["bass"] * d, bass)
        self._pk["mid"] = max(self._pk["mid"] * d, mid)
        self._pk["treb"] = max(self._pk["treb"] * d, treb)
        L = min(1.0, rms / (self._pk["rms"] + 1e-9))
        B = min(1.0, bass / (self._pk["bass"] + 1e-9))
        M = min(1.0, mid / (self._pk["mid"] + 1e-9))
        T = min(1.0, treb / (self._pk["treb"] + 1e-9))
        s = 0.5
        self.level = (1 - s) * self.level + s * L
        self.bass = (1 - s) * self.bass + s * B
        self.mid = (1 - s) * self.mid + s * M
        self.treble = (1 - s) * self.treble + s * T

        self._bavg = 0.9 * self._bavg + 0.1 * bass
        if bass > self._bavg * 1.5 and B > 0.3:
            self.beat = 1.0
        else:
            self.beat *= 0.8

        seg = mag[1:193].reshape(48, 4).mean(axis=1)
        self._pk_sp = np.maximum(self._pk_sp * d, seg)
        self.spectrum = np.sqrt(np.clip(seg / (self._pk_sp + 1e-9), 0, 1)).astype(np.float32)

        # ---- pitch detection -> note + hue + onset ----
        binhz = 44100.0 / len(x)
        lo, hi = max(2, int(80 / binhz)), int(1000 / binhz)
        region = mag[lo:hi]
        if len(region) and L > 0.15:
            k = int(np.argmax(region)) + lo
            if mag[k] > mag.mean() * 5:           # confident, tonal
                # parabolic interpolation for sub-bin (sub-semitone) accuracy
                p = 0.0
                if 1 <= k < len(mag) - 1:
                    a0, b0, c0 = mag[k - 1], mag[k], mag[k + 1]
                    denom = a0 - 2 * b0 + c0
                    if denom != 0:
                        p = 0.5 * (a0 - c0) / denom
                f = (k + p) * binhz
                chroma = int(round(69 + 12 * np.log2(f / 440.0))) % 12
                self.note_name = NOTE_NAMES[chroma]
                self.note_hue = chroma / 12.0 * 179.0
                if chroma != self._prevchroma:
                    self.onset = 1.0
                    self._prevchroma = chroma
        self.onset *= 0.85

    def snapshot(self):
        return {"level": self.level, "bass": self.bass, "mid": self.mid,
                "treble": self.treble, "beat": self.beat,
                "spectrum": self.spectrum, "raw": self.raw,
                "hue": self.note_hue, "note": self.note_name, "onset": self.onset}


# ======================================================================
def find_adb():
    for p in (os.path.join(SCRIPT_DIR, "platform-tools", "adb.exe"),
              os.path.join(SCRIPT_DIR, "adb.exe")):
        if os.path.isfile(p):
            return p
    adb = shutil.which("adb")
    if adb:
        return adb
    sys.exit("adb not found. Put Google's platform-tools folder next to owncam.py, "
             "or add adb to PATH.")


def list_devices(adb):
    out = subprocess.run([adb, "devices"], capture_output=True, text=True).stdout
    return [ln.split("\t")[0] for ln in out.splitlines()[1:]
            if ln.strip() and "\tdevice" in ln]


class SockReader:
    """File-like wrapper that hands PyAV whatever bytes have arrived instead of
    waiting to fill a big buffer - shaves buffering delay off every frame."""
    def __init__(self, sock):
        self.sock = sock

    def read(self, n):
        return self.sock.recv(n)


def discover_phone(timeout=3.0):
    """Find the OwnCam app on the local network (home Wi-Fi or phone hotspot)
    with a UDP broadcast. Returns (ip, model) or None."""
    import select
    ips = {""}
    try:
        ips.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None,
                                                       socket.AF_INET))
    except OSError:
        pass
    socks = []
    for ip in ips:
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            u.bind((ip, 0))
            socks.append((u, ip))
        except OSError:
            pass
    end = time.time() + timeout
    found = None
    while time.time() < end and not found:
        for u, ip in socks:
            targets = ["255.255.255.255"]
            if ip and not ip.startswith("127."):
                targets.append(ip.rsplit(".", 1)[0] + ".255")
            for t in targets:
                try:
                    u.sendto(b"OWNCAM?", (t, DISCOVERY_PORT))
                except OSError:
                    pass
        ready, _, _ = select.select([u for u, _ in socks], [], [], 0.6)
        for u in ready:
            try:
                data, addr = u.recvfrom(128)
            except OSError:
                continue
            if data.startswith(b"OWNCAM!"):
                found = (addr[0], data[7:].decode("utf-8", "replace"))
                break
    for u, _ in socks:
        u.close()
    return found


def adb_wifi_connect(adb, host, port="5555"):
    """Try to get adb control of the phone over the network (optional - only
    used to auto-start the app). Returns the adb serial or None."""
    for d in list_devices(adb):
        if d.startswith(host + ":"):
            return d
    cands = [f"{host}:{port}"]
    try:
        out = subprocess.run([adb, "mdns", "services"], capture_output=True,
                             text=True, timeout=5).stdout
        for ln in out.splitlines():      # Android 11+ "Wireless debugging" port
            if "_adb-tls-connect" in ln and (host + ":") in ln:
                cands.append(ln.split()[-1])
    except Exception:
        pass
    for serial in cands:
        try:
            subprocess.run([adb, "connect", serial], capture_output=True,
                           text=True, timeout=6)
        except Exception:
            continue
        if serial in list_devices(adb):
            return serial
    return None


class OwnCam:
    # key, label, audio-native
    EFFECTS = [
        # geometry / warp
        ("mirror",   "Kaleidoscope",   False),
        ("ripple",   "Liquid Ripple",  False),
        ("feedback", "Feedback Tunnel",False),
        ("beatzoom", "Beat Zoom",      True),
        ("shake",    "Beat Shake",     True),
        ("echo",     "Echo Trails",    False),
        # colour / pixel
        ("overlay",  "Color Overlay",  False),
        ("thermal",  "Thermal",        False),
        ("posterize","Posterize",      False),
        ("pixelate", "Pixelate",       False),
        ("halftone", "Halftone Dots",  False),
        ("sketch",   "Pencil Sketch",  False),
        ("rgbshift", "RGB Shift",      False),
        ("bloom",    "Bloom Glow",     False),
        ("scanlines","CRT Scanlines",  False),
        ("strobe",   "Beat Strobe",    True),
        ("glitch",   "Datamosh Glitch",False),
        # colour-select
        ("colorpop", "Color Isolate",  False),
        # edges / structure
        ("edges",    "Edge Glow",      False),
        ("neon",     "Neon Edges",     False),
        ("inkline",  "Ink Outline",    False),
        ("contours", "Blob Boxes",     False),
        ("mesh",     "Delaunay Mesh",  False),
        ("track",    "Point Tracker",  False),
        # interactive (react to you moving in frame)
        ("bodyglow", "Body Glow",      False),
        ("sparks",   "Motion Sparks",  False),
        ("particles","Falling Particles",False),
        # pitch / performance driven (unique)
        ("slitscan", "Time Warp",      True),
        ("lightpaint","Light Painting",True),
        ("notesplash","Note Bursts",   True),
        # audio HUD overlays
        ("pulse",    "Bass Pulse",     True),
        ("radialspec","Radial Spectrum",True),
        ("spectrum", "Spectrum Bars",  True),
        ("ringwave", "Waveform Ring",  True),
        ("waveform", "Waveform Scope", True),
    ]

    def __init__(self, adb, serial, use_vcam, decoder, vcam_fps, cam_opts,
                 host="127.0.0.1", adb_ok=True, dual=False, cam2_host=None):
        self.adb, self.serial = adb, serial
        # second camera feed: the same phone's other lens (port 8081), or a
        # second phone running OwnCam (cam2_host, port 8080)
        self.dual = dual
        self.cam2_host = cam2_host
        self.flash = False                 # phone torch state (Flash button)
        self.ev = 0.0                      # phone exposure compensation (EV)
        self.ae_lock = False               # phone auto-exposure lock
        self._raw2 = None
        self.flip2 = False
        self.rot2 = 0
        self.status2 = ""
        self._out2_open = False
        self.use_vcam, self.decoder = use_vcam, decoder
        self.vcam_fps, self.cam_opts = vcam_fps, cam_opts
        self.base = [adb, "-s", serial] if serial else [adb]
        # transport: host is where the phone's H.264 TCP server lives.
        #   USB  -> "127.0.0.1" (reached through `adb forward`)
        #   WiFi -> the phone's LAN IP (direct TCP, no adb proxy = lower latency)
        self.host = host
        self.wifi = host not in ("127.0.0.1", "localhost")
        # adb_ok: can we drive the phone over adb (start/stop the app)?
        # In pure-WiFi mode without wireless debugging we can't, and rely on
        # the user opening the app by hand.
        self.adb_ok = adb_ok

        self.flip_h = self.flip_v = False
        self.rotate = 0

        self.fx = {k: {"on": False, "reactive": False, "fluctuate": False}
                   for k, _, _ in self.EFFECTS}
        self._flux = {}                    # per-effect smooth random-walk state
        self.overlay_color = (0, 0, 255)   # BGR tint for Color Overlay
        self.overlay_amt = 0.4
        self.det_scale = 0.33
        self.frame_count = 0
        self._echo = None
        self._fb = None
        self._radial = None
        self._ripple_base = None
        self._raw = None                   # newest decoded frame (post-transform)
        # interactive-effect state
        self.iso_hue = 0                   # Color Isolate target hue (0-179)
        self._bgsub = None                 # background subtractor (person mask)
        self._prevgray = None              # for motion detection
        self._prevgray2 = None             # for light-painting motion
        self._pf = []                      # falling particles
        self._mp = []                      # motion sparks
        self._sbuf = collections.deque(maxlen=24)   # slit-scan time buffer
        self._lp = None                    # light-painting accumulator
        self._rings = []                   # note-burst rings

        self.audio = AudioEngine()

        self.latest = None
        self.status = "starting..."
        self.active_decoder = decoder
        self.fps = 0.0
        self.stop = False
        self.sock = None
        self.sock_lock = threading.Lock()
        self.show_output = False           # clean pop-out window for OBS Window Capture
        self._out_open = False

    # ---- adb --------------------------------------------------------
    def sh(self, *a):
        return subprocess.run(self.base + list(a), capture_output=True, text=True)

    def start_app(self):
        if not self.adb_ok:
            return  # no adb control; user launches the app on the phone
        cmd = ["shell", "am", "start", "-n", ACTIVITY]
        for k, v in self.cam_opts.items():
            cmd += ["--ei", k, str(v)]
        self.sh(*cmd)

    def send_cmd(self, byte):
        with self.sock_lock:
            if self.sock:
                try:
                    self.sock.sendall(byte)
                except OSError:
                    pass

    def send_exposure(self, ev=None):
        """'E' + signed byte = exposure compensation in tenths of an EV."""
        if ev is not None:
            self.ev = max(-4.0, min(4.0, round(float(ev), 1)))
        self.send_cmd(b"E" + int(round(self.ev * 10)).to_bytes(1, "big", signed=True))

    def send_ae_lock(self, on=None):
        if on is not None:
            self.ae_lock = bool(on)
        self.send_cmd(b"X" if self.ae_lock else b"x")

    # ---- geometry ---------------------------------------------------
    def transform(self, frame):
        import cv2
        if self.rotate == 90:
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        elif self.rotate == 180:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        elif self.rotate == 270:
            frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
        if self.flip_h:
            frame = cv2.flip(frame, 1)
        if self.flip_v:
            frame = cv2.flip(frame, 0)
        return frame

    @staticmethod
    def _letterbox(frame, w, h):
        import cv2
        fh, fw = frame.shape[:2]
        scale = min(w / fw, h / fh)
        nw, nh = max(1, int(fw * scale)), max(1, int(fh * scale))
        resized = cv2.resize(frame, (nw, nh),
                             interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
        canvas = np.zeros((h, w, 3), np.uint8)
        x, y = (w - nw) // 2, (h - nh) // 2
        canvas[y:y + nh, x:x + nw] = resized
        return canvas

    def prep_out(self, frame):
        if frame.shape[0] == OUT_H and frame.shape[1] == OUT_W:
            return frame
        return self._letterbox(frame, OUT_W, OUT_H)

    # ---- effects ----------------------------------------------------
    def apply_effects(self, frame):
        if not any(v["on"] for v in self.fx.values()):
            return frame
        self.frame_count += 1
        a = self.audio.snapshot()
        for key, _label, is_audio in self.EFFECTS:
            st = self.fx[key]
            if not st["on"]:
                continue
            amt = 1.0
            if not is_audio and st["reactive"]:
                amt = 0.15 + 1.6 * a["level"]
            if st["fluctuate"]:
                amt *= self._flux_value(key)
            frame = getattr(self, "fx_" + key)(frame, amt, a)
        return frame

    def _flux_value(self, key):
        """Smooth random-walk multiplier (~0.2..1.8) that drifts over time, so
        an effect's intensity breathes on its own."""
        st = self._flux.get(key)
        now = self.frame_count
        if st is None or now >= st[2]:
            target = 0.2 + np.random.rand() * 1.6
            dur = int(8 + np.random.rand() * 32)
            st = [st[0] if st else 1.0, target, now + dur]
            self._flux[key] = st
        st[0] += (st[1] - st[0]) * 0.12
        return st[0]

    def fx_overlay(self, frame, amt, a):
        import cv2
        strength = float(np.clip(self.overlay_amt * amt, 0.0, 0.95))
        tint = np.empty_like(frame)
        tint[:] = self.overlay_color
        return cv2.addWeighted(frame, 1.0 - strength, tint, strength, 0)

    def _corners(self, frame):
        import cv2
        small = cv2.resize(frame, (0, 0), fx=self.det_scale, fy=self.det_scale)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        c = cv2.goodFeaturesToTrack(gray, 80, 0.01, 8)
        inv = 1.0 / self.det_scale
        return ([] if c is None else
                [(int(x * inv), int(y * inv)) for x, y in c.reshape(-1, 2)])

    def fx_mirror(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        half = frame[:, :w // 2]
        frame[:, w - w // 2:] = cv2.flip(half, 1)
        top = frame[:h // 2]
        frame[h - h // 2:] = cv2.flip(top, 0)
        return frame

    def fx_ripple(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        if self._ripple_base is None or self._ripple_base[0].shape != (h, w):
            yy, xx = np.meshgrid(np.arange(w), np.arange(h))
            self._ripple_base = (xx.astype(np.float32), yy.astype(np.float32))
        bx, by = self._ripple_base
        t = self.frame_count * 0.25
        amp = 4 + amt * 8 + a["bass"] * 18
        map_x = (by + amp * np.sin(bx / 22.0 + t)).astype(np.float32)
        map_y = (bx + amp * np.cos(by / 26.0 + t)).astype(np.float32)
        return cv2.remap(frame, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)

    def fx_feedback(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        if self._fb is None or self._fb.shape != frame.shape:
            self._fb = frame.copy()
        scale = 1.04 + a["bass"] * 0.06 + (amt - 1) * 0.03
        ang = 1.5 + a["mid"] * 4
        M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, scale)
        warped = cv2.warpAffine(self._fb, M, (w, h), borderMode=cv2.BORDER_REFLECT)
        out = cv2.addWeighted(frame, 0.5, warped, 0.55, 0)
        self._fb = out
        return out

    def fx_beatzoom(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        s = 1.0 + a["beat"] * 0.18 + a["bass"] * 0.06
        M = cv2.getRotationMatrix2D((w / 2, h / 2), 0, s)
        return cv2.warpAffine(frame, M, (w, h), borderMode=cv2.BORDER_REFLECT)

    def fx_shake(self, frame, amt, a):
        k = a["beat"] * 22 + a["level"] * 6
        if k < 0.5:
            return frame
        rng = np.random.default_rng(self.frame_count)
        dx, dy = int(rng.integers(-k, k + 1)), int(rng.integers(-k, k + 1))
        return np.roll(np.roll(frame, dx, 1), dy, 0)

    def fx_halftone(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        step = 16
        small = cv2.resize(gray, (w // step, h // step), interpolation=cv2.INTER_AREA)
        out = np.zeros_like(frame)
        for j in range(small.shape[0]):
            for i in range(small.shape[1]):
                r = int((small[j, i] / 255.0) * (step / 2))
                if r > 0:
                    cv2.circle(out, (i * step + step // 2, j * step + step // 2),
                               r, (230, 230, 230), -1)
        return out

    def fx_sketch(self, frame, amt, a):
        import cv2
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        inv = 255 - gray
        blur = cv2.GaussianBlur(inv, (0, 0), 6)
        sk = cv2.divide(gray, 255 - blur, scale=256)
        return cv2.cvtColor(sk, cv2.COLOR_GRAY2BGR)

    def fx_strobe(self, frame, amt, a):
        if a["beat"] > 0.7:
            return 255 - frame
        return frame

    def fx_radialspec(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        cx, cy = w // 2, h // 2
        sp = a["spectrum"]
        n = len(sp)
        r0 = int(min(h, w) * 0.12)
        maxr = int(min(h, w) * 0.42)
        for i, v in enumerate(sp):
            ang = 2 * np.pi * i / n
            r1 = r0 + int(v * (maxr - r0))
            x0, y0 = int(cx + np.cos(ang) * r0), int(cy + np.sin(ang) * r0)
            x1, y1 = int(cx + np.cos(ang) * r1), int(cy + np.sin(ang) * r1)
            hue = int(i / n * 180)
            col = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
            cv2.line(frame, (x0, y0), (x1, y1), tuple(int(c) for c in col), 2, cv2.LINE_AA)
        return frame

    def fx_ringwave(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        cx, cy = w // 2, h // 2
        raw = a["raw"]
        n = 180
        idx = np.linspace(0, len(raw) - 1, n).astype(int)
        base = min(h, w) * 0.28
        amp = min(h, w) * 0.14 * (1 + a["level"] * 2) * amt
        pts = []
        for i in range(n):
            ang = 2 * np.pi * i / n
            r = base + raw[idx[i]] * amp
            pts.append([int(cx + np.cos(ang) * r), int(cy + np.sin(ang) * r)])
        pts = np.array(pts, np.int32).reshape(-1, 1, 2)
        cv2.polylines(frame, [pts], True, (80, 255, 220), 2, cv2.LINE_AA)
        return frame

    def _fgmask(self, frame):
        """Background-subtraction person/motion mask (downscaled). Camera should
        be roughly static (webcam-on-stand use). Returns (mask_small, scale)."""
        import cv2
        scale = 0.30
        if self._bgsub is None:
            self._bgsub = cv2.createBackgroundSubtractorMOG2(
                history=200, varThreshold=32, detectShadows=False)
        small = cv2.resize(frame, (0, 0), fx=scale, fy=scale)
        m = self._bgsub.apply(small)
        m = cv2.medianBlur(m, 5)
        m = cv2.dilate(m, np.ones((3, 3), np.uint8), iterations=2)
        return m, scale

    def fx_colorpop(self, frame, amt, a):
        import cv2
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h, tol = int(self.iso_hue), 18
        lo, hi = (h - tol) % 180, (h + tol) % 180
        if lo <= hi:
            mask = cv2.inRange(hsv, (lo, 70, 50), (hi, 255, 255))
        else:  # wraps around 0 (reds)
            mask = cv2.bitwise_or(
                cv2.inRange(hsv, (0, 70, 50), (hi, 255, 255)),
                cv2.inRange(hsv, (lo, 70, 50), (179, 255, 255)))
        gray = cv2.cvtColor(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        inv = cv2.bitwise_not(mask)
        return cv2.add(cv2.bitwise_and(frame, frame, mask=mask),
                       cv2.bitwise_and(gray, gray, mask=inv))

    def fx_inkline(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (w // 2, h // 2))
        e = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 55, 150)
        e = cv2.dilate(e, np.ones((2, 2), np.uint8))
        e = cv2.resize(e, (w, h))
        gray = cv2.cvtColor(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        bg = cv2.addWeighted(frame, 0.55, gray, 0.45, 0)
        bg[e > 0] = (40, 40, 255)          # red ink lines
        return bg

    def fx_bodyglow(self, frame, amt, a):
        import cv2
        m, sc = self._fgmask(frame)
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        inv = 1.0 / sc
        hue = int((self.frame_count * 2 + a["bass"] * 120) % 180)
        col = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
        overlay = np.zeros_like(frame)
        for c in cnts:
            if cv2.contourArea(c) < 150:
                continue
            c2 = (c.astype(np.float32) * inv).astype(np.int32)
            cv2.polylines(overlay, [c2], True, tuple(int(x) for x in col), 3, cv2.LINE_AA)
        overlay = cv2.GaussianBlur(overlay, (0, 0), 3)
        return cv2.add(frame, overlay)

    def fx_sparks(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (w // 3, h // 3))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        if self._prevgray is None or self._prevgray.shape != gray.shape:
            self._prevgray = gray
        diff = cv2.absdiff(gray, self._prevgray)
        self._prevgray = gray
        ys, xs = np.where(diff > 24)
        if len(xs) > 0:
            n = min(40, 6 + int(a["level"] * 30) + int(a["beat"] * 25))
            for k in np.random.randint(0, len(xs), size=n):
                ang = np.random.rand() * 6.283
                sp = 2 + np.random.rand() * 5
                self._mp.append([float(xs[k] * 3), float(ys[k] * 3),
                                 np.cos(ang) * sp, np.sin(ang) * sp, 1.0])
        alive = []
        for p in self._mp:
            p[0] += p[2]; p[1] += p[3]; p[3] += 0.16; p[4] -= 0.045
            if p[4] > 0 and 0 <= p[1] < h and 0 <= p[0] < w:
                c = int(255 * p[4])
                cv2.circle(frame, (int(p[0]), int(p[1])), 2, (c, 255, 255), -1)
                alive.append(p)
        self._mp = alive[-500:]
        return frame

    def fx_particles(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        m, sc = self._fgmask(frame)
        mh, mw = m.shape
        for _ in range(2 + int(a["beat"] * 22) + int(amt * 2)):
            self._pf.append([np.random.rand() * w, 0.0, 1.0 + np.random.rand() * 2.5, 1.0])
        alive = []
        for p in self._pf:
            mx, my = int(p[0] * sc), int(p[1] * sc)
            if 0 <= mx < mw and 0 <= my < mh and m[my, mx] > 0:
                p[2] = 0.0            # landed on you
                p[3] -= 0.06          # fade while resting
            else:
                p[1] += p[2]; p[2] += 0.28
            if p[1] < h and p[3] > 0:
                cv2.circle(frame, (int(p[0]), int(p[1])), 3, (120, 220, 255), -1)
                alive.append(p)
        self._pf = alive[-600:]
        return frame

    def fx_slitscan(self, frame, amt, a):
        """Each horizontal band shows a different moment in time -> movements
        melt/smear. Scroll speed rides the audio."""
        import cv2
        h, w = frame.shape[:2]
        sh, sw = h // 2, w // 2
        self._sbuf.append(cv2.resize(frame, (sw, sh)))
        N = len(self._sbuf)
        if N < 3:
            return frame
        out = np.empty((sh, sw, 3), np.uint8)
        shift = int((self.frame_count + a["bass"] * 30) )
        bands = N
        bh = sh / bands
        for k in range(bands):
            y0, y1 = int(k * bh), int((k + 1) * bh)
            src = self._sbuf[(k + shift) % N]
            out[y0:y1] = src[y0:y1]
        return cv2.resize(out, (w, h))

    def fx_lightpaint(self, frame, amt, a):
        """Long-exposure glow: fast motion leaves light-trails colored by the
        note you're playing."""
        import cv2
        h, w = frame.shape[:2]
        if self._lp is None or self._lp.shape != frame.shape:
            self._lp = np.zeros_like(frame)
        small = cv2.resize(frame, (w // 3, h // 3))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        if self._prevgray2 is None or self._prevgray2.shape != gray.shape:
            self._prevgray2 = gray
        diff = cv2.absdiff(gray, self._prevgray2)
        self._prevgray2 = gray
        mask = cv2.resize((diff > 20).astype(np.uint8) * 255, (w, h))
        hue = int(a["hue"])
        col = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
        add = np.zeros_like(frame)
        add[mask > 0] = tuple(int(c) for c in col)
        self._lp = cv2.addWeighted(self._lp, 0.94, add, 1.0, 0)
        return cv2.add(frame, self._lp)

    def fx_notesplash(self, frame, amt, a):
        """Every note you strike pops an expanding ring, coloured by pitch and
        placed by pitch across the screen."""
        import cv2
        h, w = frame.shape[:2]
        if a["onset"] > 0.5:
            hue = int(a["hue"])
            col = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
            x = int(w * (0.1 + 0.8 * (a["hue"] / 179.0)))
            y = int(h * (0.3 + 0.4 * np.random.rand()))
            self._rings.append([x, y, 12.0, 1.0, tuple(int(c) for c in col)])
        alive = []
        for r in self._rings:
            r[2] += 15
            r[3] -= 0.045
            if r[3] > 0:
                cv2.circle(frame, (int(r[0]), int(r[1])), int(r[2]), r[4],
                           max(1, int(5 * r[3])), cv2.LINE_AA)
                alive.append(r)
        self._rings = alive[-40:]
        return frame

    def fx_echo(self, frame, amt, a):
        import cv2
        keep = 0.6 * min(1.4, amt)
        if self._echo is None or self._echo.shape != frame.shape:
            self._echo = frame.copy()
        faded = cv2.convertScaleAbs(self._echo, alpha=keep)
        self._echo = cv2.max(frame, faded)
        return self._echo

    def fx_rgbshift(self, frame, amt, a):
        import cv2
        dx = int(3 + amt * 8 + a["bass"] * 22)
        b, g, r = cv2.split(frame)
        return cv2.merge((np.roll(b, -dx, 1), g, np.roll(r, dx, 1)))

    def fx_thermal(self, frame, amt, a):
        import cv2
        cm = cv2.applyColorMap(frame, cv2.COLORMAP_INFERNO)
        w = min(1.0, amt)
        return cv2.addWeighted(frame, 1 - w, cm, w, 0)

    def fx_posterize(self, frame, amt, a):
        levels = max(2, int(6 - amt * 3))
        step = 256 // levels
        return ((frame // step) * step + step // 2).astype(np.uint8)

    def fx_pixelate(self, frame, amt, a):
        import cv2
        block = int(6 + amt * 16 + a["level"] * 20)
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (max(1, w // block), max(1, h // block)))
        return cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)

    def fx_bloom(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (w // 4, h // 4))
        blur = cv2.GaussianBlur(small, (0, 0), 4)
        up = cv2.resize(blur, (w, h))
        return cv2.addWeighted(frame, 1.0, up, 0.6 * min(1.6, amt), 0)

    def fx_scanlines(self, frame, amt, a):
        frame = frame.copy()
        frame[::2] = (frame[::2] * 0.55).astype(np.uint8)
        return frame

    def fx_glitch(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        b, g, r = cv2.split(frame)
        dx = int(6 * amt)
        frame = cv2.merge((np.roll(b, -dx, 1), g, np.roll(r, dx, 1)))
        rng = np.random.default_rng(self.frame_count)
        blocks = int(3 + amt * 4 + a["beat"] * 6)
        for _ in range(blocks):
            y = int(rng.integers(0, h - 20))
            bh = int(rng.integers(6, 40))
            sh = int(rng.integers(-60, 60))
            frame[y:y + bh] = np.roll(frame[y:y + bh], sh, axis=1)
        frame[::3] = (frame[::3] * 0.7).astype(np.uint8)
        return frame

    def fx_edges(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (w // 2, h // 2))
        e = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 80, 170)
        e = cv2.resize(e, (w, h))
        glow = np.zeros_like(frame)
        glow[e > 0] = (255, 255, 120)
        return cv2.addWeighted(frame, 0.35, glow, min(1.5, amt), 0)

    def fx_neon(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (w // 2, h // 2))
        e = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 70, 160)
        hue = int((self.frame_count * 3 + a["treble"] * 120) % 180)
        color = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
        glow = np.zeros_like(small)
        glow[e > 0] = tuple(int(c) for c in color)
        glow = cv2.resize(cv2.GaussianBlur(glow, (0, 0), 2), (w, h))
        dim = cv2.convertScaleAbs(frame, alpha=0.3)
        return cv2.add(dim, glow)

    def fx_contours(self, frame, amt, a):
        import cv2
        s = 0.4
        small = cv2.resize(frame, (0, 0), fx=s, fy=s)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        th = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY_INV, 21, 6)
        cnts, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        inv = 1.0 / s
        for c in cnts:
            if cv2.contourArea(c) < 80:
                continue
            x, y, ww, hh = cv2.boundingRect(c)
            p1 = (int(x * inv), int(y * inv))
            p2 = (int((x + ww) * inv), int((y + hh) * inv))
            cv2.rectangle(frame, p1, p2, (80, 255, 80), 1, cv2.LINE_AA)
        return frame

    def fx_mesh(self, frame, amt, a):
        import cv2
        pts = self._corners(frame)
        if not pts:
            return frame
        h, w = frame.shape[:2]
        sub = cv2.Subdiv2D((0, 0, w, h))
        for p in pts:
            if 0 <= p[0] < w and 0 <= p[1] < h:
                sub.insert((float(p[0]), float(p[1])))
        for t in sub.getTriangleList():
            a1, b1, c1 = (int(t[0]), int(t[1])), (int(t[2]), int(t[3])), (int(t[4]), int(t[5]))
            if all(0 <= x < w and 0 <= y < h for x, y in (a1, b1, c1)):
                cv2.line(frame, a1, b1, (0, 220, 255), 1, cv2.LINE_AA)
                cv2.line(frame, b1, c1, (0, 220, 255), 1, cv2.LINE_AA)
                cv2.line(frame, c1, a1, (0, 220, 255), 1, cv2.LINE_AA)
        return frame

    def fx_track(self, frame, amt, a):
        import cv2
        pts = self._corners(frame)
        col = (235, 235, 235)
        for i, p in enumerate(pts):
            near = sorted(range(len(pts)),
                          key=lambda j: (pts[j][0] - p[0]) ** 2 + (pts[j][1] - p[1]) ** 2)
            for j in near[1:3]:
                cv2.line(frame, p, pts[j], (170, 170, 170), 1, cv2.LINE_AA)
        for i, p in enumerate(pts):
            cv2.rectangle(frame, (p[0] - 4, p[1] - 4), (p[0] + 4, p[1] + 4), col, 1)
            label = 20000 + ((self.frame_count * 7 + i * 131) % 9999)
            cv2.putText(frame, str(label), (p[0] + 6, p[1] - 6),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.4, col, 1, cv2.LINE_AA)
        return frame

    def fx_pulse(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        sh, sw = h // 4, w // 4
        if self._radial is None or self._radial.shape != (sh, sw):
            yy, xx = np.ogrid[:sh, :sw]
            d = np.sqrt(((xx - sw / 2) / (sw / 2)) ** 2 + ((yy - sh / 2) / (sh / 2)) ** 2)
            self._radial = (np.clip(1 - d, 0, 1) ** 2).astype(np.float32)
        inten = (a["bass"] * 0.9 + a["beat"] * 0.7) * amt
        glow_small = (self._radial * inten)[..., None] * np.array([90, 60, 255], np.float32)
        glow = cv2.resize(glow_small.astype(np.uint8), (w, h))
        return cv2.add(frame, glow)

    def fx_spectrum(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        sp = a["spectrum"]
        n = len(sp)
        bw = w / n
        maxh = int(h * 0.28 * min(2.0, amt))
        for i, v in enumerate(sp):
            bh = int(v * maxh)
            x0 = int(i * bw)
            x1 = int((i + 1) * bw) - 2
            hue = int(120 - i / n * 120)
            color = cv2.cvtColor(np.uint8([[[hue, 255, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
            cv2.rectangle(frame, (x0, h - bh), (x1, h),
                          tuple(int(c) for c in color), -1)
        return frame

    def fx_waveform(self, frame, amt, a):
        import cv2
        h, w = frame.shape[:2]
        raw = a["raw"]
        if raw is None or len(raw) < 2:
            return frame
        n = 256
        idx = np.linspace(0, len(raw) - 1, n).astype(int)
        ys = (h * 0.5 - raw[idx] * h * 0.4 * (1 + a["level"] * 2)).astype(int)
        xs = np.linspace(0, w - 1, n).astype(int)
        pts = np.stack([xs, ys], 1).reshape(-1, 1, 2)
        cv2.polylines(frame, [pts], False, (80, 255, 220), 2, cv2.LINE_AA)
        return frame

    # ---- decoder ----------------------------------------------------
    def open_container(self, stream):
        import av
        opts = {"probesize": "1000000", "flags": "low_delay"}
        dec = self.decoder
        if dec == "auto":
            dec = "cuda"
        if dec in ("cuda", "d3d11va", "qsv"):
            from av.codec.hwaccel import HWAccel
            hw = HWAccel(device_type=dec, allow_software_fallback=True)
            c = av.open(stream, format="h264", mode="r", hwaccel=hw, options=opts)
            self.active_decoder = dec + " (GPU)"
            return c
        c = av.open(stream, format="h264", mode="r", options=opts)
        self.active_decoder = "software (CPU)"
        return c

    def output_loop(self):
        """Runs effects on the NEWEST decoded frame and feeds the vcam, at the
        target rate. Decoupled from decode so heavy effects lower framerate but
        never accumulate latency."""
        vcam = None
        if self.use_vcam:
            import pyvirtualcam
            for attempt in range(4):        # a just-closed instance may still hold it
                try:
                    vcam = pyvirtualcam.Camera(width=OUT_W, height=OUT_H, fps=self.vcam_fps,
                                               fmt=pyvirtualcam.PixelFormat.BGR)
                    print(f"[+] Virtual camera: {vcam.device}")
                    break
                except Exception:
                    if attempt == 3:
                        print("[!] OBS Virtual Camera is busy (OBS is running its own "
                              "Virtual Camera).\n"
                              "    -> In OBS click 'Stop Virtual Camera', then this app can "
                              "feed it,\n"
                              "       OR just use the 'Output' button + OBS 'Window Capture'.")
                    else:
                        time.sleep(1.0)

        target_dt = 1.0 / self.vcam_fps
        t0, n = time.time(), 0
        while not self.stop:
            start = time.time()
            raw = self._raw
            if raw is not None:
                img = self.apply_effects(raw.copy())
                self.latest = img
                if vcam is not None:
                    try:
                        vcam.send(self.prep_out(img))
                    except Exception:
                        pass
                n += 1
                if n % 30 == 0:
                    self.fps = 30.0 / (time.time() - t0)
                    t0 = time.time()
            time.sleep(max(0.0, target_dt - (time.time() - start)))
        if vcam is not None:
            vcam.close()

    def cam2_worker(self):
        """Second camera feed -> self._raw2 (shown in the 'Phone Camera 2 Feed'
        window for OBS Window Capture). Only runs while Dual is on."""
        import av
        import cv2
        while not self.stop:
            if not self.dual:
                self._raw2 = None
                time.sleep(0.25)
                continue
            if self.cam2_host:
                target = (self.cam2_host, PORT)
            elif self.wifi:
                target = (self.host, PORT2)
            else:
                self.sh("forward", f"tcp:{PORT2}", f"tcp:{PORT2}")
                target = ("127.0.0.1", PORT2)
            self.status2 = "cam2 connecting..."
            got, s, c = 0, None, None
            try:
                s = socket.create_connection(target, timeout=3)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.settimeout(6.0)
                c = av.open(SockReader(s), format="h264", mode="r",
                            options={"probesize": "200000", "flags": "low_delay"})
                for frame in c.decode(video=0):
                    if self.stop or not self.dual:
                        break
                    img = frame.to_ndarray(format="bgr24")
                    if self.rot2 == 90:
                        img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
                    elif self.rot2 == 180:
                        img = cv2.rotate(img, cv2.ROTATE_180)
                    elif self.rot2 == 270:
                        img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
                    if self.flip2:
                        img = cv2.flip(img, 1)
                    self._raw2 = img
                    got += 1
                    if got == 1:
                        self.status2 = "cam2 LIVE"
            except Exception:
                pass
            finally:
                for x in (c, s):
                    try:
                        if x is not None:
                            x.close()
                    except Exception:
                        pass
            self._raw2 = None
            if self.stop or not self.dual:
                self.status2 = ""
                continue
            if got == 0:
                # The phone refused / closed the second stream. Don't keep
                # retrying: every attempt briefly interrupts the main camera.
                self.dual = False
                if self.cam2_host:
                    self.status2 = f"cam2 OFF: no OwnCam at {self.cam2_host}"
                else:
                    self.status2 = ("cam2 OFF: this phone can't run front+back "
                                    "at the same time")
                print("[!] " + self.status2)
                continue
            time.sleep(1.0)

    def worker(self):
        gpu_quick_fails = 0
        while not self.stop:
            self.status = "connecting to phone..."
            self.start_app()
            if self.wifi:
                # Direct TCP to the phone over WiFi: no adb forward hop.
                target = (self.host, PORT)
            else:
                # USB: tunnel the phone's port 8080 to localhost via adb.
                self.sh("forward", "--remove-all")
                self.sh("forward", f"tcp:{PORT}", f"tcp:{PORT}")
                target = ("127.0.0.1", PORT)
            time.sleep(0.8)

            s = None
            for _ in range(40):
                if self.stop:
                    break
                try:
                    s = socket.create_connection(target, timeout=1)
                    break
                except OSError:
                    time.sleep(0.25)
            if not s:
                if self.wifi and not self.adb_ok:
                    self.status = f"open the OwnCam app on your phone ({self.host})..."
                else:
                    self.status = "phone not responding, retrying..."
                time.sleep(1.0)
                continue

            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                s.settimeout(5.0)
                if not s.recv(4096, socket.MSG_PEEK):
                    raise OSError("no data")
                s.settimeout(None)
            except OSError:
                self.status = "phone not streaming yet, retrying..."
                try: s.close()
                except Exception: pass
                time.sleep(0.5)
                continue

            with self.sock_lock:
                self.sock = s
            if self.flash:                  # restore flash after a reconnect
                self.send_cmd(b"T")
            if self.ev:                     # restore exposure after a reconnect
                self.send_exposure()
            if self.ae_lock:
                self.send_ae_lock()
            self.status = "connected"
            container = None
            session_start = time.time()
            try:
                stream = SockReader(s)
                container = self.open_container(stream)
                for frame in container.decode(video=0):
                    if self.stop:
                        break
                    # decode-only: drain USB fast, keep just the newest frame
                    self._raw = self.transform(frame.to_ndarray(format="bgr24"))
            except Exception as e:
                gpu = self.decoder in ("auto", "cuda", "d3d11va", "qsv")
                session_len = time.time() - session_start
                if gpu and session_len > 10:
                    gpu_quick_fails = 0
                elif gpu and session_len < 3:
                    gpu_quick_fails += 1
                    if gpu_quick_fails >= 3:
                        self.decoder = "software"
                        print("[!] GPU decode keeps failing; switching to CPU decode.")
                self.status = f"stream dropped ({type(e).__name__}), reconnecting..."
            finally:
                with self.sock_lock:
                    self.sock = None
                try:
                    if container is not None:
                        container.close()
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass
            if not self.stop:
                time.sleep(0.5)

    # ---- professional UI --------------------------------------------
    def run_ui(self):
        import tkinter as tk
        from tkinter import ttk
        from PIL import Image, ImageTk
        import cv2

        BG, PANEL, ACC, TXT = "#0e0f13", "#1a1c22", "#1f6feb", "#e6e6e6"
        root = tk.Tk()
        root.title("OwnCam Control Panel")
        root.configure(bg=BG)

        main = tk.Frame(root, bg=BG)
        main.pack(fill="both", expand=True, padx=10, pady=10)

        # --- left: fixed preview + transform buttons + status ---
        left = tk.Frame(main, bg=BG)
        left.grid(row=0, column=0, sticky="n")

        # transform toolbar ABOVE the preview so it's always visible
        tb = tk.Frame(left, bg=BG)
        tb.pack(fill="x", pady=(0, 6))

        def tbtn(t, c):
            return tk.Button(tb, text=t, command=c, bg=PANEL, fg=TXT, relief="flat",
                             activebackground=ACC, padx=8, pady=5)
        out_btn_ref = {}

        def toggle_output():
            self.show_output = not self.show_output
            out_btn_ref["b"].configure(bg=ACC if self.show_output else PANEL)

        for i, (t, c) in enumerate([
                ("Mirror", lambda: setattr(self, "flip_h", not self.flip_h)),
                ("Flip",   lambda: setattr(self, "flip_v", not self.flip_v)),
                ("Rotate", lambda: setattr(self, "rotate", (self.rotate + 90) % 360)),
                ("Front",  lambda: self.send_cmd(b"F")),
                ("Back",   lambda: self.send_cmd(b"B"))]):
            tbtn(t, c).grid(row=0, column=i, padx=3)
        ob = tbtn("Output ▶", toggle_output)
        ob.grid(row=0, column=5, padx=(12, 3))
        out_btn_ref["b"] = ob

        # second camera (front + back at once): its own clean window for OBS
        def toggle_dual():
            self.dual = not self.dual
            if not self.dual:
                self.status2 = ""
        # phone flash (torch): 'T' = on, 't' = off
        def toggle_flash():
            self.flash = not self.flash
            self.send_cmd(b"T" if self.flash else b"t")
            flash_btn.configure(bg="#d9a400" if self.flash else PANEL)
        flash_btn = tbtn("Flash", toggle_flash)
        flash_btn.grid(row=0, column=9, padx=(12, 3))
        root.bind("l", lambda e: toggle_flash())

        dual_btn = tbtn("Dual cam", toggle_dual)
        dual_btn.grid(row=0, column=6, padx=(12, 3))
        tbtn("Mirror 2", lambda: setattr(self, "flip2", not self.flip2)
             ).grid(row=0, column=7, padx=3)
        tbtn("Rotate 2", lambda: setattr(self, "rot2", (self.rot2 + 90) % 360)
             ).grid(row=0, column=8, padx=3)

        # phone exposure: EV slider + AE lock (same as the phone camera app)
        exf = tk.Frame(left, bg=BG)
        exf.pack(fill="x", pady=(0, 6))
        tk.Label(exf, text="Exposure", bg=BG, fg="#888",
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        ev_lbl = tk.Label(exf, text="+0.0 EV", bg=BG, fg=TXT, width=8,
                          font=("Consolas", 10))
        ev_scale = None
        _ev_job = {}

        def on_ev(v):
            ev = round(float(v), 1)
            ev_lbl.configure(text=f"{ev:+.1f} EV")
            self.ev = ev
            # coalesce slider drags: send at most every ~60 ms
            if "j" in _ev_job:
                root.after_cancel(_ev_job.pop("j"))
            _ev_job["j"] = root.after(60, lambda: (_ev_job.pop("j", None),
                                                   self.send_exposure()))

        def nudge_ev(d):
            ev_scale.set(max(-4.0, min(4.0, round(self.ev + d, 1))))

        tk.Button(exf, text="−", command=lambda: nudge_ev(-0.3), bg=PANEL, fg=TXT,
                  relief="flat", activebackground=ACC, width=2
                  ).pack(side="left", padx=(8, 2))
        ev_scale = tk.Scale(exf, from_=-4.0, to=4.0, resolution=0.1,
                            orient="horizontal", bg=PANEL, fg=TXT,
                            highlightthickness=0, troughcolor="#333",
                            showvalue=False, sliderrelief="flat", length=330,
                            command=on_ev)
        ev_scale.set(self.ev)
        ev_scale.pack(side="left", padx=2)
        tk.Button(exf, text="+", command=lambda: nudge_ev(0.3), bg=PANEL, fg=TXT,
                  relief="flat", activebackground=ACC, width=2
                  ).pack(side="left", padx=(2, 4))
        ev_lbl.pack(side="left")
        tk.Button(exf, text="0", command=lambda: ev_scale.set(0.0), bg=PANEL,
                  fg=TXT, relief="flat", activebackground=ACC, width=2
                  ).pack(side="left", padx=(4, 8))

        def toggle_ae_lock():
            self.send_ae_lock(not self.ae_lock)
            ae_btn.configure(text="AE LOCKED" if self.ae_lock else "AE Lock",
                             bg="#d9a400" if self.ae_lock else PANEL,
                             fg="#000" if self.ae_lock else TXT)
        ae_btn = tk.Button(exf, text="AE Lock", command=toggle_ae_lock, bg=PANEL,
                           fg=TXT, relief="flat", activebackground=ACC,
                           padx=8, pady=3, width=10)
        ae_btn.pack(side="left")
        def _hk(fn):                       # ignore hotkeys while typing in a text box
            return lambda e: None if isinstance(e.widget, tk.Entry) else fn()
        root.bind("[", _hk(lambda: nudge_ev(-0.1)))
        root.bind("]", _hk(lambda: nudge_ev(0.1)))
        root.bind("x", _hk(toggle_ae_lock))

        video = tk.Label(left, bg="black")
        video.pack()

        status = tk.Label(left, text="", bg=BG, fg="#8bd", anchor="w",
                          font=("Consolas", 9))
        status.pack(fill="x", pady=(6, 0))

        # --- right: audio + searchable effects ---
        right = tk.Frame(main, bg=BG)
        right.grid(row=0, column=1, sticky="ns", padx=(12, 0))

        tk.Label(right, text="AUDIO REACTIVITY", bg=BG, fg="#888",
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        arow = tk.Frame(right, bg=BG)
        arow.pack(fill="x", pady=(2, 2))
        devs = [("off", None)] + [(name, idx) for idx, name in AudioEngine.input_devices()]
        dev_var = tk.StringVar()
        d0, n0 = AudioEngine.default_device()
        dev_var.set(n0 if d0 is not None else "off")

        def on_dev(choice):
            idx = dict((n, i) for n, i in devs).get(choice)
            self.audio.start(idx, choice)
        opt = tk.OptionMenu(arow, dev_var, *[n for n, _ in devs], command=on_dev)
        opt.configure(bg=PANEL, fg=TXT, relief="flat", highlightthickness=0,
                      activebackground=ACC, width=26, anchor="w")
        opt["menu"].configure(bg=PANEL, fg=TXT)
        opt.pack(side="left")
        meter = tk.Canvas(right, width=300, height=12, bg="#000", highlightthickness=0)
        meter.pack(fill="x", pady=(3, 8))

        tk.Label(right, text="EFFECTS", bg=BG, fg="#888",
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        search_var = tk.StringVar()
        se = tk.Entry(right, textvariable=search_var, bg=PANEL, fg="#777",
                      insertbackground=TXT, relief="flat")
        se.pack(fill="x", ipady=4, pady=(2, 6))
        se.insert(0, "search effects...")

        def _se_focus(_):
            if se.get() == "search effects...":
                se.delete(0, "end"); se.configure(fg=TXT)

        def _se_unfocus(_):
            if not se.get().strip():
                se.delete(0, "end"); se.insert(0, "search effects..."); se.configure(fg="#777")
        se.bind("<FocusIn>", _se_focus)
        se.bind("<FocusOut>", _se_unfocus)

        # Color Isolate hue picker (for the "Color Isolate" effect)
        huef = tk.Frame(right, bg=BG)
        huef.pack(fill="x", pady=(0, 4))
        tk.Label(huef, text="Isolate hue", bg=BG, fg="#888",
                 font=("Segoe UI", 8)).pack(side="left")
        hue_scale = tk.Scale(huef, from_=0, to=179, orient="horizontal", bg=PANEL,
                             fg=TXT, highlightthickness=0, troughcolor="#333",
                             showvalue=False, sliderrelief="flat",
                             command=lambda v: setattr(self, "iso_hue", int(float(v))))
        hue_scale.set(self.iso_hue)
        hue_scale.pack(side="left", fill="x", expand=True, padx=(6, 0))

        # Color Overlay: pick a tint colour + strength (for the "Color Overlay" fx)
        from tkinter import colorchooser
        ovf = tk.Frame(right, bg=BG)
        ovf.pack(fill="x", pady=(0, 4))
        tk.Label(ovf, text="Overlay", bg=BG, fg="#888",
                 font=("Segoe UI", 8)).pack(side="left")
        swatch = tk.Label(ovf, text="  ", bg="#ff0000", width=3, relief="flat")
        swatch.pack(side="left", padx=(6, 4))

        def pick_color():
            res = colorchooser.askcolor(color=swatch.cget("bg"), parent=root)
            if res and res[0]:
                r, g, bl = (int(c) for c in res[0])
                self.overlay_color = (bl, g, r)         # store BGR
                swatch.configure(bg=res[1])
        tk.Button(ovf, text="Pick", command=pick_color, bg=PANEL, fg=TXT,
                  relief="flat", activebackground=ACC).pack(side="left")
        ov_scale = tk.Scale(ovf, from_=0, to=95, orient="horizontal", bg=PANEL,
                            fg=TXT, highlightthickness=0, troughcolor="#333",
                            showvalue=False, sliderrelief="flat",
                            command=lambda v: setattr(self, "overlay_amt",
                                                      int(float(v)) / 100.0))
        ov_scale.set(int(self.overlay_amt * 100))
        ov_scale.pack(side="left", fill="x", expand=True, padx=(6, 0))

        tk.Label(right, text="rows:  click = on/off    ♪ = react to audio    "
                 "~ = fluctuate", bg=BG, fg="#666",
                 font=("Segoe UI", 7)).pack(anchor="w", pady=(2, 0))

        # scrollable list
        listwrap = tk.Frame(right, bg=BG)
        listwrap.pack(fill="both", expand=True)
        canvas = tk.Canvas(listwrap, bg=BG, highlightthickness=0, width=320, height=300)
        sb = ttk.Scrollbar(listwrap, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

        self._rows = {}

        def make_row(key, label, is_audio):
            row = tk.Frame(inner, bg=PANEL)
            enb = tk.Label(row, text="  " + label, bg=PANEL, fg=TXT, anchor="w",
                           width=16, font=("Segoe UI", 10))
            enb.pack(side="left", fill="x", expand=True, padx=(2, 0), pady=1)

            def toggle_on(_=None):
                self.fx[key]["on"] = not self.fx[key]["on"]
                on = self.fx[key]["on"]
                row.configure(bg=ACC if on else PANEL)
                enb.configure(bg=ACC if on else PANEL)
            for wdg in (row, enb):
                wdg.bind("<Button-1>", toggle_on)

            # ~ = fluctuate (breathe params); on EVERY effect
            flx = tk.Label(row, text="~", bg=PANEL, fg="#777",
                           font=("Segoe UI", 12, "bold"), width=2)

            def toggle_fl(_=None):
                self.fx[key]["fluctuate"] = not self.fx[key]["fluctuate"]
                flx.configure(fg="#fc6" if self.fx[key]["fluctuate"] else "#777")
            flx.bind("<Button-1>", toggle_fl)
            flx.pack(side="right", padx=(0, 4))

            # ♪ = react to audio (non-audio effects) / audio-native tag
            if is_audio:
                tk.Label(row, text="♪", bg=PANEL, fg="#7fd",
                         font=("Segoe UI", 9), width=2).pack(side="right")
            else:
                rea = tk.Label(row, text="♪", bg=PANEL, fg="#777",
                               font=("Segoe UI", 9, "bold"), width=2)

                def toggle_re(_=None):
                    self.fx[key]["reactive"] = not self.fx[key]["reactive"]
                    rea.configure(fg="#7fd" if self.fx[key]["reactive"] else "#777")
                rea.bind("<Button-1>", toggle_re)
                rea.pack(side="right")
            return row

        for key, label, is_audio in self.EFFECTS:
            self._rows[key] = (make_row(key, label, is_audio), label)

        def refresh(*_):
            q = search_var.get().strip().lower()
            if q == "search effects...":
                q = ""
            for key, _l, _a in self.EFFECTS:
                row, label = self._rows[key]
                if q in label.lower():
                    row.pack(fill="x", pady=1)
                else:
                    row.pack_forget()
        search_var.trace_add("write", refresh)
        refresh()

        # keys
        root.bind("q", lambda e: on_close())
        root.bind("<Escape>", lambda e: on_close())

        def on_close():
            self.stop = True
            self.audio.stop()
            try:
                cv2.destroyAllWindows()
            except Exception:
                pass
            root.after(150, root.destroy)
        root.protocol("WM_DELETE_WINDOW", on_close)

        # start audio with default device
        if d0 is not None:
            self.audio.start(d0, n0)

        def tick():
            if self.stop:
                return
            f = self.latest
            if f is not None:
                box = self._letterbox(f, BOX_W, BOX_H)
                rgb = cv2.cvtColor(box, cv2.COLOR_BGR2RGB)
                imgtk = ImageTk.PhotoImage(Image.fromarray(rgb))
                video.imgtk = imgtk
                video.configure(image=imgtk)
            # clean pop-out window for OBS "Window Capture" (no panel chrome)
            if self.show_output and f is not None:
                o = f
                if o.shape[1] > 1280:
                    o = cv2.resize(o, (1280, int(1280 * o.shape[0] / o.shape[1])))
                cv2.imshow("Phone Camera Feed", o)
                cv2.waitKey(1)
                self._out_open = True
            elif self._out_open and not self.show_output:
                cv2.destroyWindow("Phone Camera Feed")
                self._out_open = False
            # second camera: clean window "Phone Camera 2 Feed" for OBS Window Capture
            dual_btn.configure(bg=ACC if self.dual else PANEL)
            f2 = self._raw2 if self.dual else None
            if f2 is not None:
                if f2.shape[1] > 1280:
                    f2 = cv2.resize(f2, (1280, int(1280 * f2.shape[0] / f2.shape[1])))
                cv2.imshow("Phone Camera 2 Feed", f2)
                cv2.waitKey(1)
                self._out2_open = True
            elif self._out2_open and not self.dual:
                cv2.destroyWindow("Phone Camera 2 Feed")
                self._out2_open = False
            # audio meter
            a = self.audio.snapshot()
            meter.delete("all")
            meter.create_rectangle(0, 0, 300 * a["level"], 12, fill="#2ec7ff", outline="")
            meter.create_rectangle(0, 0, 300 * a["bass"], 4, fill="#ff5555", outline="")
            on_fx = [k for k, v in self.fx.items() if v["on"]]
            status.configure(
                text=f"{self.status} | {self.fps:4.1f}fps | {self.active_decoder} | "
                     f"audio:{self.audio.name[:16]} lvl {a['level']:.2f} "
                     f"note {a['note']:>2} | fx:{len(on_fx)}"
                     + (f" | {self.status2}" if self.status2 else ""))
            root.after(33, tick)

        tick()
        root.mainloop()
        self.stop = True

    def run(self):
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.output_loop, daemon=True).start()
        threading.Thread(target=self.cam2_worker, daemon=True).start()
        try:
            self.run_ui()
        finally:
            self.stop = True
            self.audio.stop()
            time.sleep(0.3)
            if self.adb_ok:
                self.sh("shell", "am", "force-stop", PACKAGE)
                if not self.wifi:
                    self.sh("forward", "--remove-all")
            print("[+] Stopped.")


def main():
    ap = argparse.ArgumentParser(description="OwnCam receiver + effects + audio.")
    ap.add_argument("--serial", default=None)
    ap.add_argument("--wifi", default=None, metavar="PHONE_IP",
                    help="Stream wirelessly: direct TCP to the phone's LAN IP "
                         "(e.g. --wifi 192.168.1.50). Lower latency than USB. "
                         "Auto-starts the app if wireless debugging is reachable; "
                         "otherwise just open the OwnCam app on the phone.")
    ap.add_argument("--dual", action="store_true",
                    help="Also stream the phone's other lens (front + back at once) "
                         "into a second window 'Phone Camera 2 Feed'. Needs a phone "
                         "whose hardware allows two cameras at the same time.")
    ap.add_argument("--cam2", default=None, metavar="IP",
                    help="Use a SECOND phone running OwnCam as camera 2 (implies --dual).")
    ap.add_argument("--no-vcam", action="store_true")
    ap.add_argument("--decoder", choices=["auto", "cuda", "d3d11va", "software"], default="auto")
    ap.add_argument("--vcam-fps", type=int, default=30)
    ap.add_argument("--cam-size", default=None)
    ap.add_argument("--cam-fps", type=int, default=None)
    ap.add_argument("--cam-bitrate", type=int, default=None)
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    adb = find_adb()
    subprocess.run([adb, "start-server"], capture_output=True)
    devs = list_devices(adb)
    if args.list:
        print("\n".join("   " + d for d in devs) or "no devices")
        return

    host = "127.0.0.1"
    serial = None
    adb_ok = True
    if args.wifi:
        # Wireless mode: parse "IP" or "IP:PORT" (port is for adb control, not video).
        if args.wifi.lower() == "auto":
            print("[+] Looking for the OwnCam app on this network...")
            found = discover_phone()
            if not found:
                sys.exit("Could not find the phone automatically.\n"
                         "  1) Open the OwnCam app on the phone.\n"
                         "  2) Phone + PC on the same Wi-Fi (or PC joined to the "
                         "phone's hotspot).\n"
                         "  3) Run again and type the IP shown in the app.")
            print(f"[+] Found {found[1]} at {found[0]}")
            args.wifi = found[0]
        host = args.wifi.split(":")[0]
        adb_port = args.wifi.split(":")[1] if ":" in args.wifi else "5555"
        # Optional: adb over the network so the app can be auto-started/stopped
        # (needs "Wireless debugging" on the phone). Video never goes through adb.
        serial = adb_wifi_connect(adb, host, adb_port)
        adb_ok = serial is not None
        if adb_ok:
            print(f"[+] WiFi + adb control via {serial} (app auto-start on).")
        else:
            serial = None
            print(f"[+] WiFi direct to {host}:{PORT}. "
                  f"Open the OwnCam app on your phone to start streaming.")
    else:
        if not devs:
            sys.exit("No authorized device. Check USB cable + USB debugging. "
                     "(Or go wireless: --wifi <PHONE_IP>)")
        serial = args.serial or devs[0]
        if args.serial and args.serial not in devs:
            sys.exit(f"Serial {args.serial} not attached.")

    try:
        import av  # noqa
        import cv2  # noqa
        from PIL import Image  # noqa
    except ImportError:
        sys.exit("Missing deps: pip install av opencv-python numpy pyvirtualcam pillow sounddevice")

    cam_opts = {}
    if args.cam_size:
        w, h = args.cam_size.lower().split("x")
        cam_opts["w"], cam_opts["h"] = int(w), int(h)
    if args.cam_fps:
        cam_opts["fps"] = args.cam_fps
    if args.cam_bitrate:
        cam_opts["bitrate"] = args.cam_bitrate

    OwnCam(adb, serial, use_vcam=not args.no_vcam, decoder=args.decoder,
           vcam_fps=args.vcam_fps, cam_opts=cam_opts,
           host=host, adb_ok=adb_ok,
           dual=args.dual or bool(args.cam2), cam2_host=args.cam2).run()


if __name__ == "__main__":
    main()
