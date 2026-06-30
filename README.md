NIMBY Rails GCJ-02 瓦片代理
=============================

本代理将 WGS84 坐标转换为 GCJ-02 坐标，使 NIMBY Rails 能够正确显示使用 GCJ-02 坐标系的地图瓦片。

## 解决的问题

国内地图服务使用 GCJ-02 加密坐标系，而 NIMBY Rails 使用 WGS84 标准坐标系。直接使用国内瓦片服务会导致地图偏移数百米。本代理在中间层实时完成坐标转换，使 NIMBY Rails 可以正确显示国内地图数据。

## 游戏版本要求

游戏版本需要**1.19**，该版本原生支持第三方瓦片。

## 特性

- **高精度 GCJ-02 → WGS84 纠偏** — 基于瓦片中心偏移 + 3×3 邻域拼接的仿射变换，消除瓦片间黑色缝隙
- **智能 4 瓦片拉取** — 根据偏移方向只拉取必要的 4 张邻居瓦片，而非完整 3×3 网格
- **HTTP 连接池** — 复用 TLS 连接，避免重复握手
- **冷启动秒回** — 首次请求直接返回原始瓦片（<1s），后台异步计算补正版并缓存
- **二级缓存** — 内存 LRU（4096 张）+ SQLite 磁盘持久化，重启不丢失
- **多线程并发** — 邻居瓦片并行拉取 + 后台预取

## 依赖

- Python ≥ 3.10
- [coordtransform](https://pypi.org/project/coordtransform/) — GCJ-02/WGS84 坐标转换
- Pillow — 图像处理

## 安装

```bash
pip install coordtransform Pillow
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
    "cache_dir": "./tile_cache"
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
| `server.cache_dir` | 磁盘缓存目录（SQLite），设为空字符串则不启用 |

**注意：** 本仓库不附带任何预设数据源。你需要自行添加瓦片数据源。使用前请查阅瓦片服务商的**服务条款**，确保你的使用方式（包括缓存行为）符合其规定。

## 数据源合规提醒

不同瓦片地图服务商有不同的服务条款和使用限制，使用本代理前请务必注意：

1. **缓存限制** — 本代理默认启用本地缓存（内存 + SQLite 磁盘）。部分地图服务商的条款**禁止或限制**缓存其瓦片数据。如需禁用磁盘缓存，将配置文件中 `server.cache_dir` 设为空字符串（`"cache_dir": ""`）。
2. **使用条款** — 某些服务商仅允许在特定应用或场景下使用其瓦片。请自行查阅你所使用的瓦片源的条款。
3. **商业使用** — 如将本代理用于商业或生产环境，务必确认所使用的瓦片源允许该用途。
4. **数据来源** — 瓦片数据来源于你配置的上游服务商，本代理仅做坐标转换和中转，不对数据内容负责。
5. **自行配置** — 本代理不预设任何瓦片数据源，你需要自行添加。

## 使用

```bash
python tile_proxy.py [--config tile_sources.json] [--port 8080] [--cache-size 4096] [--cache-dir ./tile_cache]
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
| `--cache-size` | `4096` | 内存缓存瓦片数 |
| `--cache-dir` | 配置文件中的值 | 磁盘缓存目录 |

## 架构

```
NIMBY Rails                  Tile Proxy                    Upstream Tile Server
    │                            │                                │
    │  GET /{z}/{x}/{y}.png      │                                │
    │ ───────────────────────►   │                                │
    │                            │                                │
    │    ┌─ 内存 LRU 缓存 ──┐    │                                │
    │    │  checked first   │    │                                │
    │    └──────┬───────────┘    │                                │
    │           │ miss           │                                │
    │    ┌──────▼───────────┐    │  并行拉取 4 张 GCJ-02 瓦片      │
    │    │  smart 4-tile    │ ───────────────────────────────►    │
    │    │  parallel fetch  │ ◄───────────────────────────────    │
    │    └──────┬───────────┘                                    │
    │           │                                                │
    │    ┌──────▼───────────┐                                    │
    │    │  stitch + shift  │ 残差 ≤128px, 3×3画布, AFFINE      │
    │    └──────┬───────────┘                                    │
    │           │                                                │
    │    ┌──────▼───────────┐                                    │
    │    │  cache result    │ → 内存 LRU + SQLite 磁盘            │
    │    │  + prefetch      │ → 后台预取邻居原始瓦片               │
    │    └──────┬───────────┘                                    │
    │           │                                                │
    │  PNG ◄────┘                                                │
    │ ◄───────                                                  │
```

### 冷启动流程

第一次请求某瓦片时，内存和磁盘均未命中：

1. 立即返回原始 GCJ-02 瓦片（1 次网络请求，<1s）
2. 后台线程：并行拉取 4 张邻居 → 拼接 → 仿射变换 → 写入内存+SQLite
3. 下次请求同一瓦片时命中缓存的补正版

### 补正原理

1. 计算 WGS84 瓦片中心点对应的 GCJ-02 坐标 → 得到 GCJ-02 瓦片编号
2. 以该 GCJ-02 瓦片为中心，拉取 4 张必要邻居
3. 拼接为 768×768 画布，白色填充缺损区域（世界边缘）
4. 计算残差偏移（≤128px），执行仿射变换
5. 裁回 256×256 输出


## 免责声明

本代理是一个本地中转工具，仅用于技术学习和个人游戏用途。

1. **瓦片缓存** — 本软件默认启用本地缓存（SQLite），缓存内容来自上游瓦片服务器。
   部分地图服务商的服务条款可能禁止或限制缓存其瓦片数据。
   **使用者有责任**自行查阅所使用的瓦片源的服务条款，并确保使用方式合规。

2. **非官方产品** — 本软件与 NIMBY Rails 开发者及各瓦片服务商均无任何关联。

3. **使用风险** — 本软件按"原样"提供，不提供任何明示或暗示的保证。
   使用者应自行承担使用本软件的一切风险。

4. **禁用缓存** — 如需禁用本地磁盘缓存，将配置文件中 `server.cache_dir` 设为空字符串
   （`"cache_dir": ""`）。`--cache-dir` CLI 参数仅用于覆盖配置文件的值，不传则使用配置文件中的设置。
   内存缓存无法禁用（运行时必要）。

## 许可

MIT License

Copyright (c) 2026

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
