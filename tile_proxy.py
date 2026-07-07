#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Copyright (c) 2026 Zam
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
NIMBY Rails -- WGS84 / GCJ-02 Tile Proxy
=========================================

Maps WGS84 tile requests to the corresponding GCJ-02 source tiles
and re-aligns them to the WGS84 output grid at the pixel level.

Multithreaded, with intelligent prefetching.

Architecture:
  - ThreadingHTTPServer handles concurrent requests
  - On each tile request, background threads pre-fetch neighboring
    tiles (adjacent x/y, parent/child zooms)
  - In-memory LRU cache + SQLite persistence
  - Pixel-level affine alignment between coordinate systems
"""

from __future__ import annotations

import argparse
import functools
import http.client
import io
import json
import math
import os
import sqlite3
import ssl
import sys
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse

from PIL import Image

try:
    from coordTransform import wgs84_to_gcj02 as _wgs_to_gcj
except ImportError:
    _wgs_to_gcj = None

# ///////////////////////////////////////////////////////////////////////////
#  Optional HTTP/2 support via httpx
# ///////////////////////////////////////////////////////////////////////////

try:
    import httpx
    _HTTPX_CLIENT: "httpx.Client | None" = httpx.Client(http2=True, timeout=10.0)
except ImportError:
    _HTTPX_CLIENT = None

# Global thread-pool executor — initialised in main()
_TILE_EXECUTOR: "ThreadPoolExecutor | None" = None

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
#  Image encoding helpers
# ///////////////////////////////////////////////////////////////////////////

_TILE_FORMAT = "png"  # "png" or "webp"


def _encode_tile(img: Image.Image) -> bytes:
    """Encode a PIL Image to bytes for the output tile.

    Uses fast encoding on the hot path (no PNG optimize pass).
    """
    buf = io.BytesIO()
    if _TILE_FORMAT == "webp":
        img.save(buf, "WEBP", quality=85, method=0)
    else:
        img.save(buf, "PNG", optimize=False)
    return buf.getvalue()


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
        raw_cache = srv.get("cache_dir", "")
        self.cache_dir = os.path.abspath(raw_cache) if raw_cache else None
        self.cache_size = srv.get("cache_size", 4096)

    def active_source(self) -> TileSource:
        return self.sources.get(self.active_name) or next(iter(self.sources.values()))


# ///////////////////////////////////////////////////////////////////////////
#  WGS84 → GCJ-02 tile coordinate mapping + pixel extraction
# ///////////////////////////////////////////////////////////////////////////

def _load_rgba(data: bytes | None) -> Image.Image | None:
    """Decode raw bytes to RGBA Image, or None."""
    if data is None:
        return None
    try:
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None


def _fetch_src_tile(cache, source, z, x, y):
    """Fetch a raw GCJ-02 source tile (cache → network), return RGBA Image."""
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        return None

    data = cache.get(f"{source.name}/raw/{z}/{x}/{y}")
    if data is None:
        url = source.build_url(x, y, z)
        data = fetch_tile(url, source.headers)
        if data:
            cache.put(f"{source.name}/raw/{z}/{x}/{y}", data)
    return _load_rgba(data)


@functools.lru_cache(maxsize=16384)
def _gcj_source_coord(z: int, x: int, y: int):
    """WGS84 tile (z,x,y) → (src_tx, src_ty, offset_x, offset_y) in GCJ-02.

    Uses the PUBLIC WGS84→GCJ-02 mapping only.
    Returns:
      src_tx, src_ty  — the integer GCJ-02 tile to fetch
      offset_x, offset_y — pixel offset within that tile where the WGS84
        tile centre falls (range ±128 px)
    """
    wgs_lon, wgs_lat = tile_center_lonlat(z, x, y)
    gcj_lon, gcj_lat = wgs84_to_gcj02(wgs_lon, wgs_lat)
    gcj_tx, gcj_ty = lonlat_to_tile_float(gcj_lon, gcj_lat, z)

    src_tx = int(math.floor(gcj_tx))
    src_ty = int(math.floor(gcj_ty))
    # offset = fractional tile part, converted to pixels, relative to tile centre
    offset_x = (gcj_tx - src_tx - 0.5) * TILE_SIZE
    offset_y = (gcj_ty - src_ty - 0.5) * TILE_SIZE
    return src_tx, src_ty, offset_x, offset_y


def _extract_region(tiles: dict, S: int, extra: int,
                    offset_x: float, offset_y: float) -> Image.Image:
    """Extract a 256×256 region from the stitched source grid.

    The WGS84 tile centre maps to pixel (offset_x, offset_y) within
    the centre source tile.  We extract the 256×256 window of the
    stitched canvas centred on that pixel — this IS the tile content
    that aligns with the WGS84 grid.

    A pure-translation affine transform handles sub-pixel sampling
    (bilinear interpolation).  This is pixel-level geometry, not a
    coordinate conversion.
    """
    span = 2 * extra + 1
    canvas = Image.new("RGBA", (span * S, span * S), (0, 0, 0, 0))
    for (nx, ny), img in tiles.items():
        canvas.paste(img, ((nx + extra) * S, (ny + extra) * S))

    # White edge fill for world-edge tiles with missing neighbours
    bg = Image.new("RGBA", canvas.size, (255, 255, 255, 255))
    bg.paste(canvas, (0, 0), canvas)

    # Translate so the WGS84 centre pixel is at the output centre (128,128)
    # output (px, py) → canvas (px + offset_x + extra*S, py + offset_y + extra*S)
    result = bg.transform(
        (S, S), Image.AFFINE,
        (1, 0, offset_x + extra * S, 0, 1, offset_y + extra * S),
        Image.BILINEAR,
    )
    # Fully opaque after white-bg composite — drop alpha for ~25 % smaller PNG
    return result.convert("RGB")


def _background_extract(cache, source, z: int, x: int, y: int,
                        src_tx: int, src_ty: int,
                        off_x: float, off_y: float):
    """Background: stitch GCJ-02 tiles, extract the WGS84 region, cache.

    Called after a cold-start returns the raw tile — this computes and
    caches the geometrically aligned version for subsequent requests.
    """
    try:
        S = TILE_SIZE
        n = 1 << z
        tiles: dict[tuple[int, int], Image.Image] = {}
        lock = threading.Lock()

        def _fetch(nx, ny):
            tx, ty = src_tx + nx, src_ty + ny
            if 0 <= tx < n and 0 <= ty < n:
                img = _fetch_src_tile(cache, source, z, tx, ty)
                if img is not None:
                    with lock:
                        tiles[(nx, ny)] = img

        futures = []
        for ny in (-1, 0, 1):
            for nx in (-1, 0, 1):
                futures.append(_TILE_EXECUTOR.submit(_fetch, nx, ny))
        for f in futures:
            f.result()

        if (0, 0) not in tiles:
            return

        region = _extract_region(tiles, S, 1, off_x, off_y)
        cache.put(f"{source.name}/{z}/{x}/{y}", _encode_tile(region))
    except Exception:
        pass


def tile_for_wgs84(cache, source, z: int, x: int, y: int) -> bytes | None:
    """Produce a WGS84 tile from GCJ-02 source tiles.

    The algorithm uses the PUBLIC WGS84→GCJ-02 mapping only:

      1. Map the WGS84 tile centre (z, x, y) to its GCJ-02 source
         coordinate → (src_tx, src_ty, offset_x, offset_y).
      2. The offset tells us which pixel of source tile (src_tx, src_ty)
         the WGS84 centre falls on.
      3. Fetch that source tile plus directional neighbours — BILINEAR
         interpolation at the edge needs neighbour pixels in the
         direction of the offset (≤ 128 px, so 3×3 grid is enough).
      4. Extract the 256 × 256 window centred on that offset pixel —
         this IS the content that aligns with the WGS84 tile grid.
         The extraction is pure geometry (translate + crop), not a
         coordinate conversion.

    Cold-start path: when the needed GCJ-02 tile is not cached at all,
    return it raw immediately (≪ 1 s) and spawn a background thread to
    do the full grid fetch + extraction.  The extracted version is
    cached and served on subsequent requests.
    """
    S = TILE_SIZE

    # Step 1 — WGS84 → GCJ-02 source coordinate lookup (PUBLIC mapping)
    src_tx, src_ty, off_x, off_y = _gcj_source_coord(z, x, y)
    n = 1 << z

    # ---- Cold-start check ------------------------------------------------
    raw_key = f"{source.name}/raw/{z}/{src_tx}/{src_ty}"
    out_key = f"{source.name}/{z}/{x}/{y}"
    is_cold = (cache.get(raw_key) is None
               and cache.get(out_key) is None)

    # ---- Select minimum tile set ------------------------------------------
    # BILINEAR at the output edge samples up to 1 px past the centre tile
    # boundary in the direction of the offset — never the opposite side.
    needed: list[tuple[int, int]] = [(0, 0)]
    if off_x >= 0:
        needed.append((1, 0))
        needed.append((1, 1) if off_y >= 0 else (1, -1))
    else:
        needed.append((-1, 0))
        needed.append((-1, 1) if off_y >= 0 else (-1, -1))
    if off_y >= 0:
        needed.append((0, 1))
    else:
        needed.append((0, -1))

    # ---- Parallel fetch --------------------------------------------------
    tiles: dict[tuple[int, int], Image.Image] = {}
    lock = threading.Lock()

    def _fetch_one(tx: int, ty: int, nx: int, ny: int):
        img = _fetch_src_tile(cache, source, z, tx, ty)
        if img is not None:
            with lock:
                tiles[(nx, ny)] = img

    futures = []
    for nx, ny in needed:
        tx, ty = src_tx + nx, src_ty + ny
        futures.append(_TILE_EXECUTOR.submit(_fetch_one, tx, ty, nx, ny))
    for f in futures:
        f.result()

    # ---- Cold-start: fast return ------------------------------------------
    if (0, 0) not in tiles:
        if is_cold:
            url = source.build_url(src_tx, src_ty, z)
            raw = fetch_tile(url, source.headers)
            if raw:
                cache.put(raw_key, raw)
                # Background: full extraction + cache
                _TILE_EXECUTOR.submit(
                    _background_extract,
                    cache, source, z, x, y, src_tx, src_ty, off_x, off_y,
                )
                return raw
        return None

    # ---- Warm path: extract region ----------------------------------------
    region = _extract_region(tiles, S, 1, off_x, off_y)
    return _encode_tile(region)


# ///////////////////////////////////////////////////////////////////////////
#  Fetch with retries — connection-pooled HTTPS
# ///////////////////////////////////////////////////////////////////////////

_TLS_CONTEXT = ssl.create_default_context()
try:
    _TLS_CONTEXT.options |= ssl.OP_IGNORE_UNEXPECTED_EOF  # OpenSSL 3.x
except AttributeError:
    pass


class _ConnPool:
    """Per-host FIFO connection pool for HTTPS.

    Reuses TLS connections across tile fetches, avoiding repeated
    TCP + TLS handshakes.  Connections are returned to the pool on
    success and discarded on failure.
    """
    def __init__(self, max_per_host=8):
        self._max = max_per_host
        self._pools: dict[tuple[str, int], deque] = {}
        self._lock = threading.Lock()

    def _pool(self, host: str, port: int) -> deque:
        key = (host, port)
        with self._lock:
            if key not in self._pools:
                self._pools[key] = deque()
            return self._pools[key]

    def acquire(self, host: str, port: int = 443):
        q = self._pool(host, port)
        while True:
            try:
                conn = q.popleft() if q else None
            except IndexError:
                conn = None
            if conn is None:
                return http.client.HTTPSConnection(
                    host, port, timeout=10, context=_TLS_CONTEXT)
            # Check whether the pooled connection is still alive
            try:
                conn.sock  # raises AttributeError/OSError if closed
                return conn
            except Exception:
                continue  # discard and try next

    def release(self, host: str, port: int, conn):
        q = self._pool(host, port)
        if len(q) < self._max:
            q.append(conn)
        else:
            conn.close()


_CONN_POOL = _ConnPool()


def _fetch_headers(headers: dict) -> dict:
    req = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    req.update(headers)
    return req


def _fetch_httpx(url: str, req_headers: dict, retries: int) -> bytes | None:
    """HTTP/2 fetch via httpx single multiplexed connection."""
    for attempt in range(retries):
        try:
            resp = _HTTPX_CLIENT.get(url, headers=req_headers, follow_redirects=True)
            data = resp.content
            if len(data) >= 100:
                return data
        except Exception as e:
            if attempt == retries - 1:
                err_msg = str(e)[:120]
                print(f"  [FETCH]  fail (x{retries}): {url[-80:]}  -- {err_msg}")
                return None
            time.sleep(0.3 * (attempt + 1))
    return None


def _fetch_httpclient(url: str, req_headers: dict, retries: int) -> bytes | None:
    """HTTP/1.1 fetch via connection-pooled http.client."""
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or 443
    path = parsed.path
    if parsed.query:
        path += "?" + parsed.query

    for attempt in range(retries):
        conn = _CONN_POOL.acquire(host, port)
        try:
            conn.request("GET", path, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            if len(data) >= 100:
                _CONN_POOL.release(host, port, conn)
                return data
            conn.close()
        except Exception as e:
            conn.close()
            if attempt == retries - 1:
                err_msg = str(e)[:120]
                print(f"  [FETCH]  fail (x{retries}): {url[-80:]}  -- {err_msg}")
                return None
            time.sleep(0.3 * (attempt + 1))
    return None


def fetch_tile(url: str, headers: dict, retries=3) -> bytes | None:
    """Fetch a tile, preferring HTTP/2 via httpx when available."""
    req_headers = _fetch_headers(headers)
    if _HTTPX_CLIENT is not None:
        return _fetch_httpx(url, req_headers, retries)
    return _fetch_httpclient(url, req_headers, retries)


# ///////////////////////////////////////////////////////////////////////////
#  Thread-safe tile cache
# ///////////////////////////////////////////////////////////////////////////

class TileCache:
    """Two-level tile cache: in-memory LRU dict + SQLite on disk.

    SQLite is used for persistence across restarts.  Writes are
    write-through (memory + DB).  Reads check memory first, then DB.

    Parameters:
      maxsize    — max in-memory entries (LRU eviction)
      mem_ttl    — seconds before an in-memory entry is considered stale
                  (0 = infinite)
      disk_ttl   — seconds before a SQLite entry is eligible for purge
                  (0 = infinite / persistent)
      cache_dir  — SQLite database directory (None = no disk cache)
    """

    def __init__(self, maxsize=4096, mem_ttl=600, disk_ttl=0, cache_dir=None):
        self._maxsize = maxsize
        self._mem_ttl = mem_ttl
        self._disk_ttl = disk_ttl
        self._data: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._db_lock = threading.Lock()
        self._db_writes = 0
        self._db_batch: list[tuple[str, bytes, float]] = []
        self._db_last_commit = 0.0
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            db_path = os.path.join(cache_dir, "tiles.db")
            self._db = sqlite3.connect(db_path, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA cache_size=-8000")
            self._db.execute("PRAGMA mmap_size=268435456")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS tiles ("
                "  key TEXT PRIMARY KEY,"
                "  data BLOB NOT NULL,"
                "  mtime REAL NOT NULL"
                ")"
            )

    # ---- Disk helpers (SQLite) --------------------------------------------

    def _from_db(self, key: str) -> bytes | None:
        if not self._db:
            return None
        with self._db_lock:
            if self._disk_ttl > 0:
                cutoff = time.time() - self._disk_ttl
                row = self._db.execute(
                    "SELECT data FROM tiles WHERE key=? AND mtime>?",
                    (key, cutoff),
                ).fetchone()
            else:
                row = self._db.execute(
                    "SELECT data FROM tiles WHERE key=?",
                    (key,),
                ).fetchone()
            return row[0] if row else None

    def _to_db(self, key: str, data: bytes):
        if not self._db:
            return
        now = time.time()
        with self._db_lock:
            self._db_batch.append((key, data, now))
            self._db_writes += 1
            # Flush every 20 writes or after 500ms since last flush
            if (self._db_writes % 20 == 0
                    or now - self._db_last_commit > 0.5):
                self._flush_db()

    def _flush_db(self):
        if not self._db_batch:
            return
        self._db.executemany(
            "INSERT OR REPLACE INTO tiles (key, data, mtime) VALUES (?, ?, ?)",
            self._db_batch,
        )
        # Opportunistic purge — only when disk_ttl is finite
        if self._disk_ttl > 0:
            self._db.execute(
                "DELETE FROM tiles WHERE mtime < ?",
                (time.time() - self._disk_ttl * 2,),
            )
        self._db.commit()
        self._db_batch.clear()
        self._db_last_commit = time.time()

    # ---- Public interface -------------------------------------------------

    def get(self, key: str) -> bytes | None:
        entry = self._data.get(key)
        if entry is not None:
            ts, data = entry
            if self._mem_ttl == 0 or time.time() - ts <= self._mem_ttl:
                self._data.move_to_end(key)  # LRU promotion
                return data
            # expired — remove from memory
            with self._lock:
                if key in self._data and time.time() - self._data[key][0] > self._mem_ttl:
                    del self._data[key]

        # Memory miss — try disk
        data = self._from_db(key)
        if data is not None:
            # promote back to memory (reuse lock + eviction logic in put)
            self.put(key, data)
        return data

    def put(self, key: str, data: bytes):
        with self._lock:
            if len(self._data) >= self._maxsize:
                self._data.popitem(last=False)  # O(1) evict oldest
            self._data[key] = (time.time(), data)
            self._data.move_to_end(key)
        # Disk write (best-effort, outside the memory lock)
        self._to_db(key, data)


# ///////////////////////////////////////////////////////////////////////////
#  Prefetch engine
# ///////////////////////////////////////////////////////////////////////////

def _prefetch_job(cache: TileCache, source: TileSource, z: int, x: int, y: int):
    """Prefetch raw tiles into cache so the next serve-hit has warm data.

    Does NOT apply coordinate alignment — that happens on-demand in
    tile_for_wgs84 so the aligned tile has access to real neighbours.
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
        # Already have the aligned output?  No need for raw.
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
#  Prefetch deduplication
# ///////////////////////////////////////////////////////////////////////////

