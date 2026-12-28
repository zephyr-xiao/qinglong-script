#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
new Env('小黑盒签到');
cron: 15 9 * * *

适配青龙面板 - 小黑盒（Heybox）每日签到 + 3 个分享任务（单文件版）

原仓库：https://github.com/ShuiLiZe/QingLong （小黑盒签到.py）
上游：https://github.com/Cansiny0320/heybox-daily （MIT，TypeScript 版 runDaily 移植）
本仓库改动（zephyr_xiao）：适配本仓库目录与文档规范，注明原仓库/上游来源；功能未改。

每日任务：每日签到 + 三个分享任务（分享任意帖子 / 分享游戏详情 / 分享游戏评价），
已完成的自动跳过。签到前后各读一次任务列表，用经验 / H 币余额核对奖励是否真的到账
（被风控时「签到成功」但经验、H 币一分不加，日志仍写「签到完成」）。

青龙任务命令：
  task heybox_checkin/heybox_checkin.py

环境变量：
  HEYBOX_CONFIG       整份配置 JSON（原版 private/config.json 的内容），
                      或该 JSON 文件的路径；未设置时读 HEYBOX_CONFIG_FILE
  HEYBOX_CONFIG_FILE  HEYBOX_CONFIG 为空时读取的配置文件路径（默认
                      <脚本目录>/data/heybox_config.json）
  HEYBOX_REWARD_WAIT  可选，签到后等待奖励入账的秒数，默认 30
  HEYBOX_TIMEOUT      可选，单次请求超时秒数，默认 20
  HEYBOX_PROXY        可选，HTTP/SOCKS 代理；填 direct/none/off 强制直连
                      （未设置时沿用青龙全局 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY）
  HEYBOX_NOTIFY       可选，true/false 是否推送，默认 true
  HEYBOX_NOTIFY_ONLY_FAIL  可选，true 时全部成功不推送，默认 false
  HEYBOX_CHECK        可选，true 等价 --check（青龙「运行」按钮不转发参数）
  HEYBOX_DIAGNOSE     可选，true 等价 --diagnose

常用命令：
  python3 heybox_checkin.py                # 正常签到（已签到则只读，不重复提交）
  python3 heybox_checkin.py --check        # 只读查看签到状态 / 经验 / H 币
  python3 heybox_checkin.py --diagnose     # 只读诊断：签到状态、奖励字段、H 币流水
  python3 heybox_checkin.py --self-test    # 离线回归测试（不联网）
  python3 heybox_checkin.py --status-json  # 只读输出 CK 状态 JSON（状态页用）

依赖：requests（青龙自带）+ cryptography（分享上报加密用）

作者: zephyr_xiao
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import uuid

# UTF-8 强制重配（解决 Windows GBK / 部分容器 locale 问题，Linux UTF-8 容器无副作用）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import requests
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass
except ImportError:
    print("❌ 缺少 requests 库，请在青龙面板「依赖管理」-「Python」中安装 requests")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Web 签名（移植自 src/signature.ts，算法来自 XiaHouSheng/heybox-core，MIT）
# ---------------------------------------------------------------------------

ALPHABET = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"


def _map_chars(text: str, chars: str) -> str:
    return "".join(chars[ord(c) % len(chars)] for c in text)


def _double(n: int) -> int:
    return ((n << 1) ^ 27) & 255 if n & 128 else n << 1


def _triple(n: int) -> int:
    return _double(n) ^ n


def _k(n: int) -> int:
    return _triple(_double(n))


def _c(n: int) -> int:
    return _k(_triple(_double(n)))


def _s(n: int) -> int:
    return _c(n) ^ _k(n) ^ _triple(n)


def normalize_path(path: str) -> str:
    return "/" + "/".join(part for part in path.split("/") if part) + "/"


def web_signature(path: str, time_value: int | None = None, nonce: str | None = None) -> dict:
    """等价 src/signature.ts:16-31 的 webSignature()。"""
    if time_value is None:
        time_value = int(time.time())
    if nonce is None:
        nonce = secrets.token_hex(16).upper()
    parts = [
        _map_chars(str(time_value + 1), ALPHABET[:-2]),
        _map_chars(normalize_path(path), ALPHABET),
        _map_chars(nonce, ALPHABET),
    ]
    mixed = ""
    for i in range(max(len(p) for p in parts)):
        for part in parts:
            if i < len(part):
                mixed += part[i]
    digest = hashlib.md5(mixed[:20].encode("utf-8")).hexdigest()
    input_bytes = [ord(ch) for ch in digest[-6:]]
    transforms = [_s, _c, _k, _triple]
    total = sum(input_bytes[4:])
    for row in range(4):
        acc = 0
        for col, value in enumerate(input_bytes[:4]):
            acc ^= transforms[(col - row + 4) % 4](value)
        total += acc
    hkey = _map_chars(digest[:5], ALPHABET[:-4]) + str(total % 100).zfill(2)
    return {"hkey": hkey, "_time": str(time_value), "nonce": nonce}


# ---------------------------------------------------------------------------
# Native 签名（移植自 src/native-algorithm.ts：APP 1.3.398 / shader 14 的
# SHA-512 变体，不是标准 SHA-512/HMAC，常量已从原实现原样抄录）
# ---------------------------------------------------------------------------

