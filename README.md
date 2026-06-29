# NIMBY Rails — GCJ-02 to WGS84 Tile Proxy

在高德/谷歌中国等 GCJ-02 坐标系地图上使用 NIMBY Rails 时，将星下瓦片实时转换为 WGS84 坐标系的代理服务器。

## 解决的问题

国内地图服务（高德、百度等）使用 GCJ-02 加密坐标系，而 NIMBY Rails 使用 WGS84 标准坐标系。直接使用国内瓦片服务会导致地图偏移数百米。本代理在中间层实时完成坐标转换，使 NIMBY Rails 可以正确显示国内地图数据。

## 特性

- **高精度 GCJ-02 → WGS84 纠偏** — 基于瓦片中心偏移 + 3×3 邻域拼接的仿射变换，消除瓦片间黑色缝隙
- **智能 4 瓦片拉取** — 根据偏移方向只拉取必要的 4 张邻居瓦片，而非完整 3×3 网格
- **HTTP 连接池** — 复用 TLS 连接，避免重复握手
- **冷启动秒回** — 首次请求直接返回原始瓦片（<1s），后台异步计算补正版并缓存
- **二级缓存** — 内存 LRU（4096 张）+ SQLite 磁盘持久化，重启不丢失
- **多线程并发** — 邻居瓦片并行拉取 + 后台预取
- **多数据源** — 支持高德、OpenStreetMap、Google Maps 等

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
  "active_source": "Gaode Road",

  "sources": [
    {
      "name": "Gaode Road",
      "url": "https://webrd{sub}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
      "subdomains": ["01", "02", "03", "04"],
      "y_axis": "xyz",
      "crs": "gcj02",
      "max_zoom": 18,
      "headers": {
        "Referer": "https://www.amap.com/"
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

### 内置数据源

- **Gaode Road** / **Gaode Road v2** — 高德路网图
- **Gaode Satellite** — 高德卫星图
- **OpenStreetMap** — OSM 标准地图（WGS84，直通）
- **Google Maps** — Google 地图（WGS84，直通）

## 使用

```bash
python gaode_proxy.py [--config tile_sources.json] [--port 8080] [--cache-size 4096] [--cache-dir ./tile_cache]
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

## 性能

| 场景 | 网络请求数 | 延迟 | 缓存 |
|------|-----------|------|------|
| 冷启动（首次） | 1 张 | <1s | 无 → 启动后台补正 |
| 冷启动（后台） | 4 张并行 | 1-3s | 写入内存+SQLite |
| 温请求 | 4 张并行（复用连接） | 0.3-1s | 连接池复用 |
| 热请求 | 0（全内存） | <1ms | 内存 LRU 命中 |
| 跨重启 | 0（SQLite） | 2-5ms | SQLite → 内存提权 |

## 许可

MIT
