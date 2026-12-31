# coding=utf-8
"""API 整理后端开放范围判定。"""
import re


def api_allowed(user, cfg=None) -> bool:
    if not user:
        return False
    if cfg is None:
        from system_monitor import settings_map
        cfg = settings_map()
    mode = str(cfg.get('api_access') or 'off')
    if mode == 'all':
        return True
    if mode == 'users':
        ids = {int(x) for x in re.findall(r'\d+', str(cfg.get('api_allowed_users') or ''))}
        return int(user['id']) in ids
    return False
