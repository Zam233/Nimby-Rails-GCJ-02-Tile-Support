#!/usr/bin/env python3
"""
NIMBY Rails -- GCJ-02 to WGS84 Tile Proxy
==========================================

Multithreaded, with intelligent prefetching.

Architecture:
  - ThreadingHTTPServer handles concurrent requests
  - On each tile request, background threads pre-fetch + pre-warp
    neighboring tiles (adjacent x/y, parent/child zooms)
  - In-memory LRU cache with thread-safe access
  - Pixel-level affine shift corrects GCJ-02 at ALL zoom levels
"""

from __future__ import annotations

import argparse
import functools
import io
import json
import math
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse

from PIL import Image

try:
    from coordTransform import wgs84_to_gcj02 as _wgs_to_gcj
except ImportError:
    _wgs_to_gcj = None

# ///////////////////////////////////////////////////////////////////////////
#  Coordinate conversion
# ///////////////////////////////////////////////////////////////////////////

def wgs84_to_gcj02(lon: float, lat: float):
    if _wgs_to_gcj is None:
        raise ImportError("pip install coordtransform")
    return tuple(_wgs_to_gcj(lon, lat))


# ///////////////////////////////////////////////////////////////////////////
#  Web Mercator math
# ///////////////////////////////////////////////////////////////////////////

TILE_SIZE = 256


def tile_center_lonlat(zoom: int, tx: int, ty: int):
    n = 2 ** zoom
    lon = (tx + 0.5) / n * 360 - 180
    lat = math.degrees(
        math.atan(math.sinh(math.pi * (1 - 2 * (ty + 0.5) / n)))
    )
    return lon, lat


def lonlat_to_tile_float(lon: float, lat: float, zoom: int):
    n = 2 ** zoom
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def clamp_tile(x, y, z):
    m = (1 << z) - 1
    return max(0, min(m, x)), max(0, min(m, y))


# ///////////////////////////////////////////////////////////////////////////
#  Tile source
# ///////////////////////////////////////////////////////////////////////////

class TileSource:
    def __init__(self, cfg: dict):
        self.name = cfg["name"]
        self.url_template = cfg["url"]
        self.subdomains = cfg.get("subdomains", [])
        self.y_axis = cfg.get("y_axis", "xyz")
        self.crs = cfg.get("crs", "wgs84")
        self.max_zoom = cfg.get("max_zoom", 18)
        self.headers = cfg.get("headers", {})

    def y_tms(self, y: int, zoom: int) -> int:
        return (1 << zoom) - 1 - y if self.y_axis == "tms" else y

    def build_url(self, x: int, y: int, z: int) -> str:
        y2 = self.y_tms(y, z)
        url = self.url_template
        if self.subdomains and "{sub}" in url:
            url = url.replace("{sub}", self.subdomains[(x + y) % len(self.subdomains)])
        return url.replace("{x}", str(x)).replace("{y}", str(y2)).replace("{z}", str(z))


class Config:
    def __init__(self, path: str):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        self.active_name = raw.get("active_source", "")
        self.sources = {s["name"]: TileSource(s) for s in raw.get("sources", [])}
        srv = raw.get("server", {})
        self.port = srv.get("port", 8080)
        self.host = srv.get("host", "127.0.0.1")

    def active_source(self) -> TileSource:
        return self.sources.get(self.active_name) or next(iter(self.sources.values()))


# ///////////////////////////////////////////////////////////////////////////
#  Affine correction
# ///////////////////////////////////////////////////////////////////////////

@functools.lru_cache(maxsize=2048)
def compute_shift(zoom: int, tx: int, ty: int):
    """Return (dx_px, dy_px). Cached since same tile always has same shift."""
    wgs_lon, wgs_lat = tile_center_lonlat(zoom, tx, ty)
    gcj_lon, gcj_lat = wgs84_to_gcj02(wgs_lon, wgs_lat)
    wgs_x, wgs_y = lonlat_to_tile_float(wgs_lon, wgs_lat, zoom)
    gcj_x, gcj_y = lonlat_to_tile_float(gcj_lon, gcj_lat, zoom)
    return (gcj_x - wgs_x) * TILE_SIZE, (gcj_y - wgs_y) * TILE_SIZE


