#!/usr/bin/env python3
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
from collections import deque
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
        raw_cache = srv.get("cache_dir", "")
        self.cache_dir = os.path.abspath(raw_cache) if raw_cache else None

    def active_source(self) -> TileSource:
        return self.sources.get(self.active_name) or next(iter(self.sources.values()))


# ///////////////////////////////////////////////////////////////////////////
#  Affine correction
# ///////////////////////////////////////////////////////////////////////////

def _load_rgba(data: bytes | None) -> Image.Image | None:
    """Decode raw bytes to RGBA Image, or None."""
    if data is None:
        return None
    try:
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None


def _fetch_raw_tile_cached(cache, source, z, x, y):
    """Return raw tile as RGBA Image, checking cache then upstream.

    Checks the raw tile cache first, then the aligned tile cache
    (content already re-aligned, but close enough for neighbour
    purposes), then fetches from the upstream source.
    """
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        return None

    # 1. Raw cache (fastest, most correct)
    data = cache.get(f"{source.name}/raw/{z}/{x}/{y}")
    if data is not None:
        return _load_rgba(data)

    # 2. Corrected cache (content already shifted, but close enough)
    data = cache.get(f"{source.name}/{z}/{x}/{y}")
    if data is not None:
        return _load_rgba(data)

    # 3. Fetch from upstream
    url = source.build_url(x, y, z)
    data = fetch_tile(url, source.headers)
    if data:
        cache.put(f"{source.name}/raw/{z}/{x}/{y}", data)
    return _load_rgba(data)


@functools.lru_cache(maxsize=16384)
def _tile_gcj_center(z: int, x: int, y: int):
    """Map WGS84 tile centre → its GCJ-02 tile coordinates.

    Returns (gcj_tx, gcj_ty) — the floating-point tile index in the
    GCJ-02 source that covers the same geographic point as the
    WGS84 tile (z, x, y) centre.
    """
    wgs_lon, wgs_lat = tile_center_lonlat(z, x, y)
    gcj_lon, gcj_lat = wgs84_to_gcj02(wgs_lon, wgs_lat)
    return lonlat_to_tile_float(gcj_lon, gcj_lat, z)


def _stitch_and_shift(source_tiles: dict, S: int,
                      extra: int, rdx: float, rdy: float) -> Image.Image:
    """Stitch source_tiles into a canvas and apply affine shift.

    source_tiles:  {(nx, ny): RGBA Image}
    extra:         number of extra tiles on each side of centre
    rdx, rdy:      residual pixel shift
    """
    span = 2 * extra + 1
    canvas = Image.new("RGBA", (span * S, span * S), (0, 0, 0, 0))
    for (nx, ny), img in source_tiles.items():
        canvas.paste(img, ((nx + extra) * S, (ny + extra) * S))

    # White background for world-edge missing tiles
    bg = Image.new("RGBA", canvas.size, (255, 255, 255, 255))
    bg.paste(canvas, (0, 0), canvas)

    return bg.transform(
        (S, S), Image.AFFINE,
        (1, 0, rdx + extra * S, 0, 1, rdy + extra * S),
        Image.BILINEAR,
    )


def _background_align(cache, source, z: int, x: int, y: int,
                      center_tx: int, center_ty: int,
                      rdx: float, rdy: float):
    """Background job: fetch 3×3 GCJ-02 tiles, align to WGS84 grid, cache.

    Called when a cold-start request returned a raw tile and needs the
    aligned version computed asynchronously.
    """
    try:
        S = TILE_SIZE
        n = 1 << z
        tiles: dict[tuple[int, int], Image.Image] = {}
        lock = threading.Lock()

        def _fetch(nx, ny):
            tx, ty = center_tx + nx, center_ty + ny
            if 0 <= tx < n and 0 <= ty < n:
                img = _fetch_raw_tile_cached(cache, source, z, tx, ty)
                if img is not None:
                    with lock:
                        tiles[(nx, ny)] = img

        threads = []
        for ny in (-1, 0, 1):
            for nx in (-1, 0, 1):
                t = threading.Thread(target=_fetch, args=(nx, ny), daemon=True)
                t.start()
                threads.append(t)
        for t in threads:
            t.join()

        if (0, 0) not in tiles:
            return

        shifted = _stitch_and_shift(tiles, S, 1, rdx, rdy)
        buf = io.BytesIO()
        shifted.save(buf, "PNG")
        cache.put(f"{source.name}/{z}/{x}/{y}", buf.getvalue())
    except Exception:
        pass  # background task — best effort


