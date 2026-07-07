NIMBY Rails GCJ-02 瓦片代理
=============================

本代理将 WGS84 坐标转换为 GCJ-02 坐标，使 NIMBY Rails 能够正确显示使用 GCJ-02 坐标系的地图瓦片。

## 解决的问题

部分地图服务使用 GCJ-02 坐标系，而 NIMBY Rails 使用 WGS84 标准坐标系。直接使用国内瓦片服务会导致地图偏移数百米。本代理在中间层实时完成坐标转换，使 NIMBY Rails 可以正确显示国内地图数据。

## 游戏版本要求

游戏版本需要**1.19**，该版本原生支持第三方瓦片。

## 特性

- **智能 4 瓦片拉取** — 根据偏移方向只拉取必要的 4 张邻居瓦片，而非完整 3×3 网格
- **线程池并发** — ThreadPoolExecutor 替代逐请求创建线程，减少上下文切换
- **HTTP/2 多路复用** — 可选 httpx 后端，单连接多路复用，消除 TLS 握手竞争
- **连接池** — 每主机 8 连接（原 4），复用 TLS 连接
- **冷启动秒回** — 首次请求直接返回原始瓦片（<1s），后台异步计算补正版并缓存
- **二级缓存** — 内存 LRU + 持久化 SQLite 磁盘（永不淘汰），重启不丢失
- **O(1) LRU 淘汰** — OrderedDict 实现，替代 O(n) 全表扫描
- **SQLite 批量写入** — 攒批 20 条 / 500ms 提交，PRAGMA 优化（WAL + mmap）
- **Prefetch 排重** — 相同瓦片同时只拉一次，消除冗余网络请求
- **WebP 输出** — 可选 `--format webp`，瓦片体积减小 25-35%
- **后台预取** — 请求命中后自动预取邻居 / 父 / 子 zoom 的原始瓦片

## 依赖