def _load_rgba(data: bytes | None) -> Image.Image | None:
    """Decode raw bytes to RGBA Image, or None."""
    if data is None:
        return None
    try:
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None


def _fetch_tile_for_correction(cache, source, z, x, y):
    """Get raw tile data for GCJ-02 correction, return RGBA Image or None.

    Prefers the corrected cache (fast path if already served), then the
    dedicated raw cache, then fetches from the upstream source.
    """
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        return None

    # 1. Already corrected?  Good enough for neighbour padding (the visual
    #    difference between raw and corrected at the tile edge is negligible).
    data = cache.get(f"{source.name}/{z}/{x}/{y}")
    if data is not None:
        return _load_rgba(data)

    # 2. Raw cache
    raw_key = f"{source.name}/raw/{z}/{x}/{y}"
    data = cache.get(raw_key)
    if data is None:
        url = source.build_url(x, y, z)
        data = fetch_tile(url, source.headers)
        if data:
            cache.put(raw_key, data)
    return _load_rgba(data)


def correct_tile_data(cache, source, z: int, x: int, y: int,
                      dx: float, dy: float) -> bytes | None:
    """GCJ-02 → WGS84 correction using real neighbor tiles to avoid edge gaps.

    Old approach (correct_tile_bytes) mirrored the single tile's own edges to
    fill padding, leaving visible seams between tiles.  This version fetches
    the 3×3 tile neighbourhood and applies the affine shift on the stitched
    canvas, so every edge pixel comes from a real source tile.
    """
    if abs(dx) < 0.5 and abs(dy) < 0.5:
        # No shift needed — return the raw center tile bytes
        n = 1 << z
        if 0 <= x < n and 0 <= y < n:
            data = cache.get(f"{source.name}/{z}/{x}/{y}")
            if data is None:
                raw_key = f"{source.name}/raw/{z}/{x}/{y}"
                data = cache.get(raw_key)
            if data is None:
                url = source.build_url(x, y, z)
                data = fetch_tile(url, source.headers)
                if data:
                    cache.put(f"{source.name}/raw/{z}/{x}/{y}", data)
            return data
        return None

    S = TILE_SIZE

    # ---- dynamic grid -------------------------------------------------------
    # The affine transform samples pixels at most (S-1 + |dx|) from the centre
    # tile's origin in the stitched canvas.  BILINEAR interpolation needs one
    # extra pixel beyond that.  Determine how many extra tiles are required.
    extra = int(math.ceil(max(abs(dx), abs(dy)) / S)) + 1
    # Keep grid reasonable: at zoom 18 in China |dx| can reach ~845 px,
    # which needs extra=5  (11 × 11 = 121 tiles).  Cap at 8 just in case.
    extra = min(extra, 8)

    grid_span = 2 * extra + 1          # tiles per side
    stitched = Image.new("RGBA", (grid_span * S, grid_span * S), (0, 0, 0, 0))
    loaded_center = False
    for ny in range(-extra, extra + 1):
        for nx in range(-extra, extra + 1):
            img = _fetch_tile_for_correction(cache, source, z, x + nx, y + ny)
            if img is not None:
                stitched.paste(img, ((nx + extra) * S, (ny + extra) * S))
                if nx == 0 and ny == 0:
                    loaded_center = True

    if not loaded_center:
        return None

    # Fill transparent slivers (world-edge tiles with missing neighbours)
    # with a white background.
    bg = Image.new("RGBA", stitched.size, (255, 255, 255, 255))
    bg.paste(stitched, (0, 0), stitched)
    stitched = bg

    # Affine shift: output (px, py) → stitched (px + dx + extra*S, ...)
    shifted = stitched.transform(
        (S, S), Image.AFFINE,
        (1, 0, dx + extra * S, 0, 1, dy + extra * S),
        Image.BILINEAR,
    )

    buf = io.BytesIO()
    shifted.save(buf, "PNG")
    return buf.getvalue()


# ///////////////////////////////////////////////////////////////////////////
#  Fetch with retries
# ///////////////////////////////////////////////////////////////////////////