_prefetch_inflight: dict[tuple, float] = {}
_prefetch_inflight_lock = threading.Lock()


def _dedup_prefetch(cache: TileCache, source: TileSource, z: int, x: int, y: int):
    """Submit a prefetch job, but skip if one is already in-flight for the same tile."""
    key = (source.name, z, x, y)
    with _prefetch_inflight_lock:
        if key in _prefetch_inflight:
            return  # already queued
        _prefetch_inflight[key] = time.time()
    try:
        _prefetch_job(cache, source, z, x, y)
    finally:
        with _prefetch_inflight_lock:
            _prefetch_inflight.pop(key, None)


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
                self._resp(200, data, f"image/{_TILE_FORMAT}")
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
            _TILE_EXECUTOR.submit(_dedup_prefetch, cache, source, z, x, y)
            return cached

        # 2. GCJ-02 source: extract WGS84 region; else passthrough
        if source.crs == "gcj02":
            data = tile_for_wgs84(cache, source, z, x, y)
            if data is None:
                return None
            print(f"  [REQ]  /{z}/{x}/{y}.png  ok")
            cache.put(key, data)
        else:
            url = source.build_url(x, y, z)
            data = fetch_tile(url, source.headers)
            if data is None:
                return None
            print(f"  [REQ]  /{z}/{x}/{y}.png  passthrough")
            cache.put(key, data)

        # 3. Background prefetch
        _TILE_EXECUTOR.submit(_dedup_prefetch, cache, source, z, x, y)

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
        self.send_header("Cache-Control", "public, max-age=600")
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
        description="NIMBY Rails -- WGS84 / GCJ-02 Tile Proxy",
    )
    ap.add_argument("--config", default="tile_sources.json")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--source", default=None)
    ap.add_argument("--cache-size", type=int, default=None,
                    help="memory tile cache entries (default: from config, or 4096)")
    ap.add_argument("--cache-dir", default=None,
                    help="SQLite cache directory (default: from config)")
    ap.add_argument("--workers", type=int, default=16,
                    help="thread pool workers for tile fetching (default 16)")
    ap.add_argument("--format", choices=("png", "webp"), default="png",
                    help="output tile format (default png)")
    ap.add_argument("--http2", action=argparse.BooleanOptionalAction, default=True,
                    help="enable HTTP/2 via httpx (default: enabled if httpx is installed)")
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
    if args.cache_dir is not None:
        cfg.cache_dir = os.path.abspath(args.cache_dir)

    source = cfg.active_source()

    # Resolve cache size: CLI arg wins, then config file, then default
    cache_size = args.cache_size if args.cache_size is not None else cfg.cache_size

    # Apply global settings
    global _TILE_EXECUTOR, _TILE_FORMAT, _HTTPX_CLIENT
    _TILE_EXECUTOR = ThreadPoolExecutor(max_workers=args.workers)
    _TILE_FORMAT = args.format

    # Disable httpx if the user explicitly opts out
    if not args.http2 and _HTTPX_CLIENT is not None:
        _HTTPX_CLIENT.close()
        _HTTPX_CLIENT = None

    print("=" * 50)
    print("  NIMBY Rails -- WGS84 / GCJ-02 Tile Proxy")
    print("=" * 50)
    print(f"  Source:   {source.name}")
    print(f"  Address:  http://{cfg.host}:{cfg.port}")
    print(f"  Map URL:  http://{cfg.host}:{cfg.port}/{{z}}/{{x}}/{{y}}.png")
    print(f"  Cache:    {cache_size} tiles (memory LRU + persistent SQLite)")
    if cfg.cache_dir:
        print(f"  Disk DB:  {os.path.join(cfg.cache_dir, 'tiles.db')}  (persistent, no expiry)")
    print(f"  Workers:  {args.workers} threads")
    print(f"  Format:   {_TILE_FORMAT}")
    print(f"  HTTP/2:   {'yes' if _HTTPX_CLIENT is not None else 'no'}")
    print()
    print("  Press Ctrl+C to stop")
    print("=" * 50)

    Handler.config_dict["cfg"] = cfg
    Handler.config_dict["cache"] = TileCache(
        maxsize=cache_size,
        mem_ttl=600,
        disk_ttl=0,
        cache_dir=cfg.cache_dir,
    )

    server = ThreadedTileServer((cfg.host, cfg.port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ...")
        server.shutdown()
    finally:
        # Flush any pending SQLite writes
        cache_obj = Handler.config_dict.get("cache")
        if cache_obj and hasattr(cache_obj, "_flush_db"):
            cache_obj._flush_db()
        _TILE_EXECUTOR.shutdown(wait=True)
        if _HTTPX_CLIENT is not None:
            _HTTPX_CLIENT.close()


if __name__ == "__main__":
    main()
