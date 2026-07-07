# # NovaSense 感知网络 — EasyKai 插件

[![Version](https://img.shields.io/badge/version-0.1.0-blue)](plugin.json)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-EasyKai-00c8ff)](#)

EasyKai（易开）平台感知网络插件。提供摄像头接入、RTMP 推流转发、HLS 实时观看、AI 画面分析、手机远程控制、订阅计费、PWA 远程 APP 等完整 NovaSense 解决方案。

---

## 功能

| 模块 | 功能 | 详情 |
|------|------|------|
| **设备管理** | CRUD | 摄像头添加/删除/编辑/列表，分组管理 |
| **推流控制** | RTSP→RTMP | 本地 ffmpeg 转码推送，支持自定义分辨率/码率 |
| **HLS 观看** | 实时直播 | 代理 VPS MediaMTX，hls.js 播放 |
| **AI 画面分析** | 视觉识别 | 移动检测截图 → LLM 分析 → 高置信度告警推送 |
| **手机远程控制** | 远程设置 | 切换前后摄、闪光灯、镜像、分辨率、帧率、画质、变焦、曝光、白平衡 |
| **设备能力知识库** | 矩阵上报 | 手机能力上报 + 跨用户聚合 + 平台知识库同步 |
| **订阅计费** | 心跳验证 | API Key 有效期校验，自动过期 |
| **API Key 管理** | 鉴权 | 插件级 API Key（前缀 `vsm_`），关联 EasyKai 用户 |
| **PWA 远程 APP** | 手机安装 | Service Worker + manifest，添加到桌面即用 |

## 快速开始

### 环境要求

- Python 3.10+
- EasyKai 平台（Flask）
- ffmpeg（推流用）
- MediaMTX（流媒体服务器）

### 安装

```bash
# 1. 将插件复制到 EasyKai 项目
cp -r plugins/stream_monitor /path/to/easykai/plugins/

# 2. 重启 EasyKai 服务（插件自动加载）
sudo systemctl restart easykai-admin

# 3. 访问管理后台
open https://admin.easykai.cn/plugin/stream_monitor/
```

### 配置

登录后台 → 插件管理 →  NovaSense ，配置以下参数：

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `vps_host` | VPS 公网 IP | `100.124.0.103` |
| `vps_rtmp_port` | RTMP 推流端口 | `1935` |
| `vps_hls_port` | HLS 播放端口 | `8888` |
| `vsm_api_url` | VSM 网关地址（可选） | `http://192.168.16.107:8899` |

### API Key 管理

1. 进入插件后台 → **API Key 管理**
2. 创建 Key（前缀 `vsm_`，可关联 EasyKai 用户）
3. 配置到视频网关的环境变量 `VPS_API_KEY`

## API 概览

### 管理 API（需 JWT）

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/plugin/stream_monitor/api/devices` | 设备列表 |
| POST | `/plugin/stream_monitor/api/devices` | 添加设备 |
| PUT | `/plugin/stream_monitor/api/devices/<id>` | 更新设备 |
| DELETE | `/plugin/stream_monitor/api/devices/<id>` | 删除设备 |
| POST | `/plugin/stream_monitor/api/push/start/<id>` | 启动推流 |
| POST | `/plugin/stream_monitor/api/push/stop/<id>` | 停止推流 |
| GET | `/plugin/stream_monitor/api/push/status` | 推流状态 |

### 客户端 API（需 X-API-Key）

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/plugin/stream_monitor/api/client/register` | 设备注册 |
| POST | `/plugin/stream_monitor/api/client/heartbeat` | 批量心跳 |
| GET | `/plugin/stream_monitor/api/client/config` | 获取推流配置 |
| POST | `/plugin/stream_monitor/api/client/push/status` | 上报推流状态 |
| POST | `/plugin/stream_monitor/api/client/subscription/check` | 订阅心跳验证 |
| POST | `/plugin/stream_monitor/api/client/analyze` | 上传截图做 AI 分析 |
| GET | `/plugin/stream_monitor/api/client/analyze/events` | 查询分析历史 |
| POST | `/plugin/stream_monitor/api/client/capability` | 上报手机能力矩阵 |
| GET | `/plugin/stream_monitor/api/client/capability` | 查询型号能力 |
| GET | `/plugin/stream_monitor/api/client/capability/search` | 模糊搜索能力 |

### 手机远程控制 API（需 JWT）

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/plugin/stream_monitor/api/phone/<id>/<cmd>` | 执行控制指令 |
| GET | `/plugin/stream_monitor/api/phone/<id>/settings` | 查询设备参数 |

支持的 `cmd`：`cam_switch?facing=front|back`、`torch?on=true|false`、`mirror?enabled=true|false`、`resolution?value=1280x720`、`fps?value=15`、`quality?value=80`、`zoom?value=2.0`、`exposure?value=0.5`、`white_balance?mode=auto`

### PWA 远程 APP

```
手机浏览器打开 → https://admin.easykai.cn/plugin/stream_monitor/static/pwa.html
添加到桌面 → 全屏摄像头网格
```

## 数据流

```
手机 App → 能力矩阵 → VSM 网关 → POST /api/client/capability → phone_capabilities + 聚合
                   → (异步) 同步到平台知识库

摄像头 → RTSP → ffmpeg → RTMP → VPS MediaMTX → HLS → 浏览器/PWA

移动检测 → 截图 → POST /api/client/analyze → LLMService → motion_events
    → 高置信度 → _push_notification() → 用户告警

VSM 网关心跳 → POST /api/client/subscription/check → 校验 API Key 有效期
```

## 目录结构

```
plugins/stream_monitor/
├── __init__.py        # 主插件模块 (1298行) — 路由/数据库/鉴权/推流/AI分析/订阅
├── phone_routes.py    # 手机远程控制路由
├── plugin.json        # 插件元数据
├── i18n/
│   ├── zh-CN.yml      # 中文翻译
│   └── en.yml         # 英文翻译
└── static/
    ├── manifest.json   # PWA 清单
    ├── sw.js           # Service Worker
    ├── pwa.html        # PWA 观看页面
    ├── icon-192.png    # PWA 图标
    └── icon-512.png    # PWA 图标
```

---

**EasyKai 易开** — 智能建站平台 | [https://easykai.cn](https://easykai.cn)
