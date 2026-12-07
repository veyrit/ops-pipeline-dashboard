"""Capture the local dashboard in fresh headless Firefox profiles and verify both PNGs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import zlib


WIDTH, HEIGHT = 1000, 750
MAX_FILE = 8 * 1024 * 1024
SIGNATURE = b"\x89PNG\r\n\x1a\n"
PREFS = {
    "layout.css.devPixelsPerPx": "1.0", "javascript.enabled": False,
    "browser.shell.checkDefaultBrowser": False, "browser.aboutwelcome.enabled": False,
    "browser.startup.homepage_override.mstone": "ignore", "browser.startup.homepage": "about:blank",
    "startup.homepage_welcome_url": "", "startup.homepage_welcome_url.additional": "",
    "toolkit.telemetry.enabled": False, "datareporting.healthreport.uploadEnabled": False,
    "app.normandy.enabled": False, "app.update.auto": False,
    "network.captive-portal-service.enabled": False, "network.connectivity-service.enabled": False,
    "network.prefetch-next": False, "network.dns.disablePrefetch": True, "network.trr.mode": 5,
    "network.proxy.type": 1, "network.proxy.http": "127.0.0.1", "network.proxy.http_port": 9,
    "network.proxy.ssl": "127.0.0.1", "network.proxy.ssl_port": 9, "network.proxy.no_proxies_on": "",
    "ui.systemUsesDarkTheme": 0,
}


def _png_parts(data):
    if not data.startswith(SIGNATURE):
        raise ValueError("Invalid PNG signature.")
    offset = len(SIGNATURE)
    seen = set()
    compressed = bytearray()
    after_idat = False
    transparency = None
    channels = 0
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 12 + size
        if end > len(data) or not re.fullmatch(b"[a-zA-Z]{2}[A-Z][a-zA-Z]", kind):
            raise ValueError("Invalid PNG chunk framing.")
        payload = memoryview(data)[offset + 8:end - 4]
        expected_crc, = struct.unpack_from(">I", data, end - 4)
        actual_crc = zlib.crc32(payload, zlib.crc32(kind))
        if actual_crc != expected_crc:
            raise ValueError("PNG chunk checksum mismatch.")
        if not seen and kind != b"IHDR":
            raise ValueError("Missing initial PNG header.")
        if b"IDAT" in seen and kind != b"IDAT":
            after_idat = True
        if kind == b"IHDR":
            if seen or size != 13:
                raise ValueError("Invalid PNG header.")
            w, h, depth, color, method, filtering, interlace = struct.unpack(">IIBBBBB", payload)
            if (w, h) != (WIDTH, HEIGHT) or depth != 8 or color not in (2, 6) or (method, filtering, interlace) != (0, 0, 0):
                raise ValueError("Expected a 1000x750 noninterlaced 8-bit RGB/RGBA browser capture.")
            channels = 3 if color == 2 else 4
        elif kind == b"IDAT":
            if after_idat:
                raise ValueError("PNG image data chunks must be consecutive.")
            compressed.extend(payload)
        elif kind == b"IEND":
            if size or end != len(data) or not compressed:
                raise ValueError("Invalid PNG terminator.")
            return compressed, channels, transparency
        elif kind == b"PLTE":
            if kind in seen or size not in range(3, 769, 3) or b"IDAT" in seen or b"tRNS" in seen:
                raise ValueError("Invalid PNG palette.")
        elif kind == b"tRNS":
            if channels != 3 or size != 6 or kind in seen or b"IDAT" in seen:
                raise ValueError("Invalid PNG transparency.")
            key = struct.unpack(">3H", payload)
            if max(key) > 255:
                raise ValueError("Invalid PNG transparent color.")
            transparency = bytes(key)
        elif kind in (b"acTL", b"fcTL", b"fdAT") or kind[:1].isupper():
            raise ValueError("Expected a static PNG with recognized critical chunks.")
        seen.add(kind)
        offset = end
    raise ValueError("Missing PNG terminator.")


def _unfilter(row, prev, mode, bpp):
    if mode == 0:
        return
    if mode == 1:
        for i in range(bpp, len(row)):
            row[i] = (row[i] + row[i - bpp]) & 255
        return
    if mode == 2:
        row[:] = bytes((a + b) & 255 for a, b in zip(row, prev))
        return
    if mode not in (3, 4):
        raise ValueError("Invalid PNG row filter.")
    for i in range(len(row)):
        a = row[i - bpp] if i >= bpp else 0
        b = prev[i]
        if mode == 3:
            predictor = (a + b) // 2
        else:
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            da, db, dc = abs(p - a), abs(p - b), abs(p - c)
            predictor = a if da <= db and da <= dc else b if db <= dc else c
        row[i] = (row[i] + predictor) & 255


def _visible(row, channels, key):
    if channels == 3:
        if key is not None:
            for i in range(0, len(row), 3):
                if row[i:i + 3] == key:
                    row[i:i + 3] = b"\xff\xff\xff"
        return row
    rgb = bytearray(WIDTH * 3)
    for component in range(3):
        rgb[component::3] = row[component::4]
    for x, alpha in enumerate(row[3::4]):
        if alpha != 255:
            for i in range(3 * x, 3 * x + 3):
                rgb[i] = (rgb[i] * alpha + 255 * (255 - alpha) + 127) // 255
    return rgb


def png_info(path):
    """Return the size and SHA-256 of RGB samples composited on a white page."""
    path = Path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular screenshot file.")
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("Screenshot exceeds the 8 MiB limit.")
    compressed, channels, key = _png_parts(data)
    stride = WIDTH * channels
    expected = (stride + 1) * HEIGHT
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(compressed, expected + 1)
    except zlib.error as exc:
        raise ValueError("Invalid PNG compressed data.") from exc
    if len(raw) != expected or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("Invalid PNG decoded length or zlib framing.")
    sha = hashlib.sha256()
    prev = bytearray(stride)
    varied = False
    for pos in range(0, len(raw), stride + 1):
        row = bytearray(raw[pos + 1:pos + 1 + stride])
        _unfilter(row, prev, raw[pos], channels)
        prev = row
        visible = _visible(row.copy() if key is not None else row, channels, key)
        sha.update(visible)
        if pos == 0:
            uniform_row = visible[:3] * WIDTH
        varied = varied or visible != uniform_row
    if not varied:
        raise ValueError("Screenshot has a uniform visible surface.")
    return {"width": WIDTH, "height": HEIGHT, "pixel_sha256": sha.hexdigest()}


def _environment(root):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC",
           "MOZ_HEADLESS": "1", "MOZ_NO_REMOTE": "1", "MOZ_CRASHREPORTER_DISABLE": "1",
           "MOZ_ENABLE_WAYLAND": "0", "GTK_USE_PORTAL": "0", "DBUS_SESSION_BUS_ADDRESS": "disabled:"}
    for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                 "XDG_RUNTIME_DIR"):
        location = root / name.lower()
        location.mkdir(mode=0o700)
        env[name] = str(location)
    return env


def _run(args, env, cwd, timeout):
    with tempfile.TemporaryFile(dir=cwd) as log:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            status = proc.wait(timeout=timeout)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        if status:
            log.seek(max(0, log.tell() - 1000))
            detail = log.read(1000).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Browser command failed with exit status {status}. {detail}")
        log.seek(0)
        return log.read(8192).decode("utf-8", errors="replace")


def _version(program, env, cwd):
    output = _run([program, "--version"], env, cwd, 15)
    found = re.search(r"(?m)^(?:Mozilla )?(Firefox(?: ESR)?|WebKitGTK)\s+([0-9][0-9A-Za-z.+-]*)\s*$", output)
    if not found:
        raise RuntimeError("Unrecognized browser version response.")
    name, version = found.groups()
    if name == "Firefox ESR":
        name = "Firefox"
        if "esr" not in version.lower():
            version += "esr"
    return {"name": name, "version": version}


def _capture(program, html, png, root):
    root.mkdir(mode=0o700)
    env = _environment(root)
    profile = root / "profile"
    profile.mkdir(mode=0o700)
    lines = [f"user_pref({json.dumps(k)}, {json.dumps(v)});" for k, v in PREFS.items()]
    (profile / "user.js").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run([program, "--headless", "-no-remote", "-offline", "-profile", str(profile),
          "--window-size", f"{WIDTH},{HEIGHT}", "--screenshot", str(png), html.as_uri()], env, root, 90)
    return png_info(png)["pixel_sha256"]


def capture_pair(before_html, after_html, output_dir):
    """Publish both screenshots together to a fresh or empty output directory."""
    pages = [Path(p).resolve(strict=True) for p in (before_html, after_html)]
    if any(p.name != "index.html" or not p.is_file() for p in pages):
        raise ValueError("Each input must be a local dashboard index.html.")
    dest = Path(output_dir).absolute()
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise ValueError("Use a fresh or empty screenshot directory.")
    binary = shutil.which("firefox") or shutil.which("firefox-esr")
    if not binary:
        raise RuntimeError("A local Firefox executable is required for screenshots.")
    binary = str(Path(binary).absolute())
    # Keep Firefox IPC socket paths short, even deep inside a Git step receipt.
    # Image staging stays on the destination filesystem for atomic publication.
    with (tempfile.TemporaryDirectory(dir="/tmp", prefix="ops-fx-") as browser_tmp,
          tempfile.TemporaryDirectory(dir=dest.parent, prefix=".capture-") as stage):
        root = Path(browser_tmp)
        capture = Path(stage) / "screens"
        capture.mkdir()
        probe = root / "version"
        probe.mkdir()
        metadata = _version(binary, _environment(probe), probe)
        first_pixels = _capture(binary, pages[0], capture / "before.png", root / "before")
        second_pixels = _capture(binary, pages[1], capture / "after.png", root / "after")
        if first_pixels == second_pixels:
            raise ValueError("Both screenshots contain identical visible pixels.")
        capture.rename(dest)
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before_html", type=Path)
    parser.add_argument("after_html", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    print(json.dumps(capture_pair(args.before_html, args.after_html, args.output_dir), sort_keys=True))