- Python ≥ 3.10
- [coordtransform](https://pypi.org/project/coordtransform/) — GCJ-02/WGS84 坐标转换
- Pillow — 图像处理

## 安装

```bash
pip install coordtransform Pillow
git clone https://github.com/Zam233/Nimby-Rails-GCJ-02-Tile-Support.git
```

## 配置

编辑 `tile_sources.json`：

```json
{
  "active_source": "你的数据源名称",

  "sources": [
    {
      "name": "瓦片名称",
      "url": "瓦片来源 URL",
      "subdomains": ["子域名列表1", "子域名列表2"],
      "y_axis": "xyz",
      "crs": "gcj02",
      "max_zoom": 18,
      "headers": {
        "Referer": ""
      }
    }
  ],

  "server": {
    "port": 8080,
    "host": "127.0.0.1",
    "cache_dir": ""
  }
}
```

### 参数说明

| 字段 | 说明 |
|------|------|
| `active_source` | 当前激活的数据源名称 |
| `sources[].name` | 数据源名称 |
| `sources[].url` | 瓦片 URL 模板，支持 `{x}` `{y}` `{z}` `{sub}` |
| `sources[].subdomains` | 子域名列表（可选） |
| `sources[].crs` | 坐标系：`gcj02` 或 `wgs84` |
| `sources[].max_zoom` | 最大缩放级别 |
| `server.cache_size` | 内存缓存瓦片数，默认 `4096` |
| `server.cache_dir` | 磁盘缓存目录（SQLite 持久化，永不淘汰），设为空字符串则不启用 |

**注意：** 本仓库不附带任何预设数据源。你需要自行添加瓦片数据源。使用前请查阅瓦片服务商的**服务条款**，确保你的使用方式（包括缓存行为）符合其规定。

## 数据源合规提醒

不同瓦片地图服务商有不同的服务条款和使用限制，使用本代理前请务必注意：

1. **缓存限制** — 本代理默认启用内存缓存（运行时必要）。磁盘缓存（SQLite 持久化，永不淘汰）默认关闭，需在配置文件中设置 `server.cache_dir` 手动启用。部分地图服务商的条款**禁止或限制**缓存其瓦片数据。
2. **使用条款** — 某些服务商仅允许在特定应用或场景下使用其瓦片。请自行查阅你所使用的瓦片源的条款。
3. **商业使用** — 如将本代理用于商业或生产环境，务必确认所使用的瓦片源允许该用途。
4. **数据来源** — 瓦片数据来源于你配置的上游服务商，本代理仅做坐标转换和中转，不对数据内容负责。
5. **自行配置** — 本代理不预设任何瓦片数据源，你需要自行添加。

## 使用

```bash
python tile_proxy.py [--config tile_sources.json] [--port 8080] [--cache-size 4096] [--cache-dir ./tile_cache] [--workers 16] [--format png] [--no-http2]
```

启动后，NIMBY Rails 中的地图 URL 填写：

```
http://127.0.0.1:8080/{z}/{x}/{y}.png
```

### CLI 参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--config` | `tile_sources.json` | 配置文件路径 |
| `--port` | 配置文件中的值 | 监听端口 |
| `--host` | 配置文件中的值 | 监听地址 |
| `--source` | 配置文件中的值 | 强制指定数据源 |
| `--cache-size` | 配置文件中的值 (4096) | 内存缓存瓦片数 |
| `--cache-dir` | 配置文件中的值 | 磁盘缓存目录 |
| `--workers` | `16` | 线程池工作线程数 |
| `--format` | `png` | 输出格式 (`png` / `webp`) |
| `--http2` / `--no-http2` | 自动启用 | HTTP/2 开关（需 httpx 库） |

## 架构

```
NIMBY Rails                  Tile Proxy                    Upstream Tile Server
    │                            │                                │
    │  GET /{z}/{x}/{y}.png      │                                │
    │ ───────────────────────►   │                                │
    │                            │                                │
    │    ┌─ 内存 LRU (O(1)) ─┐   │                                │
    │    │  缓存命中?         │   │                                │
    │    └──────┬───────────┘    │                                │
    │           │ miss           │                                │
    │    ┌──────▼───────────┐    │                                │
    │    │  线程池并行拉取    │    │  HTTP/2 或 HTTP/1.1 连接池     │
    │    │  ThreadPoolExecutor├───────► 上游瓦片服务器             │
    │    │  最大 16 线程     │ ◄───────────────────────────────    │
    │    └──────┬───────────┘    │                                │
    │           │                │                                │
    │    ┌──────▼───────────┐                                    │
    │    │ stitch + AFFINE  │ 残差 ≤128px, 3×3画布               │
    │    │ 双线性插值       │                                    │
    │    └──────┬───────────┘                                    │
    │           │                                                │
    │    ┌──────▼───────────┐                                    │
    │    │ 缓存结果 (PNG/WebP)│ → 内存 LRU + SQLite 磁盘(持久)    │
    │    │ + 排重后台预取    │ → 后台预取邻居/父/子 zoom          │
    │    └──────┬───────────┘                                    │
    │           │                                                │
    │  Tile ◄───┘                                                │
    │ ◄───────                                                  │
```


## 免责声明

本代理是一个为Nimby Rails游戏使用的本地中转工具，以适配1.19更新后的自定义瓦片源的功能。

1. 本软件默认启用内存缓存。磁盘缓存（SQLite 持久化，永不淘汰）需在配置文件中通过 `server.cache_dir` 手动启用。
   缓存内容来自上游瓦片服务器。部分地图服务商的服务条款可能禁止或限制缓存其瓦片数据。
   **使用者有责任**自行查阅所使用的瓦片源的服务条款，并确保使用方式合规。

2. 本软件与 NIMBY Rails 开发者及各瓦片服务商均无任何关联。

3. 本软件按"原样"提供，不提供任何明示或暗示的保证。使用者应自行承担使用本软件的一切风险。
   
4. **禁用缓存** — 如需禁用内存缓存，可关闭本程序（运行时必要，无法完全禁用）。
   如需启用磁盘缓存，在配置文件中设置 `server.cache_dir`。
   `--cache-dir` CLI 参数仅用于覆盖配置文件的值。

## 许可

```
SPDX-License-Identifier: GPL-3.0-or-later

Copyright (c) 2026 Zam

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version[reference:14].

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.

For the full license text, see the [LICENSE](LICENSE) file in the root of this project.
```