def tile_for_wgs84(cache, source, z: int, x: int, y: int) -> bytes | None:
    """Align GCJ-02 source tiles to the WGS84 tile grid.

    How it works:
      1. Map the WGS84 tile centre (z, x, y) to its GCJ-02 equivalent
         floating-point tile coordinate (gcj_tx, gcj_ty).
      2. Centre the fetch grid on the integer GCJ-02 tile that contains
         that point, so the *residual* offset is always ≤ 128 px.
      3. Fetch the minimum set of GCJ-02 tiles (4 tiles — centre + three
         directional neighbours) that the BILINEAR sampler will touch.
      4. Stitch them onto a 768 px canvas and apply an affine shift
         for the residual offset, aligning the content to the WGS84 grid.

    **Cold-start path**: when the centre GCJ-02 tile is not cached at
    all, return the raw tile immediately (≪ 1 s) and spawn a background
    thread to do the full 3×3 alignment.  The aligned version is cached
    and served on the next request.
    """
    gcj_tx, gcj_ty = _tile_gcj_center(z, x, y)

    centre_x = int(math.floor(gcj_tx))
    centre_y = int(math.floor(gcj_ty))
    rdx = (gcj_tx - centre_x - 0.5) * TILE_SIZE
    rdy = (gcj_ty - centre_y - 0.5) * TILE_SIZE

    S = TILE_SIZE
    n = 1 << z

    # ---- Cold-start check ------------------------------------------------
    raw_key = f"{source.name}/raw/{z}/{centre_x}/{centre_y}"
    cor_key = f"{source.name}/{z}/{centre_x}/{centre_y}"
    is_cold = not (cache.get(raw_key) is not None
                   or cache.get(cor_key) is not None)

    # ---- Select minimum tiles for the residual shift --------------------
    # The affine transform samples at most 128 px past the centre tile
    # boundary.  BILINEAR interpolation at the extreme pixel needs one
    # tile beyond that in the direction of the shift — never opposite.
    #
    # Minimum set (4 tiles):
    #   always: centre (0, 0)
    #   + right (rdx >= 0)  or  left (rdx < 0)
    #   + bottom (rdy >= 0) or  top (rdy < 0)
    #   + diagonal matching the x/y direction
    _NEED: list[tuple[int, int]] = [(0, 0)]
    if rdx >= 0:
        _NEED.append((1, 0))
        _NEED.append((1, 1) if rdy >= 0 else (1, -1))
    else:
        _NEED.append((-1, 0))
        _NEED.append((-1, 1) if rdy >= 0 else (-1, -1))
    if rdy >= 0:
        _NEED.append((0, 1))
    else:
        _NEED.append((0, -1))

    # ---- Parallel fetch ------------------------------------------------
    tiles: dict[tuple[int, int], Image.Image] = {}
    lock = threading.Lock()

    def _fetch_one(tx: int, ty: int, nx: int, ny: int):
        img = _fetch_raw_tile_cached(cache, source, z, tx, ty)
        if img is not None:
            with lock:
                tiles[(nx, ny)] = img

    threads = []
    for nx, ny in _NEED:
        tx, ty = centre_x + nx, centre_y + ny
        t = threading.Thread(target=_fetch_one, args=(tx, ty, nx, ny),
                             daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()

    # ---- Cold-start: fast return ------------------------------------------
    if (0, 0) not in tiles:
        if is_cold:
            # Centre tile not cached anywhere — fetch it raw now, correct bg
            url = source.build_url(centre_x, centre_y, z)
            raw = fetch_tile(url, source.headers)
            if raw:
                cache.put(raw_key, raw)
                threading.Thread(
                    target=_background_align,
                    args=(cache, source, z, x, y, centre_x, centre_y, rdx, rdy),
                    daemon=True,
                ).start()
                return raw
        return None

    # ---- Warm path: stitch + shift ---------------------------------------
    shifted = _stitch_and_shift(tiles, S, 1, rdx, rdy)
    buf = io.BytesIO()
    shifted.save(buf, "PNG")
    return buf.getvalue()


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
    def __init__(self, max_per_host=4):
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


def fetch_tile(url: str, headers: dict, retries=3) -> bytes | None:
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    req_headers.update(headers)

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
            data = resp.read()  # must consume fully before reusing conn
            if len(data) >= 100:
                _CONN_POOL.release(host, port, conn)
                return data
            # Too small — discard (server returned an error tile)
            conn.close()
        except Exception as e:
            conn.close()  # discard on error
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
    """Two-level tile cache: in-memory LRU dict + SQLite on disk.

    SQLite is used for persistence across restarts.  Writes are
    write-through (memory + DB).  Reads check memory first, then DB.
    Expired entries are purged from the DB opportunistically.
    """

    def __init__(self, maxsize=4096, ttl=600, cache_dir=None):
        self._maxsize = maxsize
        self._ttl = ttl
        self._data: dict[str, tuple[float, bytes]] = {}
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._db_lock = threading.Lock()
        self._db_writes = 0
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            db_path = os.path.join(cache_dir, "tiles.db")
            self._db = sqlite3.connect(db_path, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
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
        cutoff = time.time() - self._ttl
        with self._db_lock:
            row = self._db.execute(
                "SELECT data FROM tiles WHERE key=? AND mtime>?",
                (key, cutoff),
            ).fetchone()
            return row[0] if row else None

    def _to_db(self, key: str, data: bytes):
        if not self._db:
            return
        with self._db_lock:
            self._db.execute(
                "INSERT OR REPLACE INTO tiles (key, data, mtime) VALUES (?, ?, ?)",
                (key, data, time.time()),
            )
            self._db.commit()

            # Opportunistic purge: clean expired rows every ~200 writes
            self._db_writes += 1
            if self._db_writes % 200 == 0:
                self._db.execute(
                    "DELETE FROM tiles WHERE mtime < ?",
                    (time.time() - self._ttl * 2,),
                )
                self._db.commit()

    # ---- Public interface -------------------------------------------------

    def get(self, key: str) -> bytes | None:
        entry = self._data.get(key)
        if entry is not None:
            ts, data = entry
            if time.time() - ts <= self._ttl:
                return data
            # expired — remove from memory
            with self._lock:
                if key in self._data and time.time() - self._data[key][0] > self._ttl:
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
                oldest = min(self._data, key=lambda k: self._data[k][0])
                del self._data[oldest]
            self._data[key] = (time.time(), data)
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
        description="NIMBY Rails -- WGS84 / GCJ-02 Tile Proxy",
    )
    ap.add_argument("--config", default="tile_sources.json")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--source", default=None)
    ap.add_argument("--cache-size", type=int, default=4096,
                    help="memory tile cache (default 4096)")
    ap.add_argument("--cache-dir", default=None,
                    help="SQLite cache directory (default: from config)")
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

    print("=" * 50)
    print("  NIMBY Rails -- WGS84 / GCJ-02 Tile Proxy")
    print("=" * 50)
    print(f"  Source:   {source.name}")
    print(f"  Address:  http://{cfg.host}:{cfg.port}")
    print(f"  Map URL:  http://{cfg.host}:{cfg.port}/{{z}}/{{x}}/{{y}}.png")
    print(f"  Cache:    {args.cache_size} tiles (memory + SQLite, 10min TTL, LRU)")
    if cfg.cache_dir:
        print(f"  Disk DB:  {os.path.join(cfg.cache_dir, 'tiles.db')}")
    print(f"  Threads:  multi-threaded + background prefetch")
    print()
    print("  Press Ctrl+C to stop")
    print("=" * 50)

    Handler.config_dict["cfg"] = cfg
    Handler.config_dict["cache"] = TileCache(maxsize=args.cache_size,
                                             cache_dir=cfg.cache_dir)

    server = ThreadedTileServer((cfg.host, cfg.port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ...")
        server.shutdown()


if __name__ == "__main__":
    main()
