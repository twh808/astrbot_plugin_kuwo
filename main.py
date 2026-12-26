#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import json
import asyncio
import time
import re
import base64
import random
import string
import uuid
import email.utils
import threading
import concurrent.futures
import shutil
import subprocess
from datetime import datetime, timedelta
import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from urllib.parse import quote, unquote

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star
from astrbot.api import logger

VERSION = "3.0.4"

# 提现请求到达服务器 = 整点后多少秒；5.0 = 整点后 5 秒开始发
ARRIVE_AFTER = 5.0

# ======================================================================
# 接口与公共常量（同步自 酷我提现2元.py v3.0.0）
# ======================================================================
SIGN_BASE = 'https://integralapi.kuwo.cn/api/v1/online/sign'
TIME_PROBE_URL = SIGN_BASE + '/v1/earningSignIn/newUserSignList'
SEND_CODE_URL = SIGN_BASE + '/v1/withdraw/sendCode'
WITHDRAW_URL = SIGN_BASE + '/v1/getWithdraw'
WARM_URL = SIGN_BASE + '/v1/withdrawDetails'      # 只读小接口，用来提前建好 HTTPS 长连接
VERIFY_CODE_URL = SIGN_BASE + '/v1/verifyBindPhone'  # 提现弹窗输完码先做一次校验（apiv=7）
LOGIN_URL = 'http://ar.i.kuwo.cn/US_NEW/kuwo/login_kw'

DEFAULT_QUOTA_ID = '30002'  # 2 元提现档（确认提现 getWithdraw 用）
DEFAULT_SEND_QUOTA_ID = '60004'  # 发码专用盲盒档：只负责下发短信，不校验 2 元提现名额
DEFAULT_Q36 = 'a9441d902f38da7d2d25bf1f10001a319907'
# 旧脚本里已验证能过数美风控的 89 字符设备 ID（B+base64 形态，原值，发参前 quote 一次）
TRUSTED_SM_DEVICE_ID = (
    'BVB5cctRxT/ifPHwGzM9q2c+G53szUY8iDipOhkIAb/mSy64bK1Od/TftF/1NrBdTYm7hqnmCc3go8IWpPs80nQ=='
)

UA_ANDROID_H5 = (
    'Mozilla/5.0 (Linux; Android 13; MEIZU 18 Pro Build/TKQ1.221114.001; wv) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/89.0.4389.72 '
    'MQQBrowser/6.2 TBS/046295 Mobile Safari/537.36/ kuwopage'
)
UA_IOS = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 '
    '(KHTML, like Gecko) Mobile/15E148 KWMusic/12.1.2.0 DeviceModel/iPhone18,3 '
    'NetType/WWAN kuwopage'
)

CODE_VALID_SECONDS = 300  # 验证码 5 分钟有效；超过只告警不阻止
DEFAULT_HEDGE = 1
DEFAULT_HEDGE_GAP = 0.05
DEFAULT_WARM_BEFORE = 1.5

# 数美设备指纹 ID（提现时作为 verificationId）：默认统一用上面已验证过风控的设备 ID；
# 若某账号临时改用其他设备 ID，把手机号加到 USE_FRESH_DEVICE_PHONES，或在插件目录
# sm_device_ids.json 里写 {"18870799391": "Bxxx=="}（优先级最高，改 ID 不用动代码）
SM_DEVICE_ID_TRUSTED = TRUSTED_SM_DEVICE_ID

SM_DEVICE_IDS_FRESH = {
    "18870799391": "BAP9oCFgeZOKOEyIQ4f/9uoOtyQ8Qzmyczgzr/EpPCXaNCYvAx6sPUPVs5Oq5YdisHghZ6kRRthkbIGZLKTs1YQ==",
    "15507099836": "Bf+Yj4wLO5UM6kbBKf10ANGkvRnNUItTaFENQQRcRrRLz/o+Cj5VP7OwQwr831G/bfsfNLQLEYeNHmdKac+OAdw==",
    "18170773004": "BISVzOUKC/BRxYsbFKaHlSJ8Y4ynseLva2GHLWVpqRbP4Nih8lrZ62W9M2xRHK5mxWxZm3Bl2s3iVPgDXHgI3Kg==",
    "18679716130": "Bd03JTpRU5tmKV8NgT9sA8HmMGNqfCIDhYdnZ+xUD1kZUXGl7ANZg7zBMLaB6dxRjTh887NjLSc80MZ6lfT36bw==",
    "18970712440": "BbhKghLm0rm0pLCUJBa2TRiE++WZZ03PAxKKSE5Kn0OQdNzvNG7uPdOQNWamMsagBe8rMPVAzqQzoKb/msB9BpA==",
}
USE_FRESH_DEVICE_PHONES = set()

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_plugin_data_dir() -> str:
    """AstrBot 建议把插件持久化数据放到 data/plugin_data/<插件目录名>/，更新插件时不会被覆盖。
    非 AstrBot 环境（本地测试/仓库目录）退回插件目录下的 data/。"""
    parent = os.path.dirname(PLUGIN_DIR)
    if os.path.basename(parent).lower() == "plugins":
        d = os.path.join(os.path.dirname(parent), "plugin_data", "astrbot_plugin_kuwo")
    else:
        d = os.path.join(PLUGIN_DIR, "data")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


DATA_DIR = _resolve_plugin_data_dir()


def _migrate_aux_file(filename: str) -> str:
    """把旧版放在插件目录里的辅助数据文件迁到持久化 data/plugin_data 目录（不覆盖已有新文件）。"""
    old = os.path.join(PLUGIN_DIR, filename)
    new = os.path.join(DATA_DIR, filename)
    if os.path.abspath(old) != os.path.abspath(new) and os.path.exists(old) and not os.path.exists(new):
        try:
            shutil.copy2(old, new)
            logger.info(f"📦 已迁移旧数据文件 {filename} → {DATA_DIR}")
        except Exception as e:
            logger.warning(f"迁移旧数据文件 {filename} 失败: {e}")
    return new


SM_DEVICE_MAP_FILE = _migrate_aux_file("sm_device_ids.json")
# 用户的会话来源（QQ 的 unified_msg_origin）落盘，插件重启后定时任务依然能推送
UMO_MAP_FILE = _migrate_aux_file("umo_map.json")
# 提现会话状态落盘（同一会话：登录 → 发码 → 确认，验证码只发一次并复用）
SESSION_STATE_FILE = _migrate_aux_file("withdraw_sessions.json")

# v3.0.0 把 metadata.yaml 的 author 从 YourName 改成了 twh808，AstrBot 的 KV 是按
# plugin_id（author/name）隔离的，导致旧版数据被留在 yourname/astrbot_plugin_kuwo 命名空间。
LEGACY_PLUGIN_IDS = ("yourname/astrbot_plugin_kuwo",)
MIGRATION_MARKER_KEY = "kuwo_data_migrated_from_yourname_v1"
LEGACY_KUWO_DATA_FILES = list(dict.fromkeys([
    os.path.join(PLUGIN_DIR, "data", "kuwo_data.json"),
    os.path.join(PLUGIN_DIR, "kuwo_data.json"),
    os.path.join(DATA_DIR, "kuwo_data.json"),
]))


def _normalize_device_id(value: str) -> str:
    """把被 URL 编码过 1~N 次的设备 ID 还原为原始 base64 值（兼容旧配置里的 %252F/%253D 写法）。"""
    s = str(value or '').strip()
    for _ in range(4):
        if '%' not in s:
            break
        try:
            nxt = unquote(s)
        except Exception:
            break
        if nxt == s:
            break
        s = nxt
    return s


def _load_sm_device_map():
    try:
        import json as _json
        with open(SM_DEVICE_MAP_FILE, 'r', encoding='utf-8') as f:
            d = _json.load(f)
        return {str(k): _normalize_device_id(v) for k, v in d.items() if v}
    except Exception:
        return {}


SM_DEVICE_MAP = _load_sm_device_map()


def sm_device_id_for(phone: str) -> str:
    phone = str(phone)
    if phone in SM_DEVICE_MAP and SM_DEVICE_MAP[phone]:
        return _normalize_device_id(SM_DEVICE_MAP[phone])
    if phone in USE_FRESH_DEVICE_PHONES:
        return _normalize_device_id(SM_DEVICE_IDS_FRESH.get(phone) or TRUSTED_SM_DEVICE_ID)
    return TRUSTED_SM_DEVICE_ID