K = [
    0x428A2F98D728AE22, 0x7137449123EF65CD, 0xB5C0FBCFEC4D3B2F, 0xE9B5DBA58189DBBC,
    0x3956C25BF348B538, 0x59F111F1B605D019, 0x923F82A4AF194F9B, 0xAB1C5ED5DA6D8118,
    0xD807AA98A3030242, 0x12835B0145706FBE, 0x243185BE4EE4B28C, 0x550C7DC3D5FFB4E2,
    0x72BE5D74F27B896F, 0x80DEB1FE3B1696B1, 0x9BDC06A725C71235, 0xC19BF174CF692694,
    0xE49B69C19EF14AD2, 0xEFBE4786384F25E3, 0xFC19DC68B8CD5B5, 0x240CA1CC77AC9C65,
    0x2DE92C6F592B0275, 0x4A7484AA6EA6E483, 0x5CB0A9DCBD41FBD4, 0x76F988DA831153B5,
    0x983E5152EE66DFAB, 0xA831C66D2DB43210, 0xB00327C898FB213F, 0xBF597FC7BEEF0EE4,
    0xC6E00BF33DA88FC2, 0xD5A79147930AA725, 0x6CA6351E003826F, 0x142929670A0E6E70,
    0x27B70A8546D22FFC, 0x2E1B21385C26C926, 0x4D2C6DFC5AC42AED, 0x53380D139D95B3DF,
    0x650A73548BAF63DE, 0x766A0ABB3C77B2A8, 0x81C2C92E47EDAEE6, 0x92722C851482353B,
    0xA2BFE8A14CF10364, 0xA81A664BBC423001, 0xC24B8B70D0F89791, 0xC76C51A30654BE30,
    0xD192E819D6EF5218, 0xD69906245565A910, 0xF40E35855771202A, 0x106AA07032BBD1B8,
    0x19A4C116B8D2D0C8, 0x1E376C085141AB53, 0x2748774CDF8EEB99, 0x34B0BCB5E19B48A8,
    0x391C0CB3C5C95A63, 0x4ED8AA4AE3418ACB, 0x5B9CCA4F7763E373, 0x682E6FF3D6B2B8A3,
    0x748F82EE5DEFB2FC, 0x78A5636F43172F60, 0x84C87814A1F0AB72, 0x8CC702081A6439EC,
    0x7BA0EA2D98160007, 0x7EABF2D0C21F964A, 0x8DBE8D038B409545, 0x90BB1721582E8285,
    0x99A2AD45936D4E61, 0x9F86E289FE03E73A, 0xA84C4472FAA9A82F, 0xB3DF34FCE89E0532,
    0xB99BB8D7B173534F, 0xBC76CBAB1AEA1F9C, 0xC226A69A780F3CC3, 0xD304F19AA233957D,
    0xDE1BE20A212129DD, 0xE39BB43755141950, 0xEE84927CEA48DDD2, 0xF3EDD2773C523B67,
    0xFBFDFE53A8D32F2A, 0xBEE2C7AB77E9E25, 0xE90181CF1B09E56, 0x25F57204C725BED8,
]
MASK = (1 << 64) - 1
IV = [0x6A09E667F3BCC908, 0xBB67AE8584CAA73B, 0x3C6EF372FE94F82B, 0xA54FF53A5F1D36F1,
      0x510E527FADE682D1, 0x9B05688C2B3E6C1F, 0x1F83D9ABFB41BD6B, 0x5BE0CD19137E2179]


def _ror(x: int, bits: int) -> int:
    return ((x >> bits) | (x << (64 - bits))) & MASK


def _S0(x: int) -> int:
    return _ror(x, 21) ^ _ror(x, 31) ^ _ror(x, 39)


def _S1(x: int) -> int:
    return _ror(x, 14) ^ _ror(x, 18) ^ _ror(x, 41)


def _s0(x: int) -> int:
    return _ror(x, 1) ^ _ror(x, 8) ^ (x >> 7)


def _s1(x: int) -> int:
    return _ror(x, 38) ^ _ror(x, 55) ^ (x >> 6)


def _Ch(x: int, y: int, z: int) -> int:
    return (x & (y ^ z)) ^ y


def _Maj(x: int, y: int, z: int) -> int:
    return (x & (y | z)) | (y & z)


