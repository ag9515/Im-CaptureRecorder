# -*- coding: utf-8 -*-
"""
Im CaptureRecorder - high-quality, high-frame-rate screen recorder for Windows 10 / 11

How it works (the same approach as NVIDIA ShadowPlay)
  * Capture : Windows Desktop Duplication API (FFmpeg ddagrab)
              Frames are taken straight from GPU memory, so the CPU does very little.
  * Encoding: NVIDIA NVENC / AMD AMF hardware encoder (CPU x264 if there is none)
              A dedicated chip on the GPU does the work, so games keep their frame rate.
  * Sound   : WASAPI loopback (system sound) and microphone are recorded separately as 32-bit float,
              then trimmed to the start of the video and merged. WAV files for sound work can be kept.

Needs: Python 3.9+, FFmpeg 6.0+ (gyan.dev full build recommended), PyAudioWPatch
"""
from __future__ import annotations

import collections
import ctypes
import datetime
import glob
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from array import array

IS_WIN = os.name == "nt"
if IS_WIN:
    from ctypes import wintypes

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:  # so --selftest also runs without tkinter
    tk = ttk = filedialog = messagebox = None

try:
    import pyaudiowpatch as pyaudio
    AUDIO_OK, AUDIO_ERR = True, ""
except Exception as _e:  # noqa: BLE001
    pyaudio = None
    AUDIO_OK, AUDIO_ERR = False, str(_e)

APP_TITLE = "Im CaptureRecorder"
APP_VERSION = "1.2"


# =============================================================================
# Paths, log, settings
# =============================================================================
FROZEN = bool(getattr(sys, "frozen", False))   # True in ImCaptureRecorder.exe


def _app_dir():
    if FROZEN:
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _app_dir()


def _data_dir():
    """Next to recorder.py if that folder is writable. The exe always uses AppData, so it leaves nothing in Downloads."""
    try:
        if FROZEN:
            raise OSError
        probe = os.path.join(APP_DIR, ".write_test")
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        return APP_DIR
    except OSError:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "ImCaptureRecorder")
        os.makedirs(d, exist_ok=True)
        return d


DATA_DIR = _data_dir()
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
LOG_PATH = os.path.join(DATA_DIR, "recorder.log")
_log_lock = threading.Lock()


def rotate_log():
    try:
        if os.path.getsize(LOG_PATH) > 3 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except OSError:
        pass


def log(msg):
    stamp = datetime.datetime.now().strftime("%m-%d %H:%M:%S.%f")[:-3]
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                for line in str(msg).splitlines() or [""]:
                    f.write(f"[{stamp}] {line}\n")
        except OSError:
            pass


def default_out_dir():
    home = os.path.expanduser("~")
    videos = os.path.join(home, "Videos")
    return os.path.join(videos if os.path.isdir(videos) else home, "ImCaptureRecorder")


DEFAULT_DEV = "Windows default device"

DEFAULTS = {
    "monitor": 0,
    "fps": 60,
    "quality": "best",
    "encoder": "",
    "container": "mp4",
    "mouse": True,
    "sys_audio": True,
    "sys_device": DEFAULT_DEV,
    "mic": False,
    "mic_device": DEFAULT_DEV,
    "wav_export": True,
    "sync_ms": 0,
    "hotkey": "Ctrl+Alt+F9",
    "out_dir": default_out_dir(),
    "hide_window": True,
    "overlay": True,
    "keep_temp": False,
    "capture_mode": "monitor",
    "region_rect": None,
}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            s.update({k: v for k, v in data.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
    except OSError as e:
        log(f"settings save failed: {e}")


# =============================================================================
# Running processes
# =============================================================================
CREATE_NO_WINDOW = 0x08000000
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000


def popen_kwargs(extra_flags=0):
    if IS_WIN:
        return {"creationflags": CREATE_NO_WINDOW | extra_flags}
    return {}


def run_cmd(args, timeout=60):
    r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, **popen_kwargs())
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def cmdline(args):
    return subprocess.list2cmdline([str(a) for a in args])


# =============================================================================
# Finding FFmpeg and checking what it can do
# =============================================================================
def find_ffmpeg():
    exe = "ffmpeg.exe" if IS_WIN else "ffmpeg"
    cands = [os.path.join(APP_DIR, exe),
             os.path.join(APP_DIR, "ffmpeg", "bin", exe),
             os.path.join(APP_DIR, "bin", exe)]
    cands += sorted(glob.glob(os.path.join(APP_DIR, "ffmpeg*", "bin", exe)), reverse=True)
    w = shutil.which("ffmpeg")
    if w:
        cands.append(w)
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(os.path.join(la, "Microsoft", "WinGet", "Links", exe))
        cands += sorted(glob.glob(os.path.join(la, "Microsoft", "WinGet", "Packages",
                                               "Gyan.FFmpeg*", "*", "bin", exe)), reverse=True)
    cands += [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
              os.path.join(os.path.expanduser("~"), "scoop", "shims", "ffmpeg.exe")]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


FFMPEG_PAGE = "https://www.gyan.dev/ffmpeg/builds/"


def install_ffmpeg():
    """Install FFmpeg (Gyan.FFmpeg, full build) with winget in its own console window, so the download is visible.
    Returns the path of ffmpeg.exe, or None."""
    winget = shutil.which("winget")
    if not winget:
        log("install ffmpeg: winget not found")
        return None
    args = [winget, "install", "-e", "--id", "Gyan.FFmpeg", "--source", "winget",
            "--accept-source-agreements", "--accept-package-agreements"]
    log("install ffmpeg: " + cmdline(args))
    try:
        rc = subprocess.run(args, creationflags=subprocess.CREATE_NEW_CONSOLE).returncode
    except OSError as e:
        log(f"install ffmpeg failed: {e}")
        return None
    ff = find_ffmpeg()
    log(f"install ffmpeg: exit code {rc}, found {ff}")
    return ff


def ffmpeg_version(ffmpeg):
    try:
        _, out, _ = run_cmd([ffmpeg, "-hide_banner", "-version"], 15)
        first = out.splitlines()[0] if out else ""
        m = re.search(r"ffmpeg version (\S+)", first)
        return m.group(1) if m else first[:40]
    except Exception:  # noqa: BLE001
        return "?"


def has_ddagrab(ffmpeg):
    try:
        _, out, _ = run_cmd([ffmpeg, "-hide_banner", "-filters"], 15)
        return re.search(r"\sddagrab\s", out) is not None
    except Exception:  # noqa: BLE001
        return False


#            key           label                                            family   codec
ENCODERS = [("h264_nvenc", "H.264 · NVIDIA  (most compatible, recommended)", "nvenc", "h264"),
            ("hevc_nvenc", "HEVC/H.265 · NVIDIA  (same quality, smaller file)", "nvenc", "hevc"),
            ("av1_nvenc",  "AV1 · NVIDIA  (RTX 40 or newer, smallest file)", "nvenc", "av1"),
            ("h264_amf",   "H.264 · AMD",                                     "amf",   "h264"),
            ("hevc_amf",   "HEVC/H.265 · AMD",                                "amf",   "hevc"),
            ("av1_amf",    "AV1 · AMD  (RX 7000 or newer)",                  "amf",   "av1"),
            ("libx264",    "H.264 · CPU  (only if there is no GPU encoder)", "cpu",   "h264")]
ENC_BY_KEY = {e[0]: e for e in ENCODERS}

#             key         label                                        CQ/QP value (lower = better quality)
QUALITIES = [("best",     "Best: looks the same as the original (recommended)", {"h264": 15, "hevc": 17, "av1": 21}),
             ("high",     "High: smaller file",                        {"h264": 19, "hevc": 21, "av1": 26}),
             ("normal",   "Normal: saves space",                       {"h264": 23, "hevc": 25, "av1": 31}),
             ("lossless", "Lossless: very large file (for editing)",   {"h264": 12, "hevc": 14, "av1": 16})]
Q_BY_KEY = {q[0]: q for q in QUALITIES}

CONTAINERS = [("mp4", "MP4: plays anywhere (recommended)"),
              ("mov", "MOV: for Pro Tools and Mac editing (24-bit PCM audio)"),
              ("mkv", "MKV: 24-bit PCM audio, general use")]

FPS_CHOICES = ["30", "60", "90", "120", "144", "165", "240"]


def probe_encoders(ffmpeg):
    """Run a short real encode and return only the encoders that work (this also checks the driver and GPU)."""
    try:
        _, enc_list, _ = run_cmd([ffmpeg, "-hide_banner", "-encoders"], 15)
    except Exception:  # noqa: BLE001
        return []
    ok = []
    for key, *_ in ENCODERS:
        if not re.search(r"\s" + re.escape(key) + r"\s", enc_list):
            continue
        try:
            rc, _, err = run_cmd([ffmpeg, "-hide_banner", "-loglevel", "error",
                                  "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=30",
                                  "-frames:v", "3", "-c:v", key, "-f", "null", "-"], 25)
        except subprocess.TimeoutExpired:
            rc, err = -1, "timeout"
        if rc == 0:
            ok.append(key)
        else:
            log(f"encoder {key} not usable: {err.strip()[-300:]}")
    return ok


def dxgi_outputs():
    """Get the desktop coordinates of the monitors on graphics card 0 through DXGI.
    The order matches ddagrab(output_idx), so region coordinates line up exactly."""
    if not IS_WIN:
        return None
    from ctypes import POINTER, WINFUNCTYPE, Structure, byref, c_long, c_ubyte, c_uint, c_ulong, c_ushort, c_void_p

    class GUID(Structure):
        _fields_ = [("Data1", c_ulong), ("Data2", c_ushort), ("Data3", c_ushort), ("Data4", c_ubyte * 8)]

    class RECTL(Structure):
        _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]

    class OUTDESC(Structure):
        _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("DesktopCoordinates", RECTL),
                    ("AttachedToDesktop", wintypes.BOOL), ("Rotation", c_uint), ("Monitor", c_void_p)]

    def method(obj, index, *argtypes):
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        fn = WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])
        return lambda *a: fn(obj, *a)

    def release(obj):
        if obj:
            vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
            WINFUNCTYPE(c_ulong, c_void_p)(vtbl[2])(obj)

    iid = GUID(0x770AAE78, 0xF26F, 0x4DBA, (c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))
    factory, adapter = c_void_p(), c_void_p()
    try:
        create = ctypes.windll.dxgi.CreateDXGIFactory1
        create.argtypes = [POINTER(GUID), POINTER(c_void_p)]
        create.restype = c_long
        if create(byref(iid), byref(factory)) != 0 or not factory:
            return None
        if method(factory, 12, c_uint, POINTER(c_void_p))(0, byref(adapter)) != 0:   # EnumAdapters1
            return None
        outs = []
        for i in range(16):
            out = c_void_p()
            if method(adapter, 7, c_uint, POINTER(c_void_p))(i, byref(out)) != 0:   # EnumOutputs
                break
            try:
                d = OUTDESC()
                if method(out, 7, POINTER(OUTDESC))(byref(d)) == 0 and d.AttachedToDesktop:   # GetDesc
                    rc = d.DesktopCoordinates
                    outs.append({"idx": i, "x": rc.left, "y": rc.top, "w": rc.right - rc.left,
                                 "h": rc.bottom - rc.top, "name": d.DeviceName,
                                 "primary": rc.left == 0 and rc.top == 0})
            finally:
                release(out)
        return outs
    except Exception as e:  # noqa: BLE001
        log(f"dxgi enumeration failed: {e}")
        return None
    finally:
        release(adapter)
        release(factory)


def _ddagrab_probe(ffmpeg, i):
    """Open monitor i with ddagrab. Returns (w, h), or None if it fails."""
    args = [ffmpeg, "-hide_banner", "-loglevel", "info", "-filter_complex",
            f"ddagrab=output_idx={i}:framerate=10,hwdownload,format=bgra",
            "-frames:v", "1", "-f", "null", "-"]
    try:
        rc, _, err = run_cmd(args, 15)
    except subprocess.TimeoutExpired:
        log(f"monitor probe {i}: timeout")
        return None
    if rc != 0:
        if i == 0:
            log("monitor probe 0 failed:\n" + err[-1500:])
        return None
    w = h = 0
    for line in err.splitlines():
        if "Video:" in line:
            m = re.search(r"(?<![0-9x])(\d{3,5})x(\d{3,5})(?![0-9])", line)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
    return (w, h)


def probe_monitors(ffmpeg, max_n=6):
    """[{idx, x, y, w, h, primary}]; x/y are desktop coordinates (None if unknown)."""
    outs = dxgi_outputs()
    if outs:
        return outs if _ddagrab_probe(ffmpeg, outs[0]["idx"]) else []
    mons = []
    for i in range(max_n):
        r = _ddagrab_probe(ffmpeg, i)
        if r is None:
            break
        mons.append({"idx": i, "x": None, "y": None, "w": r[0], "h": r[1], "primary": i == 0})
    return mons


