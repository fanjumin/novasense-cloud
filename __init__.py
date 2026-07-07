#!/usr/bin/env python3
"""
plugins/novasense/__init__.py — NovaSense插件

功能：
  1. 摄像头设备 CRUD
  2. RTSP→RTMP 推流控制（调用本地 ffmpeg）
  3. HLS 实时观看（代理 VPS MediaMTX）
  4. 设备自动注册 API（供 video-stream-manager 调用）
  5. 系统配置（VPS 地址、推流参数）

调用平台 AI：
  from services.llm_service import LLMService
  可在推流事件或回调中调用 LLM 做画面分析。
"""

import os
import json
import base64
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime
from functools import wraps
from contextlib import contextmanager

from flask import Blueprint, jsonify, request, Response, stream_with_context

from plugins.base import BasePlugin
from plugins.hooks import EventName, get_event_bus
from i18n import _

# ═══════ 数据库 ═══════

DB_PATH = os.environ.get(
    'DB_PATH',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'data', 'easykai.db')
)


@contextmanager
def get_db():
    import sqlite3
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
    finally:
        conn.close()


def init_tables():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS stream_devices (
                id              TEXT PRIMARY KEY,
                user_id         INTEGER DEFAULT 0,
                name            TEXT NOT NULL DEFAULT '',
                protocol        TEXT NOT NULL DEFAULT 'rtsp',
                source_url      TEXT NOT NULL DEFAULT '',
                username        TEXT DEFAULT '',
                password        TEXT DEFAULT '',
                status          TEXT DEFAULT 'offline',
                push_enabled    INTEGER DEFAULT 0,
                push_url        TEXT DEFAULT '',
                hls_url         TEXT DEFAULT '',
                width           INTEGER DEFAULT 1280,
                height          INTEGER DEFAULT 720,
                bitrate         TEXT DEFAULT '2000k',
                last_seen       TEXT,
                created_at      TEXT DEFAULT (datetime('now')),
                updated_at      TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS stream_logs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id       TEXT NOT NULL,
                event           TEXT NOT NULL,
                message         TEXT DEFAULT '',
                created_at      TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS phone_capabilities (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id       TEXT NOT NULL,
                brand           TEXT NOT NULL,
                model           TEXT NOT NULL,
                android_version TEXT DEFAULT '',
                api_level       INTEGER DEFAULT 0,
                sensors_json    TEXT DEFAULT '{}',
                quirks_json     TEXT DEFAULT '{}',
                full_report     TEXT DEFAULT '{}',
                reported_at     TEXT DEFAULT (datetime('now')),
                UNIQUE(device_id)
            );
            CREATE TABLE IF NOT EXISTS phone_capabilities_agg (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                brand           TEXT NOT NULL,
                model           TEXT NOT NULL,
                report_count    INTEGER DEFAULT 0,
                sensors_json    TEXT DEFAULT '{}',
                quirks_json     TEXT DEFAULT '{}',
                first_seen      TEXT DEFAULT (datetime('now')),
                last_seen       TEXT DEFAULT (datetime('now')),
                UNIQUE(brand, model)
            );
            CREATE TABLE IF NOT EXISTS motion_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id       TEXT NOT NULL,
                camera_name     TEXT DEFAULT '',
                snapshot_b64    TEXT,
                analysis        TEXT DEFAULT '',
                confidence      TEXT DEFAULT '',
                ai_model        TEXT DEFAULT '',
                triggered_at    TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS stream_api_keys (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL DEFAULT 'default',
                api_key         TEXT UNIQUE NOT NULL,
                user_id         INTEGER DEFAULT 0,
                active          INTEGER DEFAULT 1,
                expires_at      TEXT,
                created_at      TEXT DEFAULT (datetime('now')),
                last_used       TEXT
            );"""
        """)


# ═══════ Flask Blueprint（路由会自动挂载到 /plugin/novasense/） ═══════

bp = Blueprint('novasense', __name__)
_plugin_instance = None  # set at enable time


# ─── 鉴权装饰器（复用平台 JWT） ───

def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = _extract_token()
        if not token:
            return jsonify({'success': False, 'error': _('未授权')}), 401
        try:
            # 复用平台 verify_admin_token
            from admin_app import verify_admin_token
            user = verify_admin_token(token)
            if not user:
                return jsonify({'success': False, 'error': _('令牌无效')}), 401
            request.current_user = user
        except ImportError:
            return jsonify({'success': False, 'error': _('认证服务不可用')}), 500
        return f(*args, **kwargs)
    return decorated


def _extract_token():
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        return auth[7:]
    return request.args.get('token', '')


# ─── 设备管理 API ───

@bp.route('/api/devices')
@require_admin
def list_devices():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM stream_devices ORDER BY updated_at DESC"
        ).fetchall()
    return jsonify({'success': True, 'data': [dict(r) for r in rows]})