def custom_sha512(data: bytes) -> bytes:
    size = ((len(data) + 1 + 16 + 127) // 128) * 128
    padded = bytearray(size)
    padded[:len(data)] = data
    padded[len(data)] = 0x80
    bits = len(data) * 8
    padded[size - 16:size - 8] = ((bits >> 64) & MASK).to_bytes(8, "big")
    padded[size - 8:size] = (bits & MASK).to_bytes(8, "big")
    state = list(IV)
    for offset in range(0, size, 128):
        w = [0] * 80
        for i in range(16):
            w[i] = int.from_bytes(padded[offset + i * 8:offset + i * 8 + 8], "big")
        for i in range(16, 80):
            w[i] = (_s1(w[i - 2]) + w[i - 7] + _s0(w[i - 15]) + w[i - 16]) & MASK
        a, b, c, d, e, f, g, h = state
        for i in range(80):
            t1 = (h + _S1(e) + _Ch(e, f, g) + K[i] + w[i]) & MASK
            t2 = (_S0(a) + _Maj(a, b, c)) & MASK
            a, b, c, d, e, f, g, h = (t1 + t2) & MASK, a, b, c, (d + t1) & MASK, e, f, g
        values = [a, b, c, d, e, f, g, h]
        for i in range(8):
            state[i] = (state[i] + values[i]) & MASK
    return b"".join(x.to_bytes(8, "big") for x in state)


def custom_hmac_sha512(key_input: bytes, data: bytes) -> bytes:
    key = bytearray(key_input)
    if len(key) > 128:
        key = bytearray(custom_sha512(bytes(key)))
    ipad = bytearray([0x52] * 128)
    opad = bytearray([0x6C] * 128)
    for i in range(len(key)):
        ipad[i] ^= key[i]
        opad[i] ^= key[i]
    return custom_sha512(bytes(opad) + custom_sha512(bytes(ipad) + data))


def _eE2(value: str) -> bytes:
    raw = value.encode("utf-8")
    nul = raw.find(b"\x00")
    output = bytearray(raw[:min(127, len(raw) if nul < 0 else nul)])
    for i in range(len(output)):
        c = output[i]
        x = (c & 0x7F) ^ 0x37
        output[i] = ((c & 7) << 4) ^ 0x37 if x == 0 or (i + 1) % 3 == 0 else x
    return bytes(output)


def _eE3(value: str) -> bytes:
    output = bytearray(_eE2(value))
    for i in range(len(output)):
        c = output[i]
        x = (c & 0x7F) ^ 0x46
        output[i] = ((c & 31) << 2) ^ 0x46 if x == 0 or (i + 1) % 5 == 0 else x
    return bytes(output)


DAILY_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
HKEY_KEY = b"LFEJGJJOKCEHODNMNFIKKONFBKIHJFKB"


def _utc_date_key(time_seconds: str) -> int:
    date = datetime.datetime.fromtimestamp(int(time_seconds), datetime.timezone.utc)
    return date.year * 10000 + date.month * 100 + date.day


def daily_nonce_alphabet(time_seconds: str) -> str:
    day = _utc_date_key(time_seconds)
    return "".join(DAILY_ALPHABET[(day + 705 + i * 7) % 62] for i in range(32))


def make_native_nonce(time_seconds: str, index_source=None) -> str:
    alphabet = daily_nonce_alphabet(time_seconds)
    if index_source is None:
        index_source = lambda _n: secrets.randbelow(32)
    return "".join(alphabet[index_source(32)] for _ in range(32))


def reflected_crc32(data: bytes, polynomial: int) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (polynomial if crc & 1 else 0)
    return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF


def sign_native(path: str, time_value: str, debug_info: str, os_version: str, version: str,
                nonce: str | None = None) -> dict:
    """等价 src/native-algorithm.ts:189-198 signNative()。path 应已 normalizePath。"""
    digest = hmac.new(HKEY_KEY, (path + time_value + debug_info).encode("utf-8"), hashlib.sha512).digest()
    hand = custom_hmac_sha512(_eE2(path + time_value), _eE3(debug_info + os_version + version)).hex()
    return {
        "_time": time_value,
        "nonce": nonce if nonce is not None else make_native_nonce(time_value),
        "hkey": format(reflected_crc32(digest, 0x88A4B5A0), "X"),
        "_rnd": "14:" + format(reflected_crc32(hand.encode("ascii"), 0xAD350290), "X"),
    }


def native_signature(endpoint: str, config: dict) -> dict:
    app = config.get("app", {})
    if (str(app.get("version")) != "1.3.398" or str(app.get("build")) != "1142"
            or str(app.get("shaderVersion")) != "14"):
        raise HeyboxError("原生签名仅支持 APP 1.3.398 / build 1142 / shader 14")
    session = config.get("session", {})
    return sign_native(normalize_path(endpoint), str(int(time.time())),
                       str(session.get("device_id", "")) + str(session.get("heybox_id", "")),
                       str(config.get("device", {}).get("osVersion", "")), str(app.get("version")))


# ---------------------------------------------------------------------------
# HTTP 客户端（移植自 src/client.ts）
# ---------------------------------------------------------------------------

class HeyboxError(RuntimeError):
    pass


class HeyboxRequestError(HeyboxError):
    pass


class HeyboxApiError(HeyboxError):
    def __init__(self, endpoint: str, status: str, detail: str = ""):
        self.endpoint = endpoint
        self.status = status
        self.detail = detail
        text = detail or ""
        if "验证码" in text and ("过期" in text or "失效" in text):
            reason = "验证码已过期，请重新登录获取新的验证码"
        elif "频繁" in text or "次数" in text and "限制" in text:
            reason = "请求过于频繁，请稍后再试"
        else:
            reason = f"接口未成功：{endpoint}（{status}）"
        super().__init__(reason)


# ---------------------------------------------------------------------------
# 环境变量 / 代理
# ---------------------------------------------------------------------------

GLOBAL_PROXY_KEYS = (
    "HTTPS_PROXY", "https_proxy",
    "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy",
)
DIRECT_PROXY_VALUES = ("direct", "none", "off", "0", "false", "-")


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except Exception:
        return default


def resolve_proxy() -> tuple:
    """代理优先级：HEYBOX_PROXY > 青龙全局代理 > 直连（与根 README 一致）。

    返回 (代理地址, 来源说明)，地址为空表示直连。
    """
    specific = (os.getenv("HEYBOX_PROXY") or "").strip()
    if specific:
        if specific.lower() in DIRECT_PROXY_VALUES:
            return "", "HEYBOX_PROXY=直连"
        return specific, "HEYBOX_PROXY"
    for key in GLOBAL_PROXY_KEYS:
        value = (os.getenv(key) or "").strip()
        if value:
            return value, key
    return "", "直连"


def mask_proxy(proxy: str) -> str:
    """隐藏代理地址里的账号密码。"""
    if not proxy:
        return ""
    try:
        scheme, rest = proxy.split("://", 1)
        if "@" in rest:
            _, host = rest.rsplit("@", 1)
            return "%s://***@%s" % (scheme, host)
    except ValueError:
        pass
    return proxy


def build_session() -> tuple:
    """建会话并关闭 trust_env，避免 requests 再次从环境变量读回代理。

    返回 (session, 代理地址, 来源说明)。
    """
    proxy, source = resolve_proxy()
    session = requests.Session()
    session.trust_env = False
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    return session, proxy, source


DEFAULT_TIMEOUT = env_int("HEYBOX_TIMEOUT", 20)


class HeyboxClient:
    def __init__(self, config: dict, session=None, timeout: int = DEFAULT_TIMEOUT):
        self.config = config
        self.session = session or build_session()[0]
        self.timeout = timeout

    def _request(self, host: str, endpoint: str, query: dict, headers: dict, body=None):
        url = f"https://{host}{endpoint}"
        try:
            response = self.session.request(
                "POST" if body else "GET", url, params=query, headers=headers,
                data=body, timeout=self.timeout, allow_redirects=False,
            )
        except Exception as exc:
            if isinstance(exc, requests.exceptions.Timeout):
                raise HeyboxRequestError(f"请求失败或超时：{endpoint}") from exc
            raise HeyboxRequestError(f"请求失败或超时：{endpoint}") from exc
        if response.status_code < 200 or response.status_code >= 300:
            raise HeyboxRequestError(f"HTTP {response.status_code}：{endpoint}")
        try:
            data = response.json()
        except Exception as exc:
            raise HeyboxRequestError(f"接口返回了非 JSON 内容：{endpoint}") from exc
        if not isinstance(data, dict):
            raise HeyboxRequestError(f"接口返回了非 JSON 内容：{endpoint}")
        if data.get("status") == "relogin":
            raise HeyboxError("APP 登录已过期，请重新运行登录命令")
        if data.get("status") == "lack_token":
            raise HeyboxError("设备令牌无效，请重新运行登录命令")
        if data.get("status") != "ok":
            raise HeyboxApiError(endpoint, str(data.get("status") or "unknown"),
                                 str(data.get("msg") or ""))
        return data.get("result")

    def web(self, endpoint: str, extra: dict | None = None, host: str = "api.xiaoheihe.cn", body=None):
        session = self.config["session"]
        app = self.config["app"]
        device = self.config["device"]
        query = {
            "app": "heybox", "os_type": "web", "x_app": "heybox", "x_client_type": "web",
            "x_os_type": "Android", "x_client_version": str(app.get("version", "")),
            "version": "999.0.4", "heybox_id": str(session["heybox_id"]),
        }
        query.update(extra or {})
        query.update(web_signature(endpoint))
        headers = {
            "User-Agent": ("Mozilla/5.0 (Linux; Android %s; %s; wv) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Version/4.0 Chrome/143.0.7499.192 Mobile Safari/537.36"
                           % (device.get("osVersion", ""), device.get("model", ""))),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://web.xiaoheihe.cn",
            "Referer": "https://web.xiaoheihe.cn/",
            "X-Requested-With": "com.max.xiaoheihe",
            "Cookie": ("pkey=%s;x_xhh_tokenid=%s;x_pkey=%s;x_heybox_id=%s"
                       % (session["pkey"], session["x_xhh_tokenid"], session["pkey"], session["heybox_id"])),
        }
        if body:
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        return self._request(host, endpoint, query, headers, body)

    def native(self, endpoint: str, extra: dict | None = None, body=None):
        session = self.config["session"]
        device = self.config["device"]
        app = self.config["app"]
        headers = {
            "User-Agent": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2272.118 Safari/537.36 ApiMaxJia/1.0",
            "Accept": "application/json", "Referer": "http://api.maxjia.com/",
            "Cookie": f"pkey={session['pkey']}; x_xhh_tokenid={session['x_xhh_tokenid']}",
        }
        if body:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        query = {
            "heybox_id": str(session["heybox_id"]), "imei": str(session["device_id"]),
            "device_info": str(device.get("model", "")), "os_type": "Android", "x_os_type": "Android",
            "x_client_type": "mobile", "os_version": str(device.get("osVersion", "")),
            "version": str(app.get("version", "")), "build": str(app.get("build", "")),
            "dw": "360", "channel": "heybox", "x_app": "heybox", "time_zone": "Asia/Shanghai",
        }
        query.update(extra or {})
        query.update(native_signature(endpoint, self.config))
        return self._request("api.xiaoheihe.cn", endpoint, query, headers, body)

    def tasks(self):
        return self.web("/task/list_v2/")

    def sign_state(self):
        return self.native("/task/sign_v4/get_sign_state")

    def sign(self):
        return self.native("/task/sign_v3/sign")

    def report(self, event: dict, session_id: str):
        data, key, sid, time_value = encrypt_report([event])
        return self.web("/account/data_report/",
                        {"type": "104", "time_": time_value, "session_id": session_id},
                        host="data.xiaoheihe.cn", body={"data": data, "key": key, "sid": sid})


# ---------------------------------------------------------------------------
# 任务快照 / 签到判断（移植自 src/tasks.ts）
# ---------------------------------------------------------------------------

SHARE_IDS = ["1", "19", "31"]
SHARE_NAMES = {"1": "分享帖子", "19": "分享游戏", "31": "分享游戏评价"}
DELAYS = [2000, 3000, 5000, 10000]


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if float(value).is_integer() and value >= 0 else None
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        n = int(value)
        return n if n >= 0 else None
    return None


def task_snapshot(result: dict, account: str) -> dict:
    """等价 tasks.ts snapshot()：读 每日任务 列表 + 经验/H 币。
    比原版宽容：分享任务缺失不阻塞。"""
    user = (result or {}).get("user") or {}
    if str(user.get("userid")) != str(account):
        raise HeyboxError("任务列表账号不匹配或登录已过期")
    groups = (result or {}).get("task_list") or []
    daily = None
    for group in groups:
        if group.get("title") == "每日任务":
            daily = group.get("tasks")
            break
    if not isinstance(daily, list) or not daily:
        raise HeyboxError("每日任务列表为空")
    tasks = []
    for task in daily:
        extra = task.get("report_extra") or {}
        tid = extra.get("task_id") if extra.get("task_id") is not None else "sign"
        tasks.append({"id": str(tid), "title": task.get("title"), "state": task.get("state")})
    level_info = user.get("level_info") or {}
    exp = _int_or_none(level_info.get("exp"))
    coin = _int_or_none(level_info.get("coin"))
    if exp is None or coin is None:
        raise HeyboxError("任务列表缺少经验或 H 币数据")
    return {
        "tasks": tasks, "exp": exp, "coin": coin,
        "battery": _int_or_none(user.get("battery")),
        "nickname": user.get("username"),
        "level": _int_or_none(level_info.get("level")),
        "maxExp": _int_or_none(level_info.get("max_exp")),
    }


def experience_delta(before: dict, after: dict):
    if before.get("level") is None or after.get("level") is None:
        return None
    delta = after["exp"] - before["exp"]
    if after["level"] == before["level"] + 1 and before.get("maxExp") is not None and before["exp"] <= before["maxExp"]:
        delta += before["maxExp"]
    elif after["level"] != before["level"]:
        return None
    return delta if delta >= 0 else None


def signed_today(state: dict | None, time_ms: int | None = None) -> bool:
    if time_ms is None:
        time_ms = int(time.time() * 1000)
    try:
        return (state or {}).get("state") in ("ok", "ignore") and int((state or {}).get("signed_date")) == int(
            (time_ms / 1000 + 8 * 3600) // 86400)
    except (TypeError, ValueError):
        return False


def sign_reward(state: dict | None) -> dict:
    """从 signState/sign 的 popup.data 里取签到奖励字段（不存原文）。"""
    if not isinstance(state, dict):
        return {}
    popup = state.get("popup")
    reward = (popup or {}).get("data") if isinstance(popup, dict) else None
    if not isinstance(reward, dict):
        reward = state
    out = {}
    for key in ("sign_in_exp", "sign_in_coin", "sign_in_streak", "plus_exp", "plus_hcoin"):
        if key in reward and reward[key] is not None:
            out[key] = reward[key]
    return out


def read_sign_history(client: HeyboxClient, time_ms: int | None = None) -> dict:
    """看 H 币流水中「完成签到任务」的入账记录（等价 sign-diagnostics.ts）。"""
    if time_ms is None:
        time_ms = int(time.time() * 1000)
    date = datetime.datetime.fromtimestamp((time_ms / 1000) + 8 * 3600, datetime.timezone.utc).strftime("%Y-%m-%d")
    try:
        result = client.web("/store/hcoin/history/", {"offset": "0", "limit": "30"})
        history = (result or {}).get("history")
        if not isinstance(history, list):
            return {"status": "invalid", "date": date}
        rows = history[:30]
        entries = []
        for row in rows:
            if not isinstance(row, dict) or row.get("event_desc") != "完成签到任务":
                continue
            ts = row.get("timestamp")
            value = _int_or_none(row.get("value"))
            if not isinstance(ts, str) or not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?$", ts):
                return {"status": "invalid", "date": date}
            if row.get("type") != "inc" or value is None:
                return {"status": "invalid", "date": date}
            if ts[:10] == date:
                entries.append({"timestamp": ts, "value": value})
        return {"status": "ok", "date": date, "scanned": len(rows),
                "limited": len(history) >= 30, "entries": entries}
    except Exception as exc:
        return {"status": "unavailable", "date": date, "error": str(exc)[:200]}


# ---------------------------------------------------------------------------
# 原版每日任务：三个分享任务（默认执行）
# ---------------------------------------------------------------------------

PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDZgjVwAiKTjZ55nG+mW6r3TSU4
ECvNYqDMIS/bhCj2QaH5GI/KZb2TBp+CBvUj9SLFnmJQ0kzHzHoGZCQ88VevCffF7JePGF9cmKQqotlfTKbV4oxV5iLz7JSG6b/Vg7AXtrTolNtWsa8HiB0tI0YClYaQlOXm4UxLeSxQwSFETwIDAQAB
-----END PUBLIC KEY-----"""


def android_base64(data: bytes) -> str:
    raw = __import__("base64").b64encode(data).decode("ascii")
    return "\n".join(raw[i:i + 76] for i in range(0, len(raw), 76)) + "\n"


def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    """按 PKCS#7 补满整块，对应 Node createCipheriv 默认开启的自动填充。"""
    pad_len = block_size - len(data) % block_size
    return data + bytes([pad_len]) * pad_len


def encrypt_report(events: list, time_value: str | None = None) -> tuple:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if time_value is None:
        time_value = str(int(time.time()))
    aes_key = os.urandom(8).hex()
    cipher = Cipher(algorithms.AES(aes_key.encode()), modes.CBC(b"abcdefghijklmnop")).encryptor()
    payload = gzip.compress(json.dumps({"events": events}, ensure_ascii=False, separators=(",", ":")).encode())
    # cryptography 的结束方法是 finalize()；它不会替调用方补位，必须自己按 PKCS#7 填充。
    padded = _pkcs7_pad(payload, algorithms.AES.block_size // 8)
    data = android_base64(cipher.update(padded) + cipher.finalize())
    public_key = serialization.load_pem_public_key(PUBLIC_KEY.encode())
    key = android_base64(public_key.encrypt(aes_key.encode(), padding.PKCS1v15()))
    sid = hashlib.md5((key + time_value).encode()).hexdigest() + hashlib.md5(data.encode()).hexdigest()
    return data, key, sid, time_value


def share_event(action: str, addition: dict, session_id: str, time_value: int | None = None) -> dict:
    if action not in ("show", "tap", "success"):
        raise ValueError("未知分享事件")
    if time_value is None:
        time_value = int(time.time())
    add = dict(addition)
    if action != "show":
        add["plat"] = "WechatSession"
    add["h_session_id"] = session_id
    return {"type": "4" if action == "tap" else "3",
            "path": f"/share/behavior/{action}", "time": str(time_value), "addition": add}


def _games_in(node, output=None):
    if output is None:
        output = []
    if not isinstance(node, (dict, list)):
        return output
    if isinstance(node, dict):
        if node.get("appid") and node.get("h_src") and not any(g["app_id"] == str(node["appid"]) for g in output):
            output.append({"app_id": str(node["appid"]), "h_src": node["h_src"]})
        children = list(node.values())
    else:
        children = node
    for child in children:
        _games_in(child, output)
    return output


def select_share(client: HeyboxClient, share_id: str) -> dict:
    if share_id == "1":
        feed = client.web("/bbs/app/feeds", {"offset": "0", "limit": "20", "pull": "1", "last_pull": "1"})
        for item in ((feed or {}).get("links") or []):
            link_id = item.get("linkid") or item.get("link_id")
            if link_id and item.get("h_src"):
                return {"src": "link", "link_id": str(link_id), "h_src": item["h_src"]}
        raise HeyboxError("没有找到可分享的帖子")
    games = _games_in(client.web("/game/all_recommend/v2"))
    if not games:
        raise HeyboxError("没有找到可分享的游戏")
    if share_id == "19":
        return {"src": "game_detail", **games[0]}
    if share_id != "31":
        raise HeyboxError("不支持的任务")
    for game in games[:5]:
        comments = client.web("/bbs/app/link/game/comments",
                              {"appid": game["app_id"], "api_version": "4", "offset": "0", "limit": "20"})
        for review in ((comments or {}).get("links") or []):
            if (review.get("linkid") or review.get("link_id")) and review.get("userid"):
                detail = client.web("/game/comment/share_data/",
                                    {"appid": game["app_id"], "userid": str(review["userid"])})
                link_id = ((detail or {}).get("comment_detail") or {}).get("linkid")
                if link_id:
                    return {"src": "game_comment", "link_id": str(link_id)}
    raise HeyboxError("没有找到可分享的游戏评价")


def _sleep(ms: int):
    time.sleep(ms / 1000)


def do_share(client: HeyboxClient, snapshot: dict, account: str, log=print) -> bool:
    """原版三个分享任务（每日任务默认执行）。返回是否全部完成。"""
    for share_id in SHARE_IDS:
        task = next((t for t in snapshot["tasks"] if t["id"] == share_id), None)
        if task and task.get("state") == "finish":
            log(f"  分享任务·{SHARE_NAMES[share_id]}：已完成，跳过")
            continue
        addition = select_share(client, share_id)
        session_id = str(uuid.uuid4())
        for action in ("show", "tap", "success"):
            client.report(share_event(action, addition, session_id), session_id)
            if action == "tap":
                _sleep(2000)
        settled = False
        for delay in DELAYS:
            _sleep(delay)
            snapshot = task_snapshot(client.tasks(), account)
            if next((t for t in snapshot["tasks"] if t["id"] == share_id), {}).get("state") == "finish":
                settled = True
                break
        if not settled:
            log(f"  分享任务·{SHARE_NAMES[share_id]}：上报后未结算，请稍后重新检查")
            return False
        log(f"  分享任务·{SHARE_NAMES[share_id]}：完成")
    return True


# ---------------------------------------------------------------------------
# 配置 / 运行
# ---------------------------------------------------------------------------

def validate_config(config: dict) -> dict:
    if not isinstance(config, dict):
        raise HeyboxError("HEYBOX_CONFIG 格式错误：应为 JSON 对象")
    for section, keys in (("session", ("heybox_id", "pkey", "device_id", "x_xhh_tokenid")),
                          ("device", ("model", "osVersion")),
                          ("app", ("version", "build", "shaderVersion"))):
        if not isinstance(config.get(section), dict):
            raise HeyboxError(f"HEYBOX_CONFIG 缺少配置段 {section}")
        for key in keys:
            if not str(config[section].get(key) or "").strip():
                raise HeyboxError(f"HEYBOX_CONFIG 缺少 {section}.{key}")
    return config


def load_configs(path: str | None = None):
    raw = (os.environ.get("HEYBOX_CONFIG") or "").strip()
    if path:
        raw = path
    if not raw:
        raw = (os.environ.get("HEYBOX_CONFIG_FILE") or "").strip()
    if not raw:
        raw = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "heybox_config.json")
    if raw.lstrip().startswith(("{", "[")):
        data = json.loads(raw)
    else:
        with open(raw, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    items = data if isinstance(data, list) else [data]
    return [validate_config(x) for x in items]


def _account_label(config: dict) -> str:
    profile = config.get("profile") or {}
    nickname = profile.get("nickname") or ""
    return f"{nickname}（heybox_id={config['session']['heybox_id']}）" if nickname else f"heybox_id={config['session']['heybox_id']}"


def describe_state(state: dict | None) -> str:
    if not state:
        return "无返回"
    reward = sign_reward(state) or {}
    bits = [f"state={state.get('state')}", f"signed_date={state.get('signed_date')}"]
    if reward:
        bits.append(f"签到奖励：{format_reward(reward)}")
    return "，".join(bits)


def format_reward(reward: dict | None) -> str:
    """把签到奖励字段排成人看得懂的一句话。"""
    if not reward:
        return "无"
    bits = []
    exp = _int_or_none(reward.get("sign_in_exp"))
    coin = _int_or_none(reward.get("sign_in_coin"))
    streak = _int_or_none(reward.get("sign_in_streak"))
    if exp is not None:
        bits.append(f"经验 +{exp}")
    if coin is not None:
        bits.append(f"H币 +{coin}")
    if streak is not None:
        bits.append(f"连续签到 {streak} 天")
    return "，".join(bits) or "无"


def format_entries(entries: list | None) -> str:
    """把 H 币流水条目排成一行，不要把 Python dict 原样丢进日志。"""
    if not entries:
        return "无"
    parts = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        timestamp = entry.get("timestamp") or "时间未知"
        value = entry.get("value", "?")
        parts.append(f"{timestamp} 签到 +{value} H币")
    return "；".join(parts) if parts else "无"


def format_delta(value) -> str:
    return f"+{value}" if value is not None else "无法确认"


def wait_reward(client: HeyboxClient, account: str, before: dict, expected_exp, expected_coin,
                wait_seconds: int = 30, log=print) -> tuple[dict, int | None, int]:
    """签到确认后轮询任务列表，等签到奖励真正入账（应对延迟/未到账）。"""
    deadline = time.time() + max(0, wait_seconds)
    snapshot = task_snapshot(client.tasks(), account)
    while True:
        exp_delta = experience_delta(before, snapshot)
        coin_delta = snapshot["coin"] - before["coin"]
        exp_ok = expected_exp is None or exp_delta is None or exp_delta >= expected_exp
        coin_ok = expected_coin is None or coin_delta >= expected_coin
        if exp_ok and coin_ok:
            return snapshot, exp_delta, coin_delta
        if time.time() >= deadline:
            return snapshot, exp_delta, coin_delta
        _sleep(2000)
        snapshot = task_snapshot(client.tasks(), account)


def run_account(config: dict, check_only: bool = False, diagnose: bool = False,
                reward_wait: int = 30, log=print) -> int:
    client = HeyboxClient(config)
    account = str(config["session"]["heybox_id"])
    label = _account_label(config)
    before = task_snapshot(client.tasks(), account)
    state = client.sign_state()
    is_signed = signed_today(state)
    reward = sign_reward(state) or {}
    log(f"【小黑盒签到】{label}")
    log(f"  等级 {before.get('level')}｜经验 {before['exp']}｜H币 {before['coin']}")
    log(f"  签到状态：{'今日已签到' if is_signed else '今日未签到'}")
    if reward:
        log(f"  签到奖励：{format_reward(reward)}")
    if diagnose:
        log(f"  签到状态详情：{describe_state(state)}")
        hist = read_sign_history(client)
        log(f"  H币流水：status={hist.get('status')}，date={hist.get('date')}，scanned={hist.get('scanned')}")
        log(f"  今日签到入账：{format_entries(hist.get('entries'))}")
    if check_only or diagnose:
        return 0 if is_signed else 1
    if is_signed:
        hist = read_sign_history(client)
        entries = hist.get("entries") or []
        log("  今日已签到，跳过签到")
        log(f"  H币签到入账：{format_entries(entries)}")
        if not do_share(client, task_snapshot(client.tasks(), account), account, log):
            return 1
        return 0

    log("  今日未签到，提交签到…")
    before_state = state
    resp = client.sign()
    log(f"  签到接口返回：{describe_state(resp)}")
    verified = False
    latest = resp
    for delay in DELAYS:
        _sleep(delay)
        latest = client.sign_state()
        if signed_today(latest):
            verified = True
            break
    if not verified:
        log("  签到未确认到账，任务已停止")
        return 1
    log("  签到确认成功（signed_date 已更新）")

    reward = sign_reward(latest) or sign_reward(resp) or sign_reward(before_state) or reward
    expected_exp = _int_or_none(reward.get("sign_in_exp"))
    expected_coin = _int_or_none(reward.get("sign_in_coin"))
    after, exp_delta, coin_delta = wait_reward(client, account, before, expected_exp, expected_coin, reward_wait, log)
    log(f"  奖励核验：经验 {before['exp']}→{after['exp']}（{format_delta(exp_delta)}）｜H币 {before['coin']}→{after['coin']}（{format_delta(coin_delta)}）")
    log(f"  接口应得：经验 +{expected_exp if expected_exp is not None else '?'}｜H币 +{expected_coin if expected_coin is not None else '?'}")
    credited = (expected_exp is None or (exp_delta is not None and exp_delta >= expected_exp)) and (
        expected_coin is None or coin_delta >= expected_coin)
    if not credited:
        log("  警告：签到状态成功但奖励未到账，疑似账号被小黑盒风控。")
        log("  本脚本不重复提交，请稍后用手动签到或换网络复核。")
    else:
        log("  奖励核验通过：签到经验、H 币已到账")
        hist = read_sign_history(client)
        log(f"  H币签到入账：{format_entries(hist.get('entries'))}")
    if not do_share(client, task_snapshot(client.tasks(), account), account, log):
        return 1
    return 0 if credited else 2


def account_status(config: dict) -> dict:
    """只读检测一个账号的 CK 状态，供 --status-json / ZeLink 状态页使用。"""
    account = str(config["session"]["heybox_id"])
    label = _account_label(config)
    try:
        client = HeyboxClient(config)
        before = task_snapshot(client.tasks(), account)
        state = client.sign_state()
        reward = sign_reward(state) or {}
        hist = read_sign_history(client)
        entries = hist.get("entries") or []
        last = entries[-1] if entries and isinstance(entries[-1], dict) else {}
        return {
            "label": label,
            "heybox_id": account,
            "state": "valid",
            "message": "签到状态正常",
            "level": before.get("level"),
            "exp": before.get("exp"),
            "coin": before.get("coin"),
            "signed_today": signed_today(state),
            "sign_in_exp": _int_or_none(reward.get("sign_in_exp")),
            "sign_in_coin": _int_or_none(reward.get("sign_in_coin")),
            "sign_in_streak": _int_or_none(reward.get("sign_in_streak")),
            "last_sign_at": last.get("timestamp"),
            "last_sign_value": last.get("value"),
        }
    except Exception as exc:
        text = str(exc)
        expired = any(word in text for word in ("登录已过期", "设备令牌", "登录已失效", "登录失效"))
        return {"label": label, "heybox_id": account,
                "state": "expired" if expired else "error", "message": text}


def build_status_report(configs: list[dict]) -> dict:
    accounts = [account_status(config) for config in configs]
    if accounts and all(item["state"] == "valid" for item in accounts):
        overall = "valid"
    elif any(item["state"] == "expired" for item in accounts):
        overall = "expired"
    elif any(item["state"] == "error" for item in accounts):
        overall = "error"
    else:
        overall = "unknown"
    return {
        "checked_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": overall == "valid",
        "state": overall,
        "accounts": accounts,
    }


def _load_notify():
    """按脚本目录 → 父目录 → 青龙默认目录逐个回退，子目录运行时也能找到 notify.py。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for directory in (here, os.path.dirname(here), "/ql/data/scripts", "/ql/scripts"):
        if not os.path.isdir(directory):
            continue
        if directory not in sys.path:
            sys.path.insert(0, directory)
        for module_name in ("notify", "sendNotify"):
            try:
                module = __import__(module_name)
                return module.send
            except Exception:
                continue
    return None


_qinglong_send = _load_notify()


def send_notify(title: str, content: str) -> bool:
    """通过青龙 notify.py 推送，带 3 次重试。返回是否成功。"""
    if not _qinglong_send:
        print("ℹ️ 未找到 notify.py（仅在青龙环境内可用），跳过推送")
        return False
    max_attempts, retry_delay = 3, 3
    for attempt in range(1, max_attempts + 1):
        try:
            _qinglong_send(title, content)
            print("📨 已通过 notify.py 推送")
            return True
        except Exception as e:
            print(f"⚠️ 推送第 {attempt}/{max_attempts} 次失败: {e}")
            if attempt < max_attempts:
                print(f"   等待 {retry_delay} 秒后重试推送...")
                time.sleep(retry_delay)
            else:
                print("⚠️ notify.py 推送最终失败")
    return False


def notify_title(script_name: str, success_count: int, total: int) -> str:
    """三档通知标题：全部成功 / 部分成功 / 全部失败（与仓库其他脚本一致）。"""
    if total == 0:
        return f"⚠️ {script_name} 未执行（0/0）"
    if success_count == total:
        return f"✅ {script_name} 全部成功（{success_count}/{total}）"
    if success_count == 0:
        return f"❌ {script_name} 全部失败（0/{total}）"
    return f"⚠️ {script_name} 部分成功（{success_count}/{total}）"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="小黑盒每日签到（青龙单文件版）")
    parser.add_argument("--check", action="store_true", help="只读查看签到状态，不提交（也可用 HEYBOX_CHECK=true）")
    parser.add_argument("--diagnose", action="store_true", help="只读诊断：签到状态、奖励字段、H 币流水（也可用 HEYBOX_DIAGNOSE=true）")
    parser.add_argument("--status-json", action="store_true", help="只读输出账号 CK 状态 JSON（供 ZeLink 状态页用）")
    parser.add_argument("--reward-wait", type=int, default=env_int("HEYBOX_REWARD_WAIT", 30),
                        help="签到后等待奖励入账的秒数（默认 30）")
    parser.add_argument("--config", help="配置文件路径（也可用 HEYBOX_CONFIG）")
    parser.add_argument("--self-test", action="store_true", help="离线回归测试（不联网）")
    args = parser.parse_args(argv)
    args.check = args.check or env_bool("HEYBOX_CHECK", False)
    args.diagnose = args.diagnose or env_bool("HEYBOX_DIAGNOSE", False)

    if args.self_test:
        return _self_test_main()

    try:
        configs = load_configs(args.config)
    except Exception as exc:
        if args.status_json:
            print(json.dumps({"checked_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                              "ok": False, "state": "error", "accounts": [], "message": str(exc)},
                             ensure_ascii=False, separators=(",", ":")))
            return 1
        print(f"读取配置失败：{exc}")
        return 1
    if args.status_json:
        print(json.dumps(build_status_report(configs), ensure_ascii=False, separators=(",", ":")))
        return 0

    proxy, proxy_source = resolve_proxy()
    print(f"🌐 网络: {mask_proxy(proxy) if proxy else '直连'}（{proxy_source}）")
    ok = 0
    lines = []
    for config in configs:
        try:
            code = run_account(config, check_only=args.check, diagnose=args.diagnose,
                               reward_wait=args.reward_wait)
            ok += 1 if code == 0 else 0
            lines.append(f"{_account_label(config)}：{'成功' if code == 0 else ('未到账' if code == 2 else '失败')}")
        except Exception as exc:
            print(f"【{_account_label(config)}】失败：{exc}")
            lines.append(f"{_account_label(config)}：失败 {str(exc)[:50]}")

    title = notify_title("小黑盒签到", ok, len(configs))
    report_lines = [
        f"# {title} - 执行报告",
        "",
        f"⏰ 执行时间: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}",
        f"📊 总计 {len(configs)} 个账号，✅ 成功 {ok}，❌ 失败 {len(configs) - ok}",
        "",
    ]
    report_lines.extend(f"- {line}" for line in lines)
    report = "\n".join(report_lines).strip()
    print("\n" + report)

    if not args.check and not args.diagnose:
        if not env_bool("HEYBOX_NOTIFY", True):
            print("ℹ️ HEYBOX_NOTIFY=false，已禁用推送")
        elif env_bool("HEYBOX_NOTIFY_ONLY_FAIL", False) and ok == len(configs):
            print("ℹ️ HEYBOX_NOTIFY_ONLY_FAIL=true 且本次全部成功，跳过推送")
        else:
            send_notify(title, report)
    # 退出码策略：全失败 exit(1)，部分失败/全成功 exit(0)（与仓库其他脚本一致）
    return 0 if ok > 0 else 1


# ---------------------------------------------------------------------------
# 离线回归测试（python3 小黑盒签到.py --self-test）
# ---------------------------------------------------------------------------

def _self_test_main() -> int:
    import unittest

    class Tests(unittest.TestCase):
        def test_web_signature_vector(self):
            got = web_signature("/task/sign_v4/get_sign_state", 1700000000,
                                "0123456789ABCDEF0123456789ABCDEF")
            self.assertEqual(got["hkey"], "ZPUVS54")
            self.assertEqual(got["_time"], "1700000000")

        def test_normalize(self):
            self.assertEqual(normalize_path("task/a"), "/task/a/")
            self.assertEqual(normalize_path("/task/a/"), "/task/a/")
            self.assertEqual(normalize_path("//a//b"), "/a/b/")

        def test_native_signature_vector(self):
            got = sign_native("/task/sign_v4/get_sign_state/", "1700000000",
                              "1234567810000001", "12", "1.3.398", nonce="x" * 32)
            self.assertEqual(got["hkey"], "FB197DB")
            self.assertEqual(got["_rnd"], "14:64FFFA8F")
            self.assertEqual(got["_time"], "1700000000")

        def test_native_nonce_vectors(self):
            self.assertEqual(make_native_nonce("1700000000", lambda _: 0), "P" * 32)
            self.assertEqual(make_native_nonce("1700000000", lambda _: 31), "k" * 32)

        def test_signed_today(self):
            ms = int(datetime.datetime(2026, 12, 21, 12, 0,
                                       tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp() * 1000)
            self.assertTrue(signed_today({"state": "ok", "signed_date": 20808}, ms))
            self.assertFalse(signed_today({"state": "ok", "signed_date": 20807}, ms))
            self.assertFalse(signed_today({"state": "no", "signed_date": 20808}, ms))

        def test_snapshot(self):
            raw = {"user": {"userid": "10000001", "battery": "88",
                            "level_info": {"exp": "1234", "coin": "5678", "level": 10, "max_exp": 18000}},
                   "task_list": [{"title": "每日任务", "tasks": [
                       {"title": "签到", "state": "finish"},
                       {"title": "分享任意帖子到社交平台", "state": "finish", "report_extra": {"task_id": 1}}]}]}
            got = task_snapshot(raw, "10000001")
            self.assertEqual(got["exp"], 1234)
            self.assertEqual(got["coin"], 5678)
            self.assertEqual(got["tasks"][0]["id"], "sign")
            self.assertEqual(got["tasks"][1]["id"], "1")

        def test_experience_delta_levelup(self):
            before = {"exp": 100, "level": 1, "maxExp": 1000}
            after = {"exp": 50, "level": 2, "maxExp": 2000}
            self.assertEqual(experience_delta(before, after), 950)
            self.assertEqual(experience_delta({"exp": 1, "level": 2}, {"exp": 5, "level": 2}), 4)

        def test_share_event(self):
            ev = share_event("tap", {"src": "link", "link_id": "1", "h_src": "x"}, "sid", 100)
            self.assertEqual(ev["type"], "4")
            self.assertEqual(ev["addition"]["plat"], "WechatSession")
            self.assertEqual(ev["addition"]["h_session_id"], "sid")
            self.assertNotIn("plat", share_event("show", {"src": "link", "link_id": "1", "h_src": "x"}, "sid")["addition"])

        def test_pkcs7_pad(self):
            self.assertEqual(_pkcs7_pad(b""), bytes([16]) * 16)
            self.assertEqual(_pkcs7_pad(b"a" * 15), b"a" * 15 + b"\x01")
            self.assertEqual(_pkcs7_pad(b"a" * 16), b"a" * 16 + bytes([16]) * 16)
            self.assertEqual(_pkcs7_pad(b"a" * 17), b"a" * 17 + bytes([15]) * 15)

        def test_encrypt_report_roundtrip(self):
            import base64
            from unittest import mock
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            events = [share_event("success", {"src": "link", "link_id": "1", "h_src": "x"}, "sid", 100)]
            with mock.patch.object(os, "urandom", return_value=bytes.fromhex("0011223344556677")) as rand:
                data, key, sid, time_value = encrypt_report(events, "1700000000")
                rand.assert_called_once_with(8)
            self.assertEqual(time_value, "1700000000")
            self.assertTrue(data.endswith("\n") and key.endswith("\n"))
            self.assertTrue(all(len(line) <= 76 for line in data.splitlines()))
            self.assertEqual(len(base64.b64decode(key)), 128)
            self.assertEqual(sid, hashlib.md5((key + time_value).encode()).hexdigest()
                             + hashlib.md5(data.encode()).hexdigest())
            decryptor = Cipher(algorithms.AES(b"0011223344556677"), modes.CBC(b"abcdefghijklmnop")).decryptor()
            raw = base64.b64decode(data)
            self.assertEqual(len(raw) % 16, 0)
            padded = decryptor.update(raw) + decryptor.finalize()
            pad_len = padded[-1]
            self.assertTrue(1 <= pad_len <= 16)
            self.assertEqual(padded[-pad_len:], bytes([pad_len]) * pad_len)
            self.assertEqual(json.loads(gzip.decompress(padded[:-pad_len]).decode("utf-8")), {"events": events})

        def test_read_sign_history(self):
            class C:
                def web(self, *a, **k):
                    return {"history": [{"event_desc": "完成签到任务", "type": "inc",
                                          "timestamp": "2026-12-21 09:15", "value": "110"}]}
            ms = int(datetime.datetime(2026, 12, 21, 12, 0,
                                       tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp() * 1000)
            got = read_sign_history(C(), ms)
            self.assertEqual(got["status"], "ok")
            self.assertEqual(got["entries"][0]["value"], 110)

        def test_notify_title(self):
            self.assertEqual(notify_title("小黑盒签到", 2, 2), "✅ 小黑盒签到 全部成功（2/2）")
            self.assertEqual(notify_title("小黑盒签到", 1, 2), "⚠️ 小黑盒签到 部分成功（1/2）")
            self.assertEqual(notify_title("小黑盒签到", 0, 2), "❌ 小黑盒签到 全部失败（0/2）")

        def test_resolve_proxy(self):
            from unittest import mock
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(resolve_proxy(), ("", "直连"))
            with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://p:1"}, clear=True):
                self.assertEqual(resolve_proxy(), ("http://p:1", "HTTPS_PROXY"))
            with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://p:1", "HEYBOX_PROXY": "direct"}, clear=True):
                self.assertEqual(resolve_proxy(), ("", "HEYBOX_PROXY=直连"))
            with mock.patch.dict(os.environ, {"HEYBOX_PROXY": "http://s:2"}, clear=True):
                self.assertEqual(resolve_proxy(), ("http://s:2", "HEYBOX_PROXY"))

        def test_format_entries(self):
            self.assertEqual(format_entries([{"timestamp": "2026-12-21 09:15", "value": "110"}]),
                             "2026-12-21 09:15 签到 +110 H币")
            self.assertEqual(format_entries([]), "无")
            self.assertEqual(format_reward({"sign_in_exp": 100, "sign_in_coin": 110, "sign_in_streak": 586}),
                             "经验 +100，H币 +110，连续签到 586 天")

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