# ======================================================================
# 0.0 旧版数据兼容（KV 命名空间 / 账号字段 / 早期文件存储）
# ======================================================================
def _parse_json_dict(raw) -> dict:
    """把 KV / 文件读到的内容统一成 dict（兼容旧 AstrBot 把 dict 存成 JSON 字符串的情况）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


def _split_legacy_account_text(text) -> dict:
    s = str(text or '').strip()
    if not s:
        return {}
    if '#' in s:
        phone, password = s.split('#', 1)
    else:
        phone, password = s, ''
    phone, password = phone.strip(), password.strip()
    if not phone:
        return {}
    return {"phone": phone, "password": password}


def _normalize_accounts_from_user(raw_user: dict) -> list:
    """兼容旧版 accounts 的各种形态：list[dict] / dict{phone: password} / 单个 account/phone 字段。"""
    raw_user = _parse_json_dict(raw_user)
    raw_items = raw_user.get("accounts")
    items = []
    if isinstance(raw_items, dict):
        for phone, val in raw_items.items():
            if isinstance(val, dict):
                d = dict(val)
                d.setdefault("phone", phone)
                items.append(d)
            else:
                items.append({"phone": str(phone), "password": str(val or "")})
    elif isinstance(raw_items, list):
        items = list(raw_items)
    elif isinstance(raw_items, str):
        for part in raw_items.replace("，", ",").replace("&", ",").replace(";", ",").split(","):
            acc = _split_legacy_account_text(part)
            if acc:
                items.append(acc)
    if not items:
        # 远古文件版只有单个 account/phone 字段
        for key in ("account", "phone", "mobile", "username"):
            v = raw_user.get(key)
            if isinstance(v, str) and v.strip():
                acc = _split_legacy_account_text(v)
                if acc and not acc.get("password"):
                    acc["password"] = str(raw_user.get("password") or raw_user.get("pwd") or "").strip()
                if acc:
                    items.append(acc)
                break
    out = []
    seen = set()
    for item in items:
        if isinstance(item, str):
            item = _split_legacy_account_text(item)
        if not isinstance(item, dict):
            continue
        phone = str(item.get("phone") or item.get("account") or item.get("username") or item.get("mobile") or "").strip()
        if not phone:
            parsed = _split_legacy_account_text(phone)
            phone = parsed.get("phone", "")
        if not phone:
            continue
        password = str(item.get("password") or item.get("pwd") or item.get("passwd") or "").strip()
        if '#' in phone:
            parsed = _split_legacy_account_text(phone)
            phone, pwd2 = parsed.get("phone", phone), parsed.get("password", "")
            if not password:
                password = pwd2
        if phone in seen:
            # 同手机号保留密码非空的那条
            for old in out:
                if old.get("phone") == phone and not old.get("password") and password:
                    old["password"] = password
            continue
        seen.add(phone)
        out.append({"phone": phone, "password": password})
    return out


# ======================================================================
# 0. 提现会话状态落盘（同一会话：登录 → 发码 → 确认）
# ======================================================================
_SESSION_FILE_LOCK = threading.Lock()


def _load_session_file() -> dict:
    try:
        with open(SESSION_STATE_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_session_file(states: dict):
    try:
        tmp = SESSION_STATE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(states, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SESSION_STATE_FILE)
    except Exception as e:
        logger.warning(f"保存提现会话状态失败: {e}")


def get_session_state(user_id: str, phone: str) -> dict:
    with _SESSION_FILE_LOCK:
        states = _load_session_file()
        st = (states.get(str(user_id)) or {}).get(str(phone))
        return dict(st) if isinstance(st, dict) else {}


def save_session_state(user_id: str, phone: str, st: dict):
    if user_id is None:
        return
    with _SESSION_FILE_LOCK:
        states = _load_session_file()
        states.setdefault(str(user_id), {})[str(phone)] = dict(st)
        _save_session_file(states)


def clear_session_state(user_id: str, phone: str):
    with _SESSION_FILE_LOCK:
        states = _load_session_file()
        ud = states.get(str(user_id))
        if isinstance(ud, dict) and str(phone) in ud:
            ud.pop(str(phone), None)
            if not ud:
                states.pop(str(user_id), None)
            _save_session_file(states)


def resolve_verification(st: dict = None, override: str = ''):
    """返回 (raw, param)：显式指定按原值直传；否则用状态里保存的 raw/param；
    默认使用 TRUSTED_SM_DEVICE_ID，按页面 JS 的 encodeURIComponent 编码一次。"""
    if override:
        raw = _normalize_device_id(override)
        return raw, quote(raw, safe='')
    if st and st.get('verificationIdRaw'):
        raw = _normalize_device_id(st['verificationIdRaw'])
        param = st.get('verificationIdParam') or quote(raw, safe='')
        return raw, param
    raw = TRUSTED_SM_DEVICE_ID
    return raw, quote(raw, safe='')


_TIME_SESSION = None


def _get_time_session():
    """校时专用长连接 session（keep-alive，降低 RTT 抖动）。"""
    global _TIME_SESSION
    if _TIME_SESSION is None:
        s = requests.Session()
        ad = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=2, max_retries=0)
        s.mount('https://', ad)
        s.mount('http://', ad)
        _TIME_SESSION = s
    return _TIME_SESSION


# ======================================================================
# 1. 加密常量
# ======================================================================
static_c = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288, 1048576, 2097152, 4194304, 8388608, 16777216, 33554432, 67108864, 134217728, 268435456, 536870912, 1073741824, 2147483648, 4294967296, 8589934592, 17179869184, 34359738368, 68719476736, 137438953472, 274877906944, 549755813888, 1099511627776, 2199023255552, 4398046511104, 8796093022208, 17592186044416, 35184372088832, 70368744177664, 140737488355328, 281474976710656, 562949953421312, 1125899906842624, 2251799813685248, 4503599627370496, 9007199254740992, 18014398509481984, 36028797018963968, 72057594037927936, 144115188075855872, 288230376151711744, 576460752303423488, 1152921504606846976, 2305843009213693952, 4611686018427387904, -9223372036854775808]
static_i = [56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35, 62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 60, 52, 44, 36, 28, 20, 12, 4, 27, 19, 11, 3]
static_e = [31, 0, 1, 2, 3, 4, -1, -1, 3, 4, 5, 6, 7, 8, -1, -1, 7, 8, 9, 10, 11, 12, -1, -1, 11, 12, 13, 14, 15, 16, -1, -1, 15, 16, 17, 18, 19, 20, -1, -1, 19, 20, 21, 22, 23, 24, -1, -1, 23, 24, 25, 26, 27, 28, -1, -1, 27, 28, 29, 30, 31, 30, -1, -1]
static_l = [0, 1048577, 3145731]
static_g = [15, 6, 19, 20, 28, 11, 27, 16, 0, 14, 22, 25, 4, 17, 30, 9, 1, 7, 23, 13, 31, 26, 2, 8, 18, 12, 29, 5, 21, 10, 3, 24]
static_f = [[14, 4, 3, 15, 2, 13, 5, 3, 13, 14, 6, 9, 11, 2, 0, 5, 4, 1, 10, 12, 15, 6, 9, 10, 1, 8, 12, 7, 8, 11, 7, 0, 0, 15, 10, 5, 14, 4, 9, 10, 7, 8, 12, 3, 13, 1, 3, 6, 15, 12, 6, 11, 2, 9, 5, 0, 4, 2, 11, 14, 1, 7, 8, 13], [15, 0, 9, 5, 6, 10, 12, 9, 8, 7, 2, 12, 3, 13, 5, 2, 1, 14, 7, 8, 11, 4, 0, 3, 14, 11, 13, 6, 4, 1, 10, 15, 3, 13, 12, 11, 15, 3, 6, 0, 4, 10, 1, 7, 8, 4, 11, 14, 13, 8, 0, 6, 2, 15, 9, 5, 7, 1, 10, 12, 14, 2, 5, 9], [10, 13, 1, 11, 6, 8, 11, 5, 9, 4, 12, 2, 15, 3, 2, 14, 0, 6, 13, 1, 3, 15, 4, 10, 14, 9, 7, 12, 5, 0, 8, 7, 13, 1, 2, 4, 3, 6, 12, 11, 0, 13, 5, 14, 6, 8, 15, 2, 7, 10, 8, 15, 4, 9, 11, 5, 9, 0, 14, 3, 10, 7, 1, 12], [7, 10, 1, 15, 0, 12, 11, 5, 14, 9, 8, 3, 9, 7, 4, 8, 13, 6, 2, 1, 6, 11, 12, 2, 3, 0, 5, 14, 10, 13, 15, 4, 13, 3, 4, 9, 6, 10, 1, 12, 11, 0, 2, 5, 0, 13, 14, 2, 8, 15, 7, 4, 15, 1, 10, 7, 5, 6, 12, 11, 3, 8, 9, 14], [2, 4, 8, 15, 7, 10, 13, 6, 4, 1, 3, 12, 11, 7, 14, 0, 12, 2, 5, 9, 10, 13, 0, 3, 1, 11, 15, 5, 6, 8, 9, 14, 14, 11, 5, 6, 4, 1, 3, 10, 2, 12, 15, 0, 13, 2, 8, 5, 11, 8, 0, 15, 7, 14, 9, 4, 12, 7, 10, 9, 1, 13, 6, 3], [12, 9, 0, 7, 9, 2, 14, 1, 10, 15, 3, 4, 6, 12, 5, 11, 1, 14, 13, 0, 2, 8, 7, 13, 15, 5, 4, 10, 8, 3, 11, 6, 10, 4, 6, 11, 7, 9, 0, 6, 4, 2, 13, 1, 9, 15, 3, 8, 15, 3, 1, 14, 12, 5, 11, 0, 2, 12, 14, 7, 5, 10, 8, 13], [4, 1, 3, 10, 15, 12, 5, 0, 2, 11, 9, 6, 8, 7, 6, 9, 11, 4, 12, 15, 0, 3, 10, 5, 14, 13, 7, 8, 13, 14, 1, 2, 13, 6, 14, 9, 4, 1, 2, 14, 11, 13, 5, 0, 1, 10, 8, 3, 0, 11, 3, 5, 9, 4, 15, 2, 7, 8, 12, 15, 10, 7, 6, 12], [13, 7, 10, 0, 6, 9, 5, 15, 8, 4, 3, 10, 11, 14, 12, 5, 2, 11, 9, 6, 15, 12, 0, 3, 4, 1, 14, 13, 1, 2, 7, 8, 1, 2, 12, 15, 10, 4, 0, 3, 13, 14, 6, 9, 7, 8, 9, 6, 15, 1, 5, 12, 3, 10, 14, 5, 8, 7, 11, 0, 4, 13, 2, 11]]
static_h = [39, 7, 47, 15, 55, 23, 63, 31, 38, 6, 46, 14, 54, 22, 62, 30, 37, 5, 45, 13, 53, 21, 61, 29, 36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27, 34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25, 32, 0, 40, 8, 48, 16, 56, 24]
static_d = [57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3, 61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7, 56, 48, 40, 32, 24, 16, 8, 0, 58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4, 62, 54, 46, 38, 30, 22, 14, 6]
static_k = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
static_j = [13, 16, 10, 23, 0, 4, -1, -1, 2, 27, 14, 5, 20, 9, -1, -1, 22, 18, 11, 3, 25, 7, -1, -1, 15, 6, 26, 19, 12, 1, -1, -1, 40, 51, 30, 36, 46, 54, -1, -1, 29, 39, 50, 44, 32, 47, -1, -1, 43, 48, 38, 55, 33, 52, -1, -1, 45, 41, 49, 35, 28, 31, -1, -1]

# ======================================================================
# 2. 加密与 API 函数
# ======================================================================
def func_a1(iArr, i2, j2):
    j3 = 0
    for i3 in range(i2):
        if iArr[i3] >= 0:
            jArr = static_c
            if (jArr[iArr[i3]] & j2) != 0:
                j3 |= jArr[i3]
    return j3

def func_a2(j2, jArr, i2):
    a2 = func_a1(static_i, 56, j2)
    for i3 in range(16):
        jArr2 = static_l
        iArr = static_k
        a2 = ((a2 & ~jArr2[iArr[i3]]) >> iArr[i3]) | ((jArr2[iArr[i3]] & a2) << (28 - iArr[i3]))
        jArr[i3] = func_a1(static_j, 64, a2)
    if i2 == 1:
        for i4 in range(8):
            j3 = jArr[i4]
            i5 = 15 - i4
            jArr[i4] = jArr[i5]
            jArr[i5] = j3

def func_a3(jArr, j2):
    p = [0] * 2
    q = [0] * 8
    m = func_a1(static_d, 64, j2)
    iArr = p
    j3 = m
    iArr[0] = int(j3 & 4294967295)
    iArr[1] = int((j3 & -4294967296) >> 32)
    for i2 in range(16):
        o = iArr[1]
        o = func_a1(static_e, 64, o)
        o ^= jArr[i2]
        for i3 in range(8):
            q[i3] = int((o >> (i3 * 8)) & 255)
        r = 0
        i4 = 7
        while True:
            t = i4
            i5 = t
            if i5 >= 0:
                i6 = r
                i6 <<= 4
                if i6 > 2147483647:
                    i6 = -4294967296 + i6
                i6 |= static_f[i5][q[i5]]
                r = i6
                i4 = i5 - 1
            else:
                break
        o = r
        o = func_a1(static_g, 32, o)
        iArr2 = p
        n = iArr2[0]
        iArr2[0] = iArr2[1]
        xor_val = n ^ o
        if -2147483648 < xor_val < 2147483647:
            iArr2[1] = int(xor_val)
            continue
        if xor_val >= 2147483647:
            iArr2[1] = xor_val - 4294967296
        else:
            iArr2[1] = xor_val + 4294967296
    iArr3 = p
    s = iArr3[0]
    iArr3[0] = iArr3[1]
    iArr3[1] = s
    m = ((iArr3[1] << 32) & -4294967296) | (4294967295 & iArr3[0])
    m = func_a1(static_h, 64, m)
    return m

def generate_q(bArr, bArr2):
    length = len(bArr)
    jArr = [0] * 16
    j2 = 0
    j3 = 0
    for i3 in range(8):
        j3 |= bArr2[i3] << (i3 * 8)
    func_a2(j3, jArr, 0)
    i4 = length // 8
    jArr2 = [0] * i4
    for i5 in range(i4):
        for i6 in range(8):
            jArr2[i5] = jArr2[i5] | ((bArr[i5 * 8 + i6] & 255) << (i6 * 8))
    jArr3 = [0] * (((i4 + 1) * 8 + 1) // 8)
    for i7 in range(i4):
        jArr3[i7] = func_a3(jArr, jArr2[i7])
    i8 = length % 8
    i9 = i4 * 8
    i10 = length - i9
    r12 = [None] * i10
    r12[0:i10] = bArr[i9:i9 + i10]
    for i11 in range(i8):
        j2 |= (r12[i11] & 255) << (i11 * 8)
    jArr3[i4] = func_a3(jArr, j2)
    bArr3 = [None] * (len(jArr3) * 8)
    i12 = 0
    i13 = 0
    while i12 < len(jArr3):
        i14 = i13
        for i15 in range(8):
            bArr3[i14] = 255 & (jArr3[i12] >> (i15 * 8))
            i14 += 1
        i12 += 1
        i13 = i14
    return base64.b64encode(bytearray(bArr3)).decode()

def create_sx():
    return (str(int(time.time() * 1000)) + '12345678')[:8]

def encrypt_devid(dev_id):
    return base64.b64encode(dev_id.ljust(16, '0')[:16].encode()).decode()

def get_q(username, password):
    dev_id = ''.join([random.choice(string.digits) for _ in range(10)])
    data = f"username={quote(username)}&password={quote(base64.b64encode(password.encode()).decode())}&dev_id={dev_id}&user={str(uuid.uuid4()).replace('-', '')}&dev_name={quote('安卓设备')}&urlencode=0&src=kwplayer_ar11.1.4.1_40.apk&devResolution=720*1080&&from=android&devType=arr&sx={create_sx()}&version=11.1.4.1"
    return generate_q(data.encode('UTF-8'), 'kwks&@69'.encode('UTF-8')), encrypt_devid(dev_id)

def encrypt_phone(phone):
    if isinstance(phone, str):
        phone = phone.encode('utf-8')
    cipher = AES.new(b'ysiVkLJHHnvMWCHq', AES.MODE_CBC, b'ichYooX+Mb1gRetP')
    return base64.b64encode(cipher.encrypt(pad(phone, AES.block_size))).decode('utf-8')

LOGIN_HEADERS = {
    'User-Agent': 'Dalvik/2.1.0 (Linux; U; Android 10; MI 8 MIUI/V12.5.2.0.QEACNXM)',
    'Accept': '*/*',
    'Host': 'ar.i.kuwo.cn',
    'Connection': 'Keep-Alive',
    'Accept-Encoding': 'gzip',
}


def login_kuwo(username, password):
    """登录酷我并返回同一会话的信息：{'loginUid','loginSid','appUid','cookies'}；失败返回 None。
    发码与确认必须复用这一份 loginUid/loginSid/appUid/cookies，不能确认时重新登录。"""
    try:
        q, _ = get_q(username, password)
        session = requests.Session()
        resp = session.get(LOGIN_URL, headers=LOGIN_HEADERS, params={'f': 'ar', 'q': q}, timeout=15)
        raw = resp.headers.get('Set-Cookie', '')

        def pick(name):
            v = resp.cookies.get(name)
            if v:
                return v
            m = re.search(rf'(?:^|[;,\s]){name}=([^;,\s]+)', raw)
            return m.group(1) if m else None

        login_uid, login_sid, app_uid = pick('userid'), pick('websid'), pick('t3kwid')
        if not (login_uid and login_sid and app_uid):
            logger.warning(f"⚠️ 酷我登录失败：Cookie 解析不出 userid/websid/t3kwid（{username}，HTTP {resp.status_code}）")
            return None
        return {
            'loginUid': login_uid,
            'loginSid': login_sid,
            'appUid': app_uid,
            'cookies': requests.utils.dict_from_cookiejar(session.cookies),
        }
    except Exception as e:
        logger.error(f"酷我登录异常: {e}")
        return None


def build_session_state(phone, info, raw_sm, quota_id, q36, send_quota_id=None, send_type=None):
    raw_sm = _normalize_device_id(raw_sm) or TRUSTED_SM_DEVICE_ID
    _sq = str(send_quota_id or DEFAULT_SEND_QUOTA_ID).strip() or DEFAULT_SEND_QUOTA_ID
    _stype = 'blindBox' if _sq == DEFAULT_SEND_QUOTA_ID else (
        str(send_type or 'tixian').strip() or 'tixian')
    return {
        'version': VERSION,
        'phone': str(phone),
        'savedAt': time.time(),
        'loginUid': info['loginUid'],
        'loginSid': info['loginSid'],
        'appUid': info['appUid'],
        'encryptedPhone': encrypt_phone(phone),
        'verificationIdRaw': raw_sm,
        'verificationIdParam': quote(raw_sm, safe=''),
        # quotaId 是提现确认档位（30002）；发码单独走 sendQuotaId（60004/blindBox）
        'quotaId': str(quota_id or DEFAULT_QUOTA_ID),
        'sendQuotaId': _sq,
        'sendType': _stype,
        'q36': str(q36 or DEFAULT_Q36),
        'cookies': info.get('cookies') or {},
        'code': None,
        'codeRequestedAt': None,
    }

def check_withdraw_today(loginUid, loginSid, target_date_str=None):
    try:
        resp = requests.get(
            'https://integralapi.kuwo.cn/api/v1/online/sign/v1/withdrawDetails',
            params={'loginUid': loginUid, 'loginSid': loginSid, 'pn': 1, 'rn': 10},
            headers={'Host': 'integralapi.kuwo.cn', 'Accept': 'application/json, text/plain, */*',
                     'Origin': 'https://h5app.kuwo.cn',
                     'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 KWMusic/12.1.2.0 DeviceModel/iPhone18,3 NetType/WIFI kuwopage',
                     'Referer': 'https://h5app.kuwo.cn/apps/earning-sign/bill.html',
                     'Accept-Language': 'zh-CN,zh-Hans;q=0.9', 'Connection': 'keep-alive'},
            timeout=5, verify=False)
        if resp.status_code != 200:
            return False
        data = resp.json()
        if data.get('code') != 200:
            return False
        if target_date_str is None:
            target_date_str = datetime.now().strftime('%Y-%m-%d')
        for item in data.get('data', {}).get('list', []):
            if item.get('createTime', '').startswith(target_date_str):
                if item.get('status') == 1 or '提现成功' in item.get('description', ''):
                    return True
        return False
    except Exception:
        return False

def parse_json(resp):
    try:
        return resp.json()
    except Exception:
        pass
    for enc in ('utf-8', 'gbk', 'utf-8-sig'):
        try:
            return json.loads(resp.content.decode(enc))
        except Exception:
            continue
    return {}


def summarize(api_json):
    """返回 (msg, text, description, code)"""
    if not isinstance(api_json, dict):
        return '', '', '', ''
    msg = str(api_json.get('msg') or '')
    data = api_json.get('data')
    code = api_json.get('code', '')
    if isinstance(data, dict):
        return msg, str(data.get('text') or ''), str(data.get('description') or ''), code
    return msg, '', '', code


def data_field(api_json, key):
    data = api_json.get('data') if isinstance(api_json, dict) else None
    return data.get(key) if isinstance(data, dict) else None


SEND_HEADERS = {
    'Host': 'integralapi.kuwo.cn',
    'Connection': 'keep-alive',
    'Accept': 'application/json, text/plain, */*',
    'User-Agent': UA_ANDROID_H5,
    'Origin': 'https://h5app.kuwo.cn',
    'X-Requested-With': 'cn.kuwo.player',
    'Sec-Fetch-Site': 'same-site',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Dest': 'empty',
    'Referer': 'https://h5app.kuwo.cn/',
    'Accept-Encoding': 'gzip, deflate',
    'Accept-Language': 'zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7',
}


def confirm_headers(ua='ios'):
    headers = {
        'Host': 'integralapi.kuwo.cn',
        'Accept': 'application/json, text/plain, */*',
        'User-Agent': UA_IOS if ua == 'ios' else UA_ANDROID_H5,
        'Origin': 'https://h5app.kuwo.cn',
        'Referer': 'https://h5app.kuwo.cn/',
        'Accept-Encoding': 'gzip, deflate',
        'Connection': 'keep-alive',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-site',
        'Sec-Fetch-Dest': 'empty',
        'Accept-Language': 'zh-CN,zh-Hans;q=0.9',
    }
    if ua == 'android':
        headers['X-Requested-With'] = 'cn.kuwo.player'
    return headers


def _build_send_code_params(st, quota_id, send_type=None):
    """构造 sendCode 参数。60004/盲盒档沿用旧版已验证能下发短信的参数，与提现档 30002 解耦。"""
    qid = str(quota_id or DEFAULT_SEND_QUOTA_ID).strip() or DEFAULT_SEND_QUOTA_ID
    if qid == DEFAULT_SEND_QUOTA_ID:
        stype = 'blindBox'
        params = {
            'loginUid': st['loginUid'],
            'loginSid': st['loginSid'],
            'mobile': st['encryptedPhone'],
            'appuid': st['appUid'],
            'apiv': '9',
            'terminal': '1',
            'quotaId': qid,
            'type': stype,
        }
    else:
        stype = str(send_type or 'tixian').strip() or 'tixian'
        params = {
            'loginUid': st['loginUid'],
            'loginSid': st['loginSid'],
            'mobile': st['encryptedPhone'],
            'appuid': st['appUid'],
            'appUid': st['appUid'],
            'apiv': '9',
            'terminal': '1',
            'quotaId': qid,
            'type': stype,
            'q36': st.get('q36') or DEFAULT_Q36,
        }
    return params, qid, stype


def send_code_request(session, st, send_type=None, bind_device=False, quota_id=None):
    """发送一次提现验证码。返回 (ok, combined, quota_exhausted)，不改动 state。

    重要：发码档位与提现档位是分开的。
      - 默认用 60004/盲盒档发短信（不校验 2 元提现名额，整点前也能稳定下发）；
      - 提现确认仍用 30002（build_confirm_params 的 quotaId/kwtxid）。
    若当前档位被服务端以「提现额度不足/quotaFlag=1」拦下、没有真正下发短信，
    自动切换另一档（60004 ↔ 30002）重试，避免整点前发码全部被挡导致收不到短信。
    """
    primary_q = str(quota_id or st.get('sendQuotaId') or DEFAULT_SEND_QUOTA_ID).strip() or DEFAULT_SEND_QUOTA_ID
    if primary_q == DEFAULT_SEND_QUOTA_ID:
        primary_t = 'blindBox'
    else:
        primary_t = str(send_type if send_type is not None else (st.get('sendType') or 'tixian')).strip() or 'tixian'

    variants = [(primary_q, primary_t)]
    for _q in (DEFAULT_SEND_QUOTA_ID, DEFAULT_QUOTA_ID):
        if _q not in [v[0] for v in variants]:
            variants.append((_q, 'blindBox' if _q == DEFAULT_SEND_QUOTA_ID else 'tixian'))

    def once(params, qid, stype, with_vid=False):
        if with_vid:
            params['verificationId'] = st['verificationIdParam']
        t0 = time.time()
        resp = session.get(SEND_CODE_URL, headers=SEND_HEADERS, params=params, timeout=12, verify=False)
        ms = (time.time() - t0) * 1000
        data = parse_json(resp)
        msg, text, desc, code = summarize(data)
        combined = f'{msg}|{text}|{desc}'
        status = data_field(data, 'status')
        quota_flag = data_field(data, 'quotaFlag')
        _quota_block = str(quota_flag) == '1' or ('提现额度不足' in combined) or (
            '额度不足' in combined and '发送成功' not in combined)
        ok = (str(status) == '1') or ('发送成功' in combined) or (
            str(msg).strip().lower() in ('success', '成功') and str(code) == '200')
        if _quota_block:
            ok = False
        logger.info(
            f"📨 发码 HTTP {resp.status_code} {ms:.0f}ms | quota={qid}/{stype} | "
            f"status={status} quotaFlag={quota_flag} code={code} | {combined[:200]}"
        )
        return ok, combined, _quota_block

    last_ok, last_combined, last_quota = False, '', False
    for idx, (qid, stype) in enumerate(variants):
        params, qid, stype = _build_send_code_params(st, qid, stype)
        ok, combined, quota_block = once(params, qid, stype, with_vid=bind_device)
        if not ok and not quota_block and bind_device:
            logger.info("⚠️ 带 verificationId 发码未成功，去掉该参数再发一次（同一会话）")
            params.pop('verificationId', None)
            ok, combined, quota_block = once(params, qid, stype, with_vid=False)
        if ok:
            return True, combined, False
        last_ok, last_combined, last_quota = ok, combined, quota_block
        if idx < len(variants) - 1:
            if not quota_block:
                break
            logger.warning(
                f"⚠️ 发码档位 {qid}/{stype} 未下发短信（{combined[:80]}），"
                f"自动切换 {variants[idx + 1][0]} 档重试"
            )
    if last_quota:
        logger.warning("⚠️ 所有发码档位均提示提现额度不足（quotaFlag=1），本次没有短信下发")
    return last_ok, last_combined, last_quota


def verify_code_request(session, st, code):
    """提现弹窗输完码后的校验：GET /v1/verifyBindPhone?loginUid&mobile&code&apiv=7
    返回 (ok, detail)。仅校验，不消耗验证码。"""
    params = {
        'loginUid': st['loginUid'],
        'mobile': st['encryptedPhone'],
        'code': code,
        'apiv': '7',
    }
    try:
        t0 = time.time()
        resp = session.get(VERIFY_CODE_URL, headers=SEND_HEADERS, params=params, timeout=10, verify=False)
        ms = (time.time() - t0) * 1000
        data = parse_json(resp)
        msg, text, desc, api_code = summarize(data)
        status = data_field(data, 'status')
        combined = f'code={api_code} status={status} {msg}|{text}|{desc}'
        ok = str(status) == '1'
        logger.info(f"🔎 验证码预校验 HTTP {resp.status_code} {ms:.0f}ms | {combined[:220]}")
        return ok, combined
    except Exception as e:
        logger.warning(f"⚠️ 验证码校验异常: {e}")
        return False, f'异常: {e}'

FREQUENT_ERROR_KEYWORD = "频繁"

# ---------------------------- 短信自动取码 ----------------------------
def fetch_sms_code(api_tpl: str, phone: str, json_key: str = 'code', since: float = 0):
    """从短信中转服务取最新验证码：SMS_API 形如 http://127.0.0.1:8899/sms?phone={phone}
    since：只要这个时间点之后收到的码（防止拿到上一场的旧码去配本场的 verificationId）"""
    if not api_tpl:
        return None
    url = api_tpl.replace('{phone}', str(phone))
    if since:
        url += ('&' if '?' in url else '?') + f'since={int(since)}'
    try:
        resp = requests.get(url, timeout=6, verify=False)
        text = resp.text or ''
    except Exception as e:
        logger.warning(f"⚠️ SMS_API 取码失败({phone}): {e}")
        return None

    key = (json_key or 'code').strip().lower()
    try:
        payload = resp.json()
    except Exception:
        payload = None
    # 服务端标注 matched=last 说明是按"最新一条"兜底的，多账号时会串号，不能拿来配 vid
    if isinstance(payload, dict) and payload.get('matched') == 'last' and phone:
        logger.warning(f"⚠️ SMS_API 只找到最近一条（非 {phone} 的），已丢弃，避免串号")
        return None

    def _dig(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                sv = str(v).strip()
                if str(k).lower() == key and sv.isdigit() and len(sv) >= 4:
                    return sv
            for v in obj.values():
                got = _dig(v)
                if got:
                    return got
        elif isinstance(obj, list):
            for v in obj:
                got = _dig(v)
                if got:
                    return got
        return None

    code = None
    try:
        code = _dig(payload if payload is not None else resp.json())
    except Exception:
        pass
    if not code:
        nums = re.findall(r'(?<!\d)(\d{6})(?!\d)', text)
        code = nums[-1] if nums else None
    return code


def poll_sms_code(api_tpl: str, phone: str, json_key: str = 'code', timeout: float = 60, interval: float = 2.0, since: float = 0):
    """轮询等短信到达，最多 timeout 秒"""
    deadline = time.time() + max(0, timeout)
    while time.time() < deadline:
        c = fetch_sms_code(api_tpl, phone, json_key, since=since)
        if c:
            return c
        time.sleep(interval)
    return None

def build_confirm_params(st, code, quota_id=None, withdraw_type='', platform='ios',
                         cli_version='12.1.2.0', source='kwplayer_ip_12.1.2.0_TJ.ipa'):
    return {
        'encry': '',
        'type': withdraw_type or '',
        'quotaId': str(quota_id or st.get('quotaId') or DEFAULT_QUOTA_ID),
        'loginUid': st['loginUid'],
        'loginSid': st['loginSid'],
        'appuid': st['appUid'],
        'appUid': st['appUid'],  # CommonParamsHandler 注入的重复参数（H5 实际请求里有）
        'source': source,
        'version': '1',
        'phone': st['encryptedPhone'],
        'verificationId': st.get('verificationIdParam') or quote(TRUSTED_SM_DEVICE_ID, safe=''),
        'apiv': '9',
        'code': code,
        'platform': platform,
        'cliVersion': cli_version,
        'q36': st.get('q36') or DEFAULT_Q36,
    }


def is_success(combined):
    return ('提现申请发起成功' in combined) or ('提现成功' in combined) or ('发起成功' in combined)


def ms_clock():
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def session_from_state(st):
    session = requests.Session()
    cookies = st.get('cookies') or {}
    if cookies:
        session.cookies = requests.utils.cookiejar_from_dict(cookies)
    return session


def new_confirm_session(st):
    s = session_from_state(st)
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4)
    s.mount('https://', adapter)
    s.mount('http://', adapter)
    return s


def do_confirm(session, st, code, retries=3, retry_delay=4.0, retry_on_expired=False, quota_id=None):
    """立即确认（顺序重试，同一会话/同一验证码/同一份参数）。返回 (ok, combined, log_lines)。"""
    params = build_confirm_params(st, code, quota_id=quota_id)
    headers = confirm_headers('ios')
    attempts = max(1, int(retries) + 1)
    last = ''
    log_lines = []
    for i in range(1, attempts + 1):
        t0 = time.time()
        try:
            resp = session.get(WITHDRAW_URL, headers=headers, params=params, timeout=12, verify=False)
        except Exception as e:
            last = f'异常: {e}'
            line = f'[{ms_clock()}] 第{i}/{attempts}次 | {last}'
            log_lines.append(line)
            logger.info(f"📱 {st.get('phone', '')} {line}")
            if i < attempts:
                time.sleep(retry_delay)
                continue
            return False, last, log_lines
        ms = (time.time() - t0) * 1000
        data = parse_json(resp)
        msg, text, desc, api_code = summarize(data)
        combined = f'{msg}|{text}|{desc}'
        last = combined
        line = f'[{ms_clock()}] 第{i}/{attempts}次 | HTTP {resp.status_code} | {ms:.1f}ms | code={api_code} | {combined[:300]}'
        log_lines.append(line)
        logger.info(f"📱 {st.get('phone', '')} {line}")
        anti = {k: v for k, v in resp.headers.items() if k.lower().startswith('anti-')}
        if anti:
            logger.info(f"🛡️ {st.get('phone', '')} 风控头: {anti}")
        if is_success(combined) or str(data_field(data, 'status')) == '1':
            return True, combined, log_lines
        if '频繁' in combined and i < attempts:
            logger.info(f"⏳ {st.get('phone', '')} 频繁限制，{retry_delay:.1f}s 后重试（同一验证码、同一会话）")
            time.sleep(retry_delay)
            continue
        if retry_on_expired and ('过期' in combined or '失效' in combined) and i < attempts:
            logger.info(f"🔁 {st.get('phone', '')} 验证码提示过期，原参数重试一次（不重发码、不重新登录）")
            continue
        break
    return False, last, log_lines


# ---------------------------- 抢名额快发路径 ----------------------------
def planned_fire_time(target_server, offset, rtt, arrive_after=0.0):
    return target_server - offset + arrive_after - rtt / 2


def build_prepared_request(st, code, quota_id=None, withdraw_type=''):
    params = build_confirm_params(st, code, quota_id=quota_id, withdraw_type=withdraw_type)
    headers = confirm_headers('ios')
    return requests.Request('GET', WITHDRAW_URL, params=params, headers=headers).prepare()


def warm_session(session, st):
    """只读小请求：把 DNS/TCP/TLS 握手提前做完，并让连接回到连接池。"""
    try:
        r = session.get(
            WARM_URL,
            params={'loginUid': st['loginUid'], 'loginSid': st['loginSid'], 'pn': 1, 'rn': 1},
            headers=confirm_headers('ios'),
            timeout=8,
            verify=False,
        )
        _ = r.content
        return True
    except Exception:
        return False


def warm_sessions_for_accounts(entries):
    """entries: [{'sessions': [...], 'state': st}]，并发预热全部连接。"""
    threads = []

    def _warm(s, st):
        warm_session(s, st)

    for e in entries:
        for s in e['sessions']:
            t = threading.Thread(target=_warm, args=(s, e['state']), daemon=True)
            t.start()
            threads.append(t)
    for t in threads:
        t.join()


def sleep_until(epoch, label=''):
    while True:
        rem = epoch - time.time()
        if rem <= 0:
            break
        if rem > 0.02:
            time.sleep(rem - 0.01)
        else:
            while time.time() < epoch:
                pass
            break
    if label:
        logger.info(f"⏰ 已到 {label}（{ms_clock()}）")


def fire_race_accounts(entries, fire_epoch, gap=DEFAULT_HEDGE_GAP):
    """多个账号同时整点快发：每个账号的每条会话在独立线程里等到 fire_epoch(+i*gap) 后发送。

    entries: [{'phone': str, 'sessions': [Session, ...], 'prepared': PreparedRequest}]
    返回 {phone: [{'ok','resp'|'err','ms'}, ...]}
    """
    results = {e['phone']: [None] * len(e['sessions']) for e in entries}
    threads = []

    def worker(phone, idx, sess, prepared):
        if fire_epoch is not None:
            sleep_until(fire_epoch + idx * gap)
        t0 = time.time()
        try:
            resp = sess.send(prepared.copy(), timeout=12, verify=False)
            results[phone][idx] = {'ok': True, 'resp': resp, 'ms': (time.time() - t0) * 1000}
        except Exception as ex:
            results[phone][idx] = {'ok': False, 'err': str(ex), 'ms': (time.time() - t0) * 1000}

    for e in entries:
        for i, sess in enumerate(e['sessions']):
            t = threading.Thread(target=worker, args=(e['phone'], i, sess, e['prepared']), daemon=True)
            threads.append(t)
            t.start()
    for t in threads:
        t.join()
    return results


def report_race_results(phone, results):
    """解析一个账号本轮的并发响应，返回 (any_ok, best_combined, all_combined)。"""
    entries = []
    for i, r in enumerate(results):
        stamp = ms_clock()
        if not r:
            continue
        if r['ok']:
            resp = r['resp']
            data = parse_json(resp)
            msg, text, desc, api_code = summarize(data)
            combined = f'{msg}|{text}|{desc}'
            logger.info(f"📱{phone} [{stamp}] #{i + 1} | HTTP {resp.status_code} | {r['ms']:.0f}ms | code={api_code} | {combined[:220]}")
            anti = {k: v for k, v in resp.headers.items() if k.lower().startswith('anti-')}
            if anti:
                logger.info(f"🛡️ {phone} #{i + 1} 风控头: {anti}")
            entries.append({'combined': combined, 'success': is_success(combined) or str(data_field(data, 'status')) == '1', 'ms': r['ms']})
        else:
            logger.info(f"📱{phone} [{stamp}] #{i + 1} | 异常 | {r['ms']:.0f}ms | {r['err']}")
            entries.append({'combined': f"异常: {r['err']}", 'success': False, 'ms': r['ms']})
    ok_entries = [e for e in entries if e['success']]
    if ok_entries:
        ok_entries.sort(key=lambda e: e['ms'])
        best = ok_entries[0]['combined']
    else:
        best = min(entries, key=lambda e: e['ms'])['combined'] if entries else ''
    return bool(ok_entries), best, [e['combined'] for e in entries]


# ---------------------------- adb 读验证码 ----------------------------
CODE_AFTER_KEYWORD = re.compile(r'(?:验证码|校验码|动态码|安全码|verification\s*code|code)[^\d]{0,16}(\d{4,8})', re.I)


def extract_code(text):
    if not text:
        return None
    m = CODE_AFTER_KEYWORD.search(text)
    if m:
        return m.group(1)
    if '酷我' in text or 'kuwo' in text.lower():
        m = re.search(r'(?<!\d)(\d{6})(?!\d)', text)
        if m:
            return m.group(1)
    return None


def find_adb(explicit=''):
    cands = []
    explicit = str(explicit or '').strip()
    if explicit:
        cands.append(explicit)
    env = os.getenv('ADB', '').strip()
    if env:
        cands.append(env)
    w = shutil.which('adb')
    if w:
        cands.append(w)
    local = os.getenv('LOCALAPPDATA') or ''
    up = os.getenv('USERPROFILE') or ''
    if local:
        cands.append(os.path.join(local, r'Android\Sdk\platform-tools\adb.exe'))
    if up:
        cands.append(os.path.join(up, r'platform-tools\adb.exe'))
    cands += [r'C:\platform-tools\adb.exe', r'D:\platform-tools\adb.exe']
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def adb_run(adb, *args, timeout=12):
    try:
        p = subprocess.run(
            [adb, '-d', *args],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        out = (p.stdout or b'').decode('utf-8', 'ignore')
        err = (p.stderr or b'').decode('utf-8', 'ignore')
        return out, err
    except Exception as e:
        return '', str(e)


def adb_read_code(adb, since_ts, note=None):
    """从已连接手机的短信 / 通知 / logcat 里找最近的一条酷我验证码。"""
    note = note or (lambda m: logger.info(m))
    if not adb:
        return None
    out, err = adb_run(adb, 'get-state', timeout=8)
    state_txt = (out + err).strip()
    if out.strip() != 'device':
        if 'unauthorized' in state_txt:
            note('⚠️ adb 设备未授权：请在手机上点「允许 USB 调试」，再重新运行')
        else:
            note(f'⚠️ adb 未就绪：{state_txt or "没有设备"}')
        return None

    since_ms = int((since_ts - 180) * 1000)
    found = []

    # 1) 短信收件箱
    out, err = adb_run(
        adb, 'shell',
        'content query --uri content://sms/inbox --projection body:date --sort "date DESC"',
    )
    for body, date_ms in re.findall(r'body=(.*?),\s*date=(\d+)', out, re.S):
        try:
            d = int(date_ms)
        except ValueError:
            continue
        if d < since_ms:
            continue
        c = extract_code(body)
        if c:
            found.append((d, c))

    # 2) 通知栏（酷我 App 的验证码短信通知 / 站内通知）
    out, err = adb_run(adb, 'shell', 'dumpsys notification --noredact')
    for block in out.split('NotificationRecord(')[1:]:
        mpost = re.search(r'postTime=(\d+)', block) or re.search(r'\bwhen=(\d+)', block)
        if mpost:
            try:
                if int(mpost.group(1)) < since_ms:
                    continue
            except ValueError:
                pass
        c = extract_code(block)
        if c:
            found.append((int(mpost.group(1)) if mpost else 0, c))

    # 3) logcat 兜底（仅在以上都没读到时）
    if not found:
        out, err = adb_run(adb, 'logcat', '-d', '-t', '400')
        for line in out.splitlines():
            if ('验证码' in line or '酷我' in line) and re.search(r'\d{6}', line):
                c = extract_code(line)
                if c:
                    found.append((0, c))

    if not found:
        return None
    found.sort(key=lambda x: x[0], reverse=True)
    return found[0][1]


# ======================================================================
# 3. AstrBot 插件主类
# ======================================================================
class KuwoPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = config or {}
        self.default_auth_limit = self.config.get('default_auth_limit', 3)
        self.verification_cron = (
            self.config.get('default_verification_cron')
            or self.config.get('verification_cron')
            or "20 58 8,12,16,19 * * *"
        )
        self.default_withdraw_cron = self.config.get('default_withdraw_cron', "0 0 0,9,13,17,20 * * *")
        self.verification_id = _normalize_device_id(
            self.config.get('verification_id') or TRUSTED_SM_DEVICE_ID
        ) or TRUSTED_SM_DEVICE_ID
        self.q36 = str(self.config.get('q36') or DEFAULT_Q36)
        _kw = str(self.config.get('kwtxid') or DEFAULT_QUOTA_ID).strip() or DEFAULT_QUOTA_ID
        if _kw == '60004':
            logger.warning("⚠️ kwtxid=60004(盲盒档) 与提现流程不匹配，已自动改用 2 元档 30002")
            _kw = DEFAULT_QUOTA_ID
        self.kwtxid = _kw
        self.timeout = self.config.get('timeout', 300)
        self.max_retries = self.config.get('max_retries', 3)
        self.retry_delay_ms = int(self.config.get('retry_delay_ms', 4000))
        # 发码档位与提现确认档位解耦：
        #   - quota_id 控制 sendCode 发码，默认 60004（盲盒档，只负责下发短信，不校验提现名额）；
        #   - kwtxid 固定给提现确认 getWithdraw 用 30002。
        # 旧版 v3.0.0~v3.0.3 把默认配置写成 30002，这里自动回落 60004，避免整点前发码被「提现额度不足」挡住。
        _qi = str(self.config.get('quota_id') or DEFAULT_SEND_QUOTA_ID).strip() or DEFAULT_SEND_QUOTA_ID
        if _qi == DEFAULT_QUOTA_ID:
            _qi = DEFAULT_SEND_QUOTA_ID
        self.quota_id = _qi
        if self.quota_id == DEFAULT_SEND_QUOTA_ID:
            self.send_type = 'blindBox'
        else:
            self.send_type = str(self.config.get('send_type') or 'tixian').strip() or 'tixian'
        self.retry_on_expired = bool(self.config.get('retry_on_expired', False))
        try:
            self.hedge = max(1, min(8, int(self.config.get('hedge') if self.config.get('hedge') is not None else DEFAULT_HEDGE)))
        except Exception:
            self.hedge = DEFAULT_HEDGE
        try:
            _hg = self.config.get('hedge_gap')
            self.hedge_gap = max(0.0, float(DEFAULT_HEDGE_GAP if _hg is None else _hg))
        except Exception:
            self.hedge_gap = DEFAULT_HEDGE_GAP
        try:
            _wb = self.config.get('warm_before')
            self.warm_before = max(0.3, float(DEFAULT_WARM_BEFORE if _wb is None else _wb))
        except Exception:
            self.warm_before = DEFAULT_WARM_BEFORE
        # 短信自动取码（配了就不用再手动输入验证码）；插件配置没填时读环境变量 SMS_API
        self.sms_api = str(self.config.get('sms_api') or os.getenv('SMS_API') or '').strip()
        self.sms_json_key = str(self.config.get('sms_json_key') or os.getenv('SMS_JSON_KEY') or 'code').strip() or 'code'
        try:
            self.sms_wait = float(self.config.get('sms_wait') or os.getenv('SMS_WAIT') or 60)
        except Exception:
            self.sms_wait = 60.0
        # adb 读手机短信验证码（未配 SMS_API 时的备选；建议只绑定一个账号时用）
        self.adb_read = bool(self.config.get('adb_read', False))
        self.adb_path = str(self.config.get('adb_path') or os.getenv('ADB') or '').strip()
        try:
            self.adb_wait = float(self.config.get('adb_wait') or self.sms_wait or 60)
        except Exception:
            self.adb_wait = 60.0
        # 验证码本地缓存有效期：服务端只有 5 分钟，本地默认也 300 秒
        try:
            self.code_ttl = float(self.config.get('code_ttl') or os.getenv('CODE_TTL') or CODE_VALID_SECONDS)
        except Exception:
            self.code_ttl = float(CODE_VALID_SECONDS)
        self.admin_qq = self.config.get('admin_qq', [])
        # 服务器当天已提标记（预登录时查 withdrawDetails，提现时跳过，避免"请求过于频繁"）
        self._today_withdrawn = {}

        self.states = {}
        # 会话来源持久化（重启后定时推送不丢）
        try:
            with open(UMO_MAP_FILE, 'r', encoding='utf-8') as _f:
                self._umo_map = json.load(_f)
            if not isinstance(self._umo_map, dict):
                self._umo_map = {}
        except Exception:
            self._umo_map = {}
        self.TIMEOUT = self.timeout
        self.timeout_tasks = {}
        self.scheduler_task = None
        self.scheduler_running = False
        self.num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]
        self._last_trigger_time = {}
        self._db_lock = asyncio.Lock()
        self._code_cache_mem = {}
        # 本场发码标记（phone -> {"vid": 设备ID, "expire":...}），用于提示语/自动配对
        self._verification_id_mem = {}
        self._time_offset = 0.0
        self._time_offset_updated_at = 0.0
        self._rtt = 0.0
        self._fired_marks = set()
        self._all_data_cache = None
        self._cron_cache = {}
        self._pre_login_tasks = {}
        self._prelogin_task_key = None   # 提现预登录任务标记，每个整点只登录一次

    def _verification_raw_for(self, phone: str) -> str:
        """解析账号的 verificationId 原值：sm_device_ids.json > 插件配置 > 内置可信设备 ID。"""
        phone = str(phone)
        if phone in SM_DEVICE_MAP and SM_DEVICE_MAP[phone]:
            return _normalize_device_id(SM_DEVICE_MAP[phone])
        if phone in USE_FRESH_DEVICE_PHONES:
            return _normalize_device_id(SM_DEVICE_IDS_FRESH.get(phone) or self.verification_id)
        if self.verification_id:
            return _normalize_device_id(self.verification_id)
        return sm_device_id_for(phone)

    # ---------- 数据持久化 ----------
    async def _retry_db_call(self, coro_func, *args, max_retries=5, base_delay=0.5, **kwargs):
        last_exc = None
        for attempt in range(max_retries):
            try:
                return await coro_func(*args, **kwargs)
            except Exception as e:
                last_exc = e
                if "database is locked" in str(e).lower() and attempt < max_retries - 1:
                    wait = base_delay * (attempt + 1)
                    logger.warning(f"⚠️ 数据库锁定，{wait:.1f}秒后重试（{attempt+1}/{max_retries}）")
                    await asyncio.sleep(wait)
                    continue
                raise
        if last_exc:
            raise last_exc

    async def _load_all_data_unlocked(self) -> dict:
        if self._all_data_cache is not None:
            return self._all_data_cache
        self._all_data_cache = await self._retry_db_call(self.get_kv_data, "kuwo_data", {})
        return self._all_data_cache

    async def _save_all_data_unlocked(self, data: dict):
        await self._retry_db_call(self.put_kv_data, "kuwo_data", data)
        self._all_data_cache = data

    async def _load_all_data(self) -> dict:
        async with self._db_lock:
            return await self._load_all_data_unlocked()

    async def _save_all_data(self, data: dict):
        async with self._db_lock:
            await self._save_all_data_unlocked(data)

    def _get_default_user_data(self) -> dict:
        return {
            "accounts": [],
            "auth_limit": self.default_auth_limit,
            "daily_withdraw": {},
            "verification_codes": {},
            "cron": self.verification_cron,
            "scheduled_job": {"cron": self.verification_cron, "enabled": True, "last_executed": None},
            "withdraw_scheduled_job": {"cron": self.default_withdraw_cron, "enabled": True, "last_executed": None},
            "last_withdraw_log": None,
        }

    def _normalize_user_data(self, raw, uid: str = None) -> dict:
        """把旧版 user_data 补齐/规范到 v3 结构（账号字段、授权、cron、定时任务）。"""
        raw = _parse_json_dict(raw)
        defaults = self._get_default_user_data()
        # 早期 KV 结构（无 cron/scheduled_job，带 withdraw_result）里 auth_limit=0 表示“无限制”
        legacy_unlimited = (
            raw.get("auth_limit") == 0
            and "scheduled_job" not in raw
            and "withdraw_scheduled_job" not in raw
            and "cron" not in raw
        )
        ud = dict(raw)
        ud["accounts"] = _normalize_accounts_from_user(raw)
        al = ud.get("auth_limit")
        try:
            al = int(defaults["auth_limit"] if al is None or str(al).strip() == "" else al)
        except Exception:
            al = int(defaults["auth_limit"])
        if legacy_unlimited and al == 0:
            al = -1
            logger.info(f"🔄 旧版用户 {uid or ''} 的 auth_limit=0（旧版语义为无限制）已迁移为 -1")
        ud["auth_limit"] = al

        if not isinstance(ud.get("daily_withdraw"), dict):
            ud["daily_withdraw"] = {}
        if not isinstance(ud.get("verification_codes"), dict):
            ud["verification_codes"] = {}

        old_verify_crons = {
            "15 55 8,12,16,19 * * *", "15 57 8,12,16,19 * * *",
            "12 55 8,12,16,19 * * *", "15 55 8,12,16,20 * * *", "15 57 8,12,16,20 * * *",
        }
        new_verify_cron = "20 58 8,12,16,19 * * *"
        cron = ud.get("cron") or defaults["cron"]
        if cron in old_verify_crons:
            cron = new_verify_cron
        ud["cron"] = cron

        vjob = ud.get("scheduled_job") if isinstance(ud.get("scheduled_job"), dict) else {}
        if not vjob.get("cron"):
            vjob["cron"] = cron
        if vjob.get("cron") in old_verify_crons:
            vjob["cron"] = new_verify_cron
        vjob.setdefault("enabled", True)
        vjob.setdefault("last_executed", None)
        ud["scheduled_job"] = vjob

        wjob = ud.get("withdraw_scheduled_job") if isinstance(ud.get("withdraw_scheduled_job"), dict) else {}
        if not wjob.get("cron"):
            wjob["cron"] = defaults["withdraw_scheduled_job"]["cron"]
        if wjob.get("cron") == "0 0 9,13,17,20 * * *":
            wjob["cron"] = "0 0 0,9,13,17,20 * * *"
        wjob.setdefault("enabled", True)
        wjob.setdefault("last_executed", None)
        ud["withdraw_scheduled_job"] = wjob
        ud.setdefault("last_withdraw_log", None)
        return ud

    def _merge_legacy_user_data(self, current: dict, legacy: dict) -> dict:
        """新命名空间已有该用户时与旧数据合并：账号按手机号去重补齐；若新记录还是刚重建的空壳，
        则授权次数/定时配置/提现记录以旧数据为准。"""
        current = self._normalize_user_data(current)
        legacy = self._normalize_user_data(legacy)
        merged = dict(current)
        accounts = {a["phone"]: dict(a) for a in current.get("accounts", []) if a.get("phone")}
        for acc in legacy.get("accounts", []):
            phone = acc.get("phone")
            if not phone:
                continue
            if phone not in accounts:
                accounts[phone] = dict(acc)
            elif not accounts[phone].get("password") and acc.get("password"):
                accounts[phone]["password"] = acc["password"]
        merged["accounts"] = list(accounts.values())
        fresh_current = (
            not current.get("daily_withdraw")
            and not current.get("verification_codes")
            and not current.get("last_withdraw_log")
        )
        for key in ("auth_limit", "daily_withdraw", "verification_codes", "cron",
                    "scheduled_job", "withdraw_scheduled_job", "last_withdraw_log"):
            if key in legacy and (fresh_current or key not in merged):
                merged[key] = legacy[key]
        return merged

    async def _migrate_legacy_data(self):
        """把旧版数据迁移到 v3.0 的 KV 命名空间与新字段结构。
        来源 1：旧 metadata author=YourName 时 AstrBot KV 的 plugin_id='yourname/astrbot_plugin_kuwo'
        来源 2：更早期文件版 data/kuwo_data.json（{uid: {account/...}}）"""
        current_pid = getattr(self, "plugin_id", "twh808/astrbot_plugin_kuwo")
        marker = await self._retry_db_call(self.get_kv_data, MIGRATION_MARKER_KEY, False)
        if marker:
            return
        logger.info("📦 检查是否存在旧版酷我插件数据...")
        old_users = {}
        kv_users = {}
        old_source = ""
        old_handled = True

        # 1) 旧 plugin_id 的 AstrBot KV 命名空间
        try:
            from astrbot.core import sp as _astrbot_sp  # type: ignore
        except Exception:
            _astrbot_sp = None
        if _astrbot_sp is None:
            logger.warning("⚠️ 无法导入 astrbot.core.sp，暂时无法检查旧版 KV 命名空间")
            old_handled = False
        else:
            for old_pid in LEGACY_PLUGIN_IDS:
                if old_pid == current_pid:
                    continue
                try:
                    raw_old = await _astrbot_sp.get_async("plugin", old_pid, "kuwo_data", None)
                except Exception as e:
                    logger.warning(f"读取旧版数据空间 {old_pid} 失败: {e}")
                    old_handled = False
                    continue
                parsed = _parse_json_dict(raw_old)
                if parsed:
                    kv_users.update({str(k): v for k, v in parsed.items()})
                    old_source = old_pid
                    logger.info(f"📦 发现旧版数据空间 {old_pid}，用户数 {len(parsed)}")
                    break

        # 2) 更早期文件版 data/kuwo_data.json
        file_users = {}
        file_paths_ok = []
        for path in LEGACY_KUWO_DATA_FILES:
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    parsed = _parse_json_dict(json.load(f))
                if parsed:
                    file_users.update({str(k): v for k, v in parsed.items()})
                    file_paths_ok.append(path)
                    logger.info(f"📦 发现旧版数据文件 {path}，用户数 {len(parsed)}")
            except Exception as e:
                logger.warning(f"读取旧版数据文件 {path} 失败: {e}")
        if file_users:
            old_users.update(file_users)
            old_source = old_source or "data/kuwo_data.json"
        # KV 命名空间里的数据比远古文件更新，同名用户以 KV 为准
        old_users.update(kv_users)

        if not old_users:
            if old_handled:
                await self._retry_db_call(self.put_kv_data, MIGRATION_MARKER_KEY, True)
                logger.info("ℹ️ 未发现旧版数据，跳过迁移")
            return

        async with self._db_lock:
            all_data = await self._load_all_data_unlocked()
            if not isinstance(all_data, dict):
                all_data = {}
            added_users = 0
            merged_users = 0
            for uid, raw_ud in old_users.items():
                uid = str(uid)
                if not isinstance(raw_ud, (dict, str)):
                    continue
                if isinstance(raw_ud, str):
                    try:
                        raw_ud = json.loads(raw_ud)
                    except Exception:
                        continue
                    if not isinstance(raw_ud, dict):
                        continue
                legacy_ud = self._normalize_user_data(raw_ud, uid)
                if uid not in all_data:
                    all_data[uid] = legacy_ud
                    added_users += 1
                else:
                    merged = self._merge_legacy_user_data(all_data[uid], legacy_ud)
                    if merged != all_data[uid]:
                        all_data[uid] = merged
                        merged_users += 1
            await self._save_all_data_unlocked(all_data)

        for path in file_paths_ok:
            try:
                os.replace(path, path + ".migrated.bak")
            except Exception as e:
                logger.warning(f"备份旧版数据文件失败 {path}: {e}")
        if old_handled:
            await self._retry_db_call(self.put_kv_data, MIGRATION_MARKER_KEY, True)
            logger.info(
                f"✅ 旧版数据迁移完成（来源 {old_source or '旧数据'}）：新增用户 {added_users} 个，合并已有用户 {merged_users} 个"
            )
        else:
            logger.warning(
                f"⚠️ 已先迁移可读取的旧数据（新增 {added_users} 个，合并 {merged_users} 个），旧版 KV 读取失败，下次启动会重试"
            )

    async def _load_data(self, user_id: str) -> dict:
        async with self._db_lock:
            all_data = await self._load_all_data_unlocked()
            if user_id not in all_data:
                all_data[user_id] = self._get_default_user_data()
                await self._save_all_data_unlocked(all_data)
            else:
                # 迁移旧验证码 cron：55/57 分（场前 5/3 分钟，常因验证码过期失败）→ 58:20（场前约 100 秒）
                ud = all_data[user_id]
                changed = False
                _old_crons = {
                    "15 55 8,12,16,19 * * *",
                    "15 57 8,12,16,19 * * *",
                    "12 55 8,12,16,19 * * *",
                    "15 55 8,12,16,20 * * *",
                    "15 57 8,12,16,20 * * *",
                }
                job = ud.get('scheduled_job')
                if job and job.get('cron') in _old_crons:
                    job['cron'] = "20 58 8,12,16,19 * * *"
                    changed = True
                if ud.get('cron') in _old_crons:
                    ud['cron'] = "20 58 8,12,16,19 * * *"
                    changed = True
                if changed:
                    await self._save_all_data_unlocked(all_data)
            return all_data[user_id]

    async def _save_data(self, user_id: str, user_data: dict):
        async with self._db_lock:
            if "accounts" in user_data:
                unique_dict = {}
                for acc in user_data["accounts"]:
                    phone = acc.get("phone")
                    if phone:
                        unique_dict[phone] = acc
                user_data["accounts"] = list(unique_dict.values())
            all_data = await self._load_all_data_unlocked()
            all_data[user_id] = user_data
            await self._save_all_data_unlocked(all_data)

    async def _delete_user_data(self, user_id: str) -> bool:
        async with self._db_lock:
            all_data = await self._load_all_data_unlocked()
            if user_id in all_data:
                del all_data[user_id]
                await self._save_all_data_unlocked(all_data)
                return True
            return False

    # ---------- 状态管理 ----------
    def _get_state(self, user_id: str) -> dict:
        if user_id not in self.states:
            self.states[user_id] = {'menu': None, 'step': None, 'last_active': time.time(), 'tmp_data': {}, 'umo': None}
        return self.states[user_id]

    def _update_state(self, user_id: str, **kwargs):
        state = self._get_state(user_id)
        state.update(kwargs)
        state['last_active'] = time.time()
        # 记住会话来源并落盘：插件重启后定时任务仍能把消息推回 QQ
        _umo = kwargs.get('umo')
        if _umo and self._umo_map.get(user_id) != _umo:
            self._umo_map[user_id] = _umo
            try:
                _tmp = UMO_MAP_FILE + '.tmp'
                with open(_tmp, 'w', encoding='utf-8') as _f:
                    json.dump(self._umo_map, _f, ensure_ascii=False)
                os.replace(_tmp, UMO_MAP_FILE)
            except Exception as _e:
                logger.warning(f"保存会话映射失败: {_e}")

    def _clear_state(self, user_id: str):
        self.states.pop(user_id, None)
        if user_id in self.timeout_tasks:
            self.timeout_tasks[user_id].cancel()
            del self.timeout_tasks[user_id]

    def _cancel_timeout(self, user_id: str):
        if user_id in self.timeout_tasks:
            self.timeout_tasks[user_id].cancel()
            del self.timeout_tasks[user_id]

    async def _timeout_callback(self, user_id: str):
        if user_id not in self.states:
            return
        state = self.states[user_id]
        # 已退出菜单（menu/step 均为空）时不该再提示超时，静默清理即可
        if not (state.get('menu') or state.get('step')):
            self._clear_state(user_id)
            return
        umo = state.get('umo')
        if umo:
            try:
                await self.context.send_message(umo, MessageChain().message("⏰ 操作已超时，已退出交互。"))
            except:
                pass
        self._clear_state(user_id)

    def _schedule_timeout(self, user_id: str):
        if user_id in self.timeout_tasks:
            self.timeout_tasks[user_id].cancel()
        self.timeout_tasks[user_id] = asyncio.create_task(self._timeout_after_delay(user_id))

    async def _timeout_after_delay(self, user_id: str):
        try:
            await asyncio.sleep(self.TIMEOUT)
            await self._timeout_callback(user_id)
        except asyncio.CancelledError:
            pass

    def _get_effective_today_str(self) -> str:
        now = datetime.now()
        if now.hour >= 23:
            return (now + timedelta(days=1)).strftime('%Y-%m-%d')
        return now.strftime('%Y-%m-%d')

    # ---------- 菜单文本 ----------
    async def _get_main_menu_text(self, user_id: str) -> str:
        user_data = await self._load_data(user_id)
        auth_limit = user_data.get('auth_limit', 0)
        auth_display = "无限制" if auth_limit == -1 else f"{auth_limit}次"
        return (f"🎵 酷我菜单 (剩余授权: {auth_display})\n1️⃣ 账号管理\n2️⃣ 获取验证码\n3️⃣ 提交验证码\n4️⃣ 提现\n0️⃣ 退出")

    def _account_menu(self) -> str:
        return "📂 账号管理\n1️⃣ 绑定账号\n2️⃣ 解绑账号\n3️⃣ 查看账号\n0️⃣ 返回主菜单"

    def _verify_menu(self) -> str:
        return "📨 获取验证码\n1️⃣ 立即获取\n2️⃣ 定时获取\n0️⃣ 返回主菜单"

    async def _get_verify_timer_menu(self, user_id: str) -> str:
        user_data = await self._load_data(user_id)
        job = user_data.get('scheduled_job', {})
        if bool(job.get('cron')) and job.get('enabled', False):
            return (f"⏰ 定时获取验证码\n当前规则：{job.get('cron')} (已启用)\n"
                    "1️⃣ 修改定时规则\n2️⃣ 删除定时规则\n3️⃣ 立即执行一次\n0️⃣ 返回")
        return "⏰ 定时获取验证码\n当前未设置定时规则\n1️⃣ 设置定时规则\n0️⃣ 返回"

    def _withdraw_menu(self) -> str:
        return "💳 提现\n1️⃣ 立即提现\n2️⃣ 开启/停用整点提现\n0️⃣ 返回主菜单"

    def _admin_menu(self) -> str:
        return ("🔧 酷我提现管理面板\n1️⃣ 查看所有账号\n2️⃣ 删除账号\n3️⃣ 修改授权次数（设置具体值或无限制）\n"
                "4️⃣ 发送验证码（可指定用户和账号，输入 all 发送全部）\n5️⃣ 为指定用户绑定账号\n"
                "6️⃣ 重置用户所有数据\n7️⃣ 查看最近提现记录\n0️⃣ 退出")

    # ---------- 辅助方法 ----------
    def _format_admin_user_list(self, all_data: dict) -> str:
        lines = []
        for idx, (uid, udata) in enumerate(all_data.items(), 1):
            accounts = udata.get('accounts', [])
            auth_limit = udata.get('auth_limit', 0)
            auth_display = "无限制" if auth_limit == -1 else f"{auth_limit}次"
            emoji = self.num_emojis[idx-1] if idx <= len(self.num_emojis) else f"{idx}."
            if accounts:
                phones_lines = "\n   ".join([f"📱 {a['phone']}" for a in accounts])
                lines.append(f"{emoji} QQ {uid}（剩余授权：{auth_display}）\n   {phones_lines}")
            else:
                lines.append(f"{emoji} QQ {uid}（剩余授权：{auth_display}）\n   (无账号)")
        return "\n".join(lines)

    def _format_accounts_list(self, accounts: list, emoji_start: int = 1) -> str:
        lines = []
        for i, acc in enumerate(accounts, emoji_start):
            emoji = self.num_emojis[i-1] if i <= len(self.num_emojis) else f"{i}."
            lines.append(f"{emoji} {acc['phone']}")
        return "\n".join(lines)

    def _poll_adb_code(self, since_ts: float, timeout: float = 60.0):
        """通过 adb 轮询连接手机的验证码短信/通知/logcat（未找到 adb 立即返回 None）。"""
        adb = find_adb(self.adb_path)
        if not adb:
            logger.info("ℹ️ 没找到 adb，跳过手机读码")
            return None
        deadline = time.time() + max(5.0, float(timeout or 60))
        _last_note = [None]

        def _note(msg):
            if _last_note[0] != msg:
                _last_note[0] = msg
                logger.warning(msg)

        while time.time() < deadline:
            c = adb_read_code(adb, since_ts, note=_note)
            if c:
                return c
            time.sleep(0.5)
        return None

    def _send_code_for_phone_sync(self, phone: str, password: str, check_today: bool = False,
                                  user_id: str = None) -> tuple:
        """登录 → 建立会话状态（落盘）→ 同一会话发码 →（可选）自动读码+预校验。
        返回 (phone, msg, ok, code)"""
        try:
            info = login_kuwo(phone, password)
            if not info:
                return (phone, "登录失败", False, None)
            raw_sm = self._verification_raw_for(phone)
            st = build_session_state(phone, info, raw_sm, self.kwtxid, self.q36, self.quota_id, self.send_type)
            if check_today and check_withdraw_today(st['loginUid'], st['loginSid'], self._get_effective_today_str()):
                return (phone, "今日已提现，跳过", False, None)
            t0 = time.time()
            session = session_from_state(st)
            ok, combined, quota_exhausted = send_code_request(session, st, self.send_type)
            if not ok:
                if quota_exhausted:
                    return (phone, f"本时段名额已抢完 | {combined[:160]}", False, None)
                return (phone, combined[:200] or "发送验证码失败", False, None)
            st['codeRequestedAt'] = time.time()
            st['code'] = None
            if user_id is not None:
                save_session_state(user_id, phone, st)
            self._verification_id_mem[phone] = {"vid": raw_sm, "expire": time.time() + 600, "ts": time.time()}
            msg = f"验证码已发送（发码 {st.get('sendQuotaId', self.quota_id)}/{st.get('sendType', self.send_type)}）"
            code = None
            if self.sms_api:
                # 只认这次发码之后收到的短信，避免把上一场的旧码配给本场会话
                code = poll_sms_code(self.sms_api, phone, self.sms_json_key, self.sms_wait, 2.0, since=t0)
                if not code:
                    msg = f"{msg} | 等了 {self.sms_wait:.0f}s 没取到短信码"
            elif self.adb_read:
                code = self._poll_adb_code(t0, self.adb_wait)
                if not code:
                    msg = f"{msg} | 等了 {self.adb_wait:.0f}s 没从手机读到验证码"
            if code:
                st['code'] = code
                if user_id is not None:
                    save_session_state(user_id, phone, st)
                okv, _detail = verify_code_request(session, st, code)
                msg = f"{msg} | 自动取码 {code[:2]}****" + ("" if okv else "（预校验未通过，仍已缓存）")
            return (phone, msg, True, code)
        except Exception as e:
            return (phone, f"异常: {e}", False, None)

    def _remember_code(self, user_id: str, phone: str, code: str):
        """缓存验证码（内存 + 落盘会话），同一会话确认时直接取用。"""
        now = time.time()
        self._code_cache_mem.setdefault(user_id, {})[phone] = {
            "code": code, "expire": now + self.code_ttl, "ts": now}
        st = get_session_state(user_id, phone)
        if st:
            st['code'] = code
            st['codeRequestedAt'] = st.get('codeRequestedAt') or now
            save_session_state(user_id, phone, st)

    def _parse_phone_selection(self, text: str, accounts: list) -> tuple:
        if text == "all":
            return [acc["phone"] for acc in accounts], None
        phones = []
        try:
            for idx_str in text.split(','):
                idx = int(idx_str.strip()) - 1
                if 0 <= idx < len(accounts):
                    phones.append(accounts[idx]["phone"])
                else:
                    return None, f"❌ 序号 {idx_str} 无效，请重新输入"
        except ValueError:
            return None, "❌ 输入格式错误，请输入数字序号（用逗号分隔）或 all"
        return phones, None

    async def _send_codes_concurrently(self, phones: list, account_map: dict, check_today: bool = False,
                                       user_id: str = None) -> list:
        task_phones = [p for p in phones if p in account_map]
        missing = [p for p in phones if p not in account_map]
        result_by_phone = {}
        auto_phones = []
        if task_phones:
            task_results = await asyncio.gather(*[
                asyncio.to_thread(self._send_code_for_phone_sync, p, account_map[p], check_today, user_id)
                for p in task_phones
            ])
            for item in task_results:
                item = tuple(item) if isinstance(item, (tuple, list)) else (None,)
                p = item[0] if len(item) > 0 else None
                m = item[1] if len(item) > 1 else ""
                ok = item[2] if len(item) > 2 else False
                code = item[3] if len(item) > 3 else None
                if p is None:
                    continue
                result_by_phone[p] = f"{'✅' if ok else '❌'} {p}: {m}"
                if ok and code and user_id:
                    self._code_cache_mem.setdefault(user_id, {})[p] = {
                        "code": code, "expire": time.time() + self.code_ttl, "ts": time.time()}
                    auto_phones.append(p)
        for p in missing:
            result_by_phone[p] = f"❌ {p}: 未找到密码"
        # 自动取到码的账号，顺手预登录，整点直接命中缓存
        if user_id:
            for p in auto_phones:
                try:
                    task = asyncio.create_task(self._pre_login(user_id, p))
                    self._pre_login_tasks[(user_id, p)] = task
                except Exception:
                    pass
        return [result_by_phone[p] for p in phones if p in result_by_phone]

    # ---------- 命令入口 ----------
    @filter.command("酷我")
    async def kuwo_menu(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        self._clear_state(user_id)
        self._update_state(user_id, menu='main', step=None, umo=event.unified_msg_origin)
        self._schedule_timeout(user_id)
        yield event.plain_result(await self._get_main_menu_text(user_id))

    @filter.command("酷我管理")
    async def admin_panel_main(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        if user_id not in self.admin_qq:
            yield event.plain_result("⛔ 您没有权限使用此命令。")
            return
        self._clear_state(user_id)
        self._update_state(user_id, menu='admin', step=None, umo=event.unified_msg_origin)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    @filter.command("管理面板")
    async def admin_panel_alias(self, event: AstrMessageEvent):
        await self.admin_panel_main(event)

    # ---------- 普通用户主菜单 ----------
    @filter.regex(r'^[0-4]$')
    async def handle_main_choice(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'main' or state.get('step'):
            return
        setattr(event, '_main_choice_processed', True)
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._clear_state(user_id)
            yield event.plain_result("👋 已退出菜单")
        elif text == "1":
            self._update_state(user_id, menu='account', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._account_menu())
        elif text == "2":
            self._update_state(user_id, menu='verify', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._verify_menu())
        elif text == "3":
            user_data = await self._load_data(user_id)
            if not user_data["accounts"]:
                yield event.plain_result("❌ 您还没有绑定账号")
                yield event.plain_result(await self._get_main_menu_text(user_id))
                return
            lines = [f"{idx+1}. {acc['phone']}" for idx, acc in enumerate(user_data["accounts"])]
            prompt = "请选择要提交验证码的账号序号：\n" + "\n".join(lines) + "\n请输入序号，输入 0 取消："
            self._schedule_timeout(user_id)
            yield event.plain_result(prompt)
            self._update_state(user_id, step='waiting_code_phone', tmp_data={'accounts': user_data["accounts"]})
        elif text == "4":
            self._update_state(user_id, menu='withdraw', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._withdraw_menu())

    # ---------- 账号管理子菜单 ----------
    @filter.regex(r'^[0-3]$')
    async def handle_account_choice(self, event: AstrMessageEvent):
        if getattr(event, '_main_choice_processed', False):
            return
        setattr(event, '_account_choice_processed', True)
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'account' or state.get('step'):
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_main_menu_text(user_id))
        elif text == "1":
            self._update_state(user_id, step='binding')
            self._schedule_timeout(user_id)
            yield event.plain_result("📱 请输入手机号#密码（可多个用 & 分隔），输入 0 取消")
        elif text == "2":
            user_data = await self._load_data(user_id)
            if not user_data["accounts"]:
                yield event.plain_result("❌ 您还没有绑定任何账号")
                self._update_state(user_id, menu='account', step=None)
                self._schedule_timeout(user_id)
                yield event.plain_result(self._account_menu())
                return
            lines = [f"{idx+1}. {acc['phone']}" for idx, acc in enumerate(user_data["accounts"])]
            prompt = "您的账号：\n" + "\n".join(lines) + "\n请输入要删除的序号（如 1），输入 0 取消："
            self._schedule_timeout(user_id)
            yield event.plain_result(prompt)
            self._update_state(user_id, step='waiting_delete', tmp_data={'accounts': user_data["accounts"]})
        elif text == "3":
            user_data = await self._load_data(user_id)
            if user_data["accounts"]:
                lines = [f"📱 {a['phone']}" for a in user_data["accounts"]]
                auth_limit = user_data.get('auth_limit', 0)
                auth_display = "无限制" if auth_limit == -1 else f"{auth_limit}次"
                lines.append(f"📊 剩余授权次数：{auth_display}")
                yield event.plain_result("📋 您绑定的账号：\n" + "\n".join(lines))
            else:
                yield event.plain_result("❌ 您还没有绑定任何账号")
            self._update_state(user_id, menu='account', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._account_menu())

    # ---------- 验证码子菜单 ----------
    @filter.regex(r'^[0-2]$')
    async def handle_verify_choice(self, event: AstrMessageEvent):
        if getattr(event, '_main_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'verify' or state.get('step'):
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_main_menu_text(user_id))
        elif text == "1":
            setattr(event, '_verify_choice_processed', True)
            logger.info(f"用户 {user_id} 选择立即获取验证码")
            yield event.plain_result(await self._do_send_code(user_id))
        elif text == "2":
            setattr(event, '_timer_choice_processed', True)
            self._update_state(user_id, menu='verify_timer', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_verify_timer_menu(user_id))

    # ---------- 定时获取验证码子菜单 ----------
    @filter.regex(r'^[0-4]$')
    async def handle_verify_timer_choice(self, event: AstrMessageEvent):
        if any(getattr(event, f, False) for f in ['_main_choice_processed', '_verify_choice_processed', '_timer_choice_processed']):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'verify_timer' or state.get('step'):
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='verify', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._verify_menu())
            return
        user_data = await self._load_data(user_id)
        job = user_data.get('scheduled_job', {})
        has_rule = bool(job.get('cron')) and job.get('enabled', False)
        if text == "1":
            setattr(event, '_timer_choice_processed', True)
            self._update_state(user_id, step='set_timer_cron')
            self._schedule_timeout(user_id)
            yield event.plain_result(
                "📝 请输入cron表达式（格式：秒 分 时 日 月 周）\n"
                "支持：*（任意）、数字、逗号分隔、范围(1-5)、步长(*/5)\n"
                "例如：20 58 8,12,16,19 * * *（整点前100秒发码）\n输入 0 取消")
        elif has_rule and text == "2":
            setattr(event, '_timer_choice_processed', True)
            self._update_state(user_id, step='confirm_delete_timer')
            self._schedule_timeout(user_id)
            yield event.plain_result("⚠️ 确定要删除定时规则吗？(y/n)")
        elif has_rule and text == "3":
            setattr(event, '_timer_choice_processed', True)
            yield event.plain_result("⏳ 正在执行定时任务，请稍候...")
            asyncio.create_task(self._execute_scheduled_job(user_id, is_manual=True))
            self._update_state(user_id, menu='verify_timer', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_verify_timer_menu(user_id))
        else:
            self._schedule_timeout(user_id)
            yield event.plain_result("❌ 无效选项，请重新选择。")
            yield event.plain_result(await self._get_verify_timer_menu(user_id))

    @filter.regex(r'^[yYnN]$')
    async def handle_confirm_delete_timer(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'confirm_delete_timer':
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        if event.message_str.strip().lower() == 'y':
            user_data = await self._load_data(user_id)
            user_data['scheduled_job'] = {"cron": None, "enabled": False, "last_executed": None}
            await self._save_data(user_id, user_data)
            yield event.plain_result("✅ 定时规则已删除。")
        else:
            yield event.plain_result("操作已取消。")
        self._update_state(user_id, menu='verify_timer', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(await self._get_verify_timer_menu(user_id))

    @filter.regex(r'^.+$')
    async def handle_set_timer_cron(self, event: AstrMessageEvent):
        if getattr(event, '_timer_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'set_timer_cron':
            return
        text = event.message_str.strip()
        if text in ("q", "Q"):
            return
        if text == "0":
            self._update_state(user_id, menu='verify_timer', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_verify_timer_menu(user_id))
            return
        parts = text.split()
        if len(parts) not in (5, 6):
            self._schedule_timeout(user_id)
            yield event.plain_result("❌ cron表达式格式错误，应为5或6个字段，请重新输入")
            return
        valid_pattern = re.compile(r'^(\*|\d+|[,\d-]+|(\*|\d+)/\d+|\d+-\d+)$')
        for part in parts:
            if not valid_pattern.match(part):
                self._schedule_timeout(user_id)
                yield event.plain_result(f"❌ 字段 '{part}' 格式无效，请重新输入")
                return
        user_data = await self._load_data(user_id)
        user_data['scheduled_job'] = {"cron": text, "enabled": True, "last_executed": None}
        await self._save_data(user_id, user_data)
        self._schedule_timeout(user_id)
        yield event.plain_result(f"✅ 定时规则已设置：{text}\n定时任务将在匹配时间自动执行。")
        self._update_state(user_id, menu='verify_timer', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(await self._get_verify_timer_menu(user_id))

    # ---------- 提现子菜单 ----------
    @filter.regex(r'^[0-2]$')
    async def handle_withdraw_choice(self, event: AstrMessageEvent):
        if getattr(event, '_main_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'withdraw' or state.get('step'):
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_main_menu_text(user_id))
        elif text == "1":
            yield event.plain_result(await self._do_withdraw(user_id, event))
            self._update_state(user_id, menu='main', step=None)
        elif text == "2":
            user_data = await self._load_data(user_id)
            job = user_data.get('withdraw_scheduled_job', {})
            if job.get('enabled', False):
                job['enabled'] = False
                await self._save_data(user_id, user_data)
                yield event.plain_result("✅ 已停用整点提现")
            else:
                job['enabled'] = True
                if not job.get('cron'):
                    job['cron'] = self.default_withdraw_cron
                await self._save_data(user_id, user_data)
                yield event.plain_result(f"✅ 已启用整点提现\n📅 定时规则：{job['cron']}\n🕐 将在匹配时间自动发送提现请求")
            self._update_state(user_id, menu='withdraw', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._withdraw_menu())

    # ---------- 验证码发送选择（手动） ----------
    @filter.regex(r'^(all|[\d,]+|0)$')
    async def handle_send_select(self, event: AstrMessageEvent):
        if getattr(event, '_verify_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'waiting_send_select':
            return
        text = event.message_str.strip().lower()
        if text == "0":
            self._update_state(user_id, menu='verify', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._verify_menu())
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        accounts = state.get('tmp_data', {}).get('accounts', [])
        user_data = await self._load_data(user_id)
        auth_limit, auth_err = self._check_send_auth(user_data)
        if auth_err:
            self._update_state(user_id, menu='main', step=None)
            yield event.plain_result(f"❌ {auth_err}\n" + await self._get_main_menu_text(user_id))
            return
        phones_to_send, err = self._parse_phone_selection(text, accounts)
        if err:
            yield event.plain_result(err)
            return
        if auth_limit != -1 and len(phones_to_send) > auth_limit:
            yield event.plain_result(f"❌ 您选择了 {len(phones_to_send)} 个账号，但剩余授权次数为 {auth_limit}，请减少选择数量。")
            return
        _all_accounts = user_data.get("accounts", [])
        _eligible = _all_accounts[:auth_limit] if auth_limit != -1 else _all_accounts
        _eligible_phones = {a.get("phone") for a in _eligible}
        if any(p not in _eligible_phones for p in phones_to_send):
            yield event.plain_result("❌ 所选账号不在当前授权范围内，请重新选择。")
            return
        if not phones_to_send:
            yield event.plain_result("❌ 未选择任何账号")
            self._update_state(user_id, menu='verify', step=None)
            yield event.plain_result(self._verify_menu())
            return
        account_map = {acc["phone"]: acc["password"] for acc in accounts}
        ordered = await self._send_codes_concurrently(phones_to_send, account_map, check_today=False, user_id=user_id)
        yield event.plain_result("📨 验证码发送结果：\n" + "\n".join(ordered))
        self._update_state(user_id, menu='main', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(await self._get_main_menu_text(user_id))

    # ---------- 提交验证码选择账号 ----------
    @filter.regex(r'^\d+$')
    async def handle_code_phone_select(self, event: AstrMessageEvent):
        if getattr(event, '_main_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'waiting_code_phone':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_main_menu_text(user_id))
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        try:
            idx = int(text)
        except:
            yield event.plain_result("❌ 请输入有效的数字")
            return
        accounts = state.get('tmp_data', {}).get('accounts', [])
        if idx < 1 or idx > len(accounts):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(accounts)} 之间的数字")
            return
        phone = accounts[idx-1]["phone"]
        self._update_state(user_id, step='waiting_code_input', tmp_data={'phone': phone})
        setattr(event, '_code_phone_processed', True)
        self._schedule_timeout(user_id)
        yield event.plain_result(f"已选择账号 {phone}，请输入验证码（发送 q 取消）：")

    # ---------- 验证码输入 ----------
    @staticmethod
    def _mask_phone(p: str) -> str:
        p = str(p or '')
        return p[:3] + '****' + p[-4:] if len(p) >= 7 else p

    def _account_index_text(self, accounts: list) -> str:
        """账号序号清单（序号即「序号#验证码」里用的号，按账号列表原顺序）"""
        lines = []
        for i, a in enumerate(accounts, 1):
            lines.append(f"{i}. {self._mask_phone(a.get('phone'))}")
        return " / ".join(lines)

    def _parse_code_batch(self, text: str, accounts: list):
        """解析多账号批量提交：18870799391#123456 & 1#654321（也认换行/逗号/空格分隔）
        返回 ([(phone, code)], [看不懂的片段])"""
        parts = [p for p in re.split(r'[&\n\r,，;；\s]+', str(text or '').strip()) if p]
        pairs, errors = [], []
        for part in parts:
            if '#' not in part:
                errors.append(part)
                continue
            key, code = part.split('#', 1)
            key, code = key.strip(), code.strip()
            if not re.fullmatch(r'\d{4,8}', code):
                errors.append(part)
                continue
            phone = ''
            if re.fullmatch(r'1\d{10}', key):
                phone = key
            elif key.isdigit():
                idx = int(key) - 1
                if 0 <= idx < len(accounts):
                    phone = accounts[idx]['phone']
            if not phone:
                errors.append(part)
                continue
            pairs.append((phone, code))
        return pairs, errors

    @filter.regex(r'^.+$')
    async def handle_code_input(self, event: AstrMessageEvent):
        if getattr(event, '_code_phone_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'waiting_code_input':
            # 机器人发完码后，用户很可能直接甩一个 6 位码过来：自动配对到刚发码的账号
            _txt = event.message_str.strip()
            if state.get('step') is not None or state.get('menu') not in (None, 'main'):
                return
            # 多账号批量提交：18870799391#123456 & 1#654321
            if '#' in _txt and re.search(r'\d\s*#\s*\d', _txt):
                _ud = await self._load_data(user_id)
                _accs = [a for a in _ud.get('accounts', []) if a.get('phone')]
                _pairs, _errs = self._parse_code_batch(_txt, _accs)
                if not _pairs:
                    yield event.plain_result(
                        "❌ 没解析出验证码。多账号格式：手机号#验证码，或 序号#验证码，多个用 & 连接\n"
                        + (f"你的账号：{self._account_index_text(_accs)}" if _accs else "当前没有绑定账号"))
                    return
                _lines = []
                for _ph, _cd in _pairs:
                    self._remember_code(user_id, _ph, _cd)
                    _t = asyncio.create_task(self._pre_login(user_id, _ph))
                    self._pre_login_tasks[(user_id, _ph)] = _t
                    _v = self._verification_id_mem.get(_ph) or {}
                    if _v.get('vid') and time.time() <= _v.get('expire', 0):
                        _lines.append(f"✅ {_ph}：{_cd}（verificationId 已配对）")
                    else:
                        _lines.append(f"⚠️ {_ph}：{_cd}（本号最近没通过机器人发码，缺本场会话，整点大概率校验失败）")
                if _errs:
                    _lines.append(f"⚠️ 有 {len(_errs)} 段没看懂，已忽略：{('，'.join(_errs))[:80]}")
                _lines.append("👉 提交完就可以等整点，各号独立并发提现")
                self._update_state(user_id, menu='main', step=None, umo=event.unified_msg_origin)
                yield event.plain_result("\n".join(_lines))
                return
            if not re.fullmatch(r'\d{4,8}', _txt):
                return
            _now = time.time()
            _pend = [(p, (v.get('ts') or 0)) for p, v in self._verification_id_mem.items()
                     if v.get('expire', 0) > _now]
            _pend.sort(key=lambda x: x[1], reverse=True)
            _target = _pend[0][0] if len(_pend) == 1 else ''
            if not _target and not _pend:
                try:
                    _ud = await self._load_data(user_id)
                    _accs = [a for a in _ud.get('accounts', []) if a.get('phone')]
                    if len(_accs) == 1:
                        _target = _accs[0]['phone']
                except Exception:
                    pass
            if not _target:
                if len(_pend) > 1:
                    try:
                        _ud = await self._load_data(user_id)
                        _accs = [a for a in _ud.get('accounts', []) if a.get('phone')]
                        _legend = self._account_index_text(_accs)
                    except Exception:
                        _legend = ''
                    yield event.plain_result(
                        "🤔 多个账号刚发过码，一条裸码分不清给谁。按序号提交，一次可发多个：\n"
                        "格式：序号#验证码，多个用 & 连接（如 1#123456&2#654321）\n"
                        + (f"你的账号：{_legend}" if _legend else "发「3」进菜单也能逐个提交"))
                return
            self._update_state(user_id, step='waiting_code_input',
                               tmp_data={'phone': _target}, umo=event.unified_msg_origin)
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(await self._get_main_menu_text(user_id))
            return
        if text in ("q", "Q"):
            return
        if not text:
            yield event.plain_result("❌ 验证码不能为空，请重新输入（发送 q 取消）")
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        phone = state.get('tmp_data', {}).get('phone')
        if not phone:
            yield event.plain_result("❌ 会话错误，请重新操作")
            self._update_state(user_id, menu='main', step=None)
            yield event.plain_result(await self._get_main_menu_text(user_id))
            return
        if user_id not in self._code_cache_mem:
            self._code_cache_mem[user_id] = {}
        self._remember_code(user_id, phone, text)
        task = asyncio.create_task(self._pre_login(user_id, phone))
        self._pre_login_tasks[(user_id, phone)] = task

        # 关键校验：这个码必须来自"机器人本场发码"，否则没有配套会话，整点必报验证码校验失败
        _v = self._verification_id_mem.get(phone) or {}
        if _v.get("vid") and time.time() <= _v.get("expire", 0):
            _vid_txt = f"verificationId 已配对（{str(_v['vid'])[:10]}…）"
        else:
            _vid_txt = "⚠️ 本号最近没有通过机器人发码，缺本场会话，整点大概率报「验证码校验失败」→ 先在菜单「2️⃣ 获取验证码」发一次码再提交"
        yield event.plain_result(f"✅ 验证码 {text} 已缓存（{int(self.code_ttl)}秒有效）\n{_vid_txt}")
        self._update_state(user_id, menu='main', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(await self._get_main_menu_text(user_id))

    # ---------- 账号绑定/解绑 ----------
    @filter.regex(r'^(0|\d{11}#.+)$')
    async def handle_binding_input(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'binding':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='account', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._account_menu())
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        user_data = await self._load_data(user_id)
        new_accounts, errors = [], []
        for part in text.split('&'):
            part = part.strip()
            if not part:
                continue
            try:
                phone, password = part.split('#', 1)
                phone, password = phone.strip(), password.strip()
                if not phone or not password:
                    errors.append(f"格式错误: {part}")
                    continue
                existing = next((a for a in user_data["accounts"] if a["phone"] == phone), None)
                if existing:
                    existing["password"] = password
                else:
                    new_accounts.append({"phone": phone, "password": password})
            except ValueError:
                errors.append(f"格式错误: {part}")
        if errors:
            yield event.plain_result("❌ 绑定失败：\n" + "\n".join(errors) + "\n请重新输入")
            return
        if new_accounts:
            user_data["accounts"].extend(new_accounts)
            await self._save_data(user_id, user_data)
            yield event.plain_result(f"✅ 成功绑定 {len(new_accounts)} 个账号，当前共 {len(user_data['accounts'])} 个账号")
        else:
            await self._save_data(user_id, user_data)
            yield event.plain_result("✅ 账号信息已更新（无新增）")
        self._update_state(user_id, menu='account', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._account_menu())

    # ---------- 解绑选择序号 ----------
    @filter.regex(r'^\d+$')
    async def handle_delete_index(self, event: AstrMessageEvent):
        if getattr(event, '_account_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'waiting_delete':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='account', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._account_menu())
            return
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        try:
            idx = int(text)
        except:
            yield event.plain_result("❌ 请输入有效的数字")
            self._update_state(user_id, menu='account', step=None)
            yield event.plain_result(self._account_menu())
            return
        accounts = state.get('tmp_data', {}).get('accounts', [])
        if idx < 1 or idx > len(accounts):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(accounts)} 之间的数字")
            return
        user_data = await self._load_data(user_id)
        phone_to_del = accounts[idx-1]["phone"]
        user_data["accounts"] = [a for a in user_data["accounts"] if a["phone"] != phone_to_del]
        await self._save_data(user_id, user_data)
        yield event.plain_result(f"✅ 已删除账号 {phone_to_del}")
        self._update_state(user_id, menu='account', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._account_menu())

    @filter.regex(r'^(\d+\s+.*|off|0)$')
    async def handle_set_cron_input(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'set_cron':
            return
        text = event.message_str.strip().lower()
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        if text == "0":
            self._update_state(user_id, menu='main', step=None)
            yield event.plain_result(await self._get_main_menu_text(user_id))
            return
        if text == "off":
            user_data = await self._load_data(user_id)
            user_data["cron"] = ""
            await self._save_data(user_id, user_data)
            yield event.plain_result("✅ 已关闭定时获取验证码")
            self._update_state(user_id, menu='main', step=None)
            yield event.plain_result(await self._get_main_menu_text(user_id))
            return
        if len(text.split()) not in (5, 6):
            yield event.plain_result("❌ cron表达式格式错误，应为5或6个字段，请重新输入")
            return
        user_data = await self._load_data(user_id)
        user_data["cron"] = text
        await self._save_data(user_id, user_data)
        yield event.plain_result(f"✅ 定时规则已更新：{text}\n⚠️ 注意：当前环境不支持调度器，定时自动获取功能不可用，请使用立即获取。")
        self._update_state(user_id, menu='main', step=None)
        yield event.plain_result(await self._get_main_menu_text(user_id))

    # ---------- 全局 q/Q ----------
    @filter.regex(r'^[qQ]$')
    async def handle_global_q(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') or state.get('menu'):
            self._clear_state(user_id)
            self._update_state(user_id, menu='main', step=None, umo=event.unified_msg_origin)
            self._schedule_timeout(user_id)
            yield event.plain_result("👋 已取消当前操作，返回主菜单")
            yield event.plain_result(await self._get_main_menu_text(user_id))
        else:
            yield event.plain_result("👋 已退出")

    # ---------- 预登录 ----------
    async def _pre_login(self, user_id: str, phone: str):
        """确保该账号有一份可复用的提现会话。已有发码会话时不重新登录（重新登录会让
        发码与确认的 loginUid/loginSid/cookies 对不上，验证码就会提示已过期/校验失败）。"""
        try:
            st = get_session_state(user_id, phone)
            if st and st.get('loginUid') and st.get('loginSid') and st.get('appUid'):
                logger.info(f"ℹ️ {phone} 已有发码会话，跳过重新登录")
                return
            user_data = await self._load_data(user_id)
            password = next((a.get("password") for a in user_data.get("accounts", []) if a.get("phone") == phone), None)
            if not password:
                logger.warning(f"预登录跳过：{phone} 无密码")
                return
            logger.info(f"🔄 开始登录并建立提现会话 {phone} ...")
            info = await asyncio.to_thread(login_kuwo, phone, password)
            if not info:
                logger.warning(f"⚠️ 登录失败: {phone}")
                return
            st = build_session_state(phone, info, self._verification_raw_for(phone), self.kwtxid, self.q36, self.quota_id, self.send_type)
            save_session_state(user_id, phone, st)
            logger.info(f"✅ 提现会话已建立并落盘: {phone}")
        except Exception as e:
            logger.error(f"预登录异常: {e}")

    # ---------- 发码授权次数校验 ----------
    @staticmethod
    def _check_send_auth(user_data: dict):
        """发验证码前校验授权次数（只校验不扣减，提现成功才扣）。返回 (auth_limit, 错误提示)。"""
        try:
            auth_limit = int(user_data.get('auth_limit', 0))
        except Exception:
            auth_limit = 0
        if auth_limit == 0:
            return auth_limit, "授权次数已用完，无法获取验证码"
        if auth_limit < 0 and auth_limit != -1:
            return auth_limit, "授权次数无效，无法获取验证码"
        return auth_limit, None

    # ---------- 立即获取验证码：展示账号列表 ----------
    async def _do_send_code(self, user_id: str) -> str:
        logger.info(f"🟢 _do_send_code 被调用，用户 {user_id}")
        user_data = await self._load_data(user_id)
        auth_limit, auth_err = self._check_send_auth(user_data)
        if auth_err:
            logger.info(f"⏭️ 用户 {user_id} {auth_err}")
            self._update_state(user_id, menu='main', step=None)
            return f"❌ {auth_err}\n" + await self._get_main_menu_text(user_id)
        accounts = user_data.get("accounts", [])
        if not accounts:
            self._update_state(user_id, menu='main', step=None)
            return "❌ 您还没有绑定任何账号\n" + await self._get_main_menu_text(user_id)
        eligible_accounts = accounts[:auth_limit] if auth_limit != -1 else accounts
        if not eligible_accounts:
            self._update_state(user_id, menu='main', step=None)
            return "❌ 没有可用的授权账号，无法获取验证码\n" + await self._get_main_menu_text(user_id)
        try:
            lines = [f"{idx+1}. {acc['phone']}" for idx, acc in enumerate(eligible_accounts)]
        except Exception as e:
            logger.error(f"构建账号列表时出错: {e}", exc_info=True)
            self._update_state(user_id, menu='main', step=None)
            return "❌ 账号数据格式异常，请重新绑定\n" + await self._get_main_menu_text(user_id)
        self._update_state(user_id, step='waiting_send_select', tmp_data={'accounts': eligible_accounts})
        return "📨 请输入要发送验证码的账号序号（多个用逗号分隔），输入 all 发送全部，输入 0 返回：\n" + "\n".join(lines)

    # ---------- 核心提现 ----------
    async def _process_withdraw(self, user_id: str, event: AstrMessageEvent = None, trigger_ts: float = None,
                                dry_run: bool = False, race_ctx: dict = None) -> str:
        user_data = await self._load_data(user_id)
        if not user_data["accounts"]:
            return "❌ 请先绑定账号"
        auth_limit = user_data.get('auth_limit', 0)
        if auth_limit == 0:
            return "❌ 授权次数已用完，无法提现"
        if auth_limit < 0 and auth_limit != -1:
            return "❌ 授权次数无效"
        accounts = user_data["accounts"][:auth_limit] if auth_limit != -1 else user_data["accounts"]
        if not accounts:
            return "❌ 没有可用的账号"

        codes = dict(user_data.get("verification_codes", {}))
        codes.update(self._code_cache_mem.get(user_id, {}))

        # 合并落盘会话里的验证码：插件重启 / 内存缓存丢了也能正常整点确认
        states = {}
        valid_accounts = []
        now_ts = time.time()
        for acc in accounts:
            phone = acc["phone"]
            st = get_session_state(user_id, phone)
            if st:
                states[phone] = st
                ci = codes.get(phone)
                if (not ci) or now_ts > ci.get("expire", 0):
                    if st.get("code") and st.get("codeRequestedAt"):
                        try:
                            _ts = float(st["codeRequestedAt"])
                        except Exception:
                            _ts = None
                        if _ts and now_ts <= _ts + self.code_ttl + 60:
                            codes[phone] = {"code": st["code"], "expire": _ts + self.code_ttl + 60, "ts": _ts}
            ci = codes.get(phone)
            if ci and now_ts <= ci.get("expire", 0):
                valid_accounts.append(acc)
        if not valid_accounts:
            return "❌ 所有账号均未配置有效验证码，请先获取验证码"
        if dry_run:
            return "dry-run"

        extra_results = []   # (phone, msg, ok)：不进入确认请求的账号（今日已提/无会话）
        prepared_items = []
        for acc in valid_accounts:
            phone = acc["phone"]
            if phone in self._today_withdrawn.get(user_id, set()):
                extra_results.append((phone, "今日已提现（服务器），跳过", False))
                continue
            st = states.get(phone)
            if not st:
                # 手动在 App 里发码提交的场景：补登录一次，建立与确认一致的会话状态
                info = await asyncio.to_thread(login_kuwo, phone, acc.get("password", ""))
                if not info:
                    extra_results.append((phone, "登录失败（无会话）", False))
                    continue
                st = build_session_state(phone, info, self._verification_raw_for(phone), self.kwtxid, self.q36, self.quota_id, self.send_type)
                save_session_state(user_id, phone, st)
                states[phone] = st
            ci = codes[phone]
            code = str(ci["code"])
            _req_at = st.get("codeRequestedAt") or ci.get("ts")
            try:
                age = int(time.time() - float(_req_at)) if _req_at else 0
            except Exception:
                age = 0
            if age > CODE_VALID_SECONDS:
                logger.warning(f"⚠️ {phone} 验证码已发出 {age}s（服务端有效期约 {CODE_VALID_SECONDS}s），仍尝试提交")
            else:
                logger.info(f"⚡ {phone} 同一会话确认 | 码龄 {age}s | 设备ID {str(st.get('verificationIdRaw', ''))[:10]}...")
            prepared_items.append({
                "phone": phone, "state": st, "code": code, "code_info": ci, "age": age,
            })

        final_map = {}

        # ---------- 立即提现：同一会话顺序确认（频繁等 retry_delay 重试） ----------
        if prepared_items and race_ctx is None:
            async def withdraw_single(item):
                phone = item["phone"]
                st = item["state"]
                sess = new_confirm_session(st)
                try:
                    ok, combined, _lines = await asyncio.to_thread(
                        do_confirm, sess, st, item["code"], self.max_retries,
                        self.retry_delay_ms / 1000.0, self.retry_on_expired, self.kwtxid)
                except Exception as e:
                    ok, combined = False, f"异常: {e}"
                finally:
                    try:
                        sess.close()
                    except Exception:
                        pass
                return phone, (combined or "未知错误")[:300], ok

            for phone, msg, ok in await asyncio.gather(*[withdraw_single(it) for it in prepared_items]):
                final_map[phone] = (msg, ok)

        # ---------- 整点快发：预建请求 + 多会话预热 + 到点并发发射 ----------
        elif prepared_items and race_ctx is not None:
            fire_local = race_ctx.get("fire_local") or time.time()
            active = {}
            for item in prepared_items:
                item["sessions"] = [new_confirm_session(item["state"]) for _ in range(self.hedge)]
                item["prepared"] = build_prepared_request(item["state"], item["code"], quota_id=self.kwtxid)
                active[item["phone"]] = item
            try:
                warm_at = fire_local - self.warm_before
                if time.time() < warm_at:
                    await asyncio.sleep(warm_at - time.time())
                if time.time() < fire_local - 0.35:
                    await asyncio.to_thread(warm_sessions_for_accounts, list(active.values()))
                attempts = max(1, int(self.max_retries) + 1)
                for attempt in range(1, attempts + 1):
                    if not active:
                        break
                    entries = list(active.values())
                    epoch = fire_local if attempt == 1 else time.time() + 0.02
                    raw = await asyncio.to_thread(fire_race_accounts, entries, epoch, self.hedge_gap)
                    retry_active = {}
                    for phone, item in list(active.items()):
                        ok_any, best, allc = report_race_results(phone, raw.get(phone, []))
                        if ok_any:
                            final_map[phone] = ((best or "提现成功")[:300], True)
                            continue
                        item["last"] = best
                        item["allc"] = allc
                        joined = "|".join(allc or [])
                        can_retry = (attempt < attempts) and (
                            "频繁" in joined or (self.retry_on_expired and ("过期" in joined or "失效" in joined)))
                        if can_retry:
                            retry_active[phone] = item
                        else:
                            final_map[phone] = ((best or "未知错误")[:300], False)
                    active = retry_active
                    if active and attempt < attempts:
                        logger.info(f"⏳ 第{attempt}轮未成功，{self.retry_delay_ms / 1000:.1f}s 后用同一验证码重试: {list(active.keys())}")
                        await asyncio.sleep(self.retry_delay_ms / 1000.0)
            finally:
                for item in prepared_items:
                    for s in item.get("sessions", []):
                        try:
                            s.close()
                        except Exception:
                            pass

        results = list(extra_results)
        for item in prepared_items:
            phone = item["phone"]
            msg, ok = final_map.get(phone, ("未执行", False))
            results.append((phone, msg, ok))

        success_count = sum(1 for r in results if r[2])
        result_lines = [f"{'✅ 提现成功' if r[2] else '❌ 提现失败'} {r[0]}: {r[1]}" for r in results]
        valid_phones = {acc["phone"] for acc in valid_accounts}
        for phone in [acc["phone"] for acc in accounts if acc["phone"] not in valid_phones]:
            result_lines.append(f"⏭️ {phone}: 无有效验证码，已跳过")
        if success_count > 0 and auth_limit != -1:
            user_data["auth_limit"] = max(0, user_data["auth_limit"] - success_count)
        for phone in [r[0] for r in results if r[2]]:
            user_data.get("verification_codes", {}).pop(phone, None)
            if user_id in self._code_cache_mem:
                self._code_cache_mem[user_id].pop(phone, None)
            self._verification_id_mem.pop(phone, None)
            clear_session_state(user_id, phone)
        today = self._get_effective_today_str()
        user_data.setdefault("daily_withdraw", {}).setdefault(today, {})
        for phone, _, ok in results:
            if ok:
                user_data["daily_withdraw"][today][phone] = True
        total = len(accounts)
        summary = (f"📊 【提现完成】\n✅ 成功: {success_count}\n❌ 失败: {len(results) - success_count}\n"
                   f"⏭️ 跳过: {total - len(valid_accounts)}\n"
                   f"📈 剩余可用次数: {'无限制' if user_data['auth_limit'] == -1 else user_data['auth_limit']}\n"
                   f"━━━━━━━━━━━━\n")
        full_result = summary + "\n".join(result_lines)
        user_data["last_withdraw_log"] = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "result": full_result}
        await self._save_data(user_id, user_data)
        return full_result

    async def _do_withdraw(self, user_id: str, event: AstrMessageEvent) -> str:
        result = await self._process_withdraw(user_id, event)
        return result + "\n" + await self._get_main_menu_text(user_id)

    # ---------- 定时任务执行 ----------
    async def _execute_withdraw_scheduled_job(self, user_id: str, preloaded_data: dict = None, race_ctx: dict = None):
        _job_start = time.time()
        lock_key = f"{user_id}_withdraw"
        now = datetime.now()
        last = self._last_trigger_time.get(lock_key)
        if last and last.strftime('%Y%m%d%H%M%S') == now.strftime('%Y%m%d%H%M%S'):
            logger.info(f"⏳ 提现任务 {lock_key} 在同一秒内已触发，跳过")
            return
        self._last_trigger_time[lock_key] = now
        try:
            logger.info(f"💳 开始执行提现定时任务，用户 {user_id}")
            user_data = preloaded_data if preloaded_data is not None else await self._load_data(user_id)
            job = user_data.get('withdraw_scheduled_job', {})
            if not job.get('cron') or not job.get('enabled'):
                logger.info(f"用户 {user_id} 提现定时任务未启用或无规则")
                return
            user_data['withdraw_scheduled_job']['last_executed'] = now.strftime('%Y-%m-%d %H:%M:%S')
            # 提现请求优先打出去：写库挪到提现完成后再做，避免占用整点前关键的那几十毫秒
            result = await self._process_withdraw(user_id, None, trigger_ts=_job_start, race_ctx=race_ctx)
            await self._save_data(user_id, user_data)
            state = self._get_state(user_id)
            umo = state.get('umo') or self._umo_map.get(user_id)
            if umo:
                try:
                    await self.context.send_message(umo, MessageChain().message(f"⏰ 整点提现完成\n{result}"))
                except Exception as e:
                    logger.error(f"发送提现定时结果失败: {e}")
            else:
                logger.info(f"提现定时任务结果（用户 {user_id}）：\n{result}")
        except Exception as e:
            logger.error(f"提现定时任务执行失败: {e}")

    async def _execute_scheduled_job(self, user_id: str, is_manual: bool = False, preloaded_data: dict = None):
        lock_key = f"{user_id}_code"
        if not is_manual:
            now = datetime.now()
            last = self._last_trigger_time.get(lock_key)
            if last and last.strftime('%Y%m%d%H%M%S') == now.strftime('%Y%m%d%H%M%S'):
                logger.info(f"⏳ 验证码任务 {lock_key} 在同一秒内已触发，跳过")
                return
            self._last_trigger_time[lock_key] = now
        try:
            logger.info(f"🔔 执行验证码定时任务，用户 {user_id}，手动={is_manual}")
            user_data = preloaded_data if preloaded_data is not None else await self._load_data(user_id)
            job = user_data.get('scheduled_job', {})
            if not job.get('cron') or not job.get('enabled'):
                await self._send_result(user_id, "⏰ 定时任务未启用或无规则，本次执行已跳过。")
                return
            user_data['scheduled_job']['last_executed'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            await self._save_data(user_id, user_data)
            accounts = user_data.get('accounts', [])
            if not accounts:
                await self._send_result(user_id, "⚠️ 您还没有绑定账号，无法获取验证码。")
                return
            auth_limit, auth_err = self._check_send_auth(user_data)
            if auth_err:
                logger.info(f"⏭️ 用户 {user_id} {auth_err}，跳过定时发码")
                await self._send_result(user_id, f"⚠️ {auth_err}。")
                return
            target_accounts = accounts[:auth_limit] if auth_limit != -1 else accounts
            seen, unique_accounts = set(), []
            for acc in target_accounts:
                if acc['phone'] not in seen:
                    seen.add(acc['phone'])
                    unique_accounts.append(acc)
            account_map = {a['phone']: a['password'] for a in unique_accounts}
            ordered = await self._send_codes_concurrently([a['phone'] for a in unique_accounts], account_map, check_today=True, user_id=user_id)
            result_msg = ("🔹 手动执行结果：\n" if is_manual else "⏰ 定时获取验证码完成\n") + "\n".join(ordered)
            if not self.sms_api:
                result_msg += ("\n👉 收到短信后直接把这个 6 位码回复给我（或发「3」进菜单选账号提交）；"
                               "必须用这次机器人发的码，别用在酷我 App 里另外发的码（verificationId 对不上）")
                _legend = self._account_index_text(unique_accounts)
                if _legend:
                    result_msg += (f"\n账号序号：{_legend}\n多账号：序号#验证码，多个用 & 连接"
                                   "（如 1#123456&2#654321），也可用 手机号#验证码")
            logger.info(result_msg)
            await self._send_result(user_id, result_msg)
        except Exception as e:
            logger.error(f"执行定时任务失败: {e}")
            await self._send_result(user_id, f"❌ 执行定时任务失败: {e}")

    async def _send_result(self, user_id: str, message: str):
        umo = self._get_state(user_id).get('umo') or self._umo_map.get(user_id)
        if umo:
            try:
                await self.context.send_message(umo, MessageChain().message(message))
            except Exception as e:
                logger.error(f"发送消息失败: {e}")
        else:
            logger.info(f"用户 {user_id} 无会话，消息未发送: {message}")

    # ---------- 时间校准（酷我服务器时间） ----------
    def _probe_server_time_sync(self):
        t0 = time.time()
        try:
            resp = _get_time_session().get(TIME_PROBE_URL, timeout=5, verify=False)
            t1 = time.time()
            if resp.status_code != 200:
                return None
            ct = parse_json(resp).get('curTime')
            if ct is None:
                return None
            server_sec = float(ct)
            if server_sec > 1e12:          # 毫秒时间戳
                server_sec /= 1000.0
            rtt = t1 - t0
            return rtt, server_sec - (t1 - rtt / 2)
        except Exception:
            return None

    def _calibrate_time_sync(self, samples=8):
        samples_list = []
        for i in range(samples):
            s = self._probe_server_time_sync()
            if s:
                samples_list.append(s)
            if i < samples - 1:
                time.sleep(0.03)
        if not samples_list:
            return None
        samples_list.sort(key=lambda x: x[0])
        return samples_list

    async def _calibrate_time(self, samples=8):
        """用酷我 newUserSignList 返回 curTime 校准（keep-alive 连接取最小 RTT 样本）。"""
        samples_list = await asyncio.to_thread(self._calibrate_time_sync, samples)
        if not samples_list:
            logger.warning("⚠️ 酷我时间校准失败：无法获取服务器时间，使用本地时间")
            return 0.0, 0.0
        best_rtt, best_offset = samples_list[0]
        rtts = [f"{r*1000:.0f}ms" for r, _ in samples_list]
        logger.info(f"⏱️ 酷我时间校准完成：偏移 {best_offset*1000:+.0f}ms (最优RTT {best_rtt*1000:.0f}ms/{len(samples_list)}样本, 所有RTT [{', '.join(rtts)}])")
        return best_offset, best_rtt

    def _get_calibrated_now_ts(self) -> float:
        return time.time() + self._time_offset

    # ---------- 提现预登录 ----------
    async def _pre_login_for_withdraw(self, user_id: str, user_data: dict):
        """整点前准备：确保目标账号都有会话（优先复用发码时的同一会话，绝不覆盖重新登录），
        并用该会话查询服务器当天是否已提。"""
        accounts = user_data.get("accounts", [])
        if not accounts:
            return
        auth_limit, auth_err = self._check_send_auth(user_data)
        if auth_limit == 0 or (auth_limit < 0 and auth_limit != -1):
            logger.info(f"⏭️ 用户 {user_id} {auth_err or '授权次数为0'}，跳过提现预登录")
            return
        target_accounts = accounts[:auth_limit] if auth_limit != -1 else accounts

        # 每场重置"服务器已提"标记，不和上一场混
        self._today_withdrawn.pop(user_id, None)

        async def _prepare_one(acc):
            phone = acc["phone"]
            try:
                st = get_session_state(user_id, phone)
                if not (st and st.get('loginUid') and st.get('loginSid') and st.get('appUid')):
                    info = await asyncio.to_thread(login_kuwo, phone, acc["password"])
                    if not info:
                        logger.warning(f"⚠️ 提现预登录失败: {phone}")
                        return
                    st = build_session_state(phone, info, self._verification_raw_for(phone), self.kwtxid, self.q36, self.quota_id, self.send_type)
                    save_session_state(user_id, phone, st)
                    logger.info(f"⚡ 提现会话已建立: {phone}")
                else:
                    logger.info(f"🔑 {phone} 复用发码会话（不重新登录）")
                today = self._get_effective_today_str()
                if await asyncio.to_thread(check_withdraw_today, st['loginUid'], st['loginSid'], today):
                    self._today_withdrawn.setdefault(user_id, set()).add(phone)
                    logger.info(f"⏭️ {phone} 服务器记录显示今日已提，本场跳过")
            except Exception as e:
                logger.warning(f"⚠️ 提现预登录异常 {phone}: {e}")

        await asyncio.gather(*[_prepare_one(acc) for acc in target_accounts])
        # 兜底：配了 SMS_API 但本地没码（定时任务漏了/短信来晚了）→ 整点前再补取一次
        if self.sms_api:
            mem_codes = self._code_cache_mem.setdefault(user_id, {})
            for acc in target_accounts:
                phone = acc["phone"]
                cur = mem_codes.get(phone)
                if cur and time.time() <= cur.get("expire", 0):
                    continue
                st = get_session_state(user_id, phone)
                if not st or not st.get("codeRequestedAt"):
                    continue
                try:
                    c = await asyncio.to_thread(fetch_sms_code, self.sms_api, phone, self.sms_json_key,
                                                since=st.get("codeRequestedAt"))
                except Exception:
                    c = None
                if c:
                    now_ts = time.time()
                    mem_codes[phone] = {"code": c, "expire": now_ts + self.code_ttl, "ts": now_ts}
                    st['code'] = c
                    save_session_state(user_id, phone, st)
                    logger.info(f"📩 {phone} 整点前兜底取码 {c[:2]}****")
                else:
                    logger.warning(f"⚠️ {phone} 整点前兜底取码仍然为空")
        logger.info(f"✅ 用户 {user_id} 提现预登录完成（{len(target_accounts)} 个账号）")

    # ---------- 整点前自动发码（场前约 90~130 秒）----------
    async def _auto_send_codes_before_withdraw(self, user_id: str, user_data: dict):
        try:
            # 重新读一份最新数据：调度器快照可能早于刚完成的验证码定时任务
            _fresh = await self._load_data(user_id)
            if _fresh:
                user_data = _fresh
            accounts = user_data.get('accounts', [])
            auth_limit, auth_err = self._check_send_auth(user_data)
            if not accounts:
                return
            if auth_err:
                logger.info(f"⏭️ 用户 {user_id} {auth_err}，跳过整点前发码")
                return
            target = accounts[:auth_limit] if auth_limit != -1 else accounts
            _job_latest = user_data.get('scheduled_job') or {}
            _last_exec = str(_job_latest.get('last_executed') or '')
            if _last_exec:
                try:
                    if (datetime.now() - datetime.strptime(_last_exec, '%Y-%m-%d %H:%M:%S')).total_seconds() < 30:
                        logger.info(f"📨 用户 {user_id} 验证码定时任务刚执行过，跳过整点前重复发码")
                        return
                except Exception:
                    pass
            _now = time.time()
            # 5 分钟内已经发过码（定时任务刚跑过/手动刚发）就不要再发，避免覆盖还在有效期内的码
            for a in target:
                st = get_session_state(user_id, a["phone"])
                if st and st.get("codeRequestedAt") and (_now - float(st["codeRequestedAt"])) < max(60, CODE_VALID_SECONDS - 20):
                    logger.info(f"📨 用户 {user_id} 近期已发过码，跳过自动发码")
                    return
            # 自己的"定时获取验证码"任务本来就会在整点前发码 → 不再重复发，防止两套会话/码打架
            _job = user_data.get('scheduled_job') or {}
            if _job.get('enabled') and _job.get('cron'):
                try:
                    _nowdt = datetime.now()
                    _nrun = self._get_next_match_time(_job['cron'], _nowdt)
                    _hour = _nowdt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                    if _nowdt < _nrun < _hour:
                        logger.info(f"📨 验证码定时任务 {_nrun.strftime('%H:%M:%S')} 会发码，跳过整点前重复发码")
                        return
                except Exception:
                    pass
            mem = self._code_cache_mem.setdefault(user_id, {})
            todo = []
            for acc in target:
                cur = mem.get(acc["phone"])
                if cur and time.time() <= cur.get("expire", 0):
                    continue
                st = get_session_state(user_id, acc["phone"])
                if st and st.get("codeRequestedAt") and (_now - float(st["codeRequestedAt"])) < max(60, CODE_VALID_SECONDS - 20):
                    continue
                todo.append(acc)
            if not todo:
                logger.info(f"📨 整点前发码跳过：用户 {user_id} 已有有效验证码")
                return
            account_map = {a["phone"]: a["password"] for a in todo}
            logger.info(f"📨 整点前自动发码：用户 {user_id}，{len(todo)} 个账号")
            ordered = await self._send_codes_concurrently(
                [a["phone"] for a in todo], account_map, check_today=True, user_id=user_id)
            logger.info("📨 整点前发码结果：\n" + "\n".join(ordered))
            push = ("⏰ 整点前提早发码完成（马上到提现时间）\n" + "\n".join(ordered)
                    + "\n👉 立刻把短信里的 6 位码回复给我（菜单「3️⃣ 提交验证码」也行），"
                      "必须用这次发的码，别用 App 里另发的码")
            _legend = self._account_index_text([a for a in accounts if a.get("phone")])
            if _legend:
                push += (f"\n账号序号：{_legend}\n多账号：序号#验证码，多个用 & 连接"
                         "（如 1#123456&2#654321），也可用 手机号#验证码")
            await self._send_result(user_id, push)
        except Exception as e:
            logger.error(f"整点前自动发码失败: {e}")

    # ---------- 调度器 ----------
    def _get_next_match_time(self, cron_expr: str, from_dt: datetime):
        """按字段跳的高效算法（避免逐秒遍历）"""
        cron_dict = self._parse_cron(cron_expr)
        hours = cron_dict.get('hour')
        minutes = cron_dict.get('minute')
        seconds = cron_dict.get('second')
        days = cron_dict.get('day')
        months = cron_dict.get('month')
        weekdays = cron_dict.get('weekday')

        hour_list = sorted(hours) if hours else list(range(24))
        minute_list = sorted(minutes) if minutes else list(range(60))
        second_list = sorted(seconds) if seconds else [0]

        base_date = from_dt.date()
        for day_offset in range(0, 367):
            check_date = base_date + timedelta(days=day_offset)
            if months is not None and check_date.month not in months:
                continue
            if days is not None and check_date.day not in days:
                continue
            if weekdays is not None and (check_date.weekday() + 1) not in weekdays:
                continue
            for h in hour_list:
                for m in minute_list:
                    for s in second_list:
                        candidate = datetime(check_date.year, check_date.month, check_date.day, h, m, s)
                        if candidate > from_dt:
                            return candidate
        return None

    async def _scheduler_loop(self):
        logger.info("🕐 高精度定时调度器已启动（验证码本地时钟，提现HTTP时间校准）")
        while self.scheduler_running:
            try:
                now = datetime.now()
                now_srv = datetime.fromtimestamp(time.time() + self._time_offset)
                all_data = await self._load_all_data()
                events = []
                for user_id, user_data in all_data.items():
                    job = user_data.get('scheduled_job', {})
                    if job.get('cron') and job.get('enabled'):
                        # 验证码同样按服务器时间调度：下发→提现的间隔才精确，不会被本地钟差吃掉
                        nt = self._get_next_match_time(job['cron'], now_srv)
                        if nt:
                            events.append((nt, user_id, 'code', user_data))
                    wjob = user_data.get('withdraw_scheduled_job', {})
                    if wjob.get('cron') and wjob.get('enabled'):
                        # withdraw 用服务器时间算下一场，避免本地/服务器时间差导致过点后重复触发
                        nt = self._get_next_match_time(wjob['cron'], now_srv)
                        if nt:
                            events.append((nt, user_id, 'withdraw', user_data))
                if not events:
                    await asyncio.sleep(30)
                    continue
                unique = {}
                for nt, uid, typ, udata in events:
                    key = (uid, typ)
                    if key not in unique or nt < unique[key][0]:
                        unique[key] = (nt, uid, typ, udata)
                events = sorted(unique.values(), key=lambda x: x[0])

                # 清理 1 小时前的触发标记，避免集合无限增长
                _now_epoch = time.time()
                self._fired_marks = {m for m in self._fired_marks if _now_epoch - m[2] < 3600}

                expired = []
                for e in events:
                    _ref_due = now_srv
                    if e[0] <= _ref_due and (_ref_due - e[0]).total_seconds() <= 30:
                        expired.append(e)
                if expired:
                    for nt, uid, typ, udata in expired:
                        ident = (uid, typ, int(nt.timestamp()))
                        if ident in self._fired_marks:
                            continue
                        self._fired_marks.add(ident)
                        logger.info(f"⏰ 触发已到期任务: 用户 {uid}, 类型 {typ}, 原定 {nt.strftime('%H:%M:%S.%f')}")
                        if typ == 'code':
                            asyncio.create_task(self._execute_scheduled_job(uid, preloaded_data=udata))
                        else:
                            asyncio.create_task(self._execute_withdraw_scheduled_job(uid, preloaded_data=udata))
                    continue

                next_time, next_uid, next_typ, next_udata = events[0]
                _now_for_next = now_srv
                delay = (next_time - _now_for_next).total_seconds()
                # 整点前约 90~130 秒自动发码（对齐脚本 code_lead=90s，避免验证码放太久过期）
                if next_typ == 'withdraw' and 90 <= delay <= 130:
                    _precode_ident = (next_uid, 'precode', int(next_time.timestamp()))
                    if _precode_ident not in self._fired_marks:
                        self._fired_marks.add(_precode_ident)
                        logger.info(f"📨 距整点 {delay:.0f}s，自动发码：用户 {next_uid}")
                        asyncio.create_task(self._auto_send_codes_before_withdraw(next_uid, next_udata))
                if delay > 30:
                    await asyncio.sleep(30)
                    continue

                now_ts = time.time()
                if next_typ == 'withdraw' and 1 <= delay <= 30 and (now_ts - self._time_offset_updated_at) > 120:
                    self._time_offset, self._rtt = await self._calibrate_time()
                    self._time_offset_updated_at = time.time()

                # 整点前 1~30 秒：准备提现会话 + 查今日是否已提（每个整点只做一次）
                if next_typ == 'withdraw' and 1 <= delay <= 30:
                    task_key = f"{next_uid}_{next_time.strftime('%Y%m%d%H%M')}"
                    if self._prelogin_task_key != task_key:
                        self._prelogin_task_key = task_key
                        logger.info(f"🔐 触发提现预登录: 用户 {next_uid}, 距整点 {delay:.1f}s")
                        asyncio.create_task(self._pre_login_for_withdraw(next_uid, next_udata))

                next_ts = next_time.timestamp()
                _arrive_next = ARRIVE_AFTER if next_typ == 'withdraw' else 0.0
                # 服务器校时后的发令时刻：到达时刻减 RTT/2（线程内 sleep_until 精确等到该时刻再发）
                _wrtt_cur = self._rtt if next_typ == 'withdraw' else 0.0
                fire_target = next_ts + _arrive_next - (_wrtt_cur / 2)
                # 提前 3 秒派发提现任务：足够预建请求、预热所有会话连接，线程再等到 fire_target 发射
                _PREWARM_LEAD = 3.0
                _dispatch_lead = _PREWARM_LEAD if next_typ == 'withdraw' else 0.0
                wait_target = fire_target - _dispatch_lead
                _bw_start = time.time()
                logger.info(
                    f"⏱️ 进入发令等待: 类型 {next_typ}, 目标 {next_time.strftime('%H:%M:%S')}, "
                    f"发送时刻 {time.strftime('%H:%M:%S.%f', time.localtime(fire_target - self._time_offset))[:-3]}(本地口径), "
                    f"距派发 {wait_target - (time.time() + self._time_offset):.3f}s, "
                    f"RTT/2 {_wrtt_cur/2*1000:.1f}ms"
                )
                _bw_deadline = time.time() + max(next_ts - time.time(), 0) + ARRIVE_AFTER + 5
                while self.scheduler_running:
                    now_ref = (time.time() + self._time_offset) if next_typ == 'withdraw' else time.time()
                    r = wait_target - now_ref
                    if r <= 0.0005:
                        break
                    if time.time() > _bw_deadline:
                        logger.warning(f"⚠️ 发令等待超过上限（目标 {next_time.strftime('%H:%M:%S')}），强制退出")
                        break
                    if r > 0.1:
                        await asyncio.sleep(min(r - 0.08, 0.2))
                    else:
                        # 最后 100ms 用 sleep(0) 高频重试，避免 asyncio.sleep 精度差导致晚 15~80ms
                        await asyncio.sleep(0)

                _bw_elapsed = time.time() - _bw_start
                _bw_late = (time.time() + self._time_offset) - wait_target
                if _bw_late > 0.15:
                    logger.warning(
                        f"⚠️ 发令等待醒来偏晚 {_bw_late*1000:.0f}ms（实际等待 {_bw_elapsed:.3f}s），事件循环可能有阻塞"
                    )
                else:
                    logger.info(
                        f"⏱️ 发令等待结束: 等待 {_bw_elapsed:.3f}s, 本地 {datetime.now().strftime('%H:%M:%S.%f')[:-3]}, "
                        f"偏晚 {_bw_late*1000:.0f}ms"
                    )

                fired = []
                for nt, uid, typ, udata in events:
                    now_ref = (time.time() + self._time_offset) if typ == 'withdraw' else time.time()
                    _arrive = ARRIVE_AFTER if typ == 'withdraw' else 0.0
                    _rr = 0.0
                    _lead = 0.0
                    if typ == 'withdraw':
                        # 必须与本场 fire_target 用同一份 RTT 快照（_wrtt_cur），
                        # 否则探测任务在等待期间完成、RTT 变小，判定会要求比发令点更晚，整场静默丢失
                        _rr = _wrtt_cur / 2
                        _lead = _dispatch_lead
                    ident = (uid, typ, int(nt.timestamp()))
                    if now_ref >= nt.timestamp() + _arrive - _rr - _lead - 0.005:
                        if ident in self._fired_marks:
                            continue
                        self._fired_marks.add(ident)
                        fired.append((nt, uid, typ, udata))

                # 兜底：已到派发点却仍为空（任何 RTT/时钟异常），强制触发本场提现，绝不让整点请求丢失
                if not fired and next_typ == 'withdraw' and (time.time() + self._time_offset) >= wait_target:
                    for nt, uid, typ, udata in events:
                        if typ != 'withdraw':
                            continue
                        ident = (uid, typ, int(nt.timestamp()))
                        if ident in self._fired_marks:
                            continue
                        self._fired_marks.add(ident)
                        fired.append((nt, uid, typ, udata))
                    if fired:
                        logger.warning(f"⚠️ 已到派发点但常规判定为空，强制触发 {len(fired)} 个提现任务")

                if not fired:
                    # 本场已提前派发过（fired_marks 命中），但服务器时间还没到整点，
                    # 下一轮 _get_next_match_time 仍会返回同一整点。这里睡到整点过去再继续：
                    # 既不空转刷屏，也把事件循环让给刚创建的提现任务，避免请求被推迟发出。
                    _wait_left = next_ts - (time.time() + self._time_offset)
                    if _wait_left > 0:
                        await asyncio.sleep(min(_wait_left + 0.002, 0.5))
                    else:
                        logger.warning(
                            f"⚠️ 已到发令时刻但未触发（目标 {next_time.strftime('%H:%M:%S')}，"
                            f"晚 {- _wait_left*1000:.0f}ms），等到期兜底"
                        )
                        await asyncio.sleep(0.05)
                    continue

                for nt, uid, typ, udata in fired:
                    _eta = None
                    if typ == 'withdraw':
                        _fire_local = nt.timestamp() + ARRIVE_AFTER - (_wrtt_cur / 2) - self._time_offset
                        _eta = _fire_local + (self._time_offset) + (_wrtt_cur / 2)
                        race_ctx = {'fire_local': _fire_local, 'target_ts': nt.timestamp()}
                    else:
                        race_ctx = None
                    logger.info(
                        f"⏰ 派发准时任务: 用户 {uid}, 类型 {typ}, 目标 {nt.strftime('%H:%M:%S')}, "
                        f"本地实际 {datetime.now().strftime('%H:%M:%S.%f')[:-3]}, "
                        f"时钟偏移 {self._time_offset*1000:+.0f}ms"
                        + (f", 预计到达 {time.strftime('%H:%M:%S.%f', time.localtime(_eta))[:-3]}(服务器)" if _eta is not None else "")
                    )
                    if typ == 'code':
                        asyncio.create_task(self._execute_scheduled_job(uid, preloaded_data=udata))
                    else:
                        asyncio.create_task(self._execute_withdraw_scheduled_job(uid, preloaded_data=udata, race_ctx=race_ctx))

            except Exception as e:
                logger.error(f"调度循环异常: {e}")
                await asyncio.sleep(30)

    # ---------- Cron 解析 ----------
    def _parse_cron(self, cron_expr: str) -> dict:
        if cron_expr in self._cron_cache:
            return self._cron_cache[cron_expr]
        parts = cron_expr.split()
        if len(parts) == 5:
            parts = ['*'] + parts
        fields = ['second', 'minute', 'hour', 'day', 'month', 'weekday']
        result = {}
        for i, part in enumerate(parts):
            if part == '*':
                result[fields[i]] = None
                continue
            values = set()
            if '/' in part:
                base, step = part.split('/')
                step = int(step)
                if base == '*':
                    max_val = {'second': 59, 'minute': 59, 'hour': 23, 'day': 31, 'month': 12, 'weekday': 7}[fields[i]]
                    values = set(range(0, max_val + 1, step))
                elif '-' in base:
                    start, end = map(int, base.split('-'))
                    values = set(range(start, end + 1, step))
                else:
                    values = {int(base)}
            elif '-' in part:
                start, end = map(int, part.split('-'))
                values = set(range(start, end + 1))
            elif ',' in part:
                values = set(int(x) for x in part.split(','))
            else:
                values = {int(part)}
            result[fields[i]] = sorted(values) if values else None
        if len(self._cron_cache) > 100:
            self._cron_cache.clear()
        self._cron_cache[cron_expr] = result
        return result

    def _match_cron(self, cron_dict: dict, dt: datetime) -> bool:
        for field, values in cron_dict.items():
            if values is None:
                continue
            current = {'second': dt.second, 'minute': dt.minute, 'hour': dt.hour,
                       'day': dt.day, 'month': dt.month, 'weekday': dt.weekday() + 1}[field]
            if current not in values:
                return False
        return True

    # ---------- 管理员查看提现记录 ----------
    async def _view_last_withdraw_logs(self) -> str:
        all_data = await self._load_all_data()
        if not all_data:
            return "📭 暂无用户数据。"
        blocks = []
        for uid, udata in all_data.items():
            log = udata.get('last_withdraw_log')
            if log:
                result = log.get('result', '')
                s = re.search(r'✅ 成功: (\d+)', result)
                f = re.search(r'❌ 失败: (\d+)', result)
                k = re.search(r'⏭️ 跳过: (\d+)', result)
                summary = f"成功 {s.group(1) if s else 0} / 失败 {f.group(1) if f else 0} / 跳过 {k.group(1) if k else 0}"
                blocks.append(f"┌─────────────────────────\n│ 👤 QQ {uid}\n│ 🕐 时间：{log.get('time', '未知')}\n"
                              f"│ 📊 概况：{summary}\n│ 📝 详情：\n│   {result.replace(chr(10), chr(10) + '│   ')}\n└─────────────────────────")
            else:
                blocks.append(f"┌─────────────────────────\n│ 👤 QQ {uid}\n│ 📭 暂无提现记录\n└─────────────────────────")
        return "📋 最近提现记录：\n\n" + "\n\n".join(blocks)

    # ---------- 管理员菜单主处理器 ----------
    @filter.regex(r'^[0-7]$')
    async def handle_admin_choice(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('menu') != 'admin' or state.get('step'):
            return
        if user_id not in self.admin_qq:
            self._clear_state(user_id)
            yield event.plain_result("⛔ 权限已变更，请重新操作。")
            return
        setattr(event, '_admin_choice_processed', True)
        self._cancel_timeout(user_id)
        self._schedule_timeout(user_id)
        text = event.message_str.strip()
        if text == "0":
            self._clear_state(user_id)
            yield event.plain_result("👋 已退出管理面板")
            return
        if text in ("1", "2", "3", "4", "6"):
            all_data = await self._load_all_data()
            if not all_data:
                yield event.plain_result("📭 暂无用户数据。")
                self._update_state(user_id, menu='admin', step=None)
                self._schedule_timeout(user_id)
                yield event.plain_result(self._admin_menu())
                return
            user_list = self._format_admin_user_list(all_data)
            if text == "1":
                lines = ["📋 所有用户账号信息：", ""]
                for uid, udata in all_data.items():
                    accounts = udata.get('accounts', [])
                    lines.append(f"👤 QQ {uid}")
                    if accounts:
                        for acc in accounts:
                            lines.append(f"   📱 {acc['phone']}")
                    else:
                        lines.append("   (无账号)")
                    lines.append("")
                yield event.plain_result("\n".join(lines))
                self._update_state(user_id, menu='admin', step=None)
                self._schedule_timeout(user_id)
                yield event.plain_result(self._admin_menu())
            elif text == "2":
                prompt = "请选择要删除账号的用户序号：\n" + user_list + "\n请输入序号，输入 0 取消："
                self._update_state(user_id, step='admin_del_select', tmp_data={'all_users': list(all_data.keys())})
                yield event.plain_result(prompt)
            elif text == "3":
                prompt = "请选择要修改授权次数的用户序号：\n" + user_list + "\n请输入序号，输入 0 取消："
                self._update_state(user_id, step='admin_mod_limit_select', tmp_data={'all_users': list(all_data.keys())})
                yield event.plain_result(prompt)
            elif text == "4":
                prompt = "请选择要发送验证码的用户序号（输入 all 发送全部）：\n" + user_list + "\n请输入序号或 all，输入 0 取消："
                self._update_state(user_id, step='admin_send_code_select_user', tmp_data={'all_users': list(all_data.keys())})
                yield event.plain_result(prompt)
            elif text == "6":
                prompt = "请选择要重置数据的用户序号：\n" + user_list + "\n请输入序号，输入 0 取消："
                self._update_state(user_id, step='admin_reset_select', tmp_data={'all_users': list(all_data.keys())})
                yield event.plain_result(prompt)
        elif text == "5":
            self._update_state(user_id, step='admin_bind_user')
            self._schedule_timeout(user_id)
            yield event.plain_result("请输入要绑定账号的目标用户QQ号：")
        elif text == "7":
            yield event.plain_result(await self._view_last_withdraw_logs())
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())

    # ---------- 管理员子步骤 ----------
    @filter.regex(r'^\d+$')
    async def handle_admin_del_select(self, event: AstrMessageEvent):
        if getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_del_select':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        try:
            idx = int(text) - 1
        except:
            yield event.plain_result("❌ 请输入有效的数字序号。")
            return
        all_users = state.get('tmp_data', {}).get('all_users', [])
        if idx < 0 or idx >= len(all_users):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(all_users)} 之间的数字。")
            return
        target_uid = all_users[idx]
        all_data = await self._load_all_data()
        accounts = all_data[target_uid].get('accounts', [])
        if not accounts:
            yield event.plain_result(f"📭 用户 {target_uid} 没有绑定账号。")
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        prompt = f"用户 {target_uid} 的账号列表：\n" + self._format_accounts_list(accounts) + "\n请输入要删除的序号（多个用逗号分隔），输入 0 取消："
        self._update_state(user_id, step='admin_del_choose', tmp_data={'target_uid': target_uid, 'accounts': accounts})
        setattr(event, '_admin_sub_processed', True)
        self._schedule_timeout(user_id)
        yield event.plain_result(prompt)

    @filter.regex(r'^[\d,]+$')
    async def handle_admin_del_choose(self, event: AstrMessageEvent):
        if getattr(event, '_admin_sub_processed', False) or getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_del_choose':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        tmp = state.get('tmp_data', {})
        target_uid, accounts = tmp.get('target_uid'), tmp.get('accounts', [])
        to_delete = []
        for idx_str in text.split(','):
            try:
                idx = int(idx_str.strip()) - 1
                if 0 <= idx < len(accounts):
                    to_delete.append(accounts[idx]['phone'])
                else:
                    yield event.plain_result(f"❌ 序号 {idx_str} 无效，请重新输入")
                    return
            except ValueError:
                yield event.plain_result("❌ 请输入有效的数字序号，用逗号分隔。")
                return
        if not to_delete:
            yield event.plain_result("❌ 未选择任何账号。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        all_data = await self._load_all_data()
        if target_uid in all_data:
            user_data = all_data[target_uid]
            user_data['accounts'] = [a for a in user_data['accounts'] if a['phone'] not in to_delete]
            await self._save_data(target_uid, user_data)
            yield event.plain_result(f"✅ 已删除用户 {target_uid} 的账号：{', '.join(to_delete)}")
        else:
            yield event.plain_result(f"❌ 用户 {target_uid} 数据不存在。")
        self._update_state(user_id, menu='admin', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    @filter.regex(r'^\d+$')
    async def handle_admin_mod_limit_select(self, event: AstrMessageEvent):
        if getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_mod_limit_select':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        try:
            idx = int(text) - 1
        except:
            yield event.plain_result("❌ 请输入有效的数字序号。")
            return
        all_users = state.get('tmp_data', {}).get('all_users', [])
        if idx < 0 or idx >= len(all_users):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(all_users)} 之间的数字。")
            return
        target_uid = all_users[idx]
        self._update_state(user_id, step='admin_mod_limit_value', tmp_data={'target_uid': target_uid})
        setattr(event, '_admin_sub_processed', True)
        self._schedule_timeout(user_id)
        yield event.plain_result(f"已选择用户 {target_uid}，请输入新的授权次数（输入 -1 表示无限制）：")

    @filter.regex(r'^-?\d+$')
    async def handle_admin_mod_limit_value(self, event: AstrMessageEvent):
        if getattr(event, '_admin_sub_processed', False) or getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_mod_limit_value':
            return
        new_limit = int(event.message_str.strip())
        target_uid = state.get('tmp_data', {}).get('target_uid')
        all_data = await self._load_all_data()
        if target_uid not in all_data:
            yield event.plain_result(f"❌ 用户 {target_uid} 不存在。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        all_data[target_uid]['auth_limit'] = new_limit
        await self._save_data(target_uid, all_data[target_uid])
        yield event.plain_result(f"✅ 用户 {target_uid} 的授权次数已设为 {new_limit if new_limit != -1 else '无限制'} 。")
        self._update_state(user_id, menu='admin', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    # ---------- 管理员发送验证码 ----------
    @filter.regex(r'^(all|\d+)$')
    async def handle_admin_send_code_select_user(self, event: AstrMessageEvent):
        if getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_send_code_select_user':
            return
        text = event.message_str.strip().lower()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        all_data = await self._load_all_data()
        if text == "all":
            if not all_data:
                yield event.plain_result("📭 暂无用户数据。")
                self._update_state(user_id, menu='admin', step=None)
                yield event.plain_result(self._admin_menu())
                return
            all_phones = []
            for uid, udata in all_data.items():
                accounts = udata.get('accounts', [])
                auth_limit, auth_err = self._check_send_auth(udata)
                if auth_err:
                    continue
                for acc in (accounts[:auth_limit] if auth_limit != -1 else accounts):
                    all_phones.append({"phone": acc['phone'], "password": acc['password'], "uid": uid})
            if not all_phones:
                yield event.plain_result("❌ 没有可发送验证码的账号（所有用户授权次数均为0/无效或无账号）。")
                self._update_state(user_id, menu='admin', step=None)
                yield event.plain_result(self._admin_menu())
                return
            task_results = await asyncio.gather(*[
                asyncio.to_thread(self._send_code_for_phone_sync, p["phone"], p["password"], False, p.get("uid"))
                for p in all_phones
            ])
            results = []
            total_success = 0
            for item in task_results:
                _it = (tuple(item) + (None, None, None))[:4]
                p, m, ok, code = _it
                results.append(f"{'✅' if ok else '❌'} {p}: {m}")
                if ok:
                    total_success += 1
                if ok and code:
                    owner = next((x.get('uid') for x in all_phones if x['phone'] == p), None)
                    if owner:
                        self._remember_code(owner, p, code)
            result_msg = f"📨 全部验证码发送完成\n✅ 成功: {total_success}\n❌ 失败: {len(task_results) - total_success}\n详情：\n" + "\n".join(results)
            yield event.plain_result(result_msg)
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        try:
            idx = int(text) - 1
        except:
            yield event.plain_result("❌ 请输入有效的数字序号。")
            return
        all_users = state.get('tmp_data', {}).get('all_users', [])
        if idx < 0 or idx >= len(all_users):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(all_users)} 之间的数字。")
            return
        target_uid = all_users[idx]
        accounts = all_data[target_uid].get('accounts', [])
        if not accounts:
            yield event.plain_result(f"📭 用户 {target_uid} 没有绑定账号。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        auth_limit, auth_err = self._check_send_auth(all_data[target_uid])
        if auth_err:
            yield event.plain_result(f"❌ 用户 {target_uid} {auth_err}。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        display_accounts = accounts[:auth_limit] if auth_limit != -1 else accounts
        prompt = f"用户 {target_uid} 的账号列表：\n" + self._format_accounts_list(display_accounts) + \
                 "\n请输入要发送验证码的账号序号（多个用逗号分隔），输入 all 发送全部，输入 0 取消："
        self._update_state(user_id, step='admin_send_code_select_account',
                           tmp_data={'target_uid': target_uid, 'accounts': display_accounts})
        setattr(event, '_admin_sub_processed', True)
        self._schedule_timeout(user_id)
        yield event.plain_result(prompt)

    @filter.regex(r'^(all|[\d,]+|0)$')
    async def handle_admin_send_code_select_account(self, event: AstrMessageEvent):
        if getattr(event, '_admin_sub_processed', False) or getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_send_code_select_account':
            return
        text = event.message_str.strip().lower()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        tmp = state.get('tmp_data', {})
        target_uid, accounts = tmp.get('target_uid'), tmp.get('accounts', [])
        if not target_uid or not accounts:
            yield event.plain_result("❌ 会话错误，请重新操作。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        all_data = await self._load_all_data()
        auth_limit, auth_err = self._check_send_auth(all_data.get(target_uid, {}))
        if auth_err:
            yield event.plain_result(f"❌ 用户 {target_uid} {auth_err}。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        phones_to_send, err = self._parse_phone_selection(text, accounts)
        if err:
            yield event.plain_result(err)
            return
        if auth_limit != -1 and len(phones_to_send) > auth_limit:
            yield event.plain_result(f"❌ 您选择了 {len(phones_to_send)} 个账号，但用户 {target_uid} 剩余授权次数为 {auth_limit}，请减少选择数量。")
            return
        if not phones_to_send:
            yield event.plain_result("❌ 未选择任何账号")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        account_map = {acc["phone"]: acc["password"] for acc in accounts}
        ordered = await self._send_codes_concurrently(phones_to_send, account_map, check_today=False, user_id=target_uid)
        yield event.plain_result("📨 验证码发送结果：\n" + "\n".join(ordered))
        self._update_state(user_id, menu='admin', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    # ---------- 管理员重置/绑定 ----------
    @filter.regex(r'^\d+$')
    async def handle_admin_reset_select(self, event: AstrMessageEvent):
        if getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_reset_select':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        try:
            idx = int(text) - 1
        except:
            yield event.plain_result("❌ 请输入有效的数字序号。")
            return
        all_users = state.get('tmp_data', {}).get('all_users', [])
        if idx < 0 or idx >= len(all_users):
            yield event.plain_result(f"❌ 序号无效，请输入 1 到 {len(all_users)} 之间的数字。")
            return
        target_uid = all_users[idx]
        self._update_state(user_id, step='admin_reset_confirm', tmp_data={'target_uid': target_uid})
        setattr(event, '_admin_sub_processed', True)
        self._schedule_timeout(user_id)
        yield event.plain_result(f"⚠️ 即将重置用户 {target_uid} 的所有数据（包括账号、授权次数、验证码缓存等），确定继续？(y/n)")

    @filter.regex(r'^[yYnN]$')
    async def handle_admin_confirm(self, event: AstrMessageEvent):
        if getattr(event, '_admin_sub_processed', False) or getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_reset_confirm':
            return
        if event.message_str.strip().lower() != 'y':
            yield event.plain_result("操作已取消。")
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        target_uid = state.get('tmp_data', {}).get('target_uid')
        if await self._delete_user_data(target_uid):
            yield event.plain_result(f"✅ 已重置用户 {target_uid} 的所有数据。")
        else:
            yield event.plain_result(f"❌ 用户 {target_uid} 数据不存在。")
        self._update_state(user_id, menu='admin', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    @filter.regex(r'^\d+$')
    async def handle_admin_bind_user(self, event: AstrMessageEvent):
        if getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_bind_user':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        self._update_state(user_id, step='admin_bind_account', tmp_data={'target_uid': text})
        self._schedule_timeout(user_id)
        yield event.plain_result(f"目标用户 {text}，请输入要绑定的手机号#密码（可多个用 & 分隔），输入 0 取消：")

    @filter.regex(r'^(0|\d{11}#.+)$')
    async def handle_admin_bind_account(self, event: AstrMessageEvent):
        if getattr(event, '_admin_sub_processed', False) or getattr(event, '_admin_choice_processed', False):
            return
        user_id = event.get_sender_id()
        state = self._get_state(user_id)
        if state.get('step') != 'admin_bind_account':
            return
        text = event.message_str.strip()
        if text == "0":
            self._update_state(user_id, menu='admin', step=None)
            self._schedule_timeout(user_id)
            yield event.plain_result(self._admin_menu())
            return
        target_uid = state.get('tmp_data', {}).get('target_uid')
        if not target_uid:
            yield event.plain_result("❌ 会话错误，请重新操作。")
            self._update_state(user_id, menu='admin', step=None)
            yield event.plain_result(self._admin_menu())
            return
        user_data = await self._load_data(target_uid)
        new_accounts, errors = [], []
        for part in text.split('&'):
            part = part.strip()
            if not part:
                continue
            try:
                phone, password = part.split('#', 1)
                phone, password = phone.strip(), password.strip()
                if not phone or not password:
                    errors.append(f"格式错误: {part}")
                    continue
                existing = next((a for a in user_data["accounts"] if a["phone"] == phone), None)
                if existing:
                    existing["password"] = password
                else:
                    new_accounts.append({"phone": phone, "password": password})
            except ValueError:
                errors.append(f"格式错误: {part}")
        if errors:
            yield event.plain_result("❌ 绑定失败：\n" + "\n".join(errors) + "\n请重新输入")
            return
        if new_accounts:
            user_data["accounts"].extend(new_accounts)
            await self._save_data(target_uid, user_data)
            yield event.plain_result(f"✅ 成功为 {target_uid} 绑定 {len(new_accounts)} 个账号，当前共 {len(user_data['accounts'])} 个账号")
        else:
            await self._save_data(target_uid, user_data)
            yield event.plain_result("✅ 账号信息已更新（无新增）")
        self._update_state(user_id, menu='admin', step=None)
        self._schedule_timeout(user_id)
        yield event.plain_result(self._admin_menu())

    # ---------- 生命周期 ----------
    async def initialize(self):
        logger.info(f"🚀 酷我插件 v{VERSION} 正在初始化（同会话发码→确认 / 整点快发 / 发码校验授权次数 / 自动迁移旧版数据）...")
        try:
            await self._migrate_legacy_data()
        except Exception as e:
            logger.error(f"⚠️ 旧版数据迁移异常（不影响插件启动，下次启动会重试）: {e}", exc_info=True)
        all_data = await self._load_all_data()
        updated = False
        for user_id, user_data in list(all_data.items()):
            normalized = self._normalize_user_data(user_data, user_id)
            if normalized != user_data:
                all_data[user_id] = normalized
                updated = True
                logger.info(f"🔄 已迁移/规范化用户 {user_id} 的旧版数据结构")
        if updated:
            await self._save_all_data(all_data)
            logger.info("✅ 数据迁移完成")
        self.scheduler_running = True
        self.scheduler_task = asyncio.create_task(self._scheduler_loop())
        logger.info("✅ 高精度定时调度器已启动")

    async def terminate(self):
        logger.info("✅ 酷我插件已卸载")
        self.scheduler_running = False
        if self.scheduler_task:
            self.scheduler_task.cancel()
            try:
                await self.scheduler_task
            except asyncio.CancelledError:
                pass
        logger.info("✅ 定时调度器已停止")





