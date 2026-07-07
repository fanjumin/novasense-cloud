"""手机相机远程控制路由 — novasense 插件

通过 VSM 网关代理转发 HTTP 请求到手机 NetCam API。
"""

from flask import Blueprint, request, jsonify
from functools import wraps

bp = Blueprint('stream_phone', __name__)

# 共享认证装饰器
def _require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization', '')
        if token.startswith('Bearer '):
            token = token[7:]
        if not token:
            return jsonify({'success': False, 'error': '未授权'}), 401
        try:
            from admin_app import verify_admin_token
            user = verify_admin_token(token)
            if not user:
                return jsonify({'success': False, 'error': '令牌无效'}), 401
            request.current_user = user
        except ImportError:
            return jsonify({'success': False, 'error': '认证服务不可用'}), 500
        return f(*args, **kwargs)
    return decorated


def _proxy_to_vsm(device_id, cmd, method='POST'):
    """通过 VSM 后端代理手机控制指令"""
    import requests as req
    from plugins.novasense import _get_plugin
    plugin = _get_plugin()
    vsm_url = plugin.get_config_value('vsm_api_url', '')
    if not vsm_url:
        return None, 'VSM 未配置'
    try:
        target = f"{vsm_url.rstrip('/')}/api/phone/{device_id}/{cmd}"
        params = {}
        if '?' in cmd:
            parts = cmd.split('?', 1)
            cmd = parts[0]
            for p in parts[1].split('&'):
                if '=' in p:
                    k, v = p.split('=', 1)
                    params[k] = v
            target = f"{vsm_url.rstrip('/')}/api/phone/{device_id}/{cmd}"
        r = req.post(target, params=params, timeout=8)
        return r.json() if r.text else {'status': r.status_code}, None
    except Exception as e:
        return None, str(e)


@bp.route('/api/phone/<device_id>/<path:command>', methods=['POST'])
@_require_admin
def phone_command(device_id, command):
    """转发手机控制指令到 VSM 后端"""
    data, err = _proxy_to_vsm(device_id, command)
    if err:
        return jsonify({'success': False, 'error': err}), 502
    return jsonify({'success': True, 'data': data})


@bp.route('/api/phone/<device_id>/settings', methods=['GET'])
@_require_admin
def phone_settings(device_id):
    """查询手机当前参数状态"""
    # 通过 VSM 的状态接口获取
    import requests as req
    from plugins.novasense import _get_plugin
    plugin = _get_plugin()
    vsm_url = plugin.get_config_value('vsm_api_url', '')
    if not vsm_url:
        return jsonify({'success': False, 'error': 'VSM 未配置'}), 400
    try:
        r = req.get(f"{vsm_url.rstrip('/')}/api/devices/{device_id}", timeout=5)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 502