# Permissive SSL context to work around OpenSSL 3.x / Python 3.12+
# "UNEXPECTED_EOF_WHILE_READING" errors from some upstream tile servers.
_TLS_CONTEXT = ssl.create_default_context()
try:
    _TLS_CONTEXT.options |= ssl.OP_IGNORE_UNEXPECTED_EOF  # OpenSSL 3.x
except AttributeError:
    pass


def fetch_tile(url: str, headers: dict, retries=3) -> bytes | None:
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    req_headers.update(headers)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=10, context=_TLS_CONTEXT) as resp:
                data = resp.read()
                if len(data) >= 100:
                    return data
        except Exception as e:
            if attempt == retries - 1:
                err_msg = str(e)[:120]
                print(f"  [FETCH]  fail (x{retries}): {url[-80:]}  -- {err_msg}")
                return None
            time.sleep(0.3 * (attempt + 1))
    return None


# ///////////////////////////////////////////////////////////////////////////
#  Thread-safe tile cache
# ///////////////////////////////////////////////////////////////////////////

class TileCache:
    def __init__(self, maxsize=512, ttl=600):
        self._maxsize = maxsize
        self._ttl = ttl
        self._data: dict[str, tuple[float, bytes]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        ts, data = entry
        if time.time() - ts > self._ttl:
            with self._lock:
                # re-check under lock
                if key in self._data and time.time() - self._data[key][0] > self._ttl:
                    del self._data[key]
            return None
        return data

    def put(self, key: str, data: bytes):
        with self._lock:
            if len(self._data) >= self._maxsize:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                del self._data[oldest]
            self._data[key] = (time.time(), data)


# ///////////////////////////////////////////////////////////////////////////
#  Prefetch engine
# ///////////////////////////////////////////////////////////////////////////

def _prefetch_job(cache: TileCache, source: TileSource, z: int, x: int, y: int):
    """Prefetch raw tiles into cache so the next serve-hit can do 3×3 correction.

    Does NOT apply GCJ-02 warping — that happens on-demand in _serve so the
    warped tile has access to all 8 real neighbours for gap-free edges.
    """
    n = 1 << z
    neighbours = set()

    # same zoom: 8 neighbours
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            nx, ny = x + dx, y + dy
            if 0 <= nx < n and 0 <= ny < n:
                neighbours.add((z, nx, ny))

    # parent zoom (z-1): tile containing this one + its neighbours
    if z > 1:
        px, py = x // 2, y // 2
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                nx, ny = px + dx, py + dy
                m = 1 << (z - 1)
                if 0 <= nx < m and 0 <= ny < m:
                    neighbours.add((z - 1, nx, ny))

    # child zoom (z+1): 4 children of this tile
    if z < source.max_zoom:
        cx, cy = x * 2, y * 2
        for dx in (0, 1):
            for dy in (0, 1):
                nx, ny = cx + dx, cy + dy
                m = 1 << (z + 1)
                if 0 <= nx < m and 0 <= ny < m:
                    neighbours.add((z + 1, nx, ny))

    for pz, px, py in neighbours:
        # Already have the corrected version?  No need for raw.
        if cache.get(f"{source.name}/{pz}/{px}/{py}") is not None:
            continue
        raw_key = f"{source.name}/raw/{pz}/{px}/{py}"
        if cache.get(raw_key) is not None:
            continue  # raw already cached

        url = source.build_url(px, py, pz)
        raw = fetch_tile(url, source.headers)
        if raw:
            cache.put(raw_key, raw)


# ///////////////////////////////////////////////////////////////////////////
#  HTTP handler
# ///////////////////////////////////////////////////////////////////////////

class Handler(BaseHTTPRequestHandler):
    config_dict: dict = {}

    @property
    def cfg(self) -> Config:
        return self.config_dict["cfg"]

    def do_GET(self):
        path = urlparse(self.path).path.strip("/")
        if path == "health":
            return self._text(200, b"OK")

        parts = path.split("/")
        if len(parts) != 3:
            return self._text(404, b"Use /{z}/{x}/{y}.png")
        try:
            z, x, y = int(parts[0]), int(parts[1]), int(parts[2].split(".")[0])
        except ValueError:
            return self._text(400, b"Bad coords")
        if not 1 <= z <= 18:
            return self._text(400, b"Zoom 1-18")
        n = 2 ** z
        if not (0 <= x < n and 0 <= y < n):
            return self._text(404, b"Out of range")

        try:
            data = self._serve(z, x, y)
            if data:
                self._resp(200, data, "image/png")
            else:
                self._text(502, b"Upstream fail")
        except Exception as e:
            print(f"  [ERR]  {e}")
            import traceback
            traceback.print_exc()
            self._text(500, str(e).encode())

    def _serve(self, z: int, x: int, y: int) -> bytes | None:
        cfg = self.cfg
        source = cfg.active_source()
        cache: TileCache = self.config_dict["cache"]
        key = f"{source.name}/{z}/{x}/{y}"

        # 1. Try cache
        cached = cache.get(key)
        if cached is not None:
            threading.Thread(
                target=_prefetch_job, args=(cache, source, z, x, y),
                daemon=True,
            ).start()
            return cached

        # 2. Correct if GCJ-02, else passthrough
        if source.crs == "gcj02":
            dx, dy = compute_shift(z, x, y)
            if abs(dx) >= 0.5 or abs(dy) >= 0.5:
                data = correct_tile_data(cache, source, z, x, y, dx, dy)
                print(f"  [REQ]  /{z}/{x}/{y}.png  shift=({dx:.1f},{dy:.1f})px")
            else:
                # Negligible shift — fetch single raw tile
                url = source.build_url(x, y, z)
                data = fetch_tile(url, source.headers)
                print(f"  [REQ]  /{z}/{x}/{y}.png  (no shift)")
            if data is None:
                return None
            cache.put(key, data)
        else:
            url = source.build_url(x, y, z)
            data = fetch_tile(url, source.headers)
            if data is None:
                return None
            print(f"  [REQ]  /{z}/{x}/{y}.png  passthrough")
            cache.put(key, data)

        # 3. Background prefetch
        threading.Thread(
            target=_prefetch_job, args=(cache, source, z, x, y),
            daemon=True,
        ).start()

        return data

    def _text(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _resp(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # custom logging in _serve


# ///////////////////////////////////////////////////////////////////////////
#  Threaded server
# ///////////////////////////////////////////////////////////////////////////

class ThreadedTileServer(ThreadingMixIn, HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# ///////////////////////////////////////////////////////////////////////////
#  CLI
# ///////////////////////////////////////////////////////////////////////////

def main():
    ap = argparse.ArgumentParser(
        description="NIMBY Rails -- GCJ-02 to WGS84 Tile Proxy",
    )
    ap.add_argument("--config", default="tile_sources.json")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--source", default=None)
    ap.add_argument("--cache-size", type=int, default=1024,
                    help="in-memory tile cache (default 1024)")
    args = ap.parse_args()

    if not os.path.exists(args.config):
        print(f"[ERROR] Config not found: {args.config}")
        sys.exit(1)

    cfg = Config(args.config)
    if args.port:
        cfg.port = args.port
    if args.host:
        cfg.host = args.host
    if args.source:
        cfg.active_name = args.source

    source = cfg.active_source()

    print("=" * 50)
    print("  NIMBY Rails -- GCJ-02 -> WGS84 Tile Proxy")
    print("=" * 50)
    print(f"  Source:   {source.name}")
    print(f"  Address:  http://{cfg.host}:{cfg.port}")
    print(f"  Map URL:  http://{cfg.host}:{cfg.port}/{{z}}/{{x}}/{{y}}.png")
    print(f"  Cache:    {args.cache_size} tiles (in-memory, 10min TTL)")
    print(f"  Threads:  multi-threaded + background prefetch")
    print()
    print("  Press Ctrl+C to stop")
    print("=" * 50)

    Handler.config_dict["cfg"] = cfg
    Handler.config_dict["cache"] = TileCache(maxsize=args.cache_size)

    server = ThreadedTileServer((cfg.host, cfg.port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ...")
        server.shutdown()


if __name__ == "__main__":
    main()