@bp.route('/api/devices', methods=['POST'])
@require_admin
def add_device():
    data = request.get_json() or {}
    for f in ['name', 'source_url']:
        if not data.get(f):
            return jsonify({'success': False, 'error': _('缺少字段: ') + f}), 400

    device_id = str(uuid.uuid4())[:8]
    with get_db() as conn:
        conn.execute("""
            INSERT INTO stream_devices (id, name, protocol, source_url, username, password,
                                        width, height, bitrate)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            device_id, data['name'], data.get('protocol', 'rtsp'),
            data['source_url'], data.get('username', ''), data.get('password', ''),
            int(data.get('width', 1280)), int(data.get('height', 720)),
            data.get('bitrate', '2000k')
        ))
        row = conn.execute("SELECT * FROM stream_devices WHERE id=?", (device_id,)).fetchone()
    return jsonify({'success': True, 'data': dict(row)})


@bp.route('/api/devices/<device_id>', methods=['PUT'])
@require_admin
def update_device(device_id):
    data = request.get_json() or {}
    fields = ['name', 'source_url', 'protocol', 'username', 'password',
              'width', 'height', 'bitrate', 'push_enabled', 'status']
    updates = [f"{f}=?" for f in fields if f in data]
    values = [data[f] for f in fields if f in data]
    if not updates:
        return jsonify({'success': False, 'error': _('没有要更新的字段')}), 400
    updates.append("updated_at=datetime('now')")
    values.append(device_id)
    with get_db() as conn:
        conn.execute(
            f"UPDATE stream_devices SET {', '.join(updates)} WHERE id=?", values
        )
        row = conn.execute("SELECT * FROM stream_devices WHERE id=?", (device_id,)).fetchone()
    return jsonify({'success': True, 'data': dict(row) if row else None})


@bp.route('/api/devices/<device_id>', methods=['DELETE'])
@require_admin
def delete_device(device_id):
    with get_db() as conn:
        conn.execute("DELETE FROM stream_logs WHERE device_id=?", (device_id,))
        conn.execute("DELETE FROM stream_devices WHERE id=?", (device_id,))
    return jsonify({'success': True})


# ─── 推流控制 ───

_active_pushes = {}
_push_lock = threading.Lock()


@bp.route('/api/push/start/<device_id>', methods=['POST'])
@require_admin
def start_push(device_id):
    plugin = _get_plugin()
    with get_db() as conn:
        dev = conn.execute("SELECT * FROM stream_devices WHERE id=?", (device_id,)).fetchone()
    if not dev:
        return jsonify({'success': False, 'error': _('设备不存在')}), 404

    dev = dict(dev)
    vps_host = plugin.get_config_value('vps_host', '100.124.0.103')
    rtmp_port = plugin.get_config_value('vps_rtmp_port', '1935')
    path_tpl = plugin.get_config_value('rtmp_push_template', 'live/{device_id}')
    rtmp_url = f"rtmp://{vps_host}:{rtmp_port}/{path_tpl.format(device_id=device_id)}"

    # 带认证的 RTSP 源
    src = dev['source_url']
    if dev['username'] and dev['password']:
        parts = src.split('://', 1)
        if len(parts) == 2:
            src = f"{parts[0]}://{dev['username']}:{dev['password']}@{parts[1]}"

    ffmpeg_cmd = [
        'ffmpeg', '-rtsp_transport', 'tcp',
        '-i', src,
        '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
        '-c:a', 'aac', '-ar', '44100', '-ac', '1',
        '-b:v', dev.get('bitrate', '2000k'),
        '-s', f"{dev.get('width', 1280)}x{dev.get('height', 720)}",
        '-f', 'flv', rtmp_url,
        '-loglevel', 'warning',
    ]

    with _push_lock:
        if device_id in _active_pushes and _active_pushes[device_id].poll() is None:
            return jsonify({'success': False, 'error': _('该设备已在推流中')}), 409
        try:
            proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            _active_pushes[device_id] = proc
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500

    hls_url = f"http://{vps_host}:{plugin.get_config_value('vps_hls_port', '8888')}/live/{device_id}/index.m3u8"
    with get_db() as conn:
        conn.execute(
            "UPDATE stream_devices SET push_enabled=1, push_url=?, hls_url=?, status='pushing', updated_at=datetime('now') WHERE id=?",
            (rtmp_url, hls_url, device_id)
        )
        conn.execute(
            "INSERT INTO stream_logs (device_id, event, message) VALUES (?, 'push_start', ?)",
            (device_id, _('推流到 ') + rtmp_url)
        )

    plugin.log(f'推流已启动: {device_id} → {rtmp_url}')
    return jsonify({'success': True, 'push_url': rtmp_url, 'hls_url': hls_url})


@bp.route('/api/push/stop/<device_id>', methods=['POST'])
@require_admin
def stop_push(device_id):
    with _push_lock:
        if device_id in _active_pushes:
            proc = _active_pushes[device_id]
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            del _active_pushes[device_id]

    with get_db() as conn:
        conn.execute(
            "UPDATE stream_devices SET push_enabled=0, status='online', updated_at=datetime('now') WHERE id=?",
            (device_id,)
        )
        conn.execute(
            "INSERT INTO stream_logs (device_id, event, message) VALUES (?, 'push_stop', ?)",
            (device_id, _('推流已停止'))
        )

    return jsonify({'success': True})


@bp.route('/api/push/status')
@require_admin
def push_status():
    devices = {}
    with _push_lock:
        for dev_id, proc in list(_active_pushes.items()):
            poll = proc.poll()
            devices[dev_id] = {'running': poll is None, 'pid': proc.pid, 'exit_code': poll}
    return jsonify({'success': True, 'data': devices})


# ─── HLS 代理观看 ───

@bp.route('/api/watch/<device_id>')
@require_admin
def watch_device(device_id):
    with get_db() as conn:
        dev = conn.execute(
            "SELECT id, name, hls_url, status FROM stream_devices WHERE id=?", (device_id,)
        ).fetchone()
    if not dev:
        return jsonify({'success': False, 'error': _('设备不存在')}), 404
    return jsonify({'success': True, 'data': dict(dev)})


@bp.route('/hls/<device_id>/<path:filename>')
@require_admin
def proxy_hls(device_id, filename):
    plugin = _get_plugin()
    vps_host = plugin.get_config_value('vps_host', '100.124.0.103')
    hls_port = plugin.get_config_value('vps_hls_port', '8888')
    target = f"http://{vps_host}:{hls_port}/live/{device_id}/{filename}"

    import requests as req
    try:
        r = req.get(target, stream=True, timeout=10)
        excluded = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
        headers = [(k, v) for k, v in r.headers.items() if k.lower() not in excluded]
        return Response(
            stream_with_context(r.iter_content(chunk_size=4096)),
            status=r.status_code, headers=headers,
            content_type=r.headers.get('content-type', 'application/octet-stream')
        )
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 502


# ─── 远程客户端 API（供 video-stream-manager 等设备调用） ───
#
# 所有客户端 API 使用 api_key 鉴权。
# 管理员在后台生成 api_key，配置到 video-stream-manager 的配置文件中。


def _require_client(f):
    """客户端鉴权装饰器"""
    @wraps(f)
    def decorated(*args, **kwargs):
        api_key = request.headers.get('X-API-Key', '') or request.args.get('api_key', '')
        if not api_key:
            return jsonify({'success': False, 'error': _('缺少 API Key')}), 401
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM stream_api_keys WHERE api_key=? AND active=1", (api_key,)
            ).fetchone()
        if not row:
            return jsonify({'success': False, 'error': _('API Key 无效')}), 401
        request.client_info = dict(row)
        return f(*args, **kwargs)
    return decorated


@bp.route('/api/client/register', methods=['POST'])
@_require_client
def client_register():
    """
    远程客户端注册设备。

    请求：
        POST /plugin/novasense/api/client/register
        X-API-Key: xxx
        {
            "device_id": "cam001",
            "name": "门口摄像头",
            "protocol": "rtsp",
            "source_url": "rtsp://192.168.16.50:554/stream1",
            "username": "admin",
            "password": "123456",
            "width": 1280,
            "height": 720,
            "bitrate": "2000k"
        }

    返回：
        {"success": true, "data": {...}}
    """
    data = request.get_json() or {}
    device_id = data.get('device_id', '')
    if not device_id:
        return jsonify({'success': False, 'error': _('缺少 device_id')}), 400

    with get_db() as conn:
        exist = conn.execute("SELECT id FROM stream_devices WHERE id=?", (device_id,)).fetchone()
        user_id = request.client_info.get('user_id', 0)
        if exist:
            conn.execute("""
                UPDATE stream_devices SET name=?, protocol=?, source_url=?, username=?, password=?,
                    width=?, height=?, bitrate=?, user_id=?, status='online', last_seen=datetime('now'),
                    updated_at=datetime('now')
                WHERE id=?
            """, (
                data.get('name', ''), data.get('protocol', 'rtsp'),
                data.get('source_url', ''), data.get('username', ''),
                data.get('password', ''),
                int(data.get('width', 1280)), int(data.get('height', 720)),
                data.get('bitrate', '2000k'), user_id,
                device_id
            ))
        else:
            conn.execute("""
                INSERT INTO stream_devices (id, user_id, name, protocol, source_url, username, password,
                    width, height, bitrate, status, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'online', datetime('now'))
            """, (
                device_id, user_id, data.get('name', ''), data.get('protocol', 'rtsp'),
                data.get('source_url', ''), data.get('username', ''),
                data.get('password', ''),
                int(data.get('width', 1280)), int(data.get('height', 720)),
                data.get('bitrate', '2000k')
            ))
        conn.execute(
            "INSERT INTO stream_logs (device_id, event, message) VALUES (?, 'online', ?)",
            (device_id, _('设备注册/更新'))
        )
        row = conn.execute("SELECT * FROM stream_devices WHERE id=?", (device_id,)).fetchone()

    return jsonify({'success': True, 'data': dict(row)})


@bp.route('/api/client/heartbeat', methods=['POST'])
@_require_client
def client_heartbeat():
    """
    批量心跳上报。

    请求：
        POST /plugin/novasense/api/client/heartbeat
        X-API-Key: xxx
        {
            "devices": ["cam001", "cam002"]
        }
    """
    data = request.get_json() or {}
    device_ids = data.get('devices', [])
    with get_db() as conn:
        for did in device_ids:
            conn.execute(
                "UPDATE stream_devices SET last_seen=datetime('now'), status='online', updated_at=datetime('now') WHERE id=?",
                (did,)
            )
    return jsonify({'success': True, 'updated': len(device_ids)})


@bp.route('/api/client/config', methods=['GET'])
@_require_client
def client_config():
    """
    远程客户端获取推流配置。

    请求：
        GET /plugin/novasense/api/client/config?api_key=xxx

    返回：
        {
            "success": true,
            "data": {
                "vps_host": "100.124.0.103",
                "vps_rtmp_port": 1935,
                "vps_hls_port": 8888,
                "rtmp_push_template": "live/{device_id}",
                "push_default_width": 1280,
                "push_default_height": 720,
                "push_default_bitrate": "2000k",
                "devices": [ ... ]
            }
        }
    """
    plugin = _get_plugin()
    config = {
        'vps_host': plugin.get_config_value('vps_host', '100.124.0.103'),
        'vps_rtmp_port': int(plugin.get_config_value('vps_rtmp_port', '1935')),
        'vps_hls_port': int(plugin.get_config_value('vps_hls_port', '8888')),
        'rtmp_push_template': plugin.get_config_value('rtmp_push_template', 'live/{device_id}'),
        'push_default_width': int(plugin.get_config_value('push_default_width', '1280')),
        'push_default_height': int(plugin.get_config_value('push_default_height', '720')),
        'push_default_bitrate': plugin.get_config_value('push_default_bitrate', '2000k'),
    }

    # 同时返回该客户端关联的设备列表
    with get_db() as conn:
        devices = conn.execute(
            "SELECT id, name, protocol, status, push_enabled, hls_url, width, height, bitrate, last_seen "
            "FROM stream_devices ORDER BY updated_at DESC"
        ).fetchall()
    config['devices'] = [dict(d) for d in devices]

    return jsonify({'success': True, 'data': config})


@bp.route('/api/client/push/status', methods=['POST'])
@_require_client
def client_push_status():
    """
    远程客户端上报推流状态。

    请求：
        POST /plugin/novasense/api/client/push/status
        X-API-Key: xxx
        {
            "device_id": "cam001",
            "running": true,
            "pid": 12345,
            "uptime_seconds": 3600,
            "error": null
        }
    """
    data = request.get_json() or {}
    device_id = data.get('device_id', '')
    if not device_id:
        return jsonify({'success': False, 'error': _('缺少 device_id')}), 400

    running = data.get('running', False)
    status = 'pushing' if running else ('error' if data.get('error') else 'online')

    with get_db() as conn:
        conn.execute(
            "UPDATE stream_devices SET status=?, push_enabled=?, updated_at=datetime('now') WHERE id=?",
            (status, 1 if running else 0, device_id)
        )

    return jsonify({'success': True})


# ─── 手机能力上报 ───

@bp.route('/api/client/capability', methods=['POST', 'GET'])
@_require_client
def client_capability():
    """
    POST /plugin/novasense/api/client/capability
    上报手机能力矩阵。由网关在收到手机上报后转发到 VPS。

    请求：
        {
            "device_id": "Xiaomi_MI8_abc123",
            "brand": "Xiaomi",
            "model": "MI 8",
            "android_version": "10",
            "api_level": 29,
            "sensors": {"light": true, "accelerometer": true, ...},
            "known_quirks": {"background_kill_aggressive": true},
            ... (完整能力矩阵 JSON)
        }

    GET /plugin/novasense/api/client/capability?brand=Xiaomi&model=MI+8
    查询某品牌型号的已知能力和 quirks。
    """
    if request.method == 'GET':
        brand = request.args.get('brand', '')
        model = request.args.get('model', '')
        if not brand or not model:
            return jsonify({'success': False, 'error': '需要 brand 和 model 参数'}), 400
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM phone_capabilities_agg WHERE brand=? AND model=?",
                (brand, model)
            ).fetchone()
        if row:
            return jsonify({'success': True, 'data': dict(row)})
        return jsonify({'success': True, 'data': None})  # 未知型号

    # POST — 接收能力报告
    data = request.get_json() or {}
    device_id = data.get('device_id', '')
    brand = data.get('brand', '')
    model = data.get('model', '')
    if not device_id or not brand or not model:
        return jsonify({'success': False, 'error': '缺少 device_id/brand/model'}), 400

    sensors_json = json.dumps(data.get('sensors', {}), ensure_ascii=False)
    quirks_json = json.dumps(data.get('known_quirks', {}), ensure_ascii=False)
    full_report = json.dumps(data, ensure_ascii=False)
    api_level = int(data.get('api_level', 0))
    android_ver = data.get('android_version', '')

    with get_db() as conn:
        # 插入/更新设备级记录
        conn.execute("""
            INSERT OR REPLACE INTO phone_capabilities
                (device_id, brand, model, android_version, api_level,
                 sensors_json, quirks_json, full_report, reported_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """, (device_id, brand, model, android_ver, api_level,
              sensors_json, quirks_json, full_report))

        # 更新聚合表
        agg = conn.execute(
            "SELECT * FROM phone_capabilities_agg WHERE brand=? AND model=?",
            (brand, model)
        ).fetchone()
        if agg:
            # 合并传感器（并集 — 只要有设备有这个传感器就算有）
            existing = json.loads(agg['sensors_json'] or '{}')
            incoming = json.loads(sensors_json or '{}')
            merged = {**existing, **{k: v for k, v in incoming.items() if v is True}}
            conn.execute("""
                UPDATE phone_capabilities_agg
                SET report_count = report_count + 1,
                    sensors_json = ?,
                    quirks_json = ?,
                    last_seen = datetime('now')
                WHERE brand=? AND model=?
            """, (json.dumps(merged, ensure_ascii=False),
                  quirks_json, brand, model))
        else:
            conn.execute("""
                INSERT INTO phone_capabilities_agg
                    (brand, model, report_count, sensors_json, quirks_json)
                VALUES (?, ?, 1, ?, ?)
            """, (brand, model, sensors_json, quirks_json))

        # 尝试同步到平台知识库（最佳努力）
        _try_sync_to_knowledge_base(brand, model, sensors_json, quirks_json)

    return jsonify({'success': True, 'message': f'{brand} {model} 能力已上报'})


def _try_sync_to_knowledge_base(brand, model, sensors_json, quirks_json):
    """同步能力数据到平台知识库。静默失败。"""
    try:
        sensors = json.loads(sensors_json)
        quirks = json.loads(quirks_json)
        avail = [k for k, v in sensors.items() if v is True and k != 'sensor_count']
        content = '手机型号: %s %s\n可用传感器: %s\n' % (brand, model, ', '.join(avail) if avail else '无')
        issues = []
        if quirks.get('camera2_zero_frames'):
            issues.append('Camera2 零帧问题')
        if quirks.get('background_kill_aggressive'):
            issues.append('后台可能被杀')
        if quirks.get('power_management_aggressive'):
            issues.append('省电管理严格')
        if issues:
            content += '已知问题:\n' + '\n'.join('- ' + i for i in issues)
        kb_id = 'cap_%s_%s' % (brand.lower(), model.lower().replace(' ', '_'))

        # 方案1: 通过平台 LLMService
        try:
            from services.llm_service import LLMService
            llm = LLMService()
            if hasattr(llm, 'save_knowledge'):
                llm.save_knowledge(
                    kb_id=kb_id, title='%s %s 设备能力' % (brand, model),
                    content=content, keywords=[brand, model] + avail,
                    category='device_capability')
                return
        except (ImportError, AttributeError):
            pass

        # 方案2: 直接调平台 API
        try:
            import requests
            ak = os.environ.get('PLATFORM_API_KEY', '')
            if ak:
                base = os.environ.get('PLATFORM_BASE_URL', 'https://platform.easykai.cn')
                requests.post(base + '/api/v1/knowledge/save', json={
                    'id': kb_id, 'title': '%s %s 设备能力' % (brand, model),
                    'content': content, 'keywords': [brand, model] + avail,
                    'category': 'device_capability', 'priority': 1
                }, headers={'Authorization': 'Bearer ' + ak}, timeout=5)
        except Exception:
            pass
    except Exception:
        pass


@bp.route('/api/client/capability/search', methods=['GET'])
@_require_client
def capability_search():
    """搜索已知设备能力。先查本地聚合表，再试平台 RAG。"""
    q = request.args.get('q', '').strip()
    if not q or len(q) < 2:
        return jsonify({'success': False, 'error': '搜索词至少 2 个字符'}), 400

    with get_db() as conn:
        rows = conn.execute(
            "SELECT brand, model, report_count, sensors_json, quirks_json, last_seen "
            "FROM phone_capabilities_agg "
            "WHERE brand || ' ' || model LIKE ? OR brand LIKE ? OR model LIKE ? "
            "ORDER BY report_count DESC LIMIT 10",
            ('%' + q + '%', '%' + q + '%', '%' + q + '%')
        ).fetchall()

    if rows:
        results = []
        for r in rows:
            sensors = json.loads(r['sensors_json'] or '{}')
            avail = [k for k, v in sensors.items() if v is True and k != 'sensor_count']
            results.append({
                'brand': r['brand'],
                'model': r['model'],
                'reports': r['report_count'],
                'sensors': avail,
                'quirks': json.loads(r['quirks_json'] or '{}'),
                'last_seen': r['last_seen']
            })
        return jsonify({'success': True, 'data': results})

    # 本地无结果，尝试平台 RAG
    try:
        import requests
        ak = os.environ.get('PLATFORM_API_KEY', '')
        if ak:
            base = os.environ.get('PLATFORM_BASE_URL', 'https://platform.easykai.cn')
            resp = requests.post(base + '/api/v1/rag/search', json={
                'query': q, 'topK': 3, 'category': 'device_capability'
            }, headers={'Authorization': 'Bearer ' + ak}, timeout=5)
            if resp.ok:
                data = resp.json().get('data', [])
                if data:
                    return jsonify({'success': True, 'data': data, 'source': 'rag'})
    except Exception:
        pass
    return jsonify({'success': True, 'data': []})


# ─── 用户 API（供 App 调用，需要 JWT 登录） ───

@bp.route('/api/user/devices', methods=['GET'])
@require_admin
def user_devices():
    """返回当前用户关联的所有网关设备。
    通过 stream_api_keys.user_id 关联到 easykai.cn 用户。
    """
    user = request.current_user
    user_id = user.get('id') or user.get('user_id') or 0

    with get_db() as conn:
        # 查找该用户的所有 API Key
        keys = conn.execute(
            "SELECT id, name, api_key, last_used FROM stream_api_keys WHERE user_id=? AND active=1",
            (user_id,)
        ).fetchall()

        # 查找这些 Key 关联的设备
        device_list = conn.execute(
            "SELECT d.id, d.name, d.protocol, d.status, d.push_enabled, "
            "d.hls_url, d.width, d.height, d.last_seen "
            "FROM stream_devices d "
            "JOIN stream_api_keys k ON d.id = k.api_key OR 1=1 "
            "WHERE k.user_id=? AND k.active=1 "
            "GROUP BY d.id ORDER BY d.updated_at DESC",
            (user_id,)
        ).fetchall()

    return jsonify({'success': True, 'data': {
        'keys': [dict(k) for k in keys],
        'devices': [dict(d) for d in device_list],
    }})


# ─── 订阅心跳验证 ───

@bp.route('/api/client/subscription/check', methods=['POST'])
@_require_client
def subscription_check():
    """
    POST /plugin/novasense/api/client/subscription/check
    网关心跳验证订阅是否有效。

    请求头: X-API-Key: vsm_xxx
    请求体: {"device_id": "gateway_xxx", "version": "0.5.0"}

    返回:
        {"success": true, "data": {"valid": true, "days_remaining": 25, "expires_at": "2026-08-01"}}
        {"success": true, "data": {"valid": false, "reason": "subscription_expired"}}
    """
    data = request.get_json() or {}
    device_id = data.get('device_id', '')
    api_key = request.headers.get('X-API-Key', '') or request.args.get('api_key', '')

    with get_db() as conn:
        key_row = conn.execute(
            "SELECT * FROM stream_api_keys WHERE api_key=? AND active=1", (api_key,)
        ).fetchone()

    if not key_row:
        return jsonify({'success': False, 'error': 'API Key 无效或已禁用'}), 401

    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    expires_at = key_row['expires_at']

    # 更新 last_used
    with get_db() as conn:
        conn.execute(
            "UPDATE stream_api_keys SET last_used=? WHERE api_key=?",
            (now, api_key)
        )

    if not expires_at:
        # 没有过期时间 = 永久有效（管理员手动创建的）
        return jsonify({'success': True, 'data': {
            'valid': True,
            'days_remaining': 36500,
            'expires_at': None
        }})

    from datetime import datetime as dt
    try:
        expire_dt = dt.strptime(expires_at, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        expire_dt = dt.strptime(expires_at, '%Y-%m-%d')

    now_dt = dt.utcnow()
    if expire_dt > now_dt:
        days = (expire_dt - now_dt).days
        return jsonify({'success': True, 'data': {
            'valid': True,
            'days_remaining': days,
            'expires_at': expires_at
        }})
    else:
        return jsonify({'success': True, 'data': {
            'valid': False,
            'reason': 'subscription_expired',
            'expires_at': expires_at
        }})


# ─── AI 画面分析 ───

@bp.route('/api/client/analyze', methods=['POST'])
@_require_client
def analyze_snapshot():
    """
    POST /plugin/novasense/api/client/analyze
    接收网关上传的移动检测截图，调 AI 分析画面内容。

    请求:
        {
            "device_id": "cam001",
            "camera_name": "门口摄像头",
            "image_base64": "/9j/4AAQ...",
            "motion_score": 0.85,
            "timestamp": "2026-07-01T10:30:00Z"
        }

    返回:
        {
            "success": true,
            "data": {
                "analysis": "画面中有一名穿黑色上衣的男子在门口停留",
                "confidence": "high",
                "ai_model": "gpt-4o"
            }
        }
    """
    data = request.get_json() or {}
    device_id = data.get('device_id', '')
    camera_name = data.get('camera_name', device_id)
    image_b64 = data.get('image_base64', '')
    motion_score = data.get('motion_score', 0)
    ts = data.get('timestamp', datetime.utcnow().isoformat())

    if not device_id or not image_b64:
        return jsonify({'success': False, 'error': '缺少 device_id 或 image_base64'}), 400

    # 默认分析结果
    analysis = _('检测到移动事件')
    confidence = 'medium'
    ai_model = 'none'

    # 尝试调用平台 LLMService 做画面分析
    try:
        from services.llm_service import LLMService
        llm = LLMService()
        prompt = _('你是家庭安防AI助手。分析这张监控截图，用一句话描述画面中有什么值得注意的。'
                   '只有明显的人、车辆、动物才需要描述。如果是无关紧要的画面变化，回答"无异常"。')
        result = llm.chat([
            {'role': 'system', 'content': prompt},
            {'role': 'user', 'content': [
                {'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{image_b64}'}}
            ]}
        ])
        if result and result.get('content'):
            analysis = result['content']
            ai_model = result.get('model', 'vision')
            # 简单判断置信度
            if any(k in analysis for k in ['人', '车', '车辆', '男子', '女子', '儿童', '动物']):
                confidence = 'high'
            elif analysis == _('无异常') or '无异常' in analysis:
                confidence = 'low'
    except ImportError:
        # LLMService 不可用（未部署在 VPS 上），使用简单规则
        if motion_score and float(motion_score) > 0.8:
            confidence = 'high'
        elif motion_score and float(motion_score) > 0.5:
            confidence = 'medium'
        else:
            confidence = 'low'
        analysis = _('检测到移动事件（AI视觉分析未配置）')
    except Exception as e:
        analysis = _('AI分析失败: ') + str(e)
        confidence = 'low'

    # 存储事件
    with get_db() as conn:
        conn.execute(
            "INSERT INTO motion_events (device_id, camera_name, snapshot_b64, analysis, confidence, ai_model) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, camera_name, image_b64[:500], analysis, confidence, ai_model)
        )

    # 推送通知（仅高置信度事件）
    if confidence == 'high' and camera_name:
        _push_notification(device_id, camera_name, analysis)

    return jsonify({'success': True, 'data': {
        'analysis': analysis,
        'confidence': confidence,
        'ai_model': ai_model
    }})


@bp.route('/api/client/analyze/events', methods=['GET'])
@_require_client
def analyze_events():
    """查询 AI 画面分析历史记录"""
    device_id = request.args.get('device_id', '')
    limit = int(request.args.get('limit', 20))
    with get_db() as conn:
        if device_id:
            rows = conn.execute(
                "SELECT id, device_id, camera_name, analysis, confidence, ai_model, triggered_at "
                "FROM motion_events WHERE device_id=? ORDER BY triggered_at DESC LIMIT ?",
                (device_id, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, device_id, camera_name, analysis, confidence, ai_model, triggered_at "
                "FROM motion_events ORDER BY triggered_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return jsonify({'success': True, 'data': [dict(r) for r in rows]})


@bp.route('/static/<path:filename>')
def serve_static(filename):
    """提供 PWA 静态文件"""
    import os as _os
    from flask import send_from_directory
    static_dir = _os.path.join(_os.path.dirname(__file__), 'static')
    return send_from_directory(static_dir, filename)


def _push_notification(device_id, camera_name, analysis):
    """推送告警通知到用户。静默失败。"""
    try:
        # 查 API Key 关联的 user_id
        api_key = request.headers.get('X-API-Key', '') or request.args.get('api_key', '')
        user_id = 0
        if api_key:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT user_id FROM stream_api_keys WHERE api_key=?", (api_key,)
                ).fetchone()
                if row:
                    user_id = row['user_id']

        if not user_id:
            return

        title = _('监控告警: ') + camera_name
        content = analysis

        # 方案1: 通过平台内部通知服务
        try:
            from app import create_notification
            create_notification(user_id=user_id, title=title, content=content,
                                category='security', source='novasense')
            return
        except (ImportError, AttributeError):
            pass

        # 方案2: 通过平台 User 模型
        try:
            from models import User, Notification
            Notification.create(user_id=user_id, title=title, content=content,
                                type='alert', source='camera')
            return
        except (ImportError, AttributeError):
            pass

        # 方案3: 直接写数据库（如果 easykai.cn 的通知存在独立的表中）
        try:
            import sqlite3
            nfy_db = os.environ.get('NOTIFICATION_DB', '')
            if nfy_db:
                conn = sqlite3.connect(nfy_db)
                conn.execute(
                    "INSERT INTO notifications (user_id, title, content, type, source, created_at) "
                    "VALUES (?, ?, ?, 'alert', 'camera', datetime('now'))",
                    (user_id, title, content))
                conn.commit()
                conn.close()
        except Exception:
            pass
    except Exception:
        pass


@bp.route('/api/client/analyze/events', methods=['GET'])
@_require_client
def list_analysis_events():
    """
    GET /plugin/novasense/api/client/analyze/events?device_id=cam001&limit=10
    查询最近的 AI 分析事件。
    """
    device_id = request.args.get('device_id', '')
    limit = min(int(request.args.get('limit', 10)), 100)

    with get_db() as conn:
        if device_id:
            rows = conn.execute(
                "SELECT id, device_id, camera_name, analysis, confidence, ai_model, triggered_at "
                "FROM motion_events WHERE device_id=? ORDER BY id DESC LIMIT ?",
                (device_id, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, device_id, camera_name, analysis, confidence, ai_model, triggered_at "
                "FROM motion_events ORDER BY id DESC LIMIT ?",
                (limit,)
            ).fetchall()
    return jsonify({'success': True, 'data': [dict(r) for r in rows]})


# ─── API Key 管理（管理员用） ───

@bp.route('/api/keys', methods=['GET'])
@require_admin
def list_api_keys():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, name, api_key, active, created_at, last_used FROM stream_api_keys ORDER BY created_at DESC"
        ).fetchall()
    return jsonify({'success': True, 'data': [dict(r) for r in rows]})


@bp.route('/api/keys', methods=['POST'])
@require_admin
def create_api_key():
    data = request.get_json() or {}
    name = data.get('name', 'default')
    user_id = data.get('user_id', 0)
    days = data.get('expire_days', 0)
    import hashlib, secrets
    raw_key = 'vsm_' + secrets.token_hex(16)
    with get_db() as conn:
        if days and days > 0:
            from datetime import datetime, timedelta
            expires = (datetime.utcnow() + timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
            conn.execute(
                "INSERT INTO stream_api_keys (name, api_key, user_id, expires_at) VALUES (?, ?, ?, ?)",
                (name, raw_key, user_id, expires))
        else:
            conn.execute(
                "INSERT INTO stream_api_keys (name, api_key, user_id) VALUES (?, ?, ?)",
                (name, raw_key, user_id))
        row = conn.execute("SELECT * FROM stream_api_keys WHERE api_key=?", (raw_key,)).fetchone()
    return jsonify({'success': True, 'data': dict(row)})


@bp.route('/api/keys/<int:key_id>/toggle', methods=['POST'])
@require_admin
def toggle_api_key(key_id):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM stream_api_keys WHERE id=?", (key_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': _('Key 不存在')}), 404
        new_active = 0 if row['active'] else 1
        conn.execute("UPDATE stream_api_keys SET active=? WHERE id=?", (new_active, key_id))
    return jsonify({'success': True, 'active': bool(new_active)})


@bp.route('/api/keys/<int:key_id>', methods=['DELETE'])
@require_admin
def delete_api_key(key_id):
    with get_db() as conn:
        conn.execute("DELETE FROM stream_api_keys WHERE id=?", (key_id,))
    return jsonify({'success': True})


# ─── 日志 ───

@bp.route('/api/logs/<device_id>')
@require_admin
def get_logs(device_id):
    limit = request.args.get('limit', 50, type=int)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM stream_logs WHERE device_id=? ORDER BY id DESC LIMIT ?",
            (device_id, limit)
        ).fetchall()
    return jsonify({'success': True, 'data': [dict(r) for r in reversed(rows)]})


# ─── MediaMTX 管理 ───

_mediamtx_proc = None
_mediamtx_lock = threading.Lock()


@bp.route('/api/mediamtx/status')
@require_admin
def mediamtx_status():
    running = _mediamtx_running()
    plugin = _get_plugin()
    return jsonify({
        'success': True,
        'running': running,
        'vps_host': plugin.get_config_value('vps_host'),
        'rtmp_port': plugin.get_config_value('vps_rtmp_port'),
        'hls_port': plugin.get_config_value('vps_hls_port'),
    })


@bp.route('/api/mediamtx/start', methods=['POST'])
@require_admin
def mediamtx_start():
    global _mediamtx_proc
    plugin = _get_plugin()
    if _mediamtx_running():
        return jsonify({'success': True, 'message': _('MediaMTX 已在运行')})
    with _mediamtx_lock:
        try:
            _mediamtx_proc = subprocess.Popen(
                [plugin.get_config_value('mediamtx_bin', '/usr/local/bin/mediamtx'),
                 plugin.get_config_value('mediamtx_cfg', '/etc/mediamtx.yml')],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            time.sleep(2)
            if _mediamtx_running():
                return jsonify({'success': True, 'message': _('MediaMTX 启动成功')})
            return jsonify({'success': False, 'error': _('MediaMTX 启动失败')}), 500
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/mediamtx/stop', methods=['POST'])
@require_admin
def mediamtx_stop():
    global _mediamtx_proc
    with _mediamtx_lock:
        subprocess.run(['pkill', '-f', 'mediamtx'], timeout=10, stderr=subprocess.DEVNULL)
        _mediamtx_proc = None
    return jsonify({'success': True, 'message': _('MediaMTX 已停止')})


def _mediamtx_running():
    try:
        r = subprocess.run(['pgrep', '-f', 'mediamtx'], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _get_plugin():
    global _plugin_instance
    return _plugin_instance


# ═══════ 插件类 ═══════

class NovaSensePlugin(BasePlugin):
    """NovaSense插件"""

    name = 'novasense'
    version = '0.1.0'
    description = 'NovaSense — 摄像头管理、RTMP推流控制、HLS实时观看'
    author = 'EasyKai'
    depends_on = []

    config_schema = {
        'vps_host': {'required': True, 'type': 'str'},
        'vps_rtmp_port': {'required': True, 'type': 'int'},
        'vps_hls_port': {'required': True, 'type': 'int'},
        'vsm_api_url': {'required': False, 'type': 'str'},
        'push_default_width': {'required': False, 'type': 'int'},
        'push_default_height': {'required': False, 'type': 'int'},
        'push_default_bitrate': {'required': False, 'type': 'str'},
    }

    # ═══════ 生命周期 ═══════

    def on_install(self, registry):
        init_tables()
        self.log('NovaSense插件安装完成，数据库表已创建')
        return True

    def on_enable(self, registry):
        global _plugin_instance
        _plugin_instance = self
        init_tables()
        self.log('NovaSense插件已启用')
        return True

    def on_disable(self, registry):
        global _plugin_instance
        # 停止所有推流
        for dev_id in list(_active_pushes.keys()):
            self.stop_push_sync(dev_id)
        _plugin_instance = None
        self.log('NovaSense插件已禁用')
        return True

    def on_uninstall(self, registry):
        # 清理数据库表
        with get_db() as conn:
            conn.execute("DROP TABLE IF EXISTS stream_logs")
            conn.execute("DROP TABLE IF EXISTS stream_devices")
            conn.execute("DROP TABLE IF EXISTS stream_api_keys")
            conn.execute("DROP TABLE IF EXISTS phone_capabilities")
            conn.execute("DROP TABLE IF EXISTS phone_capabilities_agg")
        self.log('NovaSense插件已卸载，数据库表已清理')
        return True

    # ═══════ 路由注册 ═══════

    def register_routes(self):
        from .phone_routes import bp as phone_bp
        return [bp, phone_bp]

    # ═══════ 事件处理器 ═══════

    def get_event_handlers(self):
        return {}

    # ═══════ 健康检查 ═══════

    def register_health_checks(self):
        def check_pushes():
            count = len(_active_pushes)
            running = sum(1 for p in _active_pushes.values() if p.poll() is None)
            return {'status': 'ok', 'msg': f'推流中: {running}/{count}'}

        return [{
            'check_id': 'stream_push_status',
            'name': 'NovaSense — 推流状态',
            'category': 'custom',
            'func': check_pushes,
            'severity': 'warning',
            'interval_seconds': 60,
        }]

    # ═══════ 工具方法 ═══════

    def stop_push_sync(self, device_id):
        if device_id in _active_pushes:
            proc = _active_pushes[device_id]
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            del _active_pushes[device_id]