# =============================================================================
# Building the recording command
# =============================================================================
def nvenc_preset(w, h, fps):
    """Faster preset for more pixels per second (avoids dropped frames). The CQ value sets the quality."""
    px = max(1, w) * max(1, h) * fps
    if px <= 1920 * 1080 * 60:
        return "p6"
    if px <= 2560 * 1440 * 60:
        return "p5"
    if px <= 3840 * 2160 * 60:
        return "p4"
    return "p3"


def build_capture_filter(mon_idx, fps, mouse, family, compat, region=None):
    f = f"ddagrab=output_idx={mon_idx}:framerate={fps}:draw_mouse={1 if mouse else 0}"
    if region:   # region: offset from the monitor's top left + size (even numbers)
        ox, oy, w, h = (int(v) for v in region)
        f += f":video_size={w}x{h}:offset_x={ox}:offset_y={oy}"
    if family == "cpu":
        # GPU -> system memory -> CPU encoding, with correct BT.709 colour conversion.
        f += ",hwdownload,format=bgra,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
    elif compat:
        # Fallback path for laptops with two GPUs, where the direct GPU path fails
        f += ",hwdownload,format=bgra"
    return f


def build_encoder_args(enc_key, quality, w, h, fps):
    _, _, family, group = ENC_BY_KEY[enc_key]
    qmap = Q_BY_KEY.get(quality, Q_BY_KEY["best"])[2]
    q = qmap[group]
    gop = str(max(1, int(round(fps))))  # a keyframe every second -> smooth scrubbing in editors
    if family == "nvenc":
        a = ["-c:v", enc_key]
        if quality == "lossless" and group in ("h264", "hevc"):
            a += ["-preset", "p2", "-tune", "lossless"]
        else:
            a += ["-preset", nvenc_preset(w, h, fps), "-tune", "hq",
                  "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-spatial-aq", "1"]
            if group == "h264":
                a += ["-profile:v", "high"]
        # NVENC uses the BT.601 matrix to turn RGB into YUV -> tag the container the same way
        a += ["-bf", "0", "-g", gop,
              "-colorspace", "bt470bg", "-color_primaries", "bt709",
              "-color_trc", "bt709", "-color_range", "tv"]
        return a
    if family == "amf":
        qi = q - 3 if quality == "lossless" else q
        if group == "av1":
            qi = min(255, qi * 4)  # AV1 AMF QP goes from 0 to 255
        return ["-c:v", enc_key, "-usage", "transcoding", "-quality", "quality",
                "-rc", "cqp", "-qp_i", str(qi), "-qp_p", str(qi + (4 if group == "av1" else 1)),
                "-bf", "0", "-g", gop]
    # CPU
    crf = 0 if quality == "lossless" else q
    return ["-c:v", "libx264", "-preset", "ultrafast" if quality == "lossless" else "veryfast",
            "-crf", str(crf), "-bf", "0", "-g", gop,
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv"]


def build_video_cmd(ffmpeg, capture_filter, enc_args, fps, out_path):
    return [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "warning", "-y",
            "-progress", "pipe:1", "-stats_period", "0.1",
            "-filter_complex", capture_filter,
            *enc_args,
            "-fps_mode", "cfr", "-r", str(fps),   # constant frame rate (CFR) for editing
            "-f", "matroska", out_path]           # MKV while recording (the file survives a crash)


# =============================================================================
# Writing audio (32-bit float WAV)
# =============================================================================
WAV_HEADER_BYTES = 58


class FloatWavWriter:
    """32-bit float WAV. The header is updated every 2 s, so the file opens even after a crash."""

    def __init__(self, path, rate, channels):
        self.path, self.rate, self.ch = path, int(rate), int(channels)
        self.nbytes = 0
        self.f = open(path, "wb", buffering=1024 * 1024)
        self.f.write(self._header())

    def _header(self):
        block = 4 * self.ch
        data_size = min(self.nbytes, 0xFFFFFFFF - 64)
        fmt = struct.pack("<HHIIHHH", 3, self.ch, self.rate, self.rate * block, block, 32, 0)
        riff_size = 4 + (8 + 18) + (8 + 4) + (8 + data_size)
        hdr = (b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
               + b"fmt " + struct.pack("<I", 18) + fmt
               + b"fact" + struct.pack("<II", 4, (data_size // block) & 0xFFFFFFFF)
               + b"data" + struct.pack("<I", data_size))
        assert len(hdr) == WAV_HEADER_BYTES
        return hdr

    def write(self, data):
        self.f.write(data)
        self.nbytes += len(data)

    def update_header(self):
        pos = self.f.tell()
        self.f.seek(0)
        self.f.write(self._header())
        self.f.seek(pos)

    def close(self):
        if self.f:
            self.update_header()
            self.f.close()
            self.f = None


def strip_loopback(name):
    return name.replace(" [Loopback]", "").strip()


def list_audio_devices():
    """(system sound device names, microphone names)"""
    if not AUDIO_OK:
        return [], []
    p = pyaudio.PyAudio()
    try:
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        outs, mics = [], []
        for i in range(p.get_device_count()):
            d = p.get_device_info_by_index(i)
            if d.get("hostApi") != wasapi["index"]:
                continue
            if d.get("isLoopbackDevice"):
                outs.append(strip_loopback(d["name"]))
            elif d.get("maxInputChannels", 0) > 0:
                mics.append(d["name"])
        return outs, mics
    finally:
        p.terminate()


def _wasapi_devices(p):
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    devs = [p.get_device_info_by_index(i) for i in range(p.get_device_count())]
    return wasapi, [d for d in devs if d.get("hostApi") == wasapi["index"]]


def resolve_loopback(p, name):
    if name and name != DEFAULT_DEV:
        for d in p.get_loopback_device_info_generator():
            if strip_loopback(d["name"]) == name:
                return d
        log(f"loopback device '{name}' not found, using default")
    return p.get_default_wasapi_loopback()


def resolve_render_for(p, loop_dev):
    target = strip_loopback(loop_dev["name"])
    _, devs = _wasapi_devices(p)
    for d in devs:
        if not d.get("isLoopbackDevice") and d.get("maxOutputChannels", 0) > 0 and d["name"] == target:
            return d
    return None


def resolve_mic(p, name):
    wasapi, devs = _wasapi_devices(p)
    if name and name != DEFAULT_DEV:
        for d in devs:
            if not d.get("isLoopbackDevice") and d.get("maxInputChannels", 0) > 0 and d["name"] == name:
                return d
        log(f"mic '{name}' not found, using default")
    idx = wasapi.get("defaultInputDevice", -1)
    if idx is None or idx < 0:
        raise RuntimeError("There is no default microphone")
    return p.get_device_info_by_index(idx)


class AudioCapture:
    """Record one WASAPI device as float32. Each callback logs its arrival time, used later to align with the video."""

    def __init__(self, p, dev, path, key, title, loopback):
        self.p, self.dev, self.path = p, dev, path
        self.key, self.title, self.loopback = key, title, loopback
        self.rate = int(round(dev["defaultSampleRate"]))
        self.ch = max(1, min(int(dev["maxInputChannels"]), 8))
        self.frames = 0
        self.t_arr = array("d")
        self.n_end = array("q")
        self.q = queue.Queue()
        self.first = threading.Event()
        self.status_flags = 0
        self.stream = self.keepalive = None
        self.keepalive_ok = False
        self.writer = None
        self.th = None

    # called from the PortAudio thread -> do as little as possible
    def _cb(self, in_data, frame_count, time_info, status):
        self.q.put((in_data, time.perf_counter(), status))
        if not self.first.is_set():
            self.first.set()
        return (None, pyaudio.paContinue)

    def start(self):
        self.writer = FloatWavWriter(self.path, self.rate, self.ch)
        if self.loopback:
            self._start_keepalive()
        self.stream = self.p.open(format=pyaudio.paFloat32, channels=self.ch, rate=self.rate,
                                  input=True, input_device_index=self.dev["index"],
                                  frames_per_buffer=max(64, self.rate // 100),
                                  stream_callback=self._cb)
        self.th = threading.Thread(target=self._loop, name=f"audio-{self.key}", daemon=True)
        self.th.start()
        log(f"audio {self.key}: '{self.dev['name']}' {self.rate} Hz {self.ch} ch")

    def _start_keepalive(self):
        """Loopback sends no data while nothing plays, which breaks sync -> keep playing silence."""
        rd = resolve_render_for(self.p, self.dev)
        if not rd:
            log("keepalive: matching output device not found")
            return
        och = max(1, int(rd["maxOutputChannels"]))
        orate = int(round(rd["defaultSampleRate"]))
        cache = {}

        def cb(in_data, n, ti, st):
            b = cache.get(n)
            if b is None:
                b = cache[n] = bytes(n * och * 4)
            return (b, pyaudio.paContinue)

        try:
            self.keepalive = self.p.open(format=pyaudio.paFloat32, channels=och, rate=orate,
                                         output=True, output_device_index=rd["index"],
                                         frames_per_buffer=max(64, orate // 100), stream_callback=cb)
            self.keepalive_ok = True
            log(f"keepalive: playing silence on '{rd['name']}' ({orate} Hz, {och} ch)")
        except Exception as e:  # noqa: BLE001
            self.keepalive = None
            log(f"keepalive open failed: {e}")

    def _loop(self):
        bpf = 4 * self.ch
        last_hdr = time.perf_counter()
        while True:
            item = self.q.get()
            if item is None:
                break
            data, t, st = item
            if st:
                self.status_flags |= st
            self.writer.write(data)
            self.frames += len(data) // bpf
            self.t_arr.append(t)
            self.n_end.append(self.frames)
            if t - last_hdr > 2.0:
                self.writer.update_header()
                last_hdr = t
        self.writer.close()

    def stop(self):
        for s in (self.stream, self.keepalive):
            if s is None:
                continue
            try:
                s.stop_stream()
                s.close()
            except Exception as e:  # noqa: BLE001
                log(f"audio stop: {e}")
        self.stream = self.keepalive = None
        if self.th:
            self.q.put(None)
            self.th.join(15)
            self.th = None

    def analyze(self):
        return analyze_timeline(self.n_end, self.t_arr, self.rate)


def analyze_timeline(n_end, t_arr, rate):
    """
    From the callback arrival times (t) and the running sample count (n), estimate
      - the real sample rate (sound card clock error = drift)
      - the time sample 0 was really recorded (t0)
    Data always arrives after it was recorded, so using the lower bound removes the delay.
    """
    n = len(t_arr)
    if n == 0:
        return None
    s = 1.0 / rate
    if n >= 50:
        mn = sum(n_end) / n
        mt = sum(t_arr) / n
        sxx = sxy = 0.0
        for ni, ti in zip(n_end, t_arr):
            dn = ni - mn
            sxx += dn * dn
            sxy += dn * (ti - mt)
        if sxx > 0 and sxy > 0:
            s = sxy / sxx
    t0 = min(ti - s * ni for ni, ti in zip(n_end, t_arr))
    frames = n_end[-1]
    return {"t0": t0, "real_rate": 1.0 / s, "frames": frames, "dur": frames / rate}


def drift_plan(info, rate):
    """Correct drift only in long recordings. Returns the integer sample rate to use (rate itself if no correction)."""
    ppm = (info["real_rate"] / rate - 1.0) * 1e6
    if info["dur"] >= 60 and 10 <= abs(ppm) <= 1000:
        r_int = int(round(info["real_rate"]))
        return r_int, ppm
    return rate, ppm


def audio_chain(rate, r_int, start_s, dur_s):
    """Trim to video time 0 (or pad the start with silence) and match the video length."""
    parts = []
    if r_int != rate:
        parts += [f"asetrate={r_int}", f"aresample={rate}"]
    total = max(1, int(round(dur_s * rate)))
    if start_s >= 0:
        ss = int(round(start_s * rate))
        parts.append(f"atrim=start_sample={ss}:end_sample={ss + total}")
        parts.append("asetpts=PTS-STARTPTS")
    else:
        d = int(round(-start_s * rate))
        parts.append(f"adelay=delays={d}S:all=1")
        parts.append(f"atrim=end_sample={total}")
        parts.append("asetpts=PTS-STARTPTS")
    parts.append(f"apad=whole_len={total}")
    parts.append(f"atrim=end_sample={total}")
    return ",".join(parts)


def video_tag_args(enc_key, container):
    """HEVC needs the hvc1 tag to open on Mac, in QuickTime and in Pro Tools."""
    if ENC_BY_KEY.get(enc_key, ("", "", "", ""))[3] == "hevc" and container in ("mp4", "mov"):
        return ["-tag:v", "hvc1"]
    return []


def build_final_cmd(ffmpeg, video_path, tracks, container, out_video, wav_export, dur_s, vtag=()):
    """
    tracks: [{path, rate, ch, r_int, start_s, title, wav}]
    The video is copied as is (-c:v copy, no re-encode). Only the sound is aligned and merged.
    """
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", video_path]
    for t in tracks:
        cmd += ["-f", "f32le", "-ar", str(t["rate"]), "-ac", str(t["ch"]),
                "-skip_initial_bytes", str(WAV_HEADER_BYTES), "-i", t["path"]]
    fc = []
    for i, t in enumerate(tracks):
        chain = audio_chain(t["rate"], t["r_int"], t["start_s"], dur_s)
        if wav_export:
            fc.append(f"[{i + 1}:a]{chain},asplit=2[av{i}][aw{i}]")
        else:
            fc.append(f"[{i + 1}:a]{chain}[av{i}]")
    cmd += ["-filter_complex", ";".join(fc), "-map", "0:v:0"]
    for i in range(len(tracks)):
        cmd += ["-map", f"[av{i}]"]
    cmd += ["-c:v", "copy", *vtag]
    if container == "mp4":
        cmd += ["-c:a", "aac", "-b:a", "320k"]
        for i, t in enumerate(tracks):
            if t["ch"] > 2:
                cmd += [f"-ac:a:{i}", "2"]
            if t["rate"] > 96000:
                cmd += [f"-ar:a:{i}", "48000"]
    else:
        cmd += ["-c:a", "pcm_s24le"]
    for i, t in enumerate(tracks):
        cmd += [f"-metadata:s:a:{i}", f"title={t['title']}"]
    cmd += [out_video]
    if wav_export:
        for i, t in enumerate(tracks):
            cmd += ["-map", f"[aw{i}]", "-c:a", "pcm_f32le", t["wav"]]
    return cmd


def probe_duration(ffmpeg, path):
    try:
        _, _, err = run_cmd([ffmpeg, "-hide_banner", "-i", path], 30)
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


# =============================================================================
# Windows helpers
# =============================================================================
def is_admin():
    if not IS_WIN:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def set_gpu_priority(proc):
    """Raise the GPU scheduling priority of the FFmpeg process (fewer dropped frames when a game uses 100% GPU).
    Only works with administrator rights."""
    if not IS_WIN:
        return None
    try:
        f = ctypes.windll.gdi32.D3DKMTSetProcessSchedulingPriorityClass
        f.argtypes = [wintypes.HANDLE, ctypes.c_int]
        f.restype = ctypes.c_long
        for level, name in ((4, "HIGH"), (3, "ABOVE_NORMAL")):
            st = f(int(proc._handle), level)
            log(f"GPU priority {name} -> status 0x{st & 0xFFFFFFFF:08X}  (admin={is_admin()})")
            if st == 0:
                return name
        return None
    except Exception as e:  # noqa: BLE001
        log(f"GPU priority failed: {e}")
        return None


def win_hwnd(widget):
    if not IS_WIN:
        return None
    try:
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        return u.GetAncestor(widget.winfo_id(), 2)  # GA_ROOT
    except Exception:  # noqa: BLE001
        return None


def exclude_from_capture(widget, on=True):
    """WDA_EXCLUDEFROMCAPTURE: visible to you, but not in recordings or screenshots (Windows 10 2004+)."""
    hwnd = win_hwnd(widget)
    if not hwnd:
        return False
    try:
        u = ctypes.windll.user32
        u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.SetWindowDisplayAffinity.restype = wintypes.BOOL
        return bool(u.SetWindowDisplayAffinity(hwnd, 0x11 if on else 0x0))
    except Exception:  # noqa: BLE001
        return False


def make_passive_window(widget):
    """Make a window click-through, without focus and hidden from the taskbar (for the REC mark over a game)."""
    hwnd = win_hwnd(widget)
    if not hwnd:
        return False
    try:
        u = ctypes.windll.user32
        get = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
        put = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
        get.argtypes = [wintypes.HWND, ctypes.c_int]
        get.restype = ctypes.c_ssize_t
        put.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        put.restype = ctypes.c_ssize_t
        ex = get(hwnd, -20)  # GWL_EXSTYLE
        put(hwnd, -20, ex | 0x80 | 0x20 | 0x80000 | 0x08000000)  # TOOLWINDOW|TRANSPARENT|LAYERED|NOACTIVATE
        return True
    except Exception:  # noqa: BLE001
        return False


def flash_window(widget):
    hwnd = win_hwnd(widget)
    if hwnd:
        try:
            fw = ctypes.windll.user32.FlashWindow
            fw.argtypes = [wintypes.HWND, wintypes.BOOL]
            fw(hwnd, True)
        except Exception:  # noqa: BLE001
            pass


def open_path(path, select=False):
    try:
        if IS_WIN:
            if select and os.path.isfile(path):
                subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
            else:
                os.startfile(path)  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", path if not select else os.path.dirname(path)])
    except Exception as e:  # noqa: BLE001
        log(f"open_path failed: {e}")


def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor DPI: window coordinates = real pixels
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


_single_instance_handle = None


def already_running():
    global _single_instance_handle
    if not IS_WIN:
        return False
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateMutexW.restype = wintypes.HANDLE
        _single_instance_handle = k.CreateMutexW(None, False, "ImCaptureRecorder_SingleInstance_Mutex")
        return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return False


# =============================================================================
# Global hotkey (works inside games)
# =============================================================================
VK_NAMES = {"SPACE": 0x20, "PAGEUP": 0x21, "PGUP": 0x21, "PAGEDOWN": 0x22, "PGDN": 0x22,
            "END": 0x23, "HOME": 0x24, "INSERT": 0x2D, "INS": 0x2D, "DELETE": 0x2E, "DEL": 0x2E,
            "PRINTSCREEN": 0x2C, "PRTSC": 0x2C, "PAUSE": 0x13, "SCROLLLOCK": 0x91}
VK_PRETTY = {0x20: "Space", 0x21: "PageUp", 0x22: "PageDown", 0x23: "End", 0x24: "Home",
             0x2D: "Insert", 0x2E: "Delete", 0x2C: "PrintScreen", 0x13: "Pause", 0x91: "ScrollLock"}


def parse_hotkey(text):
    parts = [p for p in text.replace(" ", "").split("+") if p]
    if not parts:
        raise ValueError("The hotkey is empty")
    mods = 0
    for p in parts[:-1]:
        u = p.upper()
        if u in ("CTRL", "CONTROL"):
            mods |= 0x2
        elif u == "ALT":
            mods |= 0x1
        elif u == "SHIFT":
            mods |= 0x4
        elif u in ("WIN", "WINDOWS"):
            mods |= 0x8
        else:
            raise ValueError(f"Unknown modifier key: {p}")
    k = parts[-1].upper()
    if re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", k):
        vk, kname = 0x6F + int(k[1:]), k
    elif re.fullmatch(r"[A-Z0-9]", k):
        vk, kname = ord(k), k
    elif re.fullmatch(r"NUM[0-9]", k):
        vk, kname = 0x60 + int(k[3]), "Num" + k[3]
    elif k in VK_NAMES:
        vk = VK_NAMES[k]
        kname = VK_PRETTY[vk]
    else:
        raise ValueError(f"Unknown key: {parts[-1]}")
    if mods == 0 and not (0x70 <= vk <= 0x87 or vk in (0x13, 0x91, 0x2C)):
        raise ValueError("Only F1-F24, Pause, ScrollLock and PrintScreen work without a modifier key")
    names = [n for bit, n in ((0x2, "Ctrl"), (0x1, "Alt"), (0x4, "Shift"), (0x8, "Win")) if mods & bit]
    return mods, vk, "+".join(names + [kname])


class HotkeyThread(threading.Thread):
    WM_HOTKEY, WM_QUIT, MOD_NOREPEAT = 0x0312, 0x0012, 0x4000

    def __init__(self, mods, vk, on_press, on_result):
        super().__init__(name="hotkey", daemon=True)
        self.mods, self.vk = mods, vk
        self.on_press, self.on_result = on_press, on_result
        self.tid = None

    def run(self):
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        self.tid = k.GetCurrentThreadId()
        msg = wintypes.MSG()
        u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # creates the message queue
        ok = bool(u.RegisterHotKey(None, 1, self.mods | self.MOD_NOREPEAT, self.vk))
        self.on_result(ok)
        if not ok:
            return
        try:
            while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    self.on_press()
        finally:
            u.UnregisterHotKey(None, 1)

    def stop(self):
        if self.tid:
            ctypes.windll.user32.PostThreadMessageW(self.tid, self.WM_QUIT, 0, 0)
        self.join(2)


# =============================================================================
# Recording session (one FFmpeg for video + audio tracks)
# =============================================================================
class Session:
    def __init__(self, cfg, ffmpeg, emit):
        self.cfg, self.ffmpeg, self.emit = cfg, ffmpeg, emit
        self.lock = threading.Lock()
        self.proc = None
        self.io_threads = []
        self.compat = False
        self.stop_requested = False
        self.tracks = []
        self.pa = None
        self.err_tail = collections.deque(maxlen=40)
        self._err_count = 0
        self._reset_video_stats()

    def _reset_video_stats(self):
        self.video_t0 = None
        self.frames = 0
        self.final_frames = None
        self.dup = 0
        self.drop = 0
        self.fps_inst = 0.0
        self._fr_mark = (0, None)
        self.proc_started = None
        self.gpu_prio = None
        self._prio_tried = False

    # ---------------------------------------------------------------- start
    def start(self):
        c = self.cfg
        os.makedirs(c["out_dir"], exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.base = os.path.join(c["out_dir"], f"REC_{stamp}")
        self.tmp_video = self.base + "_capture.mkv"
        log(f"--- session start {self.base}  cfg={json.dumps(c, ensure_ascii=False)}")

        if (c["sys_audio"] or c["mic"]) and AUDIO_OK:
            self.pa = pyaudio.PyAudio()
            if c["sys_audio"]:
                self._add_track("system", "System Audio", True,
                                lambda: resolve_loopback(self.pa, c["sys_device"]))
            if c["mic"]:
                self._add_track("mic", "Microphone", False,
                                lambda: resolve_mic(self.pa, c["mic_device"]))
            for tr in self.tracks:  # start the video only after audio is really flowing
                if not tr.first.wait(1.5):
                    log(f"audio {tr.key}: no data within 1.5 s")

        with self.lock:
            self._start_ffmpeg()

    def _add_track(self, key, title, loopback, resolver):
        try:
            dev = resolver()
            tr = AudioCapture(self.pa, dev, f"{self.base}_{key}.raw.wav", key, title, loopback)
            tr.start()
            self.tracks.append(tr)
        except Exception as e:  # noqa: BLE001
            log(f"audio {key} start failed: {e}\n{traceback.format_exc()}")
            name = "System sound" if key == "system" else "Microphone"
            self.emit("warn", f"{name} could not be recorded (the video is still recorded): {e}")

    def _start_ffmpeg(self):
        c = self.cfg
        filt = build_capture_filter(c["mon_idx"], c["fps"], c["mouse"], c["family"], self.compat,
                                    c.get("region"))
        enc = build_encoder_args(c["encoder"], c["quality"], c["w"], c["h"], c["fps"])
        cmd = build_video_cmd(self.ffmpeg, filt, enc, c["fps"], self.tmp_video)
        log("video: " + cmdline(cmd))
        self._reset_video_stats()
        self.err_tail.clear()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **popen_kwargs(ABOVE_NORMAL_PRIORITY_CLASS))
        self.proc = proc
        self.proc_started = time.perf_counter()
        self._prio_tried = False
        self.io_threads = [threading.Thread(target=self._read_progress, args=(proc,), daemon=True),
                           threading.Thread(target=self._read_stderr, args=(proc,), daemon=True)]
        for th in self.io_threads:
            th.start()
        threading.Thread(target=self._watch, args=(proc,), daemon=True).start()

    # ---------------------------------------------------------------- reading FFmpeg output
    def _read_progress(self, proc):
        block = {}
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            block[k.strip()] = v.strip()
            if k.strip() == "progress":
                now = time.perf_counter()
                if proc is self.proc:
                    self._on_progress(block, now, v.strip() == "end")
                block = {}

    def _on_progress(self, b, now, end):
        def num(key):
            try:
                return int(b.get(key, ""))
            except ValueError:
                return None

        fr = num("frame") or 0
        us = num("out_time_us")
        if us is None:
            us = num("out_time_ms")  # for older versions (the real unit is µs)
        if fr > 0 and us and us > 0:
            # The minimum of (time now - time inside the video) = the real time video frame 0 was captured
            est = now - us / 1e6
            if self.video_t0 is None or est < self.video_t0:
                self.video_t0 = est
        last_fr, last_t = self._fr_mark
        if last_t is None:
            self._fr_mark = (fr, now)
        elif now - last_t >= 1.0:
            self.fps_inst = (fr - last_fr) / (now - last_t)
            self._fr_mark = (fr, now)
        if fr > 0 and not self._prio_tried and IS_WIN:
            # Priority only works once FFmpeg has created its GPU (D3D11) device -> try after the first frame
            self._prio_tried = True
            proc = self.proc
            threading.Thread(target=lambda: setattr(self, "gpu_prio", set_gpu_priority(proc)),
                             daemon=True).start()
        self.frames = fr
        self.dup = num("dup_frames") or 0
        self.drop = num("drop_frames") or 0
        if end:
            self.final_frames = fr

    def _read_stderr(self, proc):
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            self.err_tail.append(line)
            self._err_count += 1
            if self._err_count <= 200 or self._err_count % 200 == 0:
                log("ffmpeg: " + line)

    def _watch(self, proc):
        rc = proc.wait()
        with self.lock:
            if proc is not self.proc or self.stop_requested:
                return
            log(f"ffmpeg exited unexpectedly rc={rc} frames={self.frames}")
            if not self.compat and self.cfg["family"] != "cpu" and self.frames == 0:
                self.compat = True
                self.emit("info", "The direct GPU mode did not work, so recording restarted in compatibility mode.")
                for th in self.io_threads:
                    th.join(2)
                try:
                    os.remove(self.tmp_video)
                except OSError:
                    pass
                try:
                    self._start_ffmpeg()
                    return
                except Exception as e:  # noqa: BLE001
                    log(f"compat restart failed: {e}")
        tail = "\n".join(list(self.err_tail)[-12:])
        self.emit("fatal", tail or f"FFmpeg stopped (code {rc})")

    # ---------------------------------------------------------------- status
    def elapsed(self):
        if self.video_t0 is not None:
            return max(0.0, time.perf_counter() - self.video_t0)
        return 0.0

    def file_size(self):
        try:
            return os.path.getsize(self.tmp_video)
        except OSError:
            return 0

    # ---------------------------------------------------------------- stop and save
    def _stop_ffmpeg(self):
        with self.lock:
            self.stop_requested = True
            proc = self.proc
        if not proc:
            return
        if proc.poll() is None:
            try:
                proc.stdin.write(b"q")
                proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                log("ffmpeg did not stop with 'q' -> terminate")
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for th in self.io_threads:
            th.join(5)
        try:
            proc.stdin.close()
        except OSError:
            pass

    def _stop_audio(self):
        for tr in self.tracks:
            tr.stop()
        if self.pa:
            try:
                self.pa.terminate()
            except Exception:  # noqa: BLE001
                pass
            self.pa = None

    def abort(self):
        try:
            self._stop_ffmpeg()
        finally:
            self._stop_audio()

    def stop_and_finalize(self):
        self._stop_ffmpeg()   # stop the video first
        self._stop_audio()    # then the sound, so the sound covers the whole video
        return self._finalize()

    def _finalize(self):
        c = self.cfg
        ff = self.ffmpeg
        if not os.path.exists(self.tmp_video) or os.path.getsize(self.tmp_video) < 1024:
            tail = "\n".join(list(self.err_tail)[-8:])
            raise RuntimeError("No video was recorded.\n" + tail)
        fps = c["fps"]
        frames = self.final_frames or self.frames
        dur = frames / fps if frames else (probe_duration(ff, self.tmp_video) or 0)
        if dur <= 0:
            raise RuntimeError("The recording length is unknown. Check the temporary file: " + self.tmp_video)

        out_video = f"{self.base}.{c['container']}"
        t_v0 = self.video_t0 if self.video_t0 is not None else (self.proc_started or 0) + 0.5
        if self.video_t0 is None:
            log("WARNING: video start time unknown, sync may be off")
        specs, notes = [], []
        for tr in self.tracks:
            info = tr.analyze()
            if not info or info["frames"] == 0:
                log(f"audio {tr.key}: no data, skipped")
                notes.append(f"{tr.title}: no data")
                continue
            r_int, ppm = drift_plan(info, tr.rate)
            start_s = (t_v0 - info["t0"]) * (info["real_rate"] / r_int) - c["sync_ms"] / 1000.0
            log(f"audio {tr.key}: frames={info['frames']} dur={info['dur']:.3f}s "
                f"real_rate={info['real_rate']:.3f} ({ppm:+.1f} ppm) r_int={r_int} "
                f"start_offset={start_s * 1000:+.1f} ms flags={tr.status_flags} "
                f"keepalive={('yes' if tr.keepalive_ok else 'NO') if tr.loopback else 'n/a'}")
            if abs(ppm) > 1000:
                notes.append(f"{tr.title}: the sound may have dropped out (check the sync)")
            specs.append({"path": tr.path, "rate": tr.rate, "ch": tr.ch, "r_int": r_int,
                          "start_s": start_s, "title": tr.title,
                          "wav": f"{self.base}_{tr.key}.wav"})

        vtag = video_tag_args(c["encoder"], c["container"])
        if specs:
            cmd = build_final_cmd(ff, self.tmp_video, specs, c["container"], out_video,
                                  c["wav_export"], dur, vtag)
            log("final: " + cmdline(cmd))
            rc, _, err = run_cmd(cmd, timeout=None)
            if rc != 0:
                log("final mux failed:\n" + err)
                raise RuntimeError("Saving (merging) failed. The temporary files were kept.\n" + err[-600:])
        elif c["container"] == "mkv":
            os.replace(self.tmp_video, out_video)
        else:
            rc, _, err = run_cmd([ff, "-hide_banner", "-loglevel", "error", "-y",
                                  "-i", self.tmp_video, "-map", "0", "-c", "copy", *vtag, out_video],
                                 timeout=None)
            if rc != 0:
                raise RuntimeError("Saving failed. The temporary files were kept.\n" + err[-600:])

        if not c["keep_temp"]:
            for p in [self.tmp_video] + [t["path"] for t in specs] + [tr.path for tr in self.tracks]:
                try:
                    if os.path.exists(p) and os.path.abspath(p) != os.path.abspath(out_video):
                        os.remove(p)
                except OSError:
                    pass
        result = {"video": out_video, "dur": dur, "frames": frames, "dup": self.dup,
                  "wavs": [s["wav"] for s in specs] if c["wav_export"] else [],
                  "size": os.path.getsize(out_video) if os.path.exists(out_video) else 0,
                  "notes": notes}
        log(f"saved: {json.dumps(result, ensure_ascii=False)}")
        return result


# =============================================================================
# Region (border window shown on the screen)
# =============================================================================
REGION_MIN_W, REGION_MIN_H = 160, 90


def monitor_at(mons, x, y):
    for m in mons:
        if m.get("x") is None:
            continue
        if m["x"] <= x < m["x"] + m["w"] and m["y"] <= y < m["y"] + m["h"]:
            return m
    return None


def clamp_region(rect, mons):
    """Fit the region inside one monitor with even width and height (ddagrab takes one monitor, encoders take even sizes)."""
    x, y, w, h = (int(round(float(v))) for v in rect)
    cands = [m for m in mons if m.get("x") is not None]
    if not cands:
        return [x, y, w - w % 2, h - h % 2], None
    cx, cy = x + w / 2, y + h / 2
    m = monitor_at(cands, cx, cy)
    if m is None:   # off screen -> use the nearest monitor
        def dist(mm):
            px = min(max(cx, mm["x"]), mm["x"] + mm["w"])
            py = min(max(cy, mm["y"]), mm["y"] + mm["h"])
            return (px - cx) ** 2 + (py - cy) ** 2
        m = min(cands, key=dist)
    w = max(REGION_MIN_W, min(w, m["w"]))
    h = max(REGION_MIN_H, min(h, m["h"]))
    w -= w % 2
    h -= h % 2
    x = min(max(x, m["x"]), m["x"] + m["w"] - w)
    y = min(max(y, m["y"]), m["y"] + m["h"] - h)
    return [x, y, w, h], m


def default_region(mons):
    cands = [m for m in mons if m.get("x") is not None]
    if not cands:
        return [100, 100, 1280, 720]
    m = next((mm for mm in cands if mm.get("primary")), cands[0])
    w, h = min(1280, m["w"]), min(720, m["h"])
    return [m["x"] + (m["w"] - w) // 2, m["y"] + (m["h"] - h) // 2, w, h]


def list_windows(exclude=()):
    """For 'Fit to window': visible windows as (title, content area x, y, w, h), without title bar and border."""
    if not IS_WIN:
        return []
    u = ctypes.windll.user32
    H = wintypes.HWND

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    for name, args in (("IsWindowVisible", [H]), ("IsIconic", [H]), ("GetWindowTextLengthW", [H]),
                       ("GetWindowTextW", [H, wintypes.LPWSTR, ctypes.c_int]),
                       ("GetClientRect", [H, ctypes.POINTER(RECT)]), ("ClientToScreen", [H, ctypes.POINTER(POINT)])):
        getattr(u, name).argtypes = args
    get_ex = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
    get_ex.argtypes = [H, ctypes.c_int]
    get_ex.restype = ctypes.c_ssize_t
    try:
        dwm = ctypes.windll.dwmapi
        dwm.DwmGetWindowAttribute.argtypes = [H, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    except (OSError, AttributeError):
        dwm = None
    skip = {int(h) for h in exclude if h}
    found = []

    def cb(hwnd, _):
        try:
            if not hwnd or int(hwnd) in skip or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
                return True
            if get_ex(hwnd, -20) & 0x80:   # tool window
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            if dwm:
                cloaked = ctypes.c_int(0)
                if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                    return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if not title or title == "Program Manager":
                return True
            rc, pt = RECT(), POINT(0, 0)
            u.GetClientRect(hwnd, ctypes.byref(rc))
            u.ClientToScreen(hwnd, ctypes.byref(pt))
            w, h = rc.right - rc.left, rc.bottom - rc.top
            if w >= REGION_MIN_W and h >= REGION_MIN_H:
                found.append((title, pt.x, pt.y, w, h))
        except Exception:  # noqa: BLE001
            pass
        return True

    u.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, H, wintypes.LPARAM)(cb), 0)
    return found


class RegionFrame:
    """Border around the recording region. The inside is transparent and click-through. Border and handles are drawn outside the region only."""
    M, B, HS = 10, 4, 10            # window margin, border width, handle size
    KEY = "#fe00fe"                 # this colour becomes transparent
    BG = "#1e1f22"
    IDLE, REC = "#2ecc71", "#ff3b30"
    PRESETS = [(3840, 2160), (2560, 1440), (1920, 1080), (1600, 900), (1280, 720),
               (1080, 1920), (1080, 1080)]
    CURSORS = {"n": "sb_v_double_arrow", "s": "sb_v_double_arrow", "w": "sb_h_double_arrow",
               "e": "sb_h_double_arrow", "nw": "size_nw_se", "se": "size_nw_se",
               "ne": "size_ne_sw", "sw": "size_ne_sw"}

    def __init__(self, app, rect):
        self.app = app
        self.rect = list(rect)
        self.locked = self.visible = self.excluded = self.bar_inside = False
        self._drag = None
        root, fam = app.root, app.font[0]

        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-transparentcolor", self.KEY)
        except tk.TclError:
            pass
        self.cv = tk.Canvas(self.win, bg=self.KEY, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Motion>", self._hover)
        self.cv.bind("<ButtonPress-1>", lambda e: self._press(e, self._zone(e)))
        self.cv.bind("<B1-Motion>", self._move)
        self.cv.bind("<ButtonRelease-1>", self._release)

        self.bar = tk.Toplevel(root)
        self.bar.withdraw()
        self.bar.overrideredirect(True)
        self.bar.attributes("-topmost", True)
        f = tk.Frame(self.bar, bg=self.BG, padx=6, pady=3)
        f.pack()
        small, bold = (fam, 9), (fam, 10, "bold")
        self.lbl_grip = tk.Label(f, text="⠿ Recording region", fg="#c9c9c9", bg=self.BG, font=small, cursor="fleur")
        self.lbl_size = tk.Label(f, text="", fg="white", bg=self.BG, font=bold, cursor="fleur")
        mb = dict(bg="#34363b", fg="white", activebackground="#4a4d55", activeforeground="white",
                  relief="flat", font=small, padx=8, pady=1, cursor="hand2")
        self.mb_size = tk.Menubutton(f, text="Size ▾", **mb)
        menu = tk.Menu(self.mb_size, tearoff=0, font=small)
        for w, h in self.PRESETS:
            menu.add_command(label=f"{w} × {h}", command=lambda w=w, h=h: self.set_size(w, h))
        self.mb_size["menu"] = menu
        self.mb_win = tk.Menubutton(f, text="Fit to window ▾", **mb)
        self.win_menu = tk.Menu(self.mb_win, tearoff=0, font=small, postcommand=self._fill_windows)
        self.mb_win["menu"] = self.win_menu
        self.lbl_rec = tk.Label(f, text="●  REC", fg="#ff453a", bg=self.BG, font=bold)
        self.lbl_grip.pack(side="left")
        self.lbl_size.pack(side="left", padx=(8, 10))
        self.mb_size.pack(side="left")
        self.mb_win.pack(side="left", padx=(4, 0))
        for w in (self.lbl_grip, self.lbl_size):
            w.bind("<ButtonPress-1>", lambda e: self._press(e, "move"))
            w.bind("<B1-Motion>", self._move)
            w.bind("<ButtonRelease-1>", self._release)

    # ---------------------------------------------------------------- show and hide
    def show(self):
        if self.visible:
            return
        self.visible = True
        self._apply()
        self.win.deiconify()
        if not (self.locked and self.bar_inside and not self.excluded):
            self.bar.deiconify()
        self.app.root.after(150, self._exclude)

    def _exclude(self):
        self.excluded = exclude_from_capture(self.win, True) and exclude_from_capture(self.bar, True)

    def hide(self):
        self.visible = False
        self.win.withdraw()
        self.bar.withdraw()

    def lock(self, on):
        """Red border and locked while recording."""
        self.locked = on
        if on:
            self.mb_size.pack_forget()
            self.mb_win.pack_forget()
            self.lbl_rec.pack(side="left", padx=(6, 0))
            self.lbl_grip.configure(text="Recording region")
        else:
            self.lbl_rec.pack_forget()
            self.mb_size.pack(side="left")
            self.mb_win.pack(side="left", padx=(4, 0))
            self.lbl_grip.configure(text="⠿ Recording region")
        self._redraw()
        self._place_bar()
        if self.visible:
            if on and self.bar_inside and not self.excluded:
                self.bar.withdraw()   # keeps the toolbar out of the recording when it sits inside the region
            elif not on:
                self.bar.deiconify()

    def set_rec_time(self, text):
        self.lbl_rec.configure(text=f"●  REC  {text}")

    # ---------------------------------------------------------------- drawing
    def _apply(self):
        x, y, w, h = self.rect
        M = self.M
        self.win.geometry(f"{w + 2 * M}x{h + 2 * M}+{x - M}+{y - M}")
        self._redraw()
        self.lbl_size.configure(text=f"{w} × {h}")
        self._place_bar()
        self.app._on_region_change(self.rect)

    def _redraw(self):
        c = self.cv
        c.delete("all")
        _, _, w, h = self.rect
        M, B, S = self.M, self.B, self.HS
        col = self.REC if self.locked else self.IDLE
        L, T, R, D = M, M, M + w, M + h       # the region (canvas coordinates); nothing is drawn here
        for box in ((L - B, T - B, R + B, T), (L - B, D, R + B, D + B), (L - B, T, L, D), (R, T, R + B, D)):
            c.create_rectangle(*box, fill=col, width=0)
        c.create_rectangle(L - B - 1, T - B - 1, R + B, D + B, outline="#111111", width=1)
        if not self.locked:
            mx, my = (L + R) // 2, (T + D) // 2
            for x0, y0 in ((L - S, T - S), (mx - S // 2, T - S), (R, T - S), (L - S, my - S // 2),
                           (R, my - S // 2), (L - S, D), (mx - S // 2, D), (R, D)):
                c.create_rectangle(x0, y0, x0 + S, y0 + S, fill=col, outline="#111111", width=1)

    def _place_bar(self):
        self.bar.update_idletasks()
        bw, bh = self.bar.winfo_reqwidth(), self.bar.winfo_reqheight()
        x, y, w, h = self.rect
        M = self.M
        mon = monitor_at(self.app.monitors, x + w / 2, y + h / 2)
        top, bottom = (mon["y"], mon["y"] + mon["h"]) if mon else (-10 ** 6, 10 ** 6)
        left, right = (mon["x"], mon["x"] + mon["w"]) if mon else (-10 ** 6, 10 ** 6)
        if y - M - bh >= top:
            by, inside = y - M - bh, False
        elif y + h + M + bh <= bottom:
            by, inside = y + h + M, False
        else:
            by, inside = y + 6, True
        bx = x + 6 if inside else min(max(x - M, left), right - bw)
        self.bar_inside = inside
        self.bar.geometry(f"+{bx}+{by}")

    # ---------------------------------------------------------------- mouse control
    def _zone(self, e):
        _, _, w, h = self.rect
        M = self.M
        v = "n" if e.y < M else ("s" if e.y >= M + h else "")
        z = "w" if e.x < M else ("e" if e.x >= M + w else "")
        return (v + z) or "move"

    def _hover(self, e):
        self.cv.configure(cursor="" if self.locked else self.CURSORS.get(self._zone(e), "fleur"))

    def _press(self, e, zone):
        if not self.locked:
            self._drag = (zone, e.x_root, e.y_root, list(self.rect))

    def _move(self, e):
        if not self._drag or self.locked:
            return
        zone, sx, sy, (x, y, w, h) = self._drag
        dx, dy = e.x_root - sx, e.y_root - sy
        if zone == "move":
            x, y = x + dx, y + dy
        else:
            if "w" in zone:
                nx = min(x + dx, x + w - REGION_MIN_W)
                w, x = w + (x - nx), nx
            if "e" in zone:
                w = max(REGION_MIN_W, w + dx)
            if "n" in zone:
                ny = min(y + dy, y + h - REGION_MIN_H)
                h, y = h + (y - ny), ny
            if "s" in zone:
                h = max(REGION_MIN_H, h + dy)
        self.rect = [x, y, w - w % 2, h - h % 2]
        self._apply()

    def _release(self, e):
        if self._drag:
            self._drag = None
            self.set_rect(self.rect)

    def set_rect(self, rect):
        self.rect, _ = clamp_region(rect, self.app.monitors)
        self._apply()
        self.app._on_region_change(self.rect, final=True)

    def set_size(self, w, h):
        x, y, w0, h0 = self.rect
        self.set_rect([x + (w0 - w) / 2, y + (h0 - h) / 2, w, h])

    def _fill_windows(self):
        m = self.win_menu
        m.delete(0, "end")
        mine = [self.app.root, self.win, self.bar] + ([self.app.overlay] if self.app.overlay else [])
        wins = list_windows([win_hwnd(x) for x in mine])
        if not wins:
            m.add_command(label="(no window to fit)", state="disabled")
            return
        for title, x, y, w, h in wins[:25]:
            t = title if len(title) <= 40 else title[:39] + "…"
            m.add_command(label=f"{t}    ({w}×{h})", command=lambda r=(x, y, w, h): self.set_rect(list(r)))

    def destroy(self):
        for w in (self.win, self.bar):
            try:
                w.destroy()
            except tk.TclError:
                pass


# =============================================================================
# User interface
# =============================================================================
def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def fmt_size(n):
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


class App:
    RED, RED_DARK, DARK = "#e5383b", "#b8292c", "#2b2d31"

    def __init__(self):
        self.s = load_settings()
        self.events = queue.Queue()
        self.ffmpeg = find_ffmpeg()
        self.monitors, self.encoders = [], []
        self.sys_devs, self.mic_devs = [], []
        self.session = None
        self.state = "probing"
        self.hotkey_thread = None
        self.hotkey_pretty = self.s["hotkey"]
        self.overlay = None
        self.overlay_ok = False
        self.region = None
        self.cfg_region = None
        self.last_output = None
        self.close_after_save = False
        self.pending_fatal = False
        self.asked_ffmpeg = False
        self.cfg_fps = 60
        self._disk_tick = 0

        self.root = tk.Tk()
        self._build_ui()
        self._init_overlay()
        self._load_audio_devices()
        self._register_hotkey(self.s["hotkey"], quiet=True)
        self._start_probe()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self._poll)
        self.root.after(250, self._tick)
        self.root.after(400, self._apply_window_exclusion)

    # ---------------------------------------------------------------- building the UI
    def _build_ui(self):
        r = self.root
        r.title(f"{APP_TITLE} {APP_VERSION}: high-quality screen recording")
        r.resizable(False, False)
        if IS_WIN:
            try:
                r.iconbitmap(default=sys.executable if FROZEN else os.path.join(APP_DIR, "assets", "icon.ico"))
            except tk.TclError:
                pass
        st = ttk.Style(r)
        if IS_WIN:
            try:
                st.theme_use("vista")
            except tk.TclError:
                pass
        fam = "Segoe UI" if IS_WIN else "Noto Sans CJK KR"
        self.font = (fam, 10)
        st.configure(".", font=self.font)
        st.configure("TLabelframe.Label", font=(fam, 10, "bold"))
        st.configure("Hint.TLabel", foreground="#6b6f76", font=(fam, 9))
        st.configure("State.TLabel", font=(fam, 15, "bold"))
        st.configure("Stats.TLabel", font=(fam, 10), foreground="#333")
        r.option_add("*TCombobox*Listbox.font", self.font)

        outer = ttk.Frame(r, padding=(14, 10, 14, 12))
        outer.grid(row=0, column=0, sticky="nsew")
        outer.columnconfigure(0, weight=1)
        self.inputs = []

        def reg(w, normal="normal"):
            self.inputs.append((w, normal))
            return w

        def row_label(parent, text, row):
            ttk.Label(parent, text=text).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)

        # ---- video
        vf = ttk.LabelFrame(outer, text=" Video ", padding=(10, 4, 10, 8))
        vf.grid(row=0, column=0, sticky="we")
        vf.columnconfigure(1, weight=1)
        self.v_capmode = tk.StringVar(value=self.s.get("capture_mode") or "monitor")
        row_label(vf, "Area", 0)
        rf = ttk.Frame(vf)
        rf.grid(row=0, column=1, sticky="w")
        reg(ttk.Radiobutton(rf, text="Whole monitor", value="monitor", variable=self.v_capmode,
                            command=self._on_capmode)).grid(row=0, column=0)
        reg(ttk.Radiobutton(rf, text="Region (for games in a window)", value="region",
                            variable=self.v_capmode, command=self._on_capmode)).grid(row=0, column=1, padx=(14, 0))

        self.v_monitor = tk.StringVar(value="Checking…")
        row_label(vf, "Monitor", 1)
        mf = ttk.Frame(vf)
        mf.grid(row=1, column=1, sticky="we")
        mf.columnconfigure(0, weight=1)
        self.cb_monitor = reg(ttk.Combobox(mf, textvariable=self.v_monitor, state="readonly", width=40), "readonly")
        self.cb_monitor.grid(row=0, column=0, sticky="we")
        self.btn_mon_refresh = reg(ttk.Button(mf, text="↻", width=3, command=self._refresh_monitors))
        self.btn_mon_refresh.grid(row=0, column=1, padx=(6, 0))

        row_label(vf, "Region", 2)
        gf = ttk.Frame(vf)
        gf.grid(row=2, column=1, sticky="we")
        gf.columnconfigure(0, weight=1)
        self.lbl_region = ttk.Label(gf, text="The whole monitor is recorded", style="Hint.TLabel")
        self.lbl_region.grid(row=0, column=0, sticky="w")
        self.btn_region_center = reg(ttk.Button(gf, text="Centre", width=8, command=self._center_region))
        self.btn_region_center.grid(row=0, column=1, padx=(6, 0))

        self.v_fps = tk.StringVar(value=str(self.s["fps"]))
        row_label(vf, "Frame rate", 3)
        ff = ttk.Frame(vf)
        ff.grid(row=3, column=1, sticky="w")
        reg(ttk.Combobox(ff, textvariable=self.v_fps, values=FPS_CHOICES, width=6)).grid(row=0, column=0)
        ttk.Label(ff, text="fps   (up to your monitor's refresh rate; 60 for Pro Tools)", style="Hint.TLabel").grid(
            row=0, column=1, padx=(6, 0))

        self.v_quality = tk.StringVar(value=Q_BY_KEY.get(self.s["quality"], QUALITIES[0])[1])
        row_label(vf, "Quality", 4)
        reg(ttk.Combobox(vf, textvariable=self.v_quality, values=[q[1] for q in QUALITIES],
                         state="readonly", width=40), "readonly").grid(row=4, column=1, sticky="we")

        self.v_encoder = tk.StringVar(value="Checking…")
        row_label(vf, "Encoder", 5)
        self.cb_encoder = reg(ttk.Combobox(vf, textvariable=self.v_encoder, state="readonly", width=40), "readonly")
        self.cb_encoder.grid(row=5, column=1, sticky="we")

        self.v_mouse = tk.BooleanVar(value=self.s["mouse"])
        reg(ttk.Checkbutton(vf, text="Record the mouse cursor", variable=self.v_mouse)).grid(
            row=6, column=1, sticky="w", pady=(2, 0))

        # ---- sound
        af = ttk.LabelFrame(outer, text=" Sound ", padding=(10, 4, 10, 8))
        af.grid(row=1, column=0, sticky="we", pady=(8, 0))
        af.columnconfigure(1, weight=1)
        self.v_sys = tk.BooleanVar(value=self.s["sys_audio"])
        self.v_sys_dev = tk.StringVar(value=self.s["sys_device"])
        reg(ttk.Checkbutton(af, text="System sound", variable=self.v_sys)).grid(row=0, column=0, sticky="w", pady=3)
        self.cb_sys = reg(ttk.Combobox(af, textvariable=self.v_sys_dev, state="readonly", width=36), "readonly")
        self.cb_sys.grid(row=0, column=1, sticky="we", padx=(10, 0))
        self.v_mic = tk.BooleanVar(value=self.s["mic"])
        self.v_mic_dev = tk.StringVar(value=self.s["mic_device"])
        reg(ttk.Checkbutton(af, text="Microphone", variable=self.v_mic)).grid(row=1, column=0, sticky="w", pady=3)
        self.cb_mic = reg(ttk.Combobox(af, textvariable=self.v_mic_dev, state="readonly", width=36), "readonly")
        self.cb_mic.grid(row=1, column=1, sticky="we", padx=(10, 0))
        self.btn_dev_refresh = reg(ttk.Button(af, text="↻", width=3, command=self._load_audio_devices))
        self.btn_dev_refresh.grid(row=0, column=2, rowspan=2, padx=(6, 0))

        self.v_wav = tk.BooleanVar(value=self.s["wav_export"])
        reg(ttk.Checkbutton(af, text="Also save WAV files for sound work  (32-bit float, aligned to video time 0)",
                            variable=self.v_wav)).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        sf = ttk.Frame(af)
        sf.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(sf, text="Sync offset").grid(row=0, column=0)
        self.v_sync = tk.StringVar(value=str(self.s["sync_ms"]))
        reg(ttk.Spinbox(sf, from_=-500, to=500, increment=5, textvariable=self.v_sync, width=6)).grid(
            row=0, column=1, padx=6)
        ttk.Label(sf, text="ms   (+ later / − earlier sound, usually 0)", style="Hint.TLabel").grid(row=0, column=2)

        # ---- output
        of = ttk.LabelFrame(outer, text=" Output ", padding=(10, 4, 10, 8))
        of.grid(row=2, column=0, sticky="we", pady=(8, 0))
        of.columnconfigure(1, weight=1)
        cont_label = dict(CONTAINERS).get(self.s["container"], CONTAINERS[0][1])
        self.v_container = tk.StringVar(value=cont_label)
        row_label(of, "File type", 0)
        reg(ttk.Combobox(of, textvariable=self.v_container, values=[c[1] for c in CONTAINERS],
                         state="readonly", width=40), "readonly").grid(row=0, column=1, columnspan=3, sticky="we")
        self.v_outdir = tk.StringVar(value=self.s["out_dir"])
        row_label(of, "Folder", 1)
        ttk.Entry(of, textvariable=self.v_outdir, state="readonly", width=34).grid(row=1, column=1, sticky="we")
        reg(ttk.Button(of, text="Change", width=8, command=self._choose_dir)).grid(row=1, column=2, padx=(6, 0))
        ttk.Button(of, text="Open", width=6, command=self._open_out_dir).grid(row=1, column=3, padx=(4, 0))
        self.lbl_disk = ttk.Label(of, text="", style="Hint.TLabel")
        self.lbl_disk.grid(row=2, column=1, columnspan=3, sticky="w")

        # ---- other
        xf = ttk.LabelFrame(outer, text=" Other ", padding=(10, 4, 10, 8))
        xf.grid(row=3, column=0, sticky="we", pady=(8, 0))
        xf.columnconfigure(1, weight=1)
        row_label(xf, "Hotkey", 0)
        hf = ttk.Frame(xf)
        hf.grid(row=0, column=1, sticky="w")
        self.v_hotkey = tk.StringVar(value=self.s["hotkey"])
        reg(ttk.Entry(hf, textvariable=self.v_hotkey, width=16)).grid(row=0, column=0)
        reg(ttk.Button(hf, text="Apply", width=6, command=self._apply_hotkey)).grid(row=0, column=1, padx=6)
        self.lbl_hotkey = ttk.Label(hf, text="", style="Hint.TLabel")
        self.lbl_hotkey.grid(row=0, column=2)
        self.v_hide = tk.BooleanVar(value=self.s["hide_window"])
        ttk.Checkbutton(xf, text="Keep this window out of recordings", variable=self.v_hide,
                        command=self._apply_window_exclusion).grid(row=1, column=0, columnspan=2, sticky="w")
        self.v_overlay = tk.BooleanVar(value=self.s["overlay"])
        reg(ttk.Checkbutton(xf, text="Show ● REC at the top right while recording  (not in the video)",
                            variable=self.v_overlay)).grid(row=2, column=0, columnspan=2, sticky="w")
        self.v_keep = tk.BooleanVar(value=self.s["keep_temp"])
        reg(ttk.Checkbutton(xf, text="Keep temporary files (for troubleshooting)", variable=self.v_keep)).grid(
            row=3, column=0, columnspan=2, sticky="w")
        self.lbl_gpu = ttk.Label(xf, text="GPU priority: set to High when recording starts"
                                          " (fewer drops when a game uses the whole GPU)", style="Hint.TLabel")
        self.lbl_gpu.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # ---- record button and status
        self.btn = tk.Button(outer, text="Checking…", command=self._on_button, state="disabled",
                             font=(fam, 13, "bold"), fg="white", bg=self.RED,
                             activeforeground="white", activebackground=self.RED_DARK,
                             disabledforeground="#f0f0f0", relief="flat", bd=0, height=2, cursor="hand2")
        self.btn.grid(row=4, column=0, sticky="we", pady=(12, 6))

        stf = ttk.Frame(outer)
        stf.grid(row=5, column=0, sticky="we")
        stf.columnconfigure(0, weight=1)
        self.lbl_state = ttk.Label(stf, text="Getting ready", style="State.TLabel")
        self.lbl_state.grid(row=0, column=0, sticky="w")
        self.lbl_stats = ttk.Label(stf, text="", style="Stats.TLabel")
        self.lbl_stats.grid(row=1, column=0, sticky="w")
        self.lbl_msg = ttk.Label(stf, text="", wraplength=520, justify="left")
        self.lbl_msg.grid(row=2, column=0, sticky="w", pady=(4, 0))
        bf = ttk.Frame(stf)
        bf.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.btn_last = ttk.Button(bf, text="Show last recording", command=self._open_last, state="disabled")
        self.btn_last.grid(row=0, column=0)
        ttk.Button(bf, text="Open log", command=lambda: open_path(LOG_PATH)).grid(row=0, column=1, padx=6)
        self.lbl_info = ttk.Label(stf, text="", style="Hint.TLabel")
        self.lbl_info.grid(row=4, column=0, sticky="w", pady=(6, 0))
        self._fit_screen(outer, vf, af, of, xf, stf)
        self._update_disk()

    def _init_overlay(self):
        if not IS_WIN:
            return
        try:
            ov = tk.Toplevel(self.root)
            ov.overrideredirect(True)
            ov.attributes("-topmost", True)
            ov.attributes("-alpha", 0.0)
            ov.configure(bg="#111111")
            self.ov_label = tk.Label(ov, text="●  REC  00:00:00", fg="#ff453a", bg="#111111",
                                     font=("Segoe UI", 11, "bold"), padx=12, pady=5)
            self.ov_label.pack()
            ov.update_idletasks()
            x = ov.winfo_screenwidth() - ov.winfo_reqwidth() - 24
            ov.geometry(f"+{x}+24")
            ov.update_idletasks()
            self.overlay = ov
            self.overlay_ok = make_passive_window(ov) and exclude_from_capture(ov, True)
            if not self.overlay_ok:
                log("overlay disabled (capture exclusion not supported)")
        except Exception as e:  # noqa: BLE001
            log(f"overlay init failed: {e}")
            self.overlay, self.overlay_ok = None, False

    def _fit_screen(self, outer, vf, af, of, xf, stf):
        """Two columns on low screens (1080p, or higher with display scaling), and start inside the screen."""
        r = self.root
        r.update_idletasks()
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        if r.winfo_reqheight() * 1.25 > sh and r.winfo_reqwidth() * 2 < sw:
            outer.columnconfigure((0, 1), weight=1, uniform="half")
            for w, row, col in ((vf, 0, 0), (of, 1, 0), (af, 0, 1), (xf, 1, 1)):
                w.grid_configure(row=row, column=col, sticky="nsew", pady=(8 * row, 0),
                                 padx=(0, 6) if col == 0 else (6, 0))
            self.btn.grid_configure(columnspan=2)
            stf.grid_configure(columnspan=2)
            self.lbl_msg.configure(wraplength=1000)
            r.update_idletasks()
        w, h = r.winfo_reqwidth(), r.winfo_reqheight()
        r.geometry(f"+{max(0, (sw - w) // 2)}+{max(0, (sh - h - 80) // 3)}")

    def _show_overlay(self, on):
        if self.overlay is None or not self.overlay_ok:
            return
        try:
            self.overlay.attributes("-alpha", 0.9 if on else 0.0)
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- checks
    def _start_probe(self):
        if not self.ffmpeg:
            self.state = "noffmpeg"
            self._set_msg("FFmpeg does the recording, but it is not on this PC yet.", "warn")
            self._refresh_ui()
            if IS_WIN and not self.asked_ffmpeg:
                self.asked_ffmpeg = True
                self.root.after(600, self._get_ffmpeg)
            return
        self.state = "probing"
        self._refresh_ui()

        def work():
            data = {"ver": ffmpeg_version(self.ffmpeg), "dda": has_ddagrab(self.ffmpeg)}
            data["mons"] = probe_monitors(self.ffmpeg) if data["dda"] else []
            data["encs"] = probe_encoders(self.ffmpeg)
            self.events.put(("probe", data))

        threading.Thread(target=work, daemon=True).start()

    def _get_ffmpeg(self):
        if self.state != "noffmpeg":
            return
        self.ffmpeg = find_ffmpeg()          # it may have been installed or copied here in the meantime
        if self.ffmpeg:
            self._start_probe()
            return
        if not shutil.which("winget"):
            if messagebox.askyesno(APP_TITLE, "FFmpeg is needed to record.\n\n"
                                   "Open the download page? Get ffmpeg-release-full, copy bin\\ffmpeg.exe into this "
                                   f"folder, then click Get FFmpeg again.\n\n{APP_DIR}", parent=self.root):
                webbrowser.open(FFMPEG_PAGE)
            return
        if not messagebox.askyesno(APP_TITLE, "FFmpeg is needed to record.\n\n"
                                   "Download and install it now? Windows Package Manager (winget) will install the "
                                   "package Gyan.FFmpeg and accept its license terms for you.\n\n"
                                   "A console window shows the progress and closes when it is done.", parent=self.root):
            return
        self.state = "installing"
        self._set_msg("Installing FFmpeg. This can take a few minutes.", "info")
        self._refresh_ui()
        threading.Thread(target=lambda: self.events.put(("ffmpeg", install_ffmpeg())), daemon=True).start()

    def _on_ffmpeg(self, path):
        self.ffmpeg = path
        if path:
            self._set_msg("FFmpeg is installed.", "ok")
            self._start_probe()
            return
        self.state = "noffmpeg"
        self._set_msg("FFmpeg could not be installed. Try again, or get ffmpeg-release-full from gyan.dev and "
                      f"put ffmpeg.exe in this folder: {APP_DIR}", "warn")
        self._refresh_ui()

    def _refresh_monitors(self):
        if self.state != "idle" or not self.ffmpeg:
            return
        self.v_monitor.set("Checking…")

        def work():
            self.events.put(("monitors", probe_monitors(self.ffmpeg)))

        threading.Thread(target=work, daemon=True).start()

    def _fill_monitors(self, mons):
        self.monitors = mons
        labels = []
        for m in mons:
            t = f"Monitor {m['idx'] + 1}"
            if m.get("w"):
                t += f"   ({m['w']}×{m['h']})"
            if m.get("primary") and m.get("x") is not None:
                t += "   · main monitor"
            labels.append(t)
        self.cb_monitor.configure(values=labels)
        if labels:
            idx = self.s["monitor"] if 0 <= self.s["monitor"] < len(labels) else 0
            self.v_monitor.set(labels[idx])
        else:
            self.v_monitor.set("No monitor found")

    def _on_probe(self, d):
        self.lbl_info.configure(text=f"FFmpeg {d['ver']}  ·  Settings and log: {DATA_DIR}")
        log(f"probe: ffmpeg={self.ffmpeg} ver={d['ver']} ddagrab={d['dda']} mons={d['mons']} encs={d['encs']}")
        self._fill_monitors(d["mons"])
        self.encoders = d["encs"]
        labels = [ENC_BY_KEY[k][1] for k in self.encoders]
        self.cb_encoder.configure(values=labels)
        if self.encoders:
            key = self.s["encoder"] if self.s["encoder"] in self.encoders else self.encoders[0]
            self.v_encoder.set(ENC_BY_KEY[key][1])
        else:
            self.v_encoder.set("No encoder available")
        problems = []
        if not d["dda"]:
            problems.append("This FFmpeg has no screen capture (ddagrab). Use the full build of FFmpeg 6.0 or newer.")
        elif not d["mons"]:
            problems.append("Screen capture could not be opened. Update your graphics driver and start again. (See the log.)")
        if not self.encoders:
            problems.append("No encoder is available.")
        elif not any(ENC_BY_KEY[k][2] != "cpu" for k in self.encoders):
            problems.append("No GPU encoder (NVENC/AMF) was found, so the CPU is used. "
                            "Updating your graphics driver may turn GPU encoding on.")
        if problems:
            self._set_msg("\n".join(problems), "warn")
        self.state = "idle" if (d["mons"] and self.encoders) else "broken"
        self._refresh_ui()
        self._on_capmode(initial=True)

    # ---------------------------------------------------------------- audio devices
    def _load_audio_devices(self):
        if not AUDIO_OK:
            self.cb_sys.configure(values=[DEFAULT_DEV])
            self.cb_mic.configure(values=[DEFAULT_DEV])
            self._set_msg("The audio library (PyAudioWPatch) is missing, so there will be no sound. "
                          "Run setup.bat.", "warn")
            self.v_sys.set(False)
            self.v_mic.set(False)
            return
        try:
            self.sys_devs, self.mic_devs = list_audio_devices()
        except Exception as e:  # noqa: BLE001
            log(f"audio device list failed: {e}")
            self.sys_devs, self.mic_devs = [], []
        for cb, var, devs in ((self.cb_sys, self.v_sys_dev, self.sys_devs),
                              (self.cb_mic, self.v_mic_dev, self.mic_devs)):
            vals = [DEFAULT_DEV] + devs
            cb.configure(values=vals)
            if var.get() not in vals:
                var.set(DEFAULT_DEV)

    # ---------------------------------------------------------------- hotkey
    def _register_hotkey(self, text, quiet=False):
        if not IS_WIN:
            self.lbl_hotkey.configure(text="(Windows only)")
            return
        try:
            mods, vk, pretty = parse_hotkey(text)
        except ValueError as e:
            if not quiet:
                messagebox.showwarning(APP_TITLE, str(e), parent=self.root)
            self.lbl_hotkey.configure(text="Invalid hotkey")
            return
        if self.hotkey_thread:
            self.hotkey_thread.stop()
            self.hotkey_thread = None
        self.hotkey_pretty = pretty
        self.v_hotkey.set(pretty)
        th = HotkeyThread(mods, vk, on_press=lambda: self.events.put(("hotkey",)),
                          on_result=lambda ok: self.events.put(("hotkey_result", ok, pretty)))
        th.start()
        self.hotkey_thread = th

    def _apply_hotkey(self):
        self._register_hotkey(self.v_hotkey.get())

    # ---------------------------------------------------------------- status display
    def _set_msg(self, text, kind="info"):
        color = {"info": "#333333", "warn": "#c0392b", "ok": "#1e7e46"}.get(kind, "#333333")
        self.lbl_msg.configure(text=text, foreground=color)

    def _alert(self, title, text):
        """During a game, use a message and a flashing taskbar button instead of a popup (popups steal focus)."""
        self._set_msg(text, "warn")
        try:
            focused = self.root.focus_displayof() is not None
        except (tk.TclError, KeyError):
            focused = False
        if focused:
            messagebox.showerror(title, text, parent=self.root)
        else:
            flash_window(self.root)

    def _refresh_ui(self):
        busy = self.state in ("starting", "recording", "saving")
        for w, normal in self.inputs:
            try:
                w.configure(state="disabled" if busy else normal)
            except tk.TclError:
                pass
        if not busy and hasattr(self, "lbl_region"):
            self._sync_capmode_widgets()
        hk = f"   ({self.hotkey_pretty})" if IS_WIN else ""
        if self.state == "idle":
            self.btn.configure(text="●  Start recording" + hk, state="normal", bg=self.RED,
                               activebackground=self.RED_DARK)
            self.lbl_state.configure(text="Ready", foreground="#333")
        elif self.state == "starting":
            self.btn.configure(text="Starting…", state="disabled", bg="#999999")
            self.lbl_state.configure(text="Starting…", foreground="#333")
        elif self.state == "recording":
            self.btn.configure(text="■  Stop recording" + hk, state="normal", bg=self.DARK,
                               activebackground="#111111")
        elif self.state == "saving":
            self.btn.configure(text="Saving…", state="disabled", bg="#999999")
            self.lbl_state.configure(text="Saving…  (copying video, aligning sound)", foreground="#333")
        elif self.state == "probing":
            self.btn.configure(text="Checking devices…", state="disabled", bg="#999999")
            self.lbl_state.configure(text="Checking graphics card and monitors…", foreground="#333")
        elif self.state == "noffmpeg":
            self.btn.configure(text="Get FFmpeg", state="normal", bg=self.DARK, activebackground="#111111")
            self.lbl_state.configure(text="FFmpeg needed", foreground="#c0392b")
        elif self.state == "installing":
            self.btn.configure(text="Installing FFmpeg…", state="disabled", bg="#999999")
            self.lbl_state.configure(text="Installing FFmpeg…", foreground="#333")
        else:
            self.btn.configure(text="Cannot record", state="disabled", bg="#999999")
            self.lbl_state.configure(text="Setup problem", foreground="#c0392b")

    def _update_disk(self):
        d = self.v_outdir.get()
        probe = d
        while probe and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        try:
            free = shutil.disk_usage(probe).free
            self.lbl_disk.configure(text=f"Free space {fmt_size(free)}"
                                         + ("  (low!)" if free < 10 * 1024 ** 3 else ""))
        except OSError:
            self.lbl_disk.configure(text="")

    # ---------------------------------------------------------------- region
    def _on_capmode(self, initial=False):
        mode = self.v_capmode.get()
        if not initial:
            self.s["capture_mode"] = mode
            save_settings(self.s)
        if mode == "region":
            if not any(m.get("x") is not None for m in self.monitors):
                if self.state not in ("probing",):
                    self._set_msg("The monitor position is unknown, so regions cannot be used.", "warn")
                    self.v_capmode.set("monitor")
                self._sync_capmode_widgets()
                return
            if self.region is None:
                rect = self.s.get("region_rect")
                if not (isinstance(rect, list) and len(rect) == 4):
                    rect = default_region(self.monitors)
                rect, _ = clamp_region(rect, self.monitors)
                self.region = RegionFrame(self, rect)
            self.region.show()
        elif self.region is not None:
            self.region.hide()
        self._sync_capmode_widgets()

    def _sync_capmode_widgets(self):
        region = self.v_capmode.get() == "region"
        if self.state not in ("starting", "recording", "saving"):
            try:
                self.cb_monitor.configure(state="disabled" if region else "readonly")
                self.btn_region_center.configure(state="normal" if region and self.region else "disabled")
            except tk.TclError:
                pass
        if not region:
            self.lbl_region.configure(text="The whole monitor is recorded")
        elif self.region is not None:
            self._on_region_change(self.region.rect)

    def _on_region_change(self, rect, final=False):
        x, y, w, h = rect
        m = monitor_at(self.monitors, x + w / 2, y + h / 2)
        where = f"on monitor {m['idx'] + 1}" if m else "off screen"
        self.lbl_region.configure(text=f"{w} × {h}   ·   {where}   ·   drag the border or handles")
        if final:
            self.s["region_rect"] = [int(v) for v in rect]
            save_settings(self.s)

    def _center_region(self):
        if self.region is None:
            return
        cands = [m for m in self.monitors if m.get("x") is not None]
        if not cands:
            return
        m = next((mm for mm in cands if mm.get("primary")), cands[0])
        _, _, w, h = self.region.rect
        self.region.set_rect([m["x"] + (m["w"] - w) // 2, m["y"] + (m["h"] - h) // 2, w, h])
        self.region.show()

    def _tick(self):
        try:
            if self.state == "recording" and self.session:
                ses = self.session
                el = ses.elapsed()
                self.lbl_state.configure(text=f"●  Recording   {fmt_time(el)}", foreground=self.RED)
                target = self.cfg_fps
                fps_txt = f"{ses.fps_inst:.1f}" if ses.fps_inst else "—"
                miss = ses.dup
                if el >= 3 and getattr(ses, "dup_base", None) is None:
                    ses.dup_base = ses.dup          # the first frames are warm-up, so leave them out of the warning
                late = miss - (getattr(ses, "dup_base", None) or miss)
                warn = el > 6 and ses.frames > 0 and late > max(3, ses.frames * 0.01)
                self.lbl_stats.configure(
                    text=f"{fps_txt} / {target} fps   ·   dropped {miss}   ·   {fmt_size(ses.file_size())}"
                         + ("   ⚠ Dropping frames: lower fps or quality" if warn else ""),
                    foreground="#c0392b" if warn else "#333")
                if self.overlay_ok and self.v_overlay.get():
                    self.ov_label.configure(text=f"●  REC  {fmt_time(el)}")
                if self.region is not None and self.region.locked:
                    self.region.set_rec_time(fmt_time(el))
                if IS_WIN and el > 2:
                    gp = {"HIGH": "High ✓", "ABOVE_NORMAL": "Above normal ✓"}.get(ses.gpu_prio, "not changed (default)")
                    self.lbl_gpu.configure(text=f"GPU priority: {gp}")
            self._disk_tick += 1
            if self._disk_tick % 12 == 0:
                self._update_disk()
        finally:
            self.root.after(250, self._tick)

    def _apply_window_exclusion(self):
        if not IS_WIN:
            return
        ok = exclude_from_capture(self.root, bool(self.v_hide.get()))
        if self.v_hide.get() and not ok:
            log("main window capture exclusion not supported")

    # ---------------------------------------------------------------- event handling
    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                self._handle(ev)
        except queue.Empty:
            pass
        finally:
            self.root.after(80, self._poll)

    def _handle(self, ev):
        kind = ev[0]
        if kind == "probe":
            self._on_probe(ev[1])
        elif kind == "monitors":
            self._fill_monitors(ev[1])
        elif kind == "ffmpeg":
            self._on_ffmpeg(ev[1])
        elif kind == "hotkey":
            self.toggle()
        elif kind == "hotkey_result":
            ok, pretty = ev[1], ev[2]
            if ok:
                self.lbl_hotkey.configure(text="Works inside games")
                self.s["hotkey"] = pretty
                save_settings(self.s)
            else:
                self.lbl_hotkey.configure(text="Not set: another program uses it")
                self._set_msg(f"The hotkey {pretty} could not be set. Another program, such as the NVIDIA app, "
                              "may use the same keys. Try another combination.", "warn")
            self._refresh_ui()
        elif kind == "started":
            self.state = "recording"
            self._refresh_ui()
            if self.region is not None and self.cfg_region:
                self.region.lock(True)
            self._show_overlay(bool(self.v_overlay.get()))
            if self.pending_fatal:          # FFmpeg already died right after the start
                self.pending_fatal = False
                self.stop_recording()
        elif kind == "start_failed":
            self.state = "idle"
            self.session = None
            if self.region is not None:
                self.region.lock(False)
            self._refresh_ui()
            self._alert("Could not start recording", ev[1])
        elif kind in ("info", "warn"):
            self._set_msg(ev[1], kind)
        elif kind == "fatal":
            log("fatal: " + ev[1])
            if self.state == "recording":
                self._set_msg("Recording was interrupted. Saving what was recorded so far.\n" + ev[1], "warn")
                self.stop_recording()
            elif self.state == "starting":
                self._set_msg(ev[1], "warn")
                self.pending_fatal = True
        elif kind == "saved":
            info = ev[1]
            self.state = "idle"
            self.session = None
            if self.region is not None:
                self.region.lock(False)
            self._show_overlay(False)
            self.last_output = info["video"]
            self.btn_last.configure(state="normal")
            extra = f"  +  {len(info['wavs'])} WAV" if info["wavs"] else ""
            txt = (f"Saved: {os.path.basename(info['video'])}{extra}\n"
                   f"Length {fmt_time(info['dur'])}  ·  {fmt_size(info['size'])}  ·  dropped frames {info['dup']}")
            if info["notes"]:
                txt += "\n" + "\n".join(info["notes"])
            self._set_msg(txt, "warn" if info["notes"] else "ok")
            self.lbl_stats.configure(text="")
            self._refresh_ui()
            self._update_disk()
            if self.close_after_save:
                self._quit()
        elif kind == "save_failed":
            self.state = "idle"
            self.session = None
            if self.region is not None:
                self.region.lock(False)
            self._show_overlay(False)
            self._refresh_ui()
            self._alert("Could not save", ev[1])
            if self.close_after_save:
                self._quit()

    # ---------------------------------------------------------------- recording
    def toggle(self):
        if self.state == "idle":
            self.start_recording()
        elif self.state == "recording":
            self.stop_recording()

    def _on_button(self):
        if self.state == "noffmpeg":
            self._get_ffmpeg()
        else:
            self.toggle()

    def _collect_cfg(self):
        try:
            fps = int(float(self.v_fps.get()))
        except ValueError:
            raise ValueError("Enter the frame rate as a number")
        if not 1 <= fps <= 360:
            raise ValueError("The frame rate must be between 1 and 360")
        try:
            sync_ms = int(float(self.v_sync.get()))
        except ValueError:
            sync_ms = 0
        mode = self.v_capmode.get()
        region = None
        mon_labels = list(self.cb_monitor.cget("values"))
        mi = mon_labels.index(self.v_monitor.get()) if self.v_monitor.get() in mon_labels else 0
        if mode == "region" and self.region is not None:
            rect, m = clamp_region(self.region.rect, self.monitors)
            if m is None:
                raise ValueError("The region is not on any monitor. Click 'Centre'.")
            self.region.set_rect(rect)
            region = [rect[0] - m["x"], rect[1] - m["y"], rect[2], rect[3]]   # relative to the monitor
            mon_idx, w, h = m["idx"], rect[2], rect[3]
        else:
            mm = self.monitors[mi]
            mon_idx, w, h = mm["idx"], mm["w"], mm["h"]
        enc_labels = [ENC_BY_KEY[k][1] for k in self.encoders]
        enc_key = self.encoders[enc_labels.index(self.v_encoder.get())] \
            if self.v_encoder.get() in enc_labels else self.encoders[0]
        _, _, family, group = ENC_BY_KEY[enc_key]
        if group == "h264" and max(w, h) > 4096:   # limit of H.264 hardware encoders
            alt = {"nvenc": "hevc_nvenc", "amf": "hevc_amf"}.get(family)
            if alt in self.encoders:
                enc_key, family = alt, ENC_BY_KEY[alt][2]
                self._set_msg("The screen is wider than 4096 px, so HEVC is used instead.", "info")
        quality = next((q[0] for q in QUALITIES if q[1] == self.v_quality.get()), "best")
        container = next((c[0] for c in CONTAINERS if c[1] == self.v_container.get()), "mp4")
        out_dir = self.v_outdir.get().strip() or default_out_dir()

        if mode != "region":
            self.s["monitor"] = mi
        self.s.update({"capture_mode": mode, "fps": fps, "quality": quality, "encoder": enc_key,
                       "container": container, "mouse": bool(self.v_mouse.get()),
                       "sys_audio": bool(self.v_sys.get()), "sys_device": self.v_sys_dev.get(),
                       "mic": bool(self.v_mic.get()), "mic_device": self.v_mic_dev.get(),
                       "wav_export": bool(self.v_wav.get()), "sync_ms": sync_ms, "out_dir": out_dir,
                       "hide_window": bool(self.v_hide.get()), "overlay": bool(self.v_overlay.get()),
                       "keep_temp": bool(self.v_keep.get())})
        save_settings(self.s)
        return {"mon_idx": mon_idx, "w": w, "h": h, "region": region, "fps": fps, "encoder": enc_key,
                "family": family,
                "quality": quality, "container": container, "mouse": self.s["mouse"],
                "sys_audio": self.s["sys_audio"] and AUDIO_OK, "sys_device": self.s["sys_device"],
                "mic": self.s["mic"] and AUDIO_OK, "mic_device": self.s["mic_device"],
                "wav_export": self.s["wav_export"], "sync_ms": sync_ms, "out_dir": out_dir,
                "keep_temp": self.s["keep_temp"]}

    def start_recording(self):
        try:
            cfg = self._collect_cfg()
        except ValueError as e:
            self._alert(APP_TITLE, str(e))
            return
        try:
            os.makedirs(cfg["out_dir"], exist_ok=True)
            free = shutil.disk_usage(cfg["out_dir"]).free
        except OSError as e:
            self._alert("Folder error", f"The folder could not be created: {e}")
            return
        if free < 2 * 1024 ** 3:
            self._alert("Not enough space", f"Only {fmt_size(free)} is left in the output folder.")
            return
        self.cfg_fps = cfg["fps"]
        self.cfg_region = cfg.get("region")
        self.pending_fatal = False
        self.state = "starting"
        self._set_msg("")
        self.lbl_stats.configure(text="")
        self._refresh_ui()
        self.session = Session(cfg, self.ffmpeg, lambda *a: self.events.put(a))
        ses = self.session

        def work():
            try:
                ses.start()
                self.events.put(("started",))
            except Exception as e:  # noqa: BLE001
                log("start failed: " + traceback.format_exc())
                try:
                    ses.abort()
                except Exception:  # noqa: BLE001
                    pass
                self.events.put(("start_failed", f"Recording could not start: {e}"))

        threading.Thread(target=work, name="start", daemon=True).start()

    def stop_recording(self):
        if self.state != "recording" or not self.session:
            return
        self.state = "saving"
        self._show_overlay(False)
        self._refresh_ui()
        ses = self.session

        def work():
            try:
                self.events.put(("saved", ses.stop_and_finalize()))
            except Exception as e:  # noqa: BLE001
                log("save failed: " + traceback.format_exc())
                self.events.put(("save_failed", str(e)))

        threading.Thread(target=work, name="finalize", daemon=True).start()

    # ---------------------------------------------------------------- buttons
    def _choose_dir(self):
        d = filedialog.askdirectory(parent=self.root, initialdir=self.v_outdir.get() or os.path.expanduser("~"),
                                    title="Folder for recordings")
        if d:
            self.v_outdir.set(os.path.normpath(d))
            self.s["out_dir"] = self.v_outdir.get()
            save_settings(self.s)
            self._update_disk()

    def _open_out_dir(self):
        d = self.v_outdir.get()
        os.makedirs(d, exist_ok=True)
        open_path(d)

    def _open_last(self):
        if self.last_output and os.path.exists(self.last_output):
            open_path(self.last_output, select=True)

    def on_close(self):
        if self.state == "recording":
            if messagebox.askyesno(APP_TITLE, "Recording is in progress. Save it and quit?", parent=self.root):
                self.close_after_save = True
                self.stop_recording()
            return
        if self.state == "saving":
            self.close_after_save = True
            self._set_msg("The program will close when saving is done.", "info")
            return
        if self.state == "starting":
            return
        self._quit()

    def _quit(self):
        try:
            for k, var in (("hide_window", self.v_hide), ("overlay", self.v_overlay), ("keep_temp", self.v_keep)):
                self.s[k] = bool(var.get())
            save_settings(self.s)
        finally:
            if self.hotkey_thread:
                self.hotkey_thread.stop()
            self.root.destroy()

    def run(self):
        self.root.mainloop()


# =============================================================================
# Self-test (python recorder.py --selftest)
# =============================================================================
def selftest():
    print(f"{APP_TITLE} {APP_VERSION} self-test")
    print(f"  Python      : {sys.version.split()[0]}")
    print(f"  settings/log: {DATA_DIR}")
    ff = find_ffmpeg()
    print(f"  FFmpeg      : {ff or 'NOT FOUND'}")
    if ff:
        print(f"  version     : {ffmpeg_version(ff)}")
        dda = has_ddagrab(ff)
        print(f"  ddagrab     : {'OK' if dda else 'MISSING (FFmpeg 6.0+ full build needed)'}")
        if dda:
            print(f"  monitors    : {probe_monitors(ff)}")
        print(f"  encoders    : {probe_encoders(ff)}")
    print(f"  audio lib   : {'OK' if AUDIO_OK else 'MISSING - ' + AUDIO_ERR}")
    if AUDIO_OK:
        outs, mics = list_audio_devices()
        print(f"  outputs     : {outs}")
        print(f"  mics        : {mics}")
    print(f"  admin       : {is_admin()}")
    return 0


class _FrameHost:
    """Minimal stand-in for App, so a test recording can show RegionFrame."""
    def __init__(self, root, mons):
        self.root, self.monitors, self.overlay = root, mons, None
        self.font = ("Segoe UI" if IS_WIN else "Noto Sans CJK KR", 10)

    def _on_region_change(self, rect, final=False):
        pass


def test_record(seconds, quiet=False, region_rect=None, show_frame=False):
    """Checks the setup: records a few seconds with default settings and prints the result (python recorder.py --test-record 6).
    --region X,Y,W,H : record only that region,  --frame : also show the border window (to check that it is not recorded)"""
    if IS_WIN:
        enable_dpi_awareness()
    rotate_log()
    log(f"===== test-record {seconds}s  admin={is_admin()}")
    ff = find_ffmpeg()
    print(f"ffmpeg   : {ff}")
    if not ff:
        return 2
    mons, encs = probe_monitors(ff), probe_encoders(ff)
    print(f"monitors : {mons}")
    print(f"encoders : {encs}")
    if not mons or not encs:
        print("CANNOT RECORD (no monitor or encoder)")
        return 3
    m0 = next((m for m in mons if m.get("primary")), mons[0])
    idx, w, h = m0["idx"], m0["w"], m0["h"]
    region = None
    if region_rect:
        rect, m = clamp_region(region_rect, mons)
        if m is None:
            print("REGION OUTSIDE MONITORS")
            return 3
        idx, w, h = m["idx"], rect[2], rect[3]
        region = [rect[0] - m["x"], rect[1] - m["y"], w, h]
        print(f"region   : desktop {rect} -> monitor {idx} offset {region[:2]} size {w}x{h}")
    enc = encs[0]
    if ENC_BY_KEY[enc][3] == "h264" and max(w, h) > 4096:
        alt = {"nvenc": "hevc_nvenc", "amf": "hevc_amf"}.get(ENC_BY_KEY[enc][2])
        if alt in encs:
            enc = alt
    cfg = {"mon_idx": idx, "w": w, "h": h, "fps": 60, "encoder": enc, "family": ENC_BY_KEY[enc][2],
           "quality": "best", "container": "mp4", "mouse": True, "sys_audio": AUDIO_OK,
           "sys_device": DEFAULT_DEV, "mic": False, "mic_device": DEFAULT_DEV, "wav_export": True,
           "sync_ms": 0, "out_dir": os.path.join(APP_DIR, "test_recording"), "keep_temp": False,
           "region": region}
    root = frame = None
    if region and show_frame and tk is not None:
        root = tk.Tk()
        root.withdraw()
        frame = RegionFrame(_FrameHost(root, mons), rect)
        frame.show()
        for _ in range(10):
            root.update()
            time.sleep(0.05)
        print(f"frame    : shown, capture-excluded={frame.excluded}")
    print(f"config   : monitor {idx} {w}x{h} @60fps, {enc}, audio={AUDIO_OK}")
    events = []
    ses = Session(cfg, ff, lambda *a: events.append(a))
    try:
        ses.start()
        if frame:
            frame.lock(True)
        t0 = time.time()
        next_print = t0 + 1
        beeped = False
        while time.time() - t0 < seconds:
            if root is not None:
                root.update()
                time.sleep(0.05)
            else:
                time.sleep(0.2)
            if IS_WIN and not beeped and not quiet and time.time() - t0 > 2:  # beep to check that system sound is recorded
                beeped = True
                try:
                    import winsound
                    winsound.MessageBeep(0x40)
                except Exception:  # noqa: BLE001
                    pass
            if time.time() >= next_print:
                next_print += 1
                print(f"  {time.time() - t0:4.1f}s  frames={ses.frames}  fps={ses.fps_inst:.1f}  "
                      f"missed={ses.dup}  size={fmt_size(ses.file_size())}", flush=True)
        res = ses.stop_and_finalize()
    except Exception:  # noqa: BLE001
        print("TEST RECORD FAILED:\n" + traceback.format_exc())
        log("test-record failed:\n" + traceback.format_exc())
        try:
            ses.abort()
        except Exception:  # noqa: BLE001
            pass
        return 1
    if root is not None:
        frame.destroy()
        root.destroy()
    print(f"compat   : {ses.compat}")
    print(f"admin    : {is_admin()}")
    print(f"gpu prio : {ses.gpu_prio or 'NOT RAISED'}")
    print(f"events   : {events}")
    print("RESULT   : " + json.dumps(res, ensure_ascii=False))
    return 0


def main():
    if sys.stdout is None and len(sys.argv) > 1:   # the exe has no console: write the result to a file
        sys.stdout = sys.stderr = open(os.path.join(DATA_DIR, "selftest.txt"), "w", encoding="utf-8", buffering=1)
    if "--selftest" in sys.argv:
        return selftest()
    if "--test-record" in sys.argv:
        i = sys.argv.index("--test-record")
        secs = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 and sys.argv[i + 1].isdigit() else 6
        rr = None
        if "--region" in sys.argv:
            rr = [int(v) for v in sys.argv[sys.argv.index("--region") + 1].split(",")]
        return test_record(secs, quiet="--quiet" in sys.argv, region_rect=rr, show_frame="--frame" in sys.argv)
    if tk is None:
        print("tkinter is missing. Install Python from python.org.")
        return 1
    if IS_WIN:
        enable_dpi_awareness()
        if already_running():
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo(APP_TITLE, "Im CaptureRecorder is already running.")
            r.destroy()
            return 0
    rotate_log()
    log(f"===== {APP_TITLE} {APP_VERSION} start  python {sys.version.split()[0]}  admin={is_admin()}")
    try:
        App().run()
    except Exception:  # noqa: BLE001
        log("CRASH:\n" + traceback.format_exc())
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
