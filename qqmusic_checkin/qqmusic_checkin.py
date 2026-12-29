#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
new Env('QQ音乐签到');
cron: 5 8 * * *

适配青龙面板 - QQ音乐每日签到 + 做任务 + 领奖（纯标准库单文件）

原仓库：https://github.com/ShuiLiZe/QingLong （QQ音乐签到.py）
上游参考：
  * https://github.com/cbywyz/ha-qqmusic-checkin （会员福利站签到协议）
  * https://github.com/MaYIHEI/paperclip （qqmusic.js，App 任务链路）
  * https://github.com/ZenmoFeiShi/Qx （qqmusic.js，金币任务/红包雨接口参考）
本仓库改动（zephyr_xiao）：
  * 新增「金币红包雨」模块（red_packet_rain，每日 6 个时段各 6 次）
  * 新增「App任务上报」模块（app_task_act_report，TaskActDataReport 可上报任务）
  * 新增「兑好礼任务」模块（mall_task，浏览商城/查看商品可上报，每日各 3 次）
  * 新增「金币兑换任务」模块（coin_exchange_task，默认关，花金币兑换后领 200 金币）
  * device/device-daily 子命令的 MuMu 硬编码路径改为环境变量
  * 适配本仓库目录/文档规范

全部逻辑都在本文件内（常量 / 脱敏 / 日志 / 双通道客户端 / 业务模块 / App 任务 / 主程序），
不依赖任何同目录辅助模块；青龙 cron 只跑本文件即可。凭证放 /ql/data/qqmusic/ck.txt（chmod 600）。

青龙任务命令：
  task qqmusic_checkin/qqmusic_checkin.py

环境变量：
  QQMUSIC_CK          必填。多账号换行，每行 `uin#qm_keyst` 或 `备注#uin#qm_keyst`
  QQMUSIC_MODULES     选填。增量开关，如 `-vip_lottery,+coin_lottery_draw`
  QQMUSIC_MOD_XXX     选填。单模块开关键，如 QQMUSIC_MOD_COIN_LOTTERY_DRAW=1
  QQMUSIC_DATA_DIR    选填。缓存目录，默认 /ql/data/qqmusic（青龙持久卷）
  QQMUSIC_PUSH        选填。0 关闭推送（兼容旧写法）
  QQMUSIC_NOTIFY      选填。true/false 是否推送，默认 true
  QQMUSIC_NOTIFY_ONLY_FAIL  选填。true 时全部成功不推送，默认 false
  QQMUSIC_CHECK       选填。true 等价 --check（青龙「运行」按钮不转发参数）
  QQMUSIC_DEBUG       选填。true 等价 --debug
  QQMUSIC_TIMEOUT     选填。单次请求超时秒数，默认 20
  QQMUSIC_PROXY       选填。HTTP/SOCKS 代理；填 direct/none/off 强制直连
                      （未设置时沿用青龙全局 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY）
  QQMUSIC_RAIN_KEY    选填。红包雨活动 key，默认 1joIuy
  QQMUSIC_EXCHANGE_MAX_COST  选填。金币兑换任务自动兑换时单件商品金币上限，默认 50
  QQMUSIC_ADB / QQMUSIC_SERIAL / QQMUSIC_MUMU_DIR / QQMUSIC_CK_FILE
                      选填。device/device-daily 真机自动化子命令使用

设计约束
  * 纯标准库，不引入 requests（青龙里换个镜像也能跑）。
  * 所有时间按北京时间算（容器多为 UTC，早上 8 点前会把日期算成昨天）。
  * 日志只输出脱敏后的凭证，任何异常路径都不打印明文 qm_keyst。

作者: zephyr_xiao
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from base64 import b64encode
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha1
from pathlib import Path

# UTF-8 强制重配（解决 Windows GBK / 部分容器 locale 问题，Linux UTF-8 容器无副作用）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent          # 本仓库根目录

# 青龙容器里 /ql/data 是持久卷（容器重建不丢）；本地或其它环境退到脚本同级 data/
QL_PERSIST_DIR = Path("/ql/data")
DEFAULT_DATA_DIR = QL_PERSIST_DIR / "qqmusic" if QL_PERSIST_DIR.is_dir() else SCRIPT_DIR / "data"

CN_TZ = timezone(timedelta(hours=8))

# h5 通道（签名 + Cookie）：会员福利站那一整套 vipcgi
API_SIGNED = os.environ.get("QQMUSIC_API_SIGNED") or "https://u6.y.qq.com/cgi-bin/musics.fcg"
# u6 在部分网络/代理下 TLS 握手会被掐（SSL: UNEXPECTED_EOF），u.y 同一套签名接口可作镜像兜底
API_SIGNED_FALLBACK = (os.environ.get("QQMUSIC_API_SIGNED_FALLBACK")
                       or "https://u.y.qq.com/cgi-bin/musics.fcg")
# 小程序通道（comm.authst，无签名）：金币中心 / 活动中心 / 用户信息
API_MINA = os.environ.get("QQMUSIC_API_MINA") or "https://u.y.qq.com/cgi-bin/musicu.fcg"

UA_WEB = "QQMusic 20090008(android 15)"
UA_MINA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
           "(KHTML, like Gecko) MicroMessenger/8.0 miniProgram")
MINA_APPID = os.environ.get("QQMUSIC_MINA_APPID") or "wxada7aab80ba27074"

# 活动 ID：腾讯会换，抓包拿到新值时用环境变量覆盖，不必改代码
COIN_SIGN_ACT_ID = os.environ.get("QQMUSIC_COIN_ACT_ID") or "Z25hHGi"
COIN_SIGN_SCENE_ID = os.environ.get("QQMUSIC_COIN_SCENE_ID") or "2"
DAILY_TASK_ACT_ID = os.environ.get("QQMUSIC_DAILY_TASK_ACT_ID") or "Z1NRf2o"
LOTTERY_SIGN_ACT_ID = os.environ.get("QQMUSIC_LOTTERY_ACT_ID") or "Z156KEu"
COIN_LOTTERY_PLAY_ID = os.environ.get("QQMUSIC_COIN_LOTTERY_PLAY_ID") or "PR-Lottery-20240408-33489273491"
# 红包雨活动 key（每天 6 个时段各 6 次，接口会返回当前时段与剩余次数）
RED_PACKET_RAIN_KEY = os.environ.get("QQMUSIC_RAIN_KEY") or "1joIuy"

# 每日任务楼层（App「金币中心 → 每日任务」）：主页面优先，拿不到再退旧页面
DAILY_TASK_PAGES = (
    ("18NtBy", [193]),
    ("songpopup", [85]),
)

CODE_OK = 0
CODE_ALREADY_SIGNED = 14822150       # 福利站签到：今日已签
CODE_VIP_SIGN_INELIGIBLE = 14822158  # 福利站签到：非会员/不符合参与条件
CODE_VIP_LOTTERY_INELIGIBLE = 14816513  # 臻享抽奖：非超级会员/无抽奖资格
CODE_COUPON_CLAIMED = 14816772       # 星愿礼券：今日已领
CODE_COIN_TASK_CLAIMED = 100004      # 金币中心：奖励已领过（重复领时的正常回包）
CODE_NEED_VERIFY = 109999            # 领奖需在 App 内完成安全验证（腾讯验证码）
CODE_LOGIN_EXPIRED = 2000            # 登录态失效
CODE_AUTH_INVALID = 1000             # 凭证本身不合法（内核鉴权失败，非业务错误）
CODE_FAN_SINGER_NOT_FOLLOWED = 44005  # 勋章页面业务码：当前未关注歌手

SENSITIVE_RE = re.compile(r"Q_H_L_[A-Za-z0-9_\-=+/]{6,}")
UIN_RE = re.compile(r"\buin=o?(\d{5,12})")
NICK_RE = re.compile(r"[\x00-\x1f]")

# 模块开关：额外时段任务和消耗金币的抽奖按需开启
DEFAULT_MODULES = {
    "fan_album": False,          # 显式开启后，每次最多收藏一张任务专辑
    "fan_tasks": False,          # 按需查询所有歌手的任务进度
    "fan_guard": True,           # 已拥有的乐迷勋章每日守护
    "fan_auto": True,            # 乐迷免费任务自动上报（分享/浏览/日历/点赞/AI角色）
    "task_center_sign": True,    # 任务中心每日签到（成长值）
    "vip_sign": True,            # 福利站每日签到
    "coupon": True,              # 星愿礼券
    "incentives": True,          # 星愿赛季旅程激励
    "month_milestone": True,     # 月签满 28 天里程碑
    "monthly_gift": True,        # 月度好礼池
    "vip_lottery": True,         # 会员臻享抽奖（有券才抽）
    "coin_sign": True,           # 金币中心签到 + 领当日签到奖励
    "coin_lottery_sign": True,   # 金币抽奖活动签到（附属签到）
    "red_packet_rain": True,     # 金币红包雨（每日 6 个时段各 6 次）
    "app_task_act_report": True, # App 任务上报（通知/摇钱树/小组件等可上报类型）
    "daily_task_claim": True,    # 领取「已完成」的每日任务奖励
    "mall_task": True,           # 兑好礼：浏览商城/查看商品（可上报完成，每天各 3 次）
    "coin_exchange_task": False, # 金币兑换任务（需真实兑换一件商品，消耗金币，默认关）
    "meal_checkin": False,       # 吃饭打卡，建议单独按饭点调度
    "sleep_checkin": False,      # 睡觉打卡，建议单独按睡觉和起床时间调度
    "coin_lottery_draw": False,  # 金币抽奖（消耗金币，默认关，需显式开启）
    "app_task_claim": True,      # App 金币中心/活动中心全部「可领」任务
    "app_task_report": False,    # App 行为类任务：App 通道模拟收藏/关注（默认关）
    "app_ad_task": False,        # App 看视频类任务（需真机广告计时，同上）
}

MODULE_LABELS = {
    "fan_guard": "乐迷每日守护",
    "fan_auto": "乐迷任务自动",
    "fan_tasks": "乐迷任务进度",
    "fan_album": "乐迷专辑收藏",
    "task_center_sign": "任务中心签到",
    "vip_sign": "福利站签到",
    "coupon": "星愿礼券",
    "incentives": "旅程激励",
    "month_milestone": "月里程碑",
    "monthly_gift": "月度好礼",
    "vip_lottery": "臻享抽奖",
    "coin_sign": "金币中心签到",
    "coin_lottery_sign": "金币抽奖签到",
    "red_packet_rain": "金币红包雨",
    "app_task_act_report": "App任务上报",
    "daily_task_claim": "每日任务领奖",
    "mall_task": "兑好礼任务",
    "coin_exchange_task": "金币兑换任务",
    "meal_checkin": "吃饭领金币",
    "sleep_checkin": "睡觉领金币",
    "coin_lottery_draw": "金币抽奖",
    "app_task_claim": "App任务领奖",
    "app_task_report": "App行为任务",
    "app_ad_task": "App看视频任务",
}

# 尽力而为模块：失败只记「警告」，不把整号判失败（避免青龙误报警）
# 这些是额外福利（礼券/好礼/抽奖/里程碑/旅程），有就领、没有或需资格就跳过。
OPTIONAL_MODULES = {
    "coupon", "incentives", "month_milestone", "monthly_gift", "vip_lottery", "fan_auto",
    "meal_checkin", "sleep_checkin",
}


def now_cn() -> datetime:
    """北京时间。容器系统时区不可信，签到日期必须用它。"""
    return datetime.now(CN_TZ)


# --------------------------------------------------------------------------
# 脱敏
# --------------------------------------------------------------------------

def redact(value) -> str:
    """把 qm_keyst / uin 从任意文本里抹掉，日志与通知只能看到脱敏结果。"""
    text = str(value)
    text = SENSITIVE_RE.sub(lambda m: "Q_H_L_***" + m.group(0)[-4:], text)
    text = UIN_RE.sub(lambda m: "uin=" + mask(m.group(1)), text)
    text = re.sub(r'"(qm_keyst|qqmusic_key|p_lskey)"\s*:\s*"[^"]*"',
                  r'"\1":"***"', text)
    return text


def mask(uin) -> str:
    """uin 展示用：54***321，够区分账号又不可逆。"""
    s = str(uin or "").strip()
    if len(s) <= 4:
        return s or "?"
    if len(s) <= 7:
        return s[:2] + "***" + s[-2:]
    return s[:3] + "***" + s[-3:]


def clean_nick(raw) -> str:
    """昵称清洗：去控制字符、限长，防止接口回包把日志撑爆。"""
    s = NICK_RE.sub("", str(raw or "")).strip()
    return s[:24]


# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------

class Logger:
    """统一日志：时间戳 + [标签] + 脱敏正文；可选落文件。"""

    def __init__(self, log_file: Path | None = None, debug: bool = False):
        self.debug_enabled = debug
        self.log_file = log_file
        if log_file:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.log_file = None

    def _emit(self, line: str) -> None:
        try:
            print(line, flush=True)
        except UnicodeEncodeError as exc:
            print(line.encode(exc.encoding, 'backslashreplace').decode(exc.encoding), flush=True)
        self._file(line)

    def __call__(self, tag: str, msg: str) -> None:
        line = "[{}] [{}] {}".format(now_cn().strftime("%m-%d %H:%M:%S"), tag, redact(msg))
        self._emit(line)

    def raw(self, tag: str, raw: str) -> None:
        """--debug 时打印响应原文（已脱敏），平时完全不落盘。"""
        if not self.debug_enabled:
            return
        body = redact(raw)
        if len(body) > 1200:
            body = body[:1200] + "…(截断)"
        line = "[{}] [{}] {}".format(now_cn().strftime("%m-%d %H:%M:%S"), tag, body)
        self._emit(line)

    def warn(self, msg: str, tag: str = "警告") -> None:
        """qm_app 等模块按 log.warn(...) 调用；Logger 是 __call__ 风格，这里补个别名。"""
        self(tag, msg)

    def _file(self, line: str) -> None:
        if not self.log_file:
            return
        try:
            with self.log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            self.log_file = None


class SilentLog:
    """给探活/静默场景用的空日志器。"""

    debug_enabled = False

    def __call__(self, tag: str, msg: str) -> None:
        pass

    def raw(self, tag: str, raw: str) -> None:
        pass

    def warn(self, msg: str, tag: str = "警告") -> None:
        pass


# --------------------------------------------------------------------------
# 结果结构
# --------------------------------------------------------------------------

@dataclass
class Result:
    key: str
    name: str
    ok: bool
    detail: str
    gained: int = 0                     # 成长值
    coins: int = 0                      # 金币
    skipped: bool = False               # 只读模式 / 模块关闭
    extra: dict = field(default_factory=dict)

    def __str__(self) -> str:
        return "{}：{}".format(self.name, self.detail)


# --------------------------------------------------------------------------
# 环境变量 / 账号解析
# --------------------------------------------------------------------------

@dataclass
class Account:
    uin: str
    key: str
    name: str = ""            # 环境变量里的备注
    nick: str = ""            # 接口实时昵称
    index: int = 1

    @property
    def display(self) -> str:
        """日志/推送里的账号名：备注 > 接口昵称 > 账号N。"""
        return self.name or self.nick or "账号{}".format(self.index)


def _split_ck_line(line: str):
    """解析一行 QQMUSIC_CK：`uin#qm_keyst` 或 `备注#uin#qm_keyst`。

    容忍：全角＃、多余空格、`uin#key#备注` 这种写反的三段（备注里不会有 Q_H_L_）。
    """
    s = line.replace("＃", "#").strip()
    if not s or s.startswith("#"):
        return None
    parts = [p.strip() for p in s.split("#")]
    parts = [p for p in parts if p != ""]
    if len(parts) < 2:
        return None
    if len(parts) == 2:
        uin, key = parts
        return ("", uin, key)
    # 三段：找出像 key 的那段，其余拼成备注
    key_idx = next((i for i, p in enumerate(parts) if p.startswith("Q_H_L_")), None)
    if key_idx is None:
        key_idx = len(parts) - 1
    key = parts[key_idx]
    rest = [p for i, p in enumerate(parts) if i != key_idx]
    # 剩下里以纯数字开头且长度 >=5 的当 uin
    uin_idx = next((i for i, p in enumerate(rest) if p.isdigit()), 0)
    uin = rest[uin_idx]
    name = "#".join(p for i, p in enumerate(rest) if i != uin_idx)
    return (name, uin, key)


def load_accounts(log=None) -> list:
    """读 QQMUSIC_CK（推荐），兼容旧的 QM_KEY / QM_UIN。

    返回去重后的 Account 列表；顺序即推送里的账号顺序。
    """
    log = log or SilentLog()
    raw = os.environ.get("QQMUSIC_CK") or os.environ.get("QM_CK") or ""
    if not raw and not (os.environ.get("QM_KEY") and os.environ.get("QM_UIN")):
        directory = Path((os.environ.get("QQMUSIC_DATA_DIR") or "").strip() or DEFAULT_DATA_DIR)
        try:
            raw = (directory / "ck.txt").read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError) as exc:
            log("配置", f"读取签到凭证文件失败（{type(exc).__name__}）")
    entries = []
    for line in raw.replace("\\n", "\n").splitlines():
        parsed = _split_ck_line(line)
        if not parsed:
            continue
        name, uin, key = parsed
        uin = uin.lstrip("oO")
        if not uin.isdigit():
            log("配置", "跳过一行 QQMUSIC_CK：uin 不是数字（{}）".format(mask(uin)))
            continue
        if not key.startswith("Q_H_L_") and len(key) < 20:
            log("配置", "跳过一行 QQMUSIC_CK：qm_keyst 长度异常（{}…）".format(key[:6]))
            continue
        entries.append((name, uin, key))

    if not entries:
        # 旧格式兜底：QM_KEY 多行（每行一个 key）+ QM_UIN（单行或与 key 逐行对应）
        keys = [k.strip() for k in (os.environ.get("QM_KEY") or "").splitlines() if k.strip()]
        uins = [u.strip().lstrip("oO") for u in (os.environ.get("QM_UIN") or "").splitlines() if u.strip()]
        if keys and uins:
            if len(uins) == 1:
                log("配置", "检测到旧变量 QM_KEY/QM_UIN：{} 个 key 共用 uin={}，"
                          "请在 QQMUSIC_CK 里按 `uin#qm_keyst` 逐行写清".format(len(keys), mask(uins[0])))
                entries = [("", uins[0], k) for k in keys]
            else:
                for i, k in enumerate(keys):
                    u = uins[i] if i < len(uins) else uins[-1]
                    entries.append(("", u, k))

    accounts, seen = [], {}
    for name, uin, key in entries:
        if uin in seen:
            seen[uin] += 1
            log("配置", "uin={} 重复出现 {} 次，只保留第一条".format(mask(uin), seen[uin]))
            continue
        seen[uin] = 1
        accounts.append(Account(uin=uin, key=key, name=name, index=len(accounts) + 1))
    return accounts


def load_modules() -> dict:
    """模块开关：QQMUSIC_MODULES=`-vip_lottery,+coin_lottery_draw` 这种增量写法。

    也支持单模块 `QQMUSIC_MOD_<KEY>=0/1`（命名全大写），优先级最高。
    """
    mods = dict(DEFAULT_MODULES)
    spec = (os.environ.get("QQMUSIC_MODULES") or "").strip()
    if spec:
        for token in re.split(r"[,;\s]+", spec):
            token = token.strip()
            if not token:
                continue
            if token[0] in "+-":
                on, key = token[0] == "+", token[1:].strip().lower()
            else:
                on, key = True, token.lower()
            key = key.replace("-", "_")
            if key in mods:
                mods[key] = on
    for key in list(mods):
        env_val = os.environ.get("QQMUSIC_MOD_" + key.upper())
        if env_val is not None:
            mods[key] = env_val.strip().lower() not in ("0", "false", "no", "off", "")
    return mods


def data_dir() -> Path:
    """续期缓存目录：青龙下固定 /ql/data/qqmusic（持久卷）。"""
    raw = (os.environ.get("QQMUSIC_DATA_DIR") or "").strip()
    p = Path(raw) if raw else DEFAULT_DATA_DIR
    try:
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        test = p / ".writable"
        test.write_text("ok", encoding="utf-8")
        test.unlink()
    except OSError as exc:
        fallback = SCRIPT_DIR / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        print("[配置] {} 不可写（{}），改用 {}".format(p, exc, fallback), flush=True)
        return fallback
    return p


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, payload) -> None:
    """原子写：先 .tmp 再 replace，避免断电/并发读到半截 JSON。"""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def sleep(seconds: float) -> None:
    """可被 QQMUSIC_FAST=1 关掉的 sleep（测试用，生产不要开）。"""
    if env_bool("QQMUSIC_FAST"):
        return
    if seconds > 0:
        time.sleep(seconds)


GLOBAL_PROXY_KEYS = (
    "HTTPS_PROXY", "https_proxy",
    "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy",
)
DIRECT_PROXY_VALUES = ("direct", "none", "off", "0", "false", "-")


def resolve_proxy() -> tuple:
    """代理优先级：QQMUSIC_PROXY > 青龙全局代理 > 直连（与根 README 一致）。

    返回 (代理地址, 来源说明)，地址为空表示直连。
    """
    specific = (os.environ.get("QQMUSIC_PROXY") or "").strip()
    if specific:
        if specific.lower() in DIRECT_PROXY_VALUES:
            return "", "QQMUSIC_PROXY=直连"
        return specific, "QQMUSIC_PROXY"
    for key in GLOBAL_PROXY_KEYS:
        value = (os.environ.get(key) or "").strip()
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


def proxy_handler():
    """按解析结果构造 ProxyHandler；显式传空字典避免 urllib 自己读环境变量。"""
    proxy, _ = resolve_proxy()
    if proxy:
        return urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.ProxyHandler({})


# ==========================================================================
#  合并自 qm_client.py
# ==========================================================================

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ音乐签到脚本 · 协议层。

三条通道，互不干扰，各管一段业务：

  signed  https://u6.y.qq.com/cgi-bin/musics.fcg?sign=zzc...
          h5 通道：comm 里放 g_tk(time33 变体) + Cookie(qm_keyst)。
          会员福利站、任务中心、星愿、月度好礼全在 vipcgi/lvz 下，走这条。

  mina    https://u.y.qq.com/cgi-bin/musicu.fcg
          小程序通道：comm 里放 authst=musickey，**不需要签名**。
          金币中心签到、用户昵称走这条（source: MaYIHEI/paperclip 的 qqmusic.js）。

  app     https://u6.y.qq.com/cgi-bin/musics.fcg?_webcgikey=...&sign=zzc...
          App 活动中心：comm.mesh_devops 指定后台服务名。
          每日任务列表 / 任务领奖走这条（ct=23, mesh=DevopsBase）。

凭证生命周期（qm_keyst 约 72h）：
  refresh() 用 QQConnectLogin.LoginServer/QQLogin 换新 key，滚动写进
  <数据目录>/qmkey_<uin>.txt（0600）。旧 key 不吊销，可无限续。
  续期后的 key 优先于环境变量；--fresh 强制用环境变量里的新 key。
"""





# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------

class QMError(RuntimeError):
    """业务/协议错误。code 保留接口返回值，便于上层判断。"""

    def __init__(self, message: str, code=None, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = payload or {}


class LoginExpired(QMError):
    """登录态失效：只有换新 qm_keyst 能救，重试无意义。"""


# --------------------------------------------------------------------------
# 签名算法
# --------------------------------------------------------------------------

def time33(s: str) -> int:
    """DJB2 变体，u6 通道的 comm.g_tk。"""
    h = 5381
    for ch in s:
        h += (h << 5) + ord(ch)
        h &= 0xFFFFFFFF
    return h & 0x7FFFFFFF


def zzc(payload: str) -> str:
    """u6 通道请求签名（算法出处见 THIRD_PARTY_NOTICES.md）。

    SHA1 → 固定位置抽字符 → 异或表生成 20 字节 → base64 去掉 [\\/+=] → 小写。
    """
    digest = sha1(payload.encode()).hexdigest().upper()
    p1 = "".join(digest[i] for i in (23, 14, 6, 36, 16, 7, 19))
    p2 = "".join(digest[i] for i in (16, 1, 32, 12, 19, 27, 8, 5))
    p3 = bytes(v ^ int(digest[i * 2:i * 2 + 2], 16) for i, v in enumerate((
        89, 39, 179, 150, 218, 82, 58, 252, 177, 52,
        186, 123, 120, 64, 242, 133, 143, 161, 121, 179,
    )))
    return "zzc{}{}{}".format(
        p1, re.sub(rb"[\\\\/+=]", b"", b64encode(p3)).decode(), p2
    ).lower()


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------

class QMClient:
    """一个账号一个实例；凭证、昵称、缓存都挂在实例上。"""

    def __init__(self, account: Account, cache_dir: Path, log=None,
                 debug: bool = False, fresh: bool = False, retry: int = 2):
        self.account = account
        self.uin = str(account.uin).strip()
        self.source_key = str(account.key).strip()
        self.key = self.source_key
        self.cache_dir = Path(cache_dir)
        self.cache_file = self.cache_dir / "qmkey_{}.txt".format(self.uin)
        self.profile_file = self.cache_dir / "profile_{}.json".format(self.uin)
        self.log = log or SilentLog()
        self.debug = debug
        self.retry = retry
        self.refresh_key = ""
        self.login_type = ""
        self.nick = ""
        self._profile_loaded = False
        if not fresh:
            cached = self._read_cache()
            if cached and self._cache_is_stale(cached):
                self.log("凭证", "uin={} 配置里的 key 比续期缓存新，忽略旧缓存".format(mask(self.uin)))
                cached = None
            if cached:
                self.key = cached["key"]
                self.refresh_key = cached.get("refresh_key", "")
                self.login_type = cached.get("login_type", "")
                self.log("凭证", "uin={} 使用缓存中续期后的 key".format(mask(self.uin)))

    # --- 缓存 --------------------------------------------------------------
    def _read_cache(self):
        """缓存格式：第 1 行新 key，第 2 行 JSON（refresh_key / openid / access_token / saved_at）。"""
        try:
            lines = self.cache_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        if not lines:
            return None
        key = lines[0].strip()
        if not key or not key.startswith("Q_H_L_"):
            return None
        meta = {}
        if len(lines) > 1:
            try:
                meta = json.loads(lines[1]) or {}
            except ValueError:
                meta = {}
        meta["key"] = key
        return meta

    def _cache_is_stale(self, cached: dict) -> bool:
        """配置里的 key 比续期缓存新（用户刚更新凭证）时，缓存不该遮住它。"""
        if not self.source_key or self.source_key == cached.get("key"):
            return False
        try:
            ck_time = (self.cache_dir / "ck.txt").stat().st_mtime
        except OSError:
            return False
        return ck_time > float(cached.get("saved_at") or 0) + 5

    def try_source_credential(self) -> bool:
        """缓存 key 失效后回退到配置里的原始 key；已相同或无原始 key 则返回 False。"""
        if not self.source_key or self.source_key == self.key:
            return False
        self.key = self.source_key
        self.refresh_key = ""
        self.login_type = ""
        self._profile_loaded = False
        self.log("凭证", "uin={} 回退到配置中的原始 key 重试".format(mask(self.uin)))
        return True

    def _save_cache(self) -> None:
        meta = {
            "refresh_key": self.refresh_key,
            "login_type": self.login_type,
            "saved_at": int(time.time()),
            "saved_at_cn": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.cache_file.write_text(
                self.key + "\n" + json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8")
            try:
                os.chmod(self.cache_file, 0o600)
            except OSError:
                pass
        except OSError as exc:
            self.log("凭证", "缓存写入失败（不影响本次运行）：{}".format(exc))

    # --- HTTP --------------------------------------------------------------
    def _cookie(self) -> str:
        return "qm_keyst={k}; qqmusic_key={k}; p_lskey={k}; uin=o{u}".format(
            k=self.key, u=self.uin)

    def _open(self, url: str, data, headers: dict, tag: str) -> str:
        last = None
        for attempt in range(self.retry + 1):
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                opener = urllib.request.build_opener(proxy_handler())
                with opener.open(req, timeout=env_int("QQMUSIC_TIMEOUT", 20)) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                self.log.raw("RAW/" + tag, raw)
                return raw
            except urllib.error.HTTPError as exc:
                last = exc
                # 4xx 是请求本身的问题，重试没用
                if 400 <= exc.code < 500 and exc.code not in (408, 429):
                    break
            except Exception as exc:                     # noqa: BLE001 网络层任何异常都重试
                last = exc
            if attempt < self.retry:
                self.log("网络", "{} 第 {} 次失败（{}），2s 后重试".format(tag, attempt + 1, redact(last)))
                sleep(2 * (attempt + 1))
        raise QMError("{} 请求失败（重试 {} 次）：{}".format(tag, self.retry, redact(last)))

    def _signed_request(self, tail: str, body, headers: dict, tag: str) -> str:
        """签名通道请求：主站（u6）网络层失败时自动切 u.y 镜像。

        镜像和主站收同一套 comm/sign 参数，只有 host 不同。只在**网络层**失败时切换；
        业务码（包括 2000 登录失效）原样往上抛，避免把「凭证错」误判成「站点挂了」。
        """
        urls = [API_SIGNED + tail]
        if API_SIGNED_FALLBACK and API_SIGNED_FALLBACK != API_SIGNED:
            urls.append(API_SIGNED_FALLBACK + tail)
        # 主站一旦网络层不可达就「粘住」镜像 30 分钟，避免每次请求都白等两轮重试
        if len(urls) > 1 and time.time() < getattr(self, "_mirror_until", 0):
            urls.reverse()
        last = None
        for idx, url in enumerate(urls):
            try:
                raw = self._open(url, body, headers, tag)
                if len(urls) > 1 and url.startswith(API_SIGNED_FALLBACK) and idx == 0:
                    self._mirror_until = time.time() + 1800
                return raw
            except QMError as exc:
                last = exc
                if idx + 1 < len(urls):
                    host = urllib.parse.urlparse(urls[-1]).netloc
                    self.log("网络", "{} 主站不可达（{}），改用镜像 {} 重试".format(
                        tag, redact(str(exc))[:90], host))
                    if len(urls) > 1:
                        self._mirror_until = time.time() + 1800
        raise last

    @staticmethod
    def _pick(payload: dict, req_key: str) -> dict:
        """从回包里取业务节点：优先 req_key，兼容 req1 / 模块名直挂两种老格式。"""
        node = payload.get(req_key)
        if isinstance(node, dict):
            return node
        if isinstance(payload.get("req1"), dict):
            return payload["req1"]
        for value in payload.values():
            if isinstance(value, dict) and ("data" in value or "code" in value):
                return value
        return {}

    def _check(self, payload: dict, node: dict, tag: str) -> dict:
        """统一判定登录态：外层 code 与业务 code 都要看。

        2000 是常规的「登录态失效」；1000 是凭证本身不合法（抓错了/被服务端判死），
        这两种都当凭证问题往上抛，交给上层触发续期或提示重抓，而不是当普通业务失败吞掉。
        """
        outer = payload.get("code")
        inner = node.get("code")
        if outer == CODE_LOGIN_EXPIRED or inner == CODE_LOGIN_EXPIRED:
            raise LoginExpired("登录态失效（code 2000）：qm_keyst 已过期，需要重新抓取", 2000)
        if CODE_AUTH_INVALID in (outer, inner):
            raise LoginExpired("凭证无效（code {}）：qm_keyst 不是有效的登录态".format(
                CODE_AUTH_INVALID), CODE_AUTH_INVALID)
        if outer not in (0, None) or inner not in (0, None):
            # 非 0 业务码不一定是登录问题（如会员资格、验证码），不要统一说成鉴权失败
            raise QMError("{} 返回业务码（outer={} inner={}）".format(tag, outer, inner),
                          inner or outer, payload)
        return node

    # --- 通道 --------------------------------------------------------------
    def signed(self, module: str, method: str, param: dict | None = None,
               req_key: str = "req_0", comm_extra: dict | None = None,
               cgi_key: str = "") -> dict:
        """h5 签名通道。返回 req_0 节点（含 data）。"""
        comm = {
            "g_tk": time33(self.key), "uin": int(self.uin),
            "format": "json", "inCharset": "utf-8", "outCharset": "utf-8",
            "notice": 0, "platform": "h5", "needNewCode": 1, "ct": 23, "cv": 0,
        }
        if comm_extra:
            comm.update(comm_extra)
        body = json.dumps({
            "comm": comm,
            req_key: {"module": module, "method": method, "param": param or {}},
        }, separators=(",", ":"))
        if cgi_key:                       # App 端会在 URL 里带上 cgi 名，部分接口缺它会 100018
            tail = "?_webcgikey={}&_={}&sign={}".format(cgi_key, int(time.time() * 1000), zzc(body))
        else:
            tail = "?_={}&sign={}".format(int(time.time() * 1000), zzc(body))
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": self._cookie(),
            "Referer": "https://y.qq.com/",
            "Origin": "https://y.qq.com",
            "User-Agent": UA_WEB,
        }
        raw = self._signed_request(tail, body.encode(), headers, method)
        try:
            payload = json.loads(raw)
        except ValueError:
            raise QMError("{} 响应不是 JSON：{}".format(method, redact(raw[:160])))
        node = self._pick(payload, req_key)
        return self._check(payload, node, method)

    def mina(self, module: str, method: str, param: dict | None = None,
             req_key: str = "req_0") -> dict:
        """小程序通道：comm.authst 鉴权，无签名。返回 req_0 节点。"""
        return self.raw_body({
            "comm": self._mina_comm(),
            req_key: {"module": module, "method": method, "param": param or {}},
        }, req_key, method)

    def _mina_comm(self) -> dict:
        return {
            "uin": int(self.uin), "authst": self.key, "mina": 1,
            "appid": MINA_APPID, "ct": 29, "cv": 0, "format": "json",
        }

    def app(self, module: str, method: str, param: dict | None = None,
            ct: int = 23, cv: int = 0, mesh: str = "DevopsBase",
            cgi_key: str = "", req_key: str = "req_0") -> dict:
        """App 活动中心通道（ct/mesh_devops 决定后台服务），返回 req_0 节点。"""
        comm = {
            "g_tk": time33(self.key), "uin": int(self.uin), "format": "json",
            "inCharset": "utf-8", "outCharset": "utf-8", "notice": 0,
            "platform": "h5", "needNewCode": 1, "ct": ct, "cv": cv,
        }
        if mesh:
            comm["mesh_devops"] = mesh
        body = json.dumps({
            "comm": comm,
            req_key: {"module": module, "method": method, "param": param or {}},
        }, separators=(",", ":"))
        tail = "?_webcgikey={}&_={}&sign={}".format(
            urllib.parse.quote(cgi_key or method), int(time.time() * 1000), zzc(body))
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": "uin=o{}; qm_keyst={}".format(self.uin, self.key),
            "Referer": "https://y.qq.com/",
            "Origin": "https://y.qq.com",
            "User-Agent": UA_WEB,
        }
        raw = self._signed_request(tail, body.encode(), headers, method)
        try:
            payload = json.loads(raw)
        except ValueError:
            raise QMError("{} 响应不是 JSON：{}".format(method, redact(raw[:160])))
        node = self._pick(payload, req_key)
        return self._check(payload, node, method)

    def multi(self, calls, channel: str = "mina", ct: int = 23, cv: int = 0,
              mesh: str = "DevopsBase") -> dict:
        """一次请求塞多个 req_N（签到状态 + 任务列表这种），返回 {req_key: node}。

        外层 code 判定登录态；单个节点的 code 交给调用方判断（有的节点失败不影响别的）。
        """
        if channel == "mina":
            comm = self._mina_comm()
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Cookie": self._cookie(),
                "Referer": "https://y.qq.com/",
                "User-Agent": UA_MINA,
            }
        else:
            comm = {
                "g_tk": time33(self.key), "uin": int(self.uin), "format": "json",
                "inCharset": "utf-8", "outCharset": "utf-8", "notice": 0,
                "platform": "h5", "needNewCode": 1, "ct": ct, "cv": cv,
            }
            if mesh:
                comm["mesh_devops"] = mesh
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": self._cookie(),
                "Referer": "https://y.qq.com/",
                "Origin": "https://y.qq.com",
                "User-Agent": UA_WEB,
            }
        body: dict = {"comm": comm}
        for req_key, module, method, param in calls:
            body[req_key] = {"module": module, "method": method, "param": param or {}}
        payload_text = json.dumps(body, separators=(",", ":"))
        tag = calls[0][2] if calls else "multi"
        if channel == "mina":
            raw = self._open(API_MINA, payload_text.encode(), headers, tag)
        else:
            tail = "?_webcgikey={}&_={}&sign={}".format(
                urllib.parse.quote(tag), int(time.time() * 1000), zzc(payload_text))
            raw = self._signed_request(tail, payload_text.encode(), headers, tag)
        try:
            payload = json.loads(raw)
        except ValueError:
            raise QMError("{} 响应不是 JSON：{}".format(tag, redact(raw[:160])))
        outer = payload.get("code")
        if outer == CODE_LOGIN_EXPIRED:
            raise LoginExpired("登录态失效（code 2000）", 2000)
        if outer == CODE_AUTH_INVALID:
            raise LoginExpired("凭证无效（code 1000）", CODE_AUTH_INVALID)
        if outer not in (0, None):
            raise QMError("{} 外层鉴权失败（code={}）".format(tag, outer), outer, payload)
        nodes = {req_key: (payload.get(req_key) or {}) for req_key, *_ in calls}
        inner_codes = [n.get("code") for n in nodes.values() if isinstance(n, dict)]
        if inner_codes and all(code == CODE_AUTH_INVALID for code in inner_codes):
            raise LoginExpired("凭证无效（code 1000）：qm_keyst 不是有效的登录态",
                               CODE_AUTH_INVALID)
        return nodes

    def raw_body(self, body: dict, req_key: str, tag: str) -> dict:
        """任意 body 直发（多层 req_0/req_1 合并查询、模块名直挂都靠它）。"""
        payload_text = json.dumps(body, separators=(",", ":"))
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Cookie": self._cookie(),
            "Referer": "https://y.qq.com/",
            "User-Agent": UA_MINA,
        }
        raw = self._open(API_MINA, payload_text.encode(), headers, tag)
        try:
            payload = json.loads(raw)
        except ValueError:
            raise QMError("{} 响应不是 JSON：{}".format(tag, redact(raw[:160])))
        node = self._pick(payload, req_key)
        return self._check(payload, node, tag)

    # --- 续期 --------------------------------------------------------------
    def refresh(self) -> bool:
        """用当前 musickey 换新 key。失败不抛异常：沿用旧 key 继续跑。"""
        # 只用 musickey + expired_in：这是底稿 cbywyz/ha-qqmusic-checkin 实测可无限续的组合。
        # refresh_key 是 App 抓包才有的长期凭据，我们从 `uin#qm_keyst` 拿不到，故不混用。
        param = {"expired_in": 7776000, "musicid": int(self.uin), "musickey": self.key}
        result = self._qq_login(param)
        new_key = result.get("musickey") or result.get("musickey_") or ""
        if isinstance(result.get("data"), dict):        # 老格式 data.musickey
            new_key = new_key or result["data"].get("musickey", "")
        if new_key and new_key != self.key:
            self.key = new_key
            self.refresh_key = result.get("refresh_key") or self.refresh_key
            self._save_cache()
            self.log("续期", "musickey 已刷新并写入 {}".format(self.cache_file.name))
            return True
        if new_key == self.key:
            self._save_cache()
            self.log("续期", "key 未变化（服务端认为仍在有效期）")
            return True
        self.log("续期", "未取得新 key，沿用当前 key（失效时需重新抓包）")
        return False

    def _qq_login(self, param: dict, tag: str = "refresh") -> dict:
        data_str = json.dumps({"req1": {
            "module": "QQConnectLogin.LoginServer", "method": "QQLogin", "param": param,
        }}, separators=(",", ":"))
        tail = "?sign={}&format=json&inCharset=utf8&outCharset=utf-8&data={}".format(
            zzc(data_str), urllib.parse.quote(data_str))
        headers = {
            "Cookie": self._cookie(), "Referer": "https://y.qq.com/",
            "Origin": "https://y.qq.com", "User-Agent": UA_WEB,
        }
        try:
            raw = self._signed_request(tail, None, headers, "QQLogin/" + tag)
            payload = json.loads(raw)
        except Exception as exc:                        # noqa: BLE001 续期失败不影响主流程
            self.log("续期", "{} 请求异常（沿用当前 key）：{}".format(tag, redact(exc)))
            return {}
        node = self._pick(payload, "req1")
        data = node.get("data") or {}
        if not isinstance(data, dict):
            return {}
        return data

    # --- 账号信息 ----------------------------------------------------------
    def profile(self, live: bool = True) -> dict:
        """取昵称/会员状态。失败退到本地缓存，再失败用「账号N」。"""
        if self._profile_loaded:
            return self._profile
        cached = read_json(self.profile_file, {}) or {}
        info = {}
        if live:
            info = self._fetch_profile()
        if not info and cached:
            info = {"nick": cached.get("nick", ""), "from_cache": True}
        if not info:
            info = {"nick": ""}
        info["nick"] = clean_nick(info.get("nick"))
        self._profile = info
        if info.get("nick"):
            self.nick = info["nick"]
            self.account.nick = info["nick"]
            write_json(self.profile_file, {"nick": info["nick"], "ts": int(time.time())})
        self._profile_loaded = True
        return info

    _profile: dict = {}

    def _fetch_profile(self) -> dict:
        # 候选 1：小程序通道 GetLoginUserInfo（回包 data.info.nick）
        try:
            node = self.mina("music.UserInfo.userInfoServer", "GetLoginUserInfo", {},
                             req_key="music.UserInfo.userInfoServer")
            data = node.get("data") or {}
            if isinstance(data, dict):
                found = _find_nick(data)
                if found:
                    return {"nick": found, "raw": data}
        except LoginExpired:
            raise
        except QMError as exc:
            self.log("账号", "昵称接口(小程序)不可用：{}".format(redact(exc)))
        # 候选 2：h5 签名通道
        try:
            node = self.signed("music.UserInfo.userInfoServer", "GetUserInfo",
                               {"userinfo": {"uin": int(self.uin), "type": 1}})
            found = _find_nick(node.get("data") or {})
            if found:
                return {"nick": found}
        except LoginExpired:
            raise
        except QMError as exc:
            self.log("账号", "昵称接口(h5)不可用：{}".format(redact(exc)))
        return {}

    # --- 体检 --------------------------------------------------------------
    def verify(self) -> tuple:
        """只读校验凭证：返回 (valid, 说明)。code 2000 才算失效。"""
        try:
            node = self.mina("music.UserInfo.userInfoServer", "GetLoginUserInfo", {},
                             req_key="music.UserInfo.userInfoServer")
            data = node.get("data") or {}
            nick = _find_nick(data) or ""
            return True, "凭证有效" + ("（{}）".format(nick) if nick else "")
        except LoginExpired as exc:
            return False, str(exc)
        except QMError as exc:
            # 昵称接口不通不代表 key 废了，再用福利站签到查询探一次（只读）
            try:
                self.signed("music.vipcgi.RenewalPlaySignInCgi", "GetMonthSignInData",
                            {"month": int(now_cn().strftime("%Y%m"))})
                return True, "凭证可用（昵称接口异常：{}）".format(redact(exc))
            except LoginExpired as exc2:
                return False, str(exc2)
            except QMError as exc2:
                return False, "无法确认凭证状态：{}".format(redact(exc2))


def _find_nick(data) -> str:
    """在回包里找昵称：nick / nickname / name，限深度 4，避免扫大对象。"""
    wanted = ("nick", "nickname", "nickName", "name")
    stack = [(data, 0)]
    while stack:
        node, depth = stack.pop(0)
        if depth > 4:
            continue
        if isinstance(node, dict):
            for key in wanted:
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    if key == "name" and not node.get("uin") and not node.get("logo"):
                        continue          # name 太泛，得有 uin/logo 佐证才认
                    return value.strip()
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            for value in node[:10]:
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
    return ""


# ==========================================================================
#  合并自 qm_tasks.py
# ==========================================================================

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ音乐签到脚本 · 业务层（11 个模块，一个模块一个方法）。

本文件被 QQ音乐签到.py 导入，**不要**在头部写 cron 注释（AutoAddCron 会多建任务）。

接口来源
  * 会员福利站那一套（vipcgi / lvz / StarWish）来自底稿 cbywyz/ha-qqmusic-checkin 的
    QQ音乐签到.py，已在线上长期验证。
  * 金币中心 / 活动中心那几条来自 MaYIHEI/paperclip 的 qqmusic.js（Loon 写法），
    这里只移植「读状态 + 领已完成任务的奖」，不含任何进度上报（TaskActDataReport）。

统一约定
  * 每个方法返回 Result，不改全局状态，不抛异常给调用方（checkin 那边逐个 try 兜底）。
  * check_only=True 时只读：绝不调用任何会改变账号状态的接口。
  * 已签 / 已领一律 Result(ok=True, skipped=True)，这样重复跑不会重复领，也不会误报失败。
"""




# 会员福利站（h5 签名通道）
MOD_LVZ = "music.lvz.MuFest13TaskSvr"
MOD_SIGN = "music.vipcgi.RenewalPlaySignInCgi"
MOD_STAR = "music.vipcgi.StarWishTaskCgi"
MOD_STAR_LOTTERY = "music.vipcgi.StarWishLotteryCgi"
MOD_COUPON = "music.vipcgi.VipRenewalCouponCgi"
MOD_MONTH_GIFT = "music.vipcgi.VipRenewalMonthGiftCgi"
MOD_RENEW_LOTTERY = "music.vipcgi.VipRenewalLotteryCgi"

# 金币中心 / 活动中心（小程序或 App 活动通道）
MOD_COIN_SIGN = "music.actCenter.ActCenterSignNewSvr"
MOD_FLOOR = "music.activeCenter.FloorManagerSvr"
MOD_ACT_TASK = "music.activeCenter.ActTaskNewSvr"
MOD_COIN_LOTTERY = "music.actCenter.CoinLotterySvr"
MOD_RED_PACKET_RAIN = "music.actCenter.RedPacketRainSvr"

# 乐迷勋章（h5 勋章页同源签名通道，纯 HTTP 可上报完成）
MOD_FAN_TASK = "music.medalHall.MedalTaskSrv"
MOD_FAN_RANK = "music.medalHall.MedalRankListSrv"
MOD_FAN_PRAISE = "music.medalHall.MedalAppreciationSrv"
MOD_AI_ROLE = "music.aiPlayerCompanion.AiPlayerCompanionRoleSrv"

# 乐迷任务里可直接用 CgiReportCondition(TaskType) 上报完成的免费类型
# 实测：仅这几个类型带「空 ExtInfoStr」上报即可完成（分享/浏览/日历）；
# receive_medal / song_reward / mp_reward_light 等需额外 ExtInfo 参数，纯 HTTP 不做。
FAN_REPORTABLE = (
    "share_song", "share_medal", "page_browsed", "page_browsed_qq_group",
    "calendar_reminder",
)
# 需要专用接口的类型
FAN_AI_ROLE = "set_medal_role_ai_player_singer"
FAN_PRAISE = "medal_praised_singer"
FAN_AI_ROLE_ID = 204            # SelectAiRole 默认 AI 歌手角色

# 星愿赛季默认 seasonID：ListStarWishTask 偶尔回 seasonID=0/空，但那不代表
# 「本赛季未开放」；ref 版底稿用 `or 7` 兜底，同账号同一天能正常查到券与激励档位。
DEFAULT_SEASON = 7

COUPON_TASK_TYPE = 502          # 星愿任务里 taskType=502 才是「领礼券」
COUPON_STATUS_READY = 1         # 礼券可领
COUPON_STATUS_DONE = 2          # 礼券已领
COUPON_STATUS_GONE = 3          # 已领完


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _data(node: dict) -> dict:
    return (node or {}).get("data") or {}


def _code(node: dict):
    return (node or {}).get("code")


def _ok(node: dict) -> bool:
    """节点级成功判定：外层 code 与 data.retCode 都必须是 0（缺字段按成功算）。"""
    if _code(node) not in (0, None):
        return False
    ret = _data(node).get("retCode")
    return ret in (0, None)


def _ret(data: dict):
    return data.get("retCode", data.get("Ret"))


def _is_need_verify(exc) -> bool:
    """异常是否为「需在 App 内完成安全验证」（腾讯验证码业务码 109999）。"""
    code = str(getattr(exc, "code", "") or "")
    return code == str(CODE_NEED_VERIFY) or str(CODE_NEED_VERIFY) in str(exc)


def _dig_int(data, keys, default=0) -> int:
    """在浅层 + data.Info 里找第一个整数字段（各接口命名不统一）。"""
    pools = [data or {}, (data or {}).get("Info") or {}, (data or {}).get("info") or {}]
    for pool in pools:
        if not isinstance(pool, dict):
            continue
        for key in keys:
            if key in pool:
                try:
                    return int(pool[key])
                except (TypeError, ValueError):
                    continue
    return default


def _prize_name(task: dict) -> str:
    """任务/奖品里的奖品名：PrizeList[0] 的 Name/Desc，兜底空串。"""
    for prize in (task or {}).get("PrizeList") or []:
        if not isinstance(prize, dict):
            continue
        name = prize.get("Name") or prize.get("Desc") or prize.get("prizeName")
        if name:
            return clean_nick(name)
    return ""


def _task_label(task: dict) -> str:
    name = clean_nick((task or {}).get("Name") or (task or {}).get("Title") or "")
    return name or (task or {}).get("ID") or "任务"


def _task_id(task: dict):
    return (task or {}).get("ID") or (task or {}).get("TaskID") or (task or {}).get("taskID")


def _continue_tasks(data: dict) -> list:
    """签到类接口的 ContinueTaskList → 任务 dict 列表。"""
    task_list = ((data.get("TaskListInfo") or {}).get("TaskList") or {})
    raw = task_list.get("ContinueTaskList") or task_list.get("TaskList") or {}
    if isinstance(raw, dict):
        return [v for v in raw.values() if isinstance(v, dict)]
    if isinstance(raw, list):
        return [v for v in raw if isinstance(v, dict)]
    return []


# --------------------------------------------------------------------------
# 业务实现
# --------------------------------------------------------------------------

class Tasks:
    def __init__(self, client, log):
        self.c = client
        self.log = log
        # 跨模块复用的上下文：星愿赛季、月度签到天数
        self.season = None
        self.signed_days = 0
        self.season_score = 0

    def _fan_medals(self):
        service = "music.medalHall.MedalHallHomepageSrv"
        header = _data(self.c.signed(service, "GetHomepageHeader", {
            "EncUin": "", "IsQueryTabDetail": True, "TabID": 2, "SupportCardStyle": True,
        }))
        self._fan_owner = header.get("EncUin")
        modules = (header.get("TabInfo") or {}).get("ModuleList")
        if not isinstance(modules, list):
            raise QMError("勋章首页缺少乐迷列表")
        medals = {}
        for module in modules:
            page = module
            cursor_info = module.get("Style") or {}
            visited = set()
            while True:
                for medal in page.get("MedalList") or []:
                    mid = medal.get("MedalID")
                    if mid and str(medal.get("SubType")) == "201":
                        medals[str(mid)] = medal.get("Name") or str(mid)
                if not cursor_info.get("HasNext"):
                    break
                cursor = cursor_info.get("LastPos")
                if not cursor or cursor in visited:
                    raise QMError("乐迷勋章分页位置无效")
                visited.add(cursor)
                page = _data(self.c.signed(service, "GetModuleDetail", {
                    "EncUin": header.get("EncUin", ""), "ModuleID": module["ModuleID"],
                    "PageSize": 20, "LastPos": cursor, "SupportCardStyle": True,
                }))
                if not isinstance(page.get("MedalList"), list):
                    raise QMError("乐迷勋章分页缺少列表")
                cursor_info = page
        return medals

    @staticmethod
    def _fan_album_id(task):
        link = str(task.get("BtnJumpURL") or "")
        if not link.startswith("qqmusic://qq.com/ui/album?"):
            return None
        query = urllib.parse.parse_qs(link.partition("?")[2])
        try:
            target = json.loads(query.get("p", [""])[0])
        except ValueError:
            return None
        album = str(target.get("id")) if isinstance(target, dict) else ""
        return album if re.fullmatch(r"[1-9][0-9]{0,17}", album) else None

    def _fan_album_saved(self, album):
        if not self._fan_owner:
            raise QMError("勋章主页缺少账号标识，无法核验收藏")
        offset = 0
        for _ in range(100):
            page = _data(self.c.signed("music.musicasset.AlbumFavRead", "CgiGetAlbumFavInfo", {
                "euin": self._fan_owner, "offset": offset, "size": 30,
            }))
            rows = page.get("v_list")
            if not isinstance(rows, list) or page.get("hide") not in (False, 0):
                raise QMError("专辑收藏列表不可读")
            if any(isinstance(row, dict) and str(row.get("id")) == album for row in rows):
                return True
            if str(page.get("hasmore")) == "0":
                return False
            if str(page.get("hasmore")) != "1" or not rows:
                raise QMError("专辑收藏分页状态异常")
            offset += len(rows)
        raise QMError("超过收藏查询页数上限，未能核实专辑")

    def _fan_personal_value(self, mid):
        try:
            page = _data(self.c.signed(MOD_FAN_RANK, "GetRankTabDetail", {
                "MedalID": mid, "TabID": 1, "FirstPageSize": 1, "From": 1, "Target": "",
            }))
        except LoginExpired:
            raise
        except QMError:
            return None
        card = (page.get("Detail") or {}).get("FixedInfo") or {}
        if not self._fan_owner or card.get("ItemID") != self._fan_owner:
            return None
        for item in card.get("DescList") or []:
            match = re.fullmatch(r"乐迷值\s*([0-9]+)", str(item.get("Desc"))) if isinstance(item, dict) else None
            if match:
                return int(match.group(1))
        return None

    def fan_album(self, check_only: bool = False) -> Result:
        key = "fan_album"
        name = MODULE_LABELS[key]
        album = os.environ.get("QQMUSIC_FAN_ALBUM_ID", "").strip()
        automatic = album == "auto"
        if not automatic and not re.fullmatch(r"[1-9][0-9]{0,17}", album):
            return Result(key, name, False, "QQMUSIC_FAN_ALBUM_ID 需填写专辑编号，或填 auto 每次选一张")
        medals = self._fan_medals()
        if not automatic and self._fan_album_saved(album):
            return Result(key, name, True, "专辑 {} 已在本人收藏列表，本次未重复收藏".format(album), skipped=True)
        for mid, singer in medals.items():
            def match(rows):
                return next((t for t in rows if t.get("TaskType") == "fav_new_album"
                             and self._fan_album_id(t) == album), None)

            rows = self._fan_task_list(mid)
            if automatic:
                task = None
                for candidate in rows:
                    if (candidate.get("TaskType") != "fav_new_album" or str(candidate.get("Status")) not in ("0", "1")
                            or str(candidate.get("AchievedTimes")) != "0"):
                        continue
                    candidate_id = self._fan_album_id(candidate)
                    if candidate_id and not self._fan_album_saved(candidate_id):
                        task, album = candidate, candidate_id
                        break
            else:
                task = match(rows)
            if not task:
                continue
            if str(task.get("Status")) not in ("0", "1") or str(task.get("AchievedTimes")) != "0":
                return Result(key, name, True, "该专辑无待完成收藏任务", skipped=True)
            label = "{} · 专辑 {}".format(singer, album)
            if check_only:
                return Result(key, name, True, label + " · 有收藏任务", skipped=True)
            before_value = self._fan_personal_value(mid)
            node = self.c.signed("music.musicasset.AlbumFavWrite", "FavAlbum", {"v_albumId": [int(album)]})
            reply = _data(node)
            if str(reply.get("result")) != "0" or reply.get("v_failedAlbumId") or reply.get("v_failedAlbumMid"):
                raise QMError(label + " · 收藏接口未确认成功")
            rows = self._fan_task_list(mid)
            task_id = task.get("TaskID")
            # 完成后的按钮可能没有专辑链接，用同一勋章的任务编号复查。
            if task_id:
                after = next((t for t in rows if t.get("TaskType") == "fav_new_album"
                              and str(t.get("TaskID")) == str(task_id)
                              and self._fan_album_id(t) in (None, album)), None)
            else:
                after = match(rows)
            saved = self._fan_album_saved(album)
            receipt = "已在本人收藏列表" if saved else "收藏请求已提交，列表暂未查到"
            counted = after and (str(after.get("Status")) == "2" or str(after.get("AchievedTimes")) == "1")
            progress = "勋章任务已计数" if counted else "勋章任务计数待确认"
            after_value = self._fan_personal_value(mid)
            if before_value is not None and after_value is not None:
                progress += "；本人乐迷值 {} → {}（{:+d}）".format(before_value, after_value, after_value - before_value)
            return Result(key, name, saved, "{} · {} · {}".format(label, receipt, progress))
        return Result(key, name, True, "当前勋章列表没有这张专辑的收藏任务", skipped=True)

    def fan_tasks(self, check_only: bool = False) -> Result:
        key = "fan_tasks"
        medals = self._fan_medals()
        labels = {"0": "默认", "1": "可操作", "2": "已完成", "3": "隐藏", "4": "已结束"}
        counts = {}
        failed = 0
        for mid, singer in medals.items():
            try:
                data = _data(self.c.signed("music.medalHall.MedalTaskSrv", "GetTaskList",
                                           {"From": 1, "MedalID": mid}))
                groups = data.get("Detail")
                if not isinstance(groups, list) or any(not isinstance(g, dict) or
                        not isinstance(g.get("TaskList"), list) for g in groups):
                    raise QMError("乐迷任务列表格式异常")
                for group in groups:
                    for task in group["TaskList"]:
                        state = str(task.get("Status"))
                        label = labels.get(state, "未知状态 " + state)
                        counts[label] = counts.get(label, 0) + 1
                        if state == "1" or (state == "0" and task.get("TaskType") in (
                            "follow_singer", "fav_new_album", "play_guess", "listen_song",
                            "farm_game_plant_fan_flower", "mini_game_singer", "ai_sing_singer",
                            "ai_write_song_singer", "song_reward",
                        )):
                            done, total = task.get("AchievedTimes"), task.get("TotalTimes")
                            progress = ""
                            if done is not None and total is not None:
                                progress = " · 进度 {}/{}".format(done, total)
                            if task.get("TaskType") == "fav_new_album":
                                album = self._fan_album_id(task)
                                if album:
                                    progress += " · 专辑 {} · {}".format(album, task["BtnJumpURL"])
                            self.log("乐迷任务", "{} · {} · {}{}".format(
                                singer, task.get("Title"), task.get("BtnName") or label, progress))
            except LoginExpired:
                raise
            except QMError as exc:
                self.log("乐迷任务", "{}：{}".format(singer, redact(exc)[:100]))
                failed += 1
        detail = "已查询 {}/{} 枚，任务 {} 条".format(len(medals) - failed, len(medals), sum(counts.values()))
        if counts:
            detail += "（{}）".format("、".join("{} {}".format(k, v) for k, v in counts.items()))
        return Result(key, MODULE_LABELS[key], not failed, detail, skipped=not failed)

    def fan_guard(self, check_only: bool = False) -> Result:
        key = "fan_guard"
        service = "music.medalHall.MedalSignInSrv"
        medals = self._fan_medals()
        done = pending = signed = unfollowed = failed = 0
        for mid, singer in medals.items():
            param = {"MedalID": mid}
            try:
                detail = _data(self.c.signed(service, "GetSignInDetailPage", param))
                state = str(detail.get("HasSignIn"))
                if state == "1":
                    done += 1
                elif state != "0":
                    raise QMError("无法确认守护状态")
                elif check_only:
                    pending += 1
                else:
                    self.c.signed(service, "SignIn", dict(param, NeedMedalFanValue=1, SignInMode=1))
                    after = _data(self.c.signed(service, "GetSignInDetailPage", param))
                    if str(after.get("HasSignIn")) != "1":
                        raise QMError("提交后仍未确认守护")
                    signed += 1
            except LoginExpired:
                raise
            except QMError as exc:
                if exc.code == CODE_FAN_SINGER_NOT_FOLLOWED:
                    unfollowed += 1
                    self.log("乐迷守护", "{}：未关注，跳过守护".format(singer))
                    continue
                self.log("乐迷守护", "{}：{}".format(singer, redact(exc)[:100]))
                failed += 1
        detail = "共 {} 枚，已守护 {}，本次守护 {}，待守护 {}，未关注 {}，失败 {}".format(
            len(medals), done, signed, pending, unfollowed, failed)
        return Result(key, MODULE_LABELS[key], not failed, detail, skipped=not signed and not failed)

    # -- 乐迷任务自动完成（纯 HTTP 上报）-------------------------------------
    def _fan_report(self, mid, ttype, ext=""):
        """CgiReportCondition 上报一条免费任务。未关注歌手抛 44005。

        只传 TaskType + MedalID：多传空的 GroupKeyType/ExtInfoStr 会被服务端判 10014。
        """
        param = {"TaskType": ttype, "MedalID": mid}
        if ext:
            param["ExtInfoStr"] = ext
        self.c.signed(MOD_FAN_TASK, "CgiReportCondition", param)

    def _fan_task_list(self, mid):
        detail = _data(self.c.signed(MOD_FAN_TASK, "GetTaskList", {"From": 1, "MedalID": mid}))
        tasks = []
        for g in (detail.get("Detail") or []):
            if isinstance(g, dict):
                tasks.extend(t for t in (g.get("TaskList") or []) if isinstance(t, dict))
        return tasks

    def _fan_praise(self, mid, need=3):
        """点赞任务：取全球总榜用户，逐个 PraiseMedal，最多点 12 个。"""
        if getattr(self, "_praise_capped", False):
            return 0
        data = _data(self.c.signed(MOD_FAN_RANK, "GetRankTabDetail", {
            "MedalID": mid, "TabID": 1, "FirstPageSize": 20, "From": 1, "Target": "",
        }))
        items = ((data.get("Detail") or {}).get("ItemList")) or []
        done = 0
        for item in items:
            enc = item.get("ItemID") or item.get("EncUin")
            if not enc:
                continue
            try:
                self.c.signed(MOD_FAN_PRAISE, "PraiseMedal",
                              {"From": 1, "Oper": 1, "MedalID": mid, "EncUin": enc})
                done += 1
                sleep(0.1)
            except QMError as e:
                if getattr(e, "code", None) in (10009, "10009"):
                    self._praise_capped = True     # 账号级「点过很多赞」，本次运行不再点
                    break
                continue
            if done >= max(need, 3) + 6:
                break
        return done

    def _fan_finish(self, mid, task):
        """按任务自身的 ExtInfoStr / 次数完成一条乐迷任务（尽力一次）。"""
        ty = str(task.get("TaskType") or "")
        if ty in ("share_song", "share_medal"):
            need = 1
            try:
                need = max(1, int(task.get("TotalTimes") or 1) - int(task.get("AchievedTimes") or 0))
            except (TypeError, ValueError):
                need = 1
            ext = task.get("ExtInfoStr") or "{}"
            for _ in range(min(need, 12)):
                self._fan_report(mid, ty, ext)
                sleep(0.12)
        elif ty in FAN_REPORTABLE:
            ext = (task.get("ExtInfoStr") or "{}").replace("{medalID}", mid)
            self._fan_report(mid, ty, ext)
        elif ty == FAN_AI_ROLE:
            self.c.signed(MOD_AI_ROLE, "SelectAiRole",
                          {"roleId": FAN_AI_ROLE_ID, "bizID": mid})
        elif ty == FAN_PRAISE:
            self._fan_praise(mid)

    def fan_auto(self, check_only: bool = False) -> Result:
        key = "fan_auto"
        medals = self._fan_medals()
        handled = done = notdone = unfollowed = failed = unsupported = 0
        gained = 0
        budget = env_int("QQMUSIC_FAN_BUDGET", 300)
        started = time.time()
        for mid, singer in medals.items():
            if budget and time.time() - started > budget:
                self.log("乐迷任务", "已达 {}s 时间预算，提前结束（其余勋章下次再跑）".format(budget))
                break
            try:
                tasks = self._fan_task_list(mid)
                pending = [t for t in tasks if str(t.get("Status")) != "2"]
                if not pending:
                    continue
                todo = [t for t in pending if str(t.get("TaskType") or "") in FAN_REPORTABLE
                        or str(t.get("TaskType") or "") in (FAN_AI_ROLE, FAN_PRAISE)]
                unsupported += len(pending) - len(todo)
                if not todo or check_only:
                    continue
                handled += 1
                for task in todo:
                    try:
                        self._fan_finish(mid, task)
                    except LoginExpired:
                        raise
                    except QMError as exc:
                        if exc.code == CODE_FAN_SINGER_NOT_FOLLOWED:
                            raise
                        failed += 1
                after = {str(t.get("TaskID")): t for t in self._fan_task_list(mid)}
                done_here = 0
                for task in todo:
                    hit = after.get(str(task.get("TaskID")))
                    if hit and str(hit.get("Status")) == "2":
                        done_here += 1
                        try:
                            gained += int(task.get("AwardFanValue") or 0)
                        except (TypeError, ValueError):
                            pass
                done += done_here
                notdone += len(todo) - done_here
                if getattr(self.log, "debug_enabled", False):
                    self.log("乐迷任务", "{}：完成 {}/{}，累计 {}+{}".format(
                        singer, done_here, len(todo), done, gained))
            except LoginExpired:
                raise
            except QMError as exc:
                if exc.code == CODE_FAN_SINGER_NOT_FOLLOWED:
                    unfollowed += 1
                    continue
                self.log("乐迷任务", "{}：{}".format(singer, redact(exc)[:100]))
                failed += 1
        detail = "{} 枚勋章，处理 {} 枚，完成 {} 条任务，乐迷值 +{}，未完成 {}，未关注 {}，失败 {}，其余需 App {}".format(
            len(medals), handled, done, gained, notdone, unfollowed, failed, unsupported)
        return Result(key, MODULE_LABELS[key], True, detail,
                      gained=gained, skipped=not done)

    # -- 1. 任务中心每日签到 -------------------------------------------------
    def task_center_sign(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["task_center_sign"]
        data = _data(self.c.signed(MOD_LVZ, "EveryDaySignLvzScore", {"Cmd": "qry"}))
        ret = _ret(data)
        score = _dig_int(data, ("Total", "Score", "LvzScore", "TotalScore"), -1)
        score_txt = "，当前成长值 {}".format(score) if score > 0 else ""
        if ret == 20019:
            return Result("task_center_sign", name, True, "今日已签" + score_txt, skipped=True)
        if ret in (0, 20028):      # 20028 =「今天还未领取」，是正常态不是错误
            pass
        elif ret is not None:
            return Result("task_center_sign", name, False, "查询失败（Ret={}）".format(ret))
        if check_only:
            return Result("task_center_sign", name, True, "今日未签" + score_txt, skipped=True)

        after = _data(self.c.signed(MOD_LVZ, "EveryDaySignLvzScore", {"Cmd": "get"}))
        ret2 = _ret(after)
        if ret2 == 0:
            new_score = _dig_int(after, ("Total", "Score", "LvzScore", "TotalScore"), score)
            if new_score <= 0:                 # get 回包常不带总分，再查一次拿真实成长值
                try:
                    again = _data(self.c.signed(MOD_LVZ, "EveryDaySignLvzScore", {"Cmd": "qry"}))
                    new_score = _dig_int(again, ("Total", "Score", "LvzScore", "TotalScore"), 0)
                except Exception:              # noqa: BLE001 查不到就按 0 处理，不影响签到结果
                    new_score = 0
            gained = max(0, new_score - score) if score >= 0 and new_score else 0
            tail = "，当前成长值 {}".format(new_score) if new_score > 0 else ""
            return Result("task_center_sign", name, True,
                          ("签到成功 +{} 成长值".format(gained) if gained else "签到成功") + tail,
                          gained=gained)
        if ret2 == 20019:
            return Result("task_center_sign", name, True, "今日已签" + score_txt, skipped=True)
        return Result("task_center_sign", name, False, "签到失败（Ret={}）".format(ret2))

    # -- 2. 福利站每日签到（会员） -------------------------------------------
    def vip_sign(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["vip_sign"]
        # 注意：month 必须是 int。传字符串会被服务端判成非法参数并回 10006（伪装成鉴权失败）
        month = int(now_cn().strftime("%Y%m"))
        today = now_cn().day
        data = _data(self.c.signed(MOD_SIGN, "GetMonthSignInData", {"month": month}))
        days = [d for d in (data.get("days") or []) if isinstance(d, dict)]
        signed = [d for d in days if int(d.get("signInStatus") or 0) == 2]
        monthly = data.get("monthly") or {}
        try:
            total = int(monthly.get("signedDays") or monthly.get("totalSignedDays") or len(signed))
        except (TypeError, ValueError):
            total = len(signed)
        self.signed_days = total
        tail = "，本月已签 {}/{} 天".format(total, len(days) or 30)

        if today in [int(d.get("day") or 0) for d in signed]:
            return Result("vip_sign", name, True, "今日已签" + tail, skipped=True,
                          extra={"signed_days": total})
        if check_only:
            return Result("vip_sign", name, True, "今日未签" + tail, skipped=True,
                          extra={"signed_days": total})

        try:
            node = self.c.signed(MOD_SIGN, "RenewalPlaySignIn", {})
        except LoginExpired:
            raise
        except QMError as exc:
            if exc.code == CODE_ALREADY_SIGNED:
                return Result("vip_sign", name, True, "今日已签" + tail, skipped=True,
                              extra={"signed_days": total})
            if exc.code == CODE_VIP_SIGN_INELIGIBLE:
                # 非会员/不符合参与条件属于服务端资格限制，不是登录或接口故障
                return Result("vip_sign", name, True,
                              "非会员或不符合福利站签到条件，跳过（业务码 {}）".format(exc.code),
                              skipped=True, extra={"signed_days": total})
            raise
        data2 = _data(node)
        if not _ok(node) and _ret(data2) not in (0, CODE_ALREADY_SIGNED):
            return Result("vip_sign", name, False, "签到失败（ret={}）".format(_ret(data2)))
        if _ret(data2) == CODE_ALREADY_SIGNED:
            return Result("vip_sign", name, True, "今日已签" + tail, skipped=True,
                          extra={"signed_days": total})

        gift = ((data2.get("todayIncentive") or {}).get("incentiveName")
                or (data2.get("todayIncentive") or {}).get("name") or "")
        total += 1
        self.signed_days = total
        detail = "签到成功，本月已签 {}/{} 天".format(total, len(days) or 30)
        gained = 0
        m = re.match(r"(\d+)\s*成长值", gift or "")
        if m:
            gained = int(m.group(1))
        if gift:
            detail += "，今日奖励 {}".format(clean_nick(gift))
        return Result("vip_sign", name, True, detail, gained=gained,
                      extra={"signed_days": total})

    # -- 3. 星愿礼券 ---------------------------------------------------------
    def coupon(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["coupon"]
        data = _data(self.c.signed(MOD_STAR, "ListStarWishTask",
                                   {"source": "renewalplay_station"}))
        season = data.get("seasonID") or data.get("seasonId")
        # seasonID=0 / 任务列表里没有 502 条目，都不等于「没有券池」。
        # ref 版实测同一账号同一天能查到 8 张可领券，所以这里不再提前退出，
        # 直接去查券池（与 ref 版 module_coupon 口径一致）。
        self.season = season or DEFAULT_SEASON

        info = _data(self.c.signed(MOD_COUPON, "QueryVipRenewCouponInfo", {}))
        coupons = [c for c in (info.get("couponInfos") or info.get("couponList")
                               or info.get("coupons") or [])
                   if isinstance(c, dict)]
        if not coupons:
            return Result("coupon", name, True, "暂无礼券可领", skipped=True)

        ready = [c for c in coupons if int(c.get("status") or 0) == COUPON_STATUS_READY]
        done_cnt = len([c for c in coupons if int(c.get("status") or 0) in
                        (COUPON_STATUS_DONE, COUPON_STATUS_GONE)])
        stat = "共 {} 张，可领 {} 张，已领 {} 张".format(len(coupons), len(ready), done_cnt)
        if not ready:
            return Result("coupon", name, True, "无待领礼券（{}）".format(stat), skipped=True)
        if check_only:
            return Result("coupon", name, True, "待领 {} 张（{}）".format(len(ready), stat),
                          skipped=True)

        claimed, fail = [], []
        for item in ready[:4]:                       # 一次最多领 4 张，防接口抽风
            coupon_id = item.get("couponID") or item.get("couponId") or item.get("id")
            if not coupon_id:
                continue
            try:
                res = _data(self.c.signed(MOD_COUPON, "ClaimVipRenewCoupon",
                                          {"couponID": coupon_id}))
            except Exception as exc:               # noqa: BLE001 单张失败不影响其它张
                fail.append(str(exc)[:40])
                continue
            code = _ret(res)
            # ClaimVipRenewCoupon 的 data 里通常没有 retCode/Ret（成功时 _ret 回 None），
            # 而 signed() 内部已经把外层/业务 code 校验过，能走到这里就是成功。
            # 以前把 None 当失败，会误报「领取失败」并反复重试同一张券。
            if code in (0, CODE_COUPON_CLAIMED, None):
                title = clean_nick(item.get("couponName") or item.get("name") or "")
                claimed.append(title or str(coupon_id))
            else:
                fail.append("{}:code={}".format(coupon_id, code))
            sleep(0.6)

        if claimed:
            detail = "领取 {} 张：{}".format(len(claimed), "、".join(claimed))
            if fail:
                detail += "（{} 张失败）".format(len(fail))
            return Result("coupon", name, True, detail)
        return Result("coupon", name, False, "礼券领取失败：{}".format("；".join(fail) or "无可用券"))

    # -- 4. 星愿赛季旅程激励 -------------------------------------------------
    def incentives(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["incentives"]
        season = self.season
        if not season:
            season = _data(self.c.signed(MOD_STAR, "ListStarWishTask",
                                         {"source": "renewalplay_station"})).get("seasonID")
            self.season = season
        # seasonID 为空/0 只说明任务列表没带赛季号，不能直接判「本赛季未开放」。
        # 回退到默认赛季先查一次，只有 GetIncentives 本身失败才跳过（与 ref 版口径一致）。
        season = season or DEFAULT_SEASON

        try:
            data = _data(self.c.signed(MOD_STAR_LOTTERY, "GetIncentives", {"seasonID": season}))
        except Exception as exc:                       # noqa: BLE001 seasonID 不匹配/接口异常
            return Result("incentives", name, True,
                          "旅程激励查询失败（seasonID={}）：{}，跳过".format(season, str(exc)[:60]),
                          skipped=True)
        items = [i for i in (data.get("incentives") or data.get("list") or [])
                 if isinstance(i, dict)]
        if not items:
            return Result("incentives", name, True, "本赛季无旅程激励", skipped=True)
        ready = [i for i in items if int(i.get("status") or 0) == 1]
        got = len([i for i in items if int(i.get("status") or 0) in (2, 3)])
        stat = "共 {} 档，可领 {} 档，已领 {} 档".format(len(items), len(ready), got)
        if not ready:
            return Result("incentives", name, True, "无待领激励（{}）".format(stat), skipped=True)
        if check_only:
            return Result("incentives", name, True, "待领 {} 档（{}）".format(len(ready), stat),
                          skipped=True)

        res = _data(self.c.signed(MOD_STAR_LOTTERY, "ClaimIncentives", {"seasonID": season}))
        code = _ret(res)
        if code in (0, None):
            return Result("incentives", name, True, "已领取 {} 档奖励".format(len(ready)))
        return Result("incentives", name, False, "领取失败（ret={}）".format(code), extra=stat)

    # -- 5. 月签满 28 天里程碑 ----------------------------------------------
    def month_milestone(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["month_milestone"]
        month = int(now_cn().strftime("%Y%m"))   # 必须 int，字符串会回 10006
        data = _data(self.c.signed(MOD_SIGN, "GetMonthSignInMilestoneIncentive",
                                   {"month": month}))
        items = [i for i in (data.get("milestoneIncentive") or data.get("incentives")
                             or data.get("list") or []) if isinstance(i, dict)]
        if not items:
            return Result("month_milestone", name, True, "本月无里程碑配置", skipped=True)
        ready = [i for i in items
                 if int(i.get("incentiveStatus") or i.get("status") or 0) == 1]
        stat = "共 {} 档，可领 {} 档".format(len(items), len(ready))
        if not ready:
            return Result("month_milestone", name, True, "暂无可领里程碑（{}）".format(stat),
                          skipped=True)
        # 接口要求带上当月签到天数；天数不够就别硬领（会白跑一次失败）
        sign = _data(self.c.signed(MOD_SIGN, "GetMonthSignInData", {"month": month}))
        days = [d for d in (sign.get("days") or []) if isinstance(d, dict)]
        signed_days = len([d for d in days if int(d.get("signInStatus") or 0) == 2])
        need = max([int(i.get("signInDay") or 0) for i in ready] or [28]) or 28
        if signed_days < need:
            return Result("month_milestone", name, True,
                          "本月已签 {} 天，未达 {} 天门槛（{}）".format(signed_days, need, stat),
                          skipped=True, extra={"signed_days": signed_days})
        if check_only:
            return Result("month_milestone", name, True, "待领 {} 档（{}）".format(len(ready), stat),
                          skipped=True, extra={"signed_days": signed_days})
        node = self.c.signed(MOD_SIGN, "ClaimMilestoneIncentive",
                             {"month": month, "signInDay": signed_days})
        data2 = _data(node)
        code = _ret(data2)
        if _ok(node) or code in (0, None):
            return Result("month_milestone", name, True,
                          "已领取里程碑（本月已签 {} 天）".format(signed_days),
                          extra={"signed_days": signed_days})
        return Result("month_milestone", name, False, "领取失败（ret={}）".format(code))

    # -- 6. 月度好礼池 -------------------------------------------------------
    def monthly_gift(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["monthly_gift"]
        data = _data(self.c.signed(MOD_MONTH_GIFT, "QueryVipRenewalMonthlyGiftPool", {}))
        # 真实结构：data.giftPools[]，每项 {poolType, poolStatus, gift:{giftName,availableStock}}
        pools = [p for p in (data.get("giftPools") or []) if isinstance(p, dict)]
        if not pools and data.get("poolStatus") is not None:
            pools = [data]                                  # 兼容单池老结构
        if not pools:
            return Result("monthly_gift", name, True, "本月无好礼池", skipped=True)

        def _gift(pool):
            return pool.get("gift") or {}

        claimable = [p for p in pools
                     if int(p.get("poolStatus") or 0) == 3
                     and int(_gift(p).get("availableStock") or 0) > 0]
        statuses = "、".join("池{}状态{}库存{}".format(
            p.get("poolType"), p.get("poolStatus"), int(_gift(p).get("availableStock") or 0))
            for p in pools)
        if not claimable:
            soon = min([int(_gift(p).get("nextStockRefreshTime") or 0) for p in pools] or [0])
            tail = ""
            if soon > 0:
                tail = "，下次补货 {}".format(
                    time.strftime("%m-%d %H:%M", time.localtime(soon)))
            return Result("monthly_gift", name, True, "无可领好礼（{}）{}".format(statuses, tail),
                          skipped=True)
        if check_only:
            titles = "、".join(clean_nick(_gift(p).get("giftName") or "好礼") for p in claimable)
            return Result("monthly_gift", name, True, "可领：{}".format(titles), skipped=True)

        got, fail = [], []
        for pool in claimable[:2]:                          # 一次最多领 2 个池，防抽风
            title = clean_nick(_gift(pool).get("giftName") or "好礼")
            param = {"giftPoolType": pool.get("poolType"), "tab": "cjhy"}
            try:
                data2 = _data(self.c.signed(MOD_MONTH_GIFT,
                                            "ReceiveVipRenewalMonthlyGift", param))
            except Exception as exc:                       # noqa: BLE001 单池失败不影响其它池
                fail.append("{}（{}）".format(title, redact(str(exc))[:80]))
                continue
            code = _ret(data2)
            if code in (0, None):
                got.append(title)
            else:
                fail.append("{}（ret={}）".format(title, code))
        if got:
            return Result("monthly_gift", name, True,
                          "领取成功：{}".format("、".join(got)) +
                          ("；失败：{}".format("；".join(fail)) if fail else ""))
        return Result("monthly_gift", name, False, "领取失败：{}".format("；".join(fail)))

    # -- 7. 会员臻享抽奖 -----------------------------------------------------
    def vip_lottery(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["vip_lottery"]
        data = _data(self.c.signed(MOD_RENEW_LOTTERY, "QueryVipRenewDrawInfo", {}))
        try:
            chances = int(data.get("lotteryCount") or data.get("drawCount")
                          or data.get("chance") or 0)
        except (TypeError, ValueError):
            chances = 0
        if chances <= 0:
            return Result("vip_lottery", name, True, "暂无抽奖次数", skipped=True)
        if check_only:
            return Result("vip_lottery", name, True,
                          "可抽 {} 次（未抽，--check 只读）".format(chances), skipped=True)

        prizes, stop = [], ""
        for _ in range(min(chances, 10)):          # 次数是免费的，尽量抽完；10 次/日足够
            try:
                res = _data(self.c.signed(MOD_RENEW_LOTTERY, "DrawVipRenewActivity",
                                          {"lotteryPageType": 1}))
            except LoginExpired:
                raise
            except QMError as exc:
                if exc.code == CODE_VIP_LOTTERY_INELIGIBLE:
                    if not prizes:
                        return Result("vip_lottery", name, True,
                                      "非超级会员或不符合抽奖条件，跳过（业务码 {}）".format(exc.code),
                                      skipped=True)
                    stop = "业务码 {}".format(exc.code)
                    break
                raise
            if _ret(res) not in (0, None):
                stop = "ret={}{}".format(_ret(res),
                                         "（" + clean_nick(res.get("msg") or res.get("Msg") or "") + "）"
                                         if (res.get("msg") or res.get("Msg")) else "")
                break
            prize = (res.get("prize") or {}).get("prizeName") or \
                    (res.get("prize") or {}).get("name") or "已抽奖"
            prizes.append(clean_nick(prize))
            sleep(0.8)
        if not prizes:
            return Result("vip_lottery", name, False, "抽奖失败（无回包或次数不足）")
        return Result("vip_lottery", name, True, "抽奖 {} 次：{}{}".format(
            len(prizes), "、".join(prizes),
            "；随后中止（{}）".format(stop) if stop else ""))

    # -- 8. 金币中心签到 -----------------------------------------------------
    def coin_sign(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["coin_sign"]
        act, scene = COIN_SIGN_ACT_ID, COIN_SIGN_SCENE_ID
        nodes = self.c.multi([
            ("req_0", MOD_COIN_SIGN, "GetSignInSummary", {"ActID": act}),
            ("req_1", MOD_COIN_SIGN, "GetSignInTaskList", {"ActID": act, "ScenesID": scene}),
        ], channel="mina")
        summary = _data(nodes.get("req_0"))
        tasks = _data(nodes.get("req_1"))
        if not _ok(nodes.get("req_1")) and not _ok(nodes.get("req_0")):
            return Result("coin_sign", name, False,
                          "查询失败（code={}/{}）".format(_code(nodes.get("req_0")),
                                                         _code(nodes.get("req_1"))))
        info = tasks.get("Info") or summary.get("Info") or {}
        task_list = _continue_tasks(tasks)
        signed = bool(info.get("IsSignIn"))
        coins = _dig_int(summary, ("CoinNum", "Coin", "TotalCoin"), 0)

        if signed:
            detail = "今日已签" + ("，金币 {}".format(coins) if coins else "")
            return self._coin_after_sign(name, signed=True, tasks=task_list,
                                        check_only=check_only, detail=detail)
        if check_only:
            return Result("coin_sign", name, True, "今日未签（--check 只读）", skipped=True)

        res = _data(self.c.mina(MOD_COIN_SIGN, "SignIn", {"ActID": act, "ScenesID": scene}))
        ok_sign = (int(res.get("retCode") or 0) == 0 and
                   bool((res.get("Info") or {}).get("IsSignIn")))
        if not ok_sign:
            return Result("coin_sign", name, False,
                          "签到失败（retCode={}）".format(res.get("retCode")))
        sleep(0.8)
        # 签完再拉一次任务列表，领今天的签到奖励
        after = _data(self.c.multi([
            ("req_0", MOD_COIN_SIGN, "GetSignInTaskList", {"ActID": act, "ScenesID": scene}),
        ], channel="mina").get("req_0"))
        task_list = _continue_tasks(after) or task_list
        return self._coin_after_sign(name, signed=False, tasks=task_list,
                                    check_only=False, detail="签到成功")

    def _coin_after_sign(self, name, signed, tasks, check_only, detail) -> Result:
        """签到之后领取「已完成」的签到任务奖励，金币数累加到 Result.coins。"""
        act, scene = COIN_SIGN_ACT_ID, COIN_SIGN_SCENE_ID
        claimable = [t for t in tasks if int(t.get("State") or 0) == 2]
        if not claimable:
            return Result("coin_sign", name, True, detail, skipped=signed)
        if check_only:
            return Result("coin_sign", name, True,
                          "{}，另有 {} 个奖励待领".format(detail, len(claimable)), skipped=True)

        got, coins, already, fails, need_verify = 0, 0, 0, 0, 0
        seen = set()
        for idx, task in enumerate(claimable):
            task_id = _task_id(task)
            if not task_id:
                fails += 1
                continue
            identity = str(task_id)
            if identity in seen:
                continue
            seen.add(identity)
            try:
                node = self.c.mina(MOD_COIN_SIGN, "AwardPrize",
                                   {"ActID": act, "ScenesID": scene, "TaskID": task_id})
            except LoginExpired:
                raise
            except Exception as exc:               # noqa: BLE001 单个失败继续
                if _is_need_verify(exc):
                    need_verify = len(claimable) - idx
                    break
                fails += 1
                continue
            code = _app_ret(node) if isinstance(node, dict) and str(node.get("code", 0)) == "0" else None
            if code == CODE_COIN_TASK_CLAIMED:
                already += 1
            elif str(code) == str(CODE_NEED_VERIFY):
                need_verify = len(claimable) - idx
                break
            elif code == 0:
                got += 1
                coins += _dig_int(_app_data(node), ("awardValue", "RewardGold", "coinNum", "coin"), 0)
            else:
                fails += 1
            sleep(0.5)
        if got:
            detail += "，领 {} 个奖励".format(got)
        if coins:
            detail += " +{} 金币".format(coins)
        if already:
            detail += "，{} 个此前已领".format(already)
        if need_verify:
            detail += "，{} 个奖励需在 App 内完成安全验证后领取".format(need_verify)
        if fails:
            detail += "，{} 个领取失败".format(fails)
        return Result("coin_sign", name, not fails, detail, coins=coins,
                      skipped=signed and not got and not fails)

    # -- 9. 金币抽奖活动签到（附属签到） -------------------------------------
    def coin_lottery_sign(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["coin_lottery_sign"]
        act = LOTTERY_SIGN_ACT_ID
        nodes = self.c.multi([
            ("req_0", MOD_COIN_SIGN, "GetSignInSummary", {"ActID": act}),
            ("req_1", MOD_COIN_SIGN, "GetSignInTaskList", {"ActID": act}),
        ], channel="app", ct=1, cv=200605, mesh="DevopsCoinCenter3")
        summary = _data(nodes.get("req_0"))
        tasks = _data(nodes.get("req_1"))
        if not _ok(nodes.get("req_1")) and not _ok(nodes.get("req_0")):
            return Result("coin_lottery_sign", name, False,
                          "查询失败（code={}/{})".format(_code(nodes.get("req_0")),
                                                         _code(nodes.get("req_1"))))
        info = tasks.get("Info") or summary.get("Info") or {}
        if bool(info.get("IsSignIn")):
            return Result("coin_lottery_sign", name, True, "今日已签", skipped=True)
        if check_only:
            return Result("coin_lottery_sign", name, True, "今日未签（--check 只读）", skipped=True)

        res = _data(self.c.app(MOD_COIN_SIGN, "SignIn", {"ActID": act},
                              ct=1, cv=200605, mesh="DevopsCoinCenter3",
                              cgi_key="SignIn"))
        ok_sign = int(res.get("retCode") or 0) == 0 and \
            bool((res.get("Info") or {}).get("IsSignIn"))
        if not ok_sign:
            return Result("coin_lottery_sign", name, False,
                          "签到失败（retCode={}）".format(res.get("retCode")))
        return Result("coin_lottery_sign", name, True, "签到成功（抽奖券 +1）")

    # -- 9b. 金币红包雨（每日 6 个时段各 6 次） -------------------------------
    @staticmethod
    def _rain_rest_chance(data):
        """解析 Raining 回包里当前时段的剩余次数：优先 status=2 的时段，其次按时间戳匹配。"""
        config = (data or {}).get("BaseConfig")
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                return 0, ""
        session = config.get("session") if isinstance(config, dict) else None
        segments = session.get("timeSegment") if isinstance(session, dict) else None
        if not isinstance(segments, list):
            return 0, ""
        now = int(time.time())
        active = next((s for s in segments if isinstance(s, dict) and str(s.get("status")) == "2"), None)
        if active is None:
            active = next((s for s in segments if isinstance(s, dict)
                           and isinstance(s.get("timeRangeTs"), list) and len(s["timeRangeTs"]) == 2
                           and int(s["timeRangeTs"][0]) <= now <= int(s["timeRangeTs"][1])), None)
        if not active:
            return 0, ""
        try:
            rest = max(0, int(active.get("restChance") or 0))
        except (TypeError, ValueError):
            rest = 0
        window = "-".join(str(x) for x in (active.get("timeRange") or [])[:2])
        return rest, window

    @staticmethod
    def _rain_coin_value(data):
        """红包雨回包结构随版本变：优先解析 PrizeInfos 里的中奖结果，再递归找金币字段。"""
        total = 0
        prize_infos = (data or {}).get("PrizeInfos")
        if isinstance(prize_infos, str):
            try:
                prize_infos = json.loads(prize_infos)
            except ValueError:
                prize_infos = None
        if isinstance(prize_infos, dict):
            for result in prize_infos.get("results") or []:
                info = result.get("info") if isinstance(result, dict) else None
                if not isinstance(info, dict):
                    continue
                count = 1
                try:
                    count = max(1, int(result.get("num") or 1))
                except (TypeError, ValueError):
                    count = 1
                for prize in info.get("thePrize") or []:
                    if not isinstance(prize, dict):
                        continue
                    try:
                        num = int(prize.get("sendPrizeNum") or 0)
                    except (TypeError, ValueError):
                        num = 0
                    if num <= 0:
                        match = re.search(r"(\d+)\s*金币", str(prize.get("prizeName") or ""))
                        num = int(match.group(1)) if match else 0
                    total += num * count
        if total > 0:
            return total
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for key in ("awardValue", "RewardGold", "rewardGold", "coinNum", "coin"):
                    if key in node:
                        try:
                            value = int(node[key])
                        except (TypeError, ValueError):
                            continue
                        if value > 0:
                            return value
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                stack.extend(v for v in node if isinstance(v, (dict, list)))
        return 0

    def red_packet_rain(self, check_only: bool = False) -> Result:
        key = "red_packet_rain"
        name = MODULE_LABELS[key]
        data = _data(self.c.app(MOD_RED_PACKET_RAIN, "Raining", {"RainKey": RED_PACKET_RAIN_KEY},
                                ct=1, cv=200605, mesh="DevopsCoinCenter3", cgi_key="Raining"))
        rest, window = self._rain_rest_chance(data)
        if rest <= 0:
            return Result(key, name, True, "当前不在红包雨时段或次数已用完", skipped=True)
        if check_only:
            return Result(key, name, True, "当前时段可领 {} 次{}".format(
                rest, "（{}）".format(window) if window else ""), skipped=True)
        done, coins, fails = 0, 0, 0
        for _ in range(min(rest, 6)):
            try:
                chance = _data(self.c.app(MOD_RED_PACKET_RAIN, "IncrChance",
                                          {"RainKey": RED_PACKET_RAIN_KEY, "IncrType": 2},
                                          ct=1, cv=200605, mesh="DevopsCoinCenter3", cgi_key="IncrChance"))
                code = chance.get("Code")
                if code is not None and str(code) not in ("0", "10000"):
                    fails += 1
                    break
                sleep(0.8)
                res = _data(self.c.app(MOD_RED_PACKET_RAIN, "DrawPrizes",
                                       {"RainKey": RED_PACKET_RAIN_KEY, "HitNum": 10, "HitStreakNum": 0},
                                       ct=1, cv=200605, mesh="DevopsCoinCenter3", cgi_key="DrawPrizes"))
                code = res.get("Code")
                if code is not None and str(code) not in ("0", "10000"):
                    fails += 1
                    break
            except LoginExpired:
                raise
            except Exception as exc:            # noqa: BLE001 单次失败不影响已到账结果
                fails += 1
                self.log("红包雨", "第 {} 次失败：{}".format(done + 1, redact(str(exc))[:80]))
                break
            done += 1
            coins += self._rain_coin_value(res)
            sleep(0.5)
        detail = "红包雨 {} 次".format(done)
        if coins:
            detail += "，+{} 金币".format(coins)
        if fails:
            detail += "，{} 次失败".format(fails)
        if not done:
            return Result(key, name, False, detail)
        return Result(key, name, True, detail, coins=coins)

    # -- 10. 领取「已完成」的每日任务奖励 ------------------------------------
    def daily_task_claim(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["daily_task_claim"]
        tasks, _ = self._fetch_daily_tasks()
        if tasks is None:
            return Result("daily_task_claim", name, False, "任务列表拉取失败（部分页面或全部页面查询失败）")
        if not tasks:
            return Result("daily_task_claim", name, True, "今日无每日任务", skipped=True)

        claimable = []
        activity_states = []
        timers = 0
        for task in tasks:
            state = str(task.get("State"))
            status = {"1": "待做", "2": "待领", "3": "已领"}.get(state, "状态 {}".format(state))
            if str(task.get("Type")) == "600":
                timers += 1
                status = "{}（定时任务由 App 任务领奖处理）".format(status)
            else:
                activity_states.append(state)
                if state == "2":
                    if isinstance(task.get("PrizeList"), (list, tuple)) and any(
                        tp == 12 and value > 0 for tp, value in _prizes(task)
                    ):
                        claimable.append(task)
                    else:
                        status = "请进入活动页查看奖励"
            if check_only:
                self.log("每日任务明细", "{} · {}".format(status, _task_label(task)))

        timer_detail = "，另有 {} 个定时任务由 App 任务领奖处理".format(timers) if timers else ""
        if not claimable:
            done = activity_states.count("3")
            todo = activity_states.count("1")
            detail = "无可领金币奖励（活动页共 {} 个：已领 {}、待做 {}、需进入活动页查看奖励 {}）".format(
                len(activity_states), done, todo, activity_states.count("2"))
            if todo:
                detail += "，待做任务需在 App/活动页完成"
            return Result("daily_task_claim", name, True, detail + timer_detail, skipped=True)
        if check_only:
            detail = "待领 {} 个任务奖励（--check 只读）：{}".format(
                len(claimable), "、".join(str(_task_label(t)) for t in claimable[:5]))
            return Result("daily_task_claim", name, True, detail + timer_detail, skipped=True)

        claimed, coins, fails, already, need_verify = [], 0, 0, 0, 0
        seen = set()
        for idx, task in enumerate(claimable):
            task_id = _task_id(task)
            act_id = task.get("_actID") or DAILY_TASK_ACT_ID
            if not task_id:
                fails += 1
                continue
            identity = (act_id, str(task_id))
            if identity in seen:
                continue
            seen.add(identity)
            try:
                node = self.c.app(MOD_ACT_TASK, "AwardTaskPrize",
                                  {"actID": act_id, "TaskID": task_id},
                                  ct=23, cv=0, mesh="DevopsBase",
                                  cgi_key="AwardTaskPrize")
            except LoginExpired:
                raise
            except QMError as exc:
                code = str(getattr(exc, "code", "") or "")
                if code == str(CODE_NEED_VERIFY):
                    # 服务端要求先在 App 内过腾讯验证码，后面的任务同样会被拦，直接停止
                    need_verify = len(claimable) - idx
                    break
                if code in (str(CODE_COIN_TASK_CLAIMED), "14816772"):
                    already += 1
                    continue
                fails += 1
                continue
            except Exception:                      # noqa: BLE001 单个失败继续
                fails += 1
                continue
            code = _app_ret(node) if isinstance(node, dict) and str(node.get("code", 0)) == "0" else None
            if code in (CODE_COIN_TASK_CLAIMED, 14816772):
                already += 1
            elif str(code) == str(CODE_NEED_VERIFY):
                need_verify = len(claimable) - idx
                break
            elif code == 0:
                claimed.append(str(_task_label(task)))
                coins += _dig_int(_app_data(node), ("awardValue", "RewardGold", "coinNum", "coin"), 0)
            else:
                fails += 1
            sleep(0.7)

        if claimed:
            detail = "领取 {} 个任务奖励：{}".format(len(claimed), "、".join(claimed[:6]))
            if len(claimed) > 6:
                detail += " 等"
            if coins:
                detail += "，共 +{} 金币".format(coins)
        elif need_verify:
            detail = "{} 个奖励需在 App 内完成安全验证后领取（业务码 {}，请在 QQ 音乐 App 金币中心手动领取）".format(
                need_verify, CODE_NEED_VERIFY)
        elif fails:
            detail = "{} 个奖励领取失败".format(fails)
        elif already:
            return Result("daily_task_claim", name, True,
                          "{} 个奖励均已领取".format(already) + timer_detail, skipped=True)
        else:
            return Result("daily_task_claim", name, True,
                          "无可领奖励" + timer_detail, skipped=True)
        if claimed and need_verify:
            detail += "，另有 {} 个奖励需在 App 内完成安全验证后领取（业务码 {}）".format(
                need_verify, CODE_NEED_VERIFY)
        if fails and (claimed or need_verify):
            detail += "，{} 个奖励领取失败".format(fails)
        if already and (claimed or need_verify):
            detail += "，{} 个此前已领".format(already)
        return Result("daily_task_claim", name, not fails, detail + timer_detail,
                      coins=coins, skipped=not fails and not claimed)

    def _fetch_daily_tasks(self):
        """返回首个有任务的页面。只有各页都查询成功且无任务时才返回空列表。"""
        first_empty_page = None
        page_failed = False
        for page_id, floors in DAILY_TASK_PAGES:
            try:
                node = self.c.app(MOD_FLOOR, "GetFloors", {
                    "Release": 1, "PageID": page_id, "PersonalityMode": 1,
                    "FloorIDs": floors,
                }, ct=1, cv=200605, mesh="DevopsCoinCenter3", cgi_key="GetFloors")
            except Exception as exc:               # noqa: BLE001 换下一个页面
                self.log("每日任务", "页面 {} 拉取失败：{}".format(page_id, str(exc)[:60]))
                page_failed = True
                continue
            data = _app_data(node)
            page_floors = data.get("Floors")
            if (not isinstance(page_floors, list) or str(node.get("code", 0)) != "0"
                    or (any(key in data for key in ("retCode", "Ret", "ret")) and _app_ret(node) != 0)):
                page_failed = True
                continue
            tasks = []
            for floor in page_floors:
                items = floor.get("ItemList") if isinstance(floor, dict) else None
                if not isinstance(items, list):
                    continue
                for item in items:
                    conf = item.get("ResourceConf") if isinstance(item, dict) else None
                    if isinstance(conf, str):
                        try:
                            conf = json.loads(conf)
                        except ValueError:
                            continue
                    if not isinstance(conf, dict):
                        continue
                    act_id = conf.get("ActID") or DAILY_TASK_ACT_ID
                    module_conf = conf.get("ActTaskModule")
                    task_list = module_conf.get("TaskList") if isinstance(module_conf, dict) else None
                    if not isinstance(task_list, list):
                        continue
                    for task in task_list:
                        if isinstance(task, dict):
                            task = dict(task)
                            task["_actID"] = act_id
                            if "PrizeList" not in task and module_conf.get("PrizeList"):
                                task["PrizeList"] = module_conf["PrizeList"]
                            tasks.append(task)
            if tasks:
                return tasks, page_id
            if first_empty_page is None:
                first_empty_page = page_id
        return (None, None) if page_failed or first_empty_page is None else ([], first_empty_page)

    # -- 11. 金币抽奖（消耗金币，默认关） ------------------------------------
    def coin_lottery_draw(self, check_only: bool = False) -> Result:
        name = MODULE_LABELS["coin_lottery_draw"]
        param = {"Param": 1, "Playid": COIN_LOTTERY_PLAY_ID}
        try:
            data = _data(self.c.app(MOD_COIN_LOTTERY, "GetCoinUserInfo", param,
                                    ct=1, cv=200605, mesh="DevopsCoinCenter3",
                                    cgi_key="GetCoinUserInfo"))
        except Exception as exc:                    # noqa: BLE001
            return Result("coin_lottery_draw", name, False, "查询失败：{}".format(str(exc)[:60]))
        remain = _dig_int(data, ("lotteryRemain", "lotteryRemainNum", "remain"), 0)
        if remain <= 0:
            return Result("coin_lottery_draw", name, True, "无剩余抽奖次数", skipped=True)
        if check_only:
            return Result("coin_lottery_draw", name, True,
                          "剩 {} 次（--check 只读，不消耗金币）".format(remain), skipped=True)

        gifts, coins = [], 0
        for _ in range(min(remain, 10)):
            try:
                res = _data(self.c.app(MOD_COIN_LOTTERY, "UserCoinLottery", param,
                                       ct=1, cv=200605, mesh="DevopsCoinCenter3",
                                       cgi_key="UserCoinLottery"))
            except Exception:                       # noqa: BLE001
                break
            if int(res.get("retCode") if res.get("retCode") is not None else 0) != 0:
                break
            gift = res.get("lotteryGift")
            if isinstance(gift, str):
                text = gift.strip()
                if text.startswith("{"):            # 有的回包把奖品塞成 JSON 字符串
                    try:
                        import json
                        gift = json.loads(text)
                    except ValueError:
                        gift = text
            if isinstance(gift, dict):
                label = clean_nick(gift.get("giftName") or gift.get("prizeName")
                                   or gift.get("name") or "")
                value = gift.get("awardValue") or gift.get("RewardGold") or 0
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    value = 0
                gifts.append("{} +{}".format(label, value) if label and value
                             else (label or "已领取"))
                coins += value
            elif isinstance(gift, str) and gift:
                gifts.append(clean_nick(gift))
            else:
                gifts.append("已领取")
            coins += _dig_int(res, ("awardValue", "RewardGold", "coinNum", "coin"), 0)
            sleep(0.4)
        if not gifts:
            return Result("coin_lottery_draw", name, False, "抽奖失败（接口未返回奖品）")
        detail = "抽奖 {} 次：{}".format(len(gifts), "、".join(gifts[:8]))
        return Result("coin_lottery_draw", name, True, detail, coins=coins)


# ==========================================================================
#  合并自 qm_app.py
# ==========================================================================

"""QQ音乐 App 端（金币中心 / 活动中心）任务模块。

与网页端共用同一条 h5 签名通道：u6.y.qq.com/cgi-bin/musics.fcg + qm_keyst，
差别只在 comm：App 金币中心用 ct=11 / cv=21000508 / mesh_devops=DevopsCoinCenter3，
任务领奖用 ct=23 / cv=0 / mesh_devops=DevopsBase。

任务清单来自 FloorManagerSvr/GetFloors 的楼层 ResourceConf，按 State 判定：
  0 = 未开始   1 = 进行中   2 = 可领奖
领取走 ActTaskNewSvr/AwardTaskPrize，成功判 req_0.data.retCode == 0。
"""



APP_COIN_COMM = {"ct": 11, "cv": 21000508, "mesh_devops": "DevopsCoinCenter3"}
APP_TASK_COMM = {"ct": 23, "cv": 0, "mesh_devops": "DevopsBase"}

FLOOR_PAGES = (
    ("18NtBy", [71, 98, 100, 99, 77]),
    ("songpopup", [81, 84, 85]),
)

APP_TASK_ACT_ID = "Z1NRf2o"
TIMER_MODULE_ID = "ZGp4ja"
APP_COIN_SIGN_ACT_ID = "Z25hHGi"
COIN_SIGN_SCENE = "2"

# 行为类任务（需要「做过动作」才 State=2）：听歌时长 / 分享 / 收藏 / 关注
BEHAVIOR_TYPES = {1: "听歌", 7: "分享", 8: "收藏歌曲", 9: "收藏歌单", 13: "关注歌手", 36: "收藏有声书"}
AD_TYPES = {1003, 8000}

# App 行为任务（App 通道模拟客户端动作可推进 State 1→2）——取自 qqmusic.js 的每日任务链路。
APP_BEHAVIOR_TASK_IDS = {
    "favorite_song": "Z1mKlEI",
    "favorite_playlist": "ZBiJs9",
    "favorite_audiobook": "Z5bnvq",
    "follow_singer": "2wgcMV",
}
APP_BEHAVIOR_TYPES = {"favorite_song": 8, "favorite_playlist": 9, "favorite_audiobook": 36, "follow_singer": 13}
APP_BEHAVIOR_TYP_IDS = {"2tuNRp": "favorite_song", "CeYSX": "favorite_audiobook"}
APP_BEHAVIOR_CANDIDATES = {
    "favorite_playlist": ["9611383852"],
    "favorite_audiobook": ["93654004"],
    "follow_singer": ["0039zms40xSD5K"],
}

# 兑好礼（金币商城）任务模块：浏览商城(1005)/查看商品(1006) 与 H5 同款
# TaskActDataReport(actData=1) 可直接完成（每日各 3 次，共 150+90 金币），
# 兑换商品(34) 真实兑换后由服务端置为可领。模块号腾讯可能调整，可环境变量覆盖。
MALL_TASK_MODULE_ID = os.environ.get("QQMUSIC_MALL_TASK_MODULE_ID") or "Z1igNGg"
MALL_REPORT_TYPES = {1005, 1006}
MALL_EXCHANGE_CLAIM_TYPE = 34

# 新用户专享福利模块：金币兑换任务(Type 30) 完成任意商品兑换后领 200 金币（周期 5）。
NEW_USER_TASK_MODULE_ID = os.environ.get("QQMUSIC_NEW_USER_TASK_MODULE_ID") or "Z1aOF3U"
COIN_EXCHANGE_TASK_TYPE = 30
# 兑好礼 Tab 的 PageID，用于拉取可兑换商品列表（秒杀热兑 / 金币兑换都在这个 Tab）
EXCHANGE_PAGE_ID = os.environ.get("QQMUSIC_EXCHANGE_PAGE_ID") or "Zicb9v"
# 自动兑换时单件商品的金币上限（最便宜的秒杀通常 10~20 金币，防止误兑贵的）
EXCHANGE_MAX_COST = env_int("QQMUSIC_EXCHANGE_MAX_COST", 50)
# 兑换下单（ark 交易网关 PlaceOrder）的 comm：H5 抓包为 ct=11 / cv=20090008 / ark_business=ads_earning
APP_EXCHANGE_COMM = {"ct": 11, "cv": 20090008, "mesh_devops": "DevopsBase",
                     "ark_business": "ads_earning"}


def _app_data(node):
    d = node.get("data") if isinstance(node, dict) else None
    return d if isinstance(d, dict) else {}


def _app_ret(node):
    d = _app_data(node)
    for k in ("retCode", "Ret", "ret"):
        if k in d:
            value = d[k]
            if type(value) is int:
                return value
            if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,16}", value.strip()):
                return int(value)
            return None
    return None


def _prizes(task):
    out = []
    for p in task.get("PrizeList") or []:
        if not isinstance(p, dict):
            continue
        try:
            out.append((int(p.get("Type") or 0), int(p.get("Value") or 0)))
        except (TypeError, ValueError):
            continue
    return out


def _app_task_label(task):
    name = (task.get("Name") or "").strip() or task.get("ID", "?")
    gift = [v for t, v in _prizes(task) if t == 12 and v > 0]
    if gift:
        return "{} +{}金币".format(name, "/".join(str(g) for g in gift))
    return name


def _task_type_num(task):
    try:
        return int(task.get("Type") or 0)
    except (TypeError, ValueError):
        return 0


def _parse_floor_tasks(floors):
    tasks = []
    for floor in floors or []:
        if not isinstance(floor, dict):
            continue
        title = floor.get("Title") or ""
        for item in floor.get("ItemList") or []:
            if not isinstance(item, dict):
                continue
            raw = item.get("ResourceConf")
            conf = {}
            if isinstance(raw, str):
                try:
                    conf = json.loads(raw)
                except ValueError:
                    conf = {}
            elif isinstance(raw, dict):
                conf = raw
            mod = conf.get("ActTaskModule") if isinstance(conf, dict) else None
            if not isinstance(mod, dict):
                continue
            task_list = mod.get("TaskList")
            if not isinstance(task_list, list):
                continue
            act_id = conf.get("ActID") or mod.get("ActID") or APP_TASK_ACT_ID
            for task in task_list:
                if not isinstance(task, dict):
                    continue
                task = dict(task)
                task["_actID"] = task.get("_actID") or task.get("ActID") or act_id
                task["_floor"] = title
                tasks.append(task)
    return tasks


class AppTasks(object):
    """App 端任务：沿用 Tasks 的调用约定，方法名即模块名。"""

    def __init__(self, client, log):
        self.c = client
        self.log = log
        self._cache = None
        self._floor_failures = []

    # ---------------- 采集 ----------------

    @staticmethod
    def _query_data(node):
        if not isinstance(node, dict):
            raise ValueError("响应缺少业务节点")
        if node.get("code") not in (0, "0", None):
            raise ValueError("接口 code={}".format(node["code"]))
        data = node.get("data")
        if not isinstance(data, dict):
            raise ValueError("响应缺少业务数据")
        for key in ("retCode", "Ret", "ret"):
            if key in data and data[key] not in (0, "0"):
                raise ValueError("业务 {}={}".format(key, data[key]))
        return data

    def _read_tasks(self, label, query, failures, *args):
        try:
            return query(*args)
        except LoginExpired:
            raise
        except Exception as exc:
            failures.append(label)
            self.log.warn("{} 查询失败：{}".format(label, redact(str(exc))))
            return []

    @staticmethod
    def _is_ready(task):
        return (task.get("State") in (2, "2")
                and isinstance(task.get("PrizeList"), list)
                and any(tp == 12 and value > 0 for tp, value in _prizes(task)))

    def _unique_tasks(self, tasks, act_id=APP_TASK_ACT_ID):
        by_identity = {}
        for task in tasks:
            if not isinstance(task, dict):
                continue
            task_id = task.get("ID")
            if type(task_id) not in (str, int) or not task_id:
                continue
            act = task.get("_actID") or task.get("ActID") or act_id
            identity = (str(act), str(task_id))
            previous = by_identity.get(identity)
            if previous is None or (self._is_ready(task) and not self._is_ready(previous)):
                by_identity[identity] = dict(task, _actID=act)
        return list(by_identity.values())

    def _floors(self, page, ids):
        node = self.c.signed(MOD_FLOOR, "GetFloors", {
            "Release": 1, "PageID": page, "PersonalityMode": 1, "FloorIDs": ids,
        }, comm_extra=APP_COIN_COMM)
        floors = self._query_data(node).get("Floors")
        if not isinstance(floors, list):
            raise ValueError("响应缺少 Floors 列表")
        return _parse_floor_tasks(floors)

    def tasks(self):
        if self._cache is None:
            all_tasks = []
            self._floor_failures.clear()
            for page, ids in FLOOR_PAGES:
                all_tasks.extend(self._read_tasks("楼层 {}".format(page), self._floors,
                                                  self._floor_failures, page, ids))
            self._cache = self._unique_tasks(all_tasks)
        return self._cache

    def _timer_tasks(self):
        node = self.c.signed(MOD_ACT_TASK, "GetTaskModules", {
            "actID": APP_TASK_ACT_ID, "taskModuleIDs": [TIMER_MODULE_ID],
        }, comm_extra=APP_TASK_COMM)
        mods = self._query_data(node).get("taskModules")
        mod = mods.get(TIMER_MODULE_ID) if isinstance(mods, dict) else None
        if not isinstance(mod, dict) or not isinstance(mod.get("TaskList"), list):
            raise ValueError("定时宝箱响应缺少 TaskList 列表")
        return mod["TaskList"]

    def _coin_sign_tasks(self):
        node = self.c.signed(MOD_COIN_SIGN, "GetSignInTaskList", {
            "ActID": APP_COIN_SIGN_ACT_ID, "ScenesID": COIN_SIGN_SCENE,
        }, comm_extra=APP_COIN_COMM)
        data = self._query_data(node)
        info = data.get("Info")
        if isinstance(info, dict) and isinstance(info.get("TaskList"), list):
            return self._unique_tasks(info["TaskList"], info.get("ActID") or APP_COIN_SIGN_ACT_ID)
        if isinstance(data.get("TaskList"), list):
            return self._unique_tasks(data["TaskList"], data.get("ActID") or APP_COIN_SIGN_ACT_ID)
        if isinstance(data.get("TaskListInfo"), dict):
            # ContinueTaskList 由 coin_sign 的 AwardPrize 领取。
            return []
        raise ValueError("金币连签响应缺少任务列表")

    # ---------------- 动作 ----------------

    def _award(self, act_id, task_id):
        node = self.c.signed(MOD_ACT_TASK, "AwardTaskPrize", {
            "actID": act_id, "TaskID": task_id,
        }, comm_extra=APP_TASK_COMM)
        if not isinstance(node, dict) or node.get("code") not in (0, "0", None):
            raise ValueError("领取接口返回失败")
        ret = _app_ret(node)
        d = _app_data(node)
        coins = 0
        try:
            coins = int(d.get("awardValue") or 0)
        except (TypeError, ValueError):
            coins = 0
        return ret, coins, d

    def _claim_ready(self, tasks, name, check_only):
        tasks = self._unique_tasks(tasks)
        ready = [task for task in tasks if self._is_ready(task)]
        res = Result("app_task_claim", name, True, "")
        if not ready:
            pending = sum(task.get("State") in (1, "1") for task in tasks)
            res.skipped = "无可领任务"
            res.detail = "查询返回 {} 条任务，其中可领金币奖励 0 项，待做 {} 条".format(len(tasks), pending)
            return res
        if check_only:
            res.skipped = "体检"
            labels = "、".join(str(_app_task_label(task)) for task in ready[:12])
            res.detail = "{} 个可领：{}".format(len(ready), labels)
            return res
        done, fails = [], []
        already_claimed = 0
        need_verify = 0
        for idx, task in enumerate(ready):
            act, task_id = task["_actID"], task["ID"]
            try:
                ret, gain, _ = self._award(act, task_id)
            except LoginExpired:
                raise
            except Exception as exc:
                code = str(getattr(exc, "code", "") or "")
                if _is_need_verify(exc):
                    # 服务端要求先在 App 内过腾讯验证码，后面的任务同样会被拦
                    need_verify = len(ready) - idx
                    break
                if code in (str(CODE_COIN_TASK_CLAIMED), "14816772"):
                    already_claimed += 1
                    continue
                fails.append("{}/{}：{}".format(act, task_id, redact(str(exc))))
                continue
            if ret == 0:
                res.coins += gain
                done.append(str(task.get("Name") or task_id))
            elif ret in (100004, 14816772):
                already_claimed += 1
            elif str(ret) == str(CODE_NEED_VERIFY):
                need_verify = len(ready) - idx
                break
            else:
                fails.append("{}/{} ret={}".format(act, task_id, ret))
            sleep(random.uniform(0.6, 1.4))
        if done:
            res.detail = "领取 {} 项：{}".format(len(done), "、".join(done[:12]))
            if res.coins:
                res.detail += "（合计 +{} 金币）".format(res.coins)
        if already_claimed:
            detail = "{} 项已领取".format(already_claimed)
            res.detail = "{}；{}".format(res.detail, detail) if res.detail else detail
        if need_verify:
            detail = "{} 项需在 App 内完成安全验证后领取".format(need_verify)
            res.detail = "{}；{}".format(res.detail, detail) if res.detail else detail
            res.skipped = "需 App 验证"
        if fails:
            res.ok = False
            detail = "领取失败 {} 项（{}）".format(len(fails), "、".join(fails[:4]))
            res.detail = "{}；{}".format(res.detail, detail) if res.detail else detail
        elif not done and not need_verify:
            res.skipped = "无新增"
            res.detail = (res.detail + "，无新增奖励") if res.detail else "无新增奖励"
        return res

    @staticmethod
    def _with_query_status(result, failures, total_sources):
        if failures:
            result.ok = False
            result.skipped = False
            names = "、".join(failures)
            if len(failures) == total_sources:
                result.detail = "查询失败（{}）".format(names)
            else:
                result.detail = "部分查询失败（{}）；已查询来源：{}".format(names, result.detail)
        return result

    # ---------------- 模块 ----------------

    def app_task_claim(self, check_only: bool = False) -> Result:
        """领取楼层、定时宝箱和金币连签中可领的金币奖励。"""
        name = MODULE_LABELS.get("app_task_claim", "App 任务领奖")
        tasks = list(self.tasks())
        failures = list(self._floor_failures)
        tasks.extend(self._read_tasks("定时宝箱", self._timer_tasks, failures))
        tasks.extend(self._read_tasks("金币连签", self._coin_sign_tasks, failures))
        result = self._claim_ready(tasks, name, check_only)
        return self._with_query_status(result, failures, len(FLOOR_PAGES) + 2)

    def _checkin_data(self, method, param=None, module="music.actCenter.CoinsActiveSvr"):
        channel = {"ct": 1, "cv": 200605} if module != MOD_ACT_TASK else {}
        node = self.c.app(module, method, param or {}, **channel)
        data = _app_data(node)
        code = data.get("RetCode", _app_ret(node))
        if code not in (0, "0"):
            raise QMError("{} 返回业务码 {}".format(method, code), code)
        return data

    @staticmethod
    def _checkin_failure(key, exc):
        code = str(getattr(exc, "code", ""))
        if code == str(CODE_NEED_VERIFY):
            return Result(key, MODULE_LABELS[key], True, "需在 App 内完成安全验证后领取", skipped=True)
        if code in (str(CODE_COIN_TASK_CLAIMED), "14816772"):
            return Result(key, MODULE_LABELS[key], True, "该奖励已领取", skipped=True)
        return Result(key, MODULE_LABELS[key], False, redact(str(exc))[:120])

    @staticmethod
    def _meal_window(task):
        extra = task.get("Ext")
        config = extra.get("ActExt") if isinstance(extra, dict) else None
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                return None
        hours = config.get("timeRange") if isinstance(config, dict) else None
        if (isinstance(hours, list) and len(hours) == 2 and all(
            isinstance(clock, str) and re.fullmatch(
                r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]|24:00:00", clock
            ) for clock in hours
        ) and hours[0] < hours[1]):
            return hours
        return None

    def meal_checkin(self, check_only: bool = False) -> Result:
        key = "meal_checkin"
        name = MODULE_LABELS[key]
        try:
            data = self._checkin_data("EatMainPage")
            tasks = data.get("Tasks")
            if not isinstance(tasks, list):
                raise QMError("吃饭活动未返回饭点列表")
            windows = [(task, self._meal_window(task)) for task in tasks if isinstance(task, dict)]
            if tasks and not any(window for _, window in windows):
                raise QMError("吃饭活动未返回有效的饭点时间")
            clock = now_cn().strftime("%H:%M:%S")
            current = [(task, window) for task, window in windows
                       if window and window[0] <= clock <= window[1]]
            if not current:
                return Result(key, name, True, "当前不在饭点，或今日无饭点活动", skipped=True)
            if len(current) != 1:
                raise QMError("吃饭活动返回多个重叠饭点")
            task, window = current[0]
            title = clean_nick(re.sub(r"<[^>]*>", "", str(task.get("Detail") or "")))
            label = "{}（{}–{}）".format(title or "当前饭点", window[0][:5], window[1][:5])
            state = str(task.get("State"))
            if state in ("0", "3"):
                detail = "该档暂未开放" if state == "0" else "该档已领取"
                return Result(key, name, True, "{} {}".format(label, detail), skipped=True)
            act_id, task_id = data.get("ActID"), task.get("ID")
            if state not in ("1", "2") or not act_id or not task_id:
                raise QMError("吃饭活动返回未知饭点状态或缺少活动编号")
            if check_only:
                detail = "可打卡" if state == "1" else "可领补贴"
                return Result(key, name, True, "{} {}".format(label, detail), skipped=True)
            if state == "1":
                # 页面上的「领取补贴」按钮先登记该档，再调用领奖接口。
                self._checkin_data("TaskActDataReport", {
                    "actID": act_id, "taskID": task_id, "actData": 1,
                }, MOD_ACT_TASK)
            reward = self._checkin_data("AwardTaskPrize", {
                "actID": act_id, "TaskID": task_id,
            }, MOD_ACT_TASK)
            coins = max(0, _dig_int(reward, ("awardValue", "RewardGold", "coinNum", "coin")))
            after = self._checkin_data("EatMainPage")
            updated = next((item for item in (after.get("Tasks") or [])
                            if isinstance(item, dict) and item.get("ID") == task_id), {})
            if after.get("ActID") != act_id or str(updated.get("State")) != "3":
                raise QMError("{} 领奖提交成功，尚未查到已领状态".format(label))
            suffix = " +{} 金币".format(coins) if coins else "（接口未返回实际金额）"
            return Result(key, name, True, "{} 已领{}".format(label, suffix), coins=coins)
        except LoginExpired:
            raise
        except QMError as exc:
            return self._checkin_failure(key, exc)

    def sleep_checkin(self, check_only: bool = False) -> Result:
        key = "sleep_checkin"
        name = MODULE_LABELS[key]
        try:
            data = self._checkin_data("SleepMainPage")
            status = str(data.get("sStatus"))
            if status in ("2", "6", "9", "10"):
                label = "已有睡觉打卡，等待起床时段" if status in ("2", "6") else "等待睡觉时段"
                return Result(key, name, True, label, skipped=True)
            if status not in ("1", "3", "4", "5", "7", "8") or not data.get("ActID"):
                raise QMError("睡觉活动返回未知状态或缺少活动编号")
            noon = status in ("1", "3", "4")
            label = "午觉" if noon else "晚觉"
            param = {"type": 1 if noon else 2}
            in_progress, wake_done = ("2", "4") if noon else ("6", "8")
            task = data.get("sleepTask")
            pending_prize = isinstance(task, dict) and bool(task.get("ID")) and str(task.get("State")) == "2"
            if status == wake_done and not pending_prize:
                return Result(key, name, True, "{}已完成起床打卡，暂无待领奖励".format(label), skipped=True)
            start = status in ("1", "5")
            if check_only:
                action = "可打卡" if start else "可领奖" if status == wake_done else "可起床打卡"
                return Result(key, name, True, "{}{}".format(label, action), skipped=True)
            if start:
                self._checkin_data("DoSleep", param)
                after = self._checkin_data("SleepMainPage")
                if after.get("ActID") != data["ActID"] or str(after.get("sStatus")) != in_progress:
                    raise QMError("{}请求已提交，尚未确认睡觉打卡".format(label))
                return Result(key, name, True, "{}已打卡，等待起床时段".format(label))
            if status != wake_done:
                self._checkin_data("EndSleep", param)
                after = self._checkin_data("SleepMainPage")
                if after.get("ActID") != data["ActID"] or str(after.get("sStatus")) != wake_done:
                    raise QMError("{}请求已提交，尚未确认起床打卡".format(label))
                task = after.get("sleepTask")
            reward = self._checkin_data("GetSleepPrize", param)
            coin_fields = ("awardValue", "RewardGold", "coinNum", "rewardCoins")
            coins = _dig_int(reward, coin_fields)
            if coins <= 0 and isinstance(reward.get("reply"), dict):
                coins = _dig_int(reward["reply"], coin_fields)
            if coins > 0:
                return Result(key, name, True, "{}基础奖励 +{} 金币".format(label, coins), coins=coins)
            # 起床打卡和奖品到账是两个状态。空领奖回包要靠任务状态复查。
            after = self._checkin_data("SleepMainPage")
            updated = after.get("sleepTask")
            if (after.get("ActID") == data["ActID"] and isinstance(task, dict)
                    and isinstance(updated, dict) and task.get("ID")
                    and str(task.get("State")) == "2" and updated.get("ID") == task["ID"]
                    and str(updated.get("State")) == "3"):
                return Result(key, name, True, "{}基础奖励已领（接口未返回实际金额）".format(label))
            raise QMError("{}已起床打卡，领奖已提交，尚未确认到账".format(label))
        except LoginExpired:
            raise
        except QMError as exc:
            return self._checkin_failure(key, exc)

    def _pending_app_tasks(self, module, types):
        task_types = {str(task_type) for task_type in types}
        pending = sum(task.get("State") in (1, "1") and str(task.get("Type")) in task_types
                      for task in self.tasks())
        result = Result(module, MODULE_LABELS[module], True,
                        "待在官方 App 完成 {} 项".format(pending), skipped=True)
        return self._with_query_status(result, self._floor_failures, len(FLOOR_PAGES))

    # ---------------- App 行为类任务（收藏 / 关注） ----------------
    # 服务端只认「真的做过动作」：用 App 端同款通道（ct/cv/mesh）调客户端同款接口，
    # 就能把 State 1(待做) 推成 2(可领)。链路参考 qqmusic.js 每日任务：
    # 查原状态 -> 做动作 -> 1.5s×4 重查 -> 没变就撤销本次临时动作。
    # 领奖不由这里做，交给排在后面的 app_task_claim。

    @staticmethod
    def _behavior_kind(task):
        task_id = str(task.get("ID") or "")
        for kind, want in APP_BEHAVIOR_TASK_IDS.items():
            if task_id == want:
                return kind
        try:
            task_type = int(task.get("Type") or 0)
        except (TypeError, ValueError):
            task_type = 0
        for kind, want in APP_BEHAVIOR_TYPES.items():
            if task_type == want:
                return kind
        return APP_BEHAVIOR_TYP_IDS.get(str(task.get("TaskActTypID") or ""), "")

    @staticmethod
    def _behavior_status(value):
        if value is True or value == 1 or value == "1" or value == "true":
            return True
        if value is False or value == 0 or value == "0" or value == "false":
            return False
        return None

    @classmethod
    def _behavior_target_status(cls, root, target):
        """递归找与 target 对应的状态值（同 qqmusic.js readTargetStatus）。"""
        target = str(target)
        stack, seen = [root], 0
        while stack and seen < 4000:
            seen += 1
            value = stack.pop()
            if isinstance(value, dict):
                if target in value:
                    got = cls._behavior_status(value[target])
                    if got is not None:
                        return got
                for key in ("id", "userid", "userId", "mid", "singerMID", "singerMid"):
                    if str(value.get(key) or "") == target:
                        for sk in ("status", "follow", "followed", "isFollow",
                                   "fav", "isFav", "operation", "oper"):
                            if sk in value:
                                got = cls._behavior_status(value[sk])
                                if got is not None:
                                    return got
                for item in value.values():
                    if isinstance(item, (dict, list)):
                        stack.append(item)
            elif isinstance(value, list):
                stack.extend(value)
        return None

    @classmethod
    def _behavior_follow_status(cls, data, target, maps=None):
        """从 FollowStatus / cgi_qry_concern_status 的 data 读关注状态（None=未知）。

        maps 只在「单目标查询」的接口约定下传入：全响应恰好一条 status 时才采用
        （qqmusic.js readSingleMappedStatus 的语义）。未传 maps 时不做单值猜测。
        """
        if not isinstance(data, dict):
            return None
        target = str(target)
        got = cls._behavior_target_status(data, target)
        if got is not None:
            return got
        if not maps:
            return None
        entries = []
        for key in maps:
            mapping = data.get(key)
            if isinstance(mapping, dict):
                entries.extend(mapping.values())
        if len(entries) != 1:
            return None
        return cls._behavior_status(entries[0])

    @staticmethod
    def _behavior_app_ok(node):
        """App 通道的业务成功判定（同 qqmusic.js appRequestSucceeded）。"""
        if not isinstance(node, dict) or node.get("code") not in (0, "0", None):
            return False
        data = node.get("data")
        if not isinstance(data, dict):
            return True
        for key in ("retCode", "RetCode", "ret", "Ret", "code"):
            if key in data and str(data.get(key)) != "0":
                return False
        if isinstance(data.get("result"), (int, str)) and str(data.get("result")) != "0":
            return False
        return True

    @staticmethod
    def _behavior_values(root, keys):
        out, stack = [], [root]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in keys and isinstance(item, (str, int)) and not isinstance(item, bool):
                        out.append(str(item))
                    if isinstance(item, (dict, list)):
                        stack.append(item)
            elif isinstance(value, list):
                stack.extend(value)
        return out

    def _favorite_song_candidates(self):
        node = self.c.mina("music.musicToplist.Toplist", "GetDetail",
                           {"topId": 26, "offset": 0, "num": 10, "withTags": True})
        body = ((node.get("data") or {}).get("data") or {})
        out = []
        for song in body.get("song") or []:
            try:
                out.append({"songId": int(song.get("songId")),
                            "songType": int(song.get("songType") or 0)})
            except (TypeError, ValueError):
                continue
        random.shuffle(out)
        return out

    def _search_behavior_candidates(self, search_type):
        node = self.c.app("music.search.SearchCgiService", "DoSearchForQQMusicMobile", {
            "query": "音乐", "highlight": 1, "searchid": "", "sub_searchid": 0,
            "search_type": search_type, "sin": 0, "ein": 29, "page_num": 1,
            "num_per_page": 15, "cat": 2, "grp": 1, "remoteplace": "txt.mqq.all",
            "multi_zhida": 1,
        }, ct=1, cv=200605)
        if not self._behavior_app_ok(node):
            return []
        data = node.get("data") or {}
        if search_type == 4:
            return [v for v in self._behavior_values(data, ("dissid",)) if v.isdigit()]
        return [v for v in self._behavior_values(data, ("mid", "singerMID", "singer_mid"))
                if re.fullmatch(r"[A-Za-z0-9]{10,20}", v)]

    def _favorite_playlist_candidates(self):
        out = list(APP_BEHAVIOR_CANDIDATES["favorite_playlist"])
        try:
            out.extend(self._search_behavior_candidates(4))
        except Exception as exc:                        # noqa: BLE001
            self.log.warn("歌单候选搜索失败：{}".format(redact(str(exc))[:80]))
        return list(dict.fromkeys(out))

    def _favorite_audiobook_candidates(self):
        out = list(APP_BEHAVIOR_CANDIDATES["favorite_audiobook"])
        try:
            node = self.c.app("music.longRadio.LongRadioContent", "GetChannelPageV2", {
                "tabIndex": -1, "abt": "39445_39445003", "splashEndInterval": -1,
                "categoryId": "42800344", "page": 1,
            }, ct=1, cv=200605)
            if self._behavior_app_ok(node):
                for v in self._behavior_values(node.get("data") or {},
                                               ("albumID", "albumId", "album_id",
                                                "radioID", "radioId", "radio_id")):
                    if v.isdigit() and 6 <= len(v) <= 12:
                        out.append(v)
        except Exception as exc:                        # noqa: BLE001
            self.log.warn("有声书候选搜索失败：{}".format(redact(str(exc))[:80]))
        return list(dict.fromkeys(out))

    def _singer_candidates(self):
        out = list(APP_BEHAVIOR_CANDIDATES["follow_singer"])
        try:
            out.extend(self._search_behavior_candidates(7))
        except Exception as exc:                        # noqa: BLE001
            self.log.warn("歌手候选搜索失败：{}".format(redact(str(exc))[:80]))
        return list(dict.fromkeys(out))

    def _add_favorite_song(self, song):
        node = self.c.app("music.musicasset.PlaylistDetailWrite", "AddSonglist", {
            "dirId": 201, "tid": 0, "bFmtUtf8": True,
            "v_songInfo": [{"songId": song["songId"], "songType": song["songType"]}],
        }, ct=1, cv=200605)
        data = node.get("data") or {}
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        entries = result.get("songlist") if isinstance(result.get("songlist"), list) else []
        entry = next((item for item in entries if isinstance(item, dict)
                      and str(item.get("songId") or item.get("backendSongId")) == str(song["songId"])), None)
        if not isinstance(entry, dict) or "existed" not in entry:
            return None
        try:
            existed = int(entry.get("existed"))
        except (TypeError, ValueError):
            return None
        return existed == 0        # True=本次新加，False=原本已收藏

    def _remove_favorite_song(self, song):
        try:
            node = self.c.app("music.musicasset.PlaylistDetailWrite", "DelSonglist", {
                "dirId": 201, "tid": 0, "bFmtUtf8": True,
                "v_songInfo": [{"songId": song["songId"], "songType": song["songType"]}],
            }, ct=1, cv=200605)
            return self._behavior_app_ok(node)
        except Exception as exc:                        # noqa: BLE001
            self.log.warn("撤销临时收藏歌曲失败：{}".format(redact(str(exc))[:80]))
            return False

    def _wait_task_state(self, task_id, want=2):
        """动作后 1.5s×4 重查任务（只读），看 State 是否到 want。"""
        for _ in range(4):
            time.sleep(1.5)
            self._cache = None
            for item in self.tasks():
                if str(item.get("ID")) == str(task_id):
                    if str(item.get("State")) == str(want):
                        return True
                    break
        return False

    def _try_favorite_song(self, task):
        try:
            candidates = self._favorite_song_candidates()
        except Exception as exc:                        # noqa: BLE001
            return False, "候选获取失败：{}".format(redact(str(exc))[:60])
        tried = 0
        last_note = ""
        for song in candidates:
            try:
                added = self._add_favorite_song(song)
            except Exception as exc:                    # noqa: BLE001
                self.log.warn("收藏歌曲 {} 失败：{}".format(song["songId"], redact(str(exc))[:60]))
                continue
            if added is None:
                return False, "返回结构未知，放弃"
            if added is not True:
                continue                                # 原本已收藏，换一个候选
            tried += 1
            try:
                ready = self._wait_task_state(task.get("ID"))
            except Exception as exc:                    # noqa: BLE001
                ready = False
                self.log.warn("任务状态复查异常：{}".format(redact(str(exc))[:60]))
            cleaned = self._remove_favorite_song(song)
            note = "临时收藏已撤销" if cleaned else "临时收藏撤销失败，可能仍有残留"
            if ready:
                return True, "已自动完成：{}（{}）".format(_app_task_label(task), note)
            last_note = note
            self.log.warn("收藏歌曲 {} 后任务状态未更新，换下一首候选".format(song["songId"]))
        if tried:
            return False, "任务状态未更新（已试 {} 首候选，{}）".format(tried, last_note)
        return False, "没找到可收藏的歌曲"

    def _try_favorite_playlist(self, task):
        for playlist_id in self._favorite_playlist_candidates():
            try:
                node = self.c.app("music.follow.FollowStatus", "QueryFollowStatus",
                                  {"type": 500, "id": str(playlist_id)}, ct=1, cv=200605)
                if not self._behavior_app_ok(node):
                    continue
                status = self._behavior_follow_status(node.get("data") or {}, playlist_id,
                                                           ("m_user_status", "m_singer_status"))
                if status is not False:
                    continue                            # 已收藏或状态未知
                node = self.c.app("music.musicasset.PlaylistFavWrite", "FavPlaylist",
                                  {"v_playlistId": [int(playlist_id)]}, ct=1, cv=200605)
                if not self._behavior_app_ok(node):
                    continue
            except Exception as exc:                    # noqa: BLE001
                self.log.warn("收藏歌单 {} 失败：{}".format(playlist_id, redact(str(exc))[:60]))
                continue
            try:
                ready = self._wait_task_state(task.get("ID"))
            except Exception as exc:                    # noqa: BLE001
                ready = False
                self.log.warn("任务状态复查异常：{}".format(redact(str(exc))[:60]))
            try:
                self.c.app("music.musicasset.PlaylistFavWrite", "CancelFavPlaylist",
                           {"v_playlistId": [int(playlist_id)]}, ct=1, cv=200605)
                cleaned = True
            except Exception as exc:                    # noqa: BLE001
                cleaned = False
                self.log.warn("撤销临时收藏歌单失败：{}".format(redact(str(exc))[:60]))
            note = "临时收藏已撤销" if cleaned else "临时收藏撤销失败，可能仍有残留"
            if ready:
                return True, "已自动完成：{}（{}）".format(_app_task_label(task), note)
            return False, "任务状态未更新（{}）".format(note)
        return False, "没找到可收藏的歌单"

    def _try_favorite_audiobook(self, task):
        for book_id in self._favorite_audiobook_candidates():
            try:
                node = self.c.app("music.follow.FollowStatus", "QueryFollowStatus",
                                  {"type": 400, "id": str(book_id)}, ct=1, cv=200605)
                if not self._behavior_app_ok(node):
                    continue
                status = self._behavior_follow_status(node.get("data") or {}, book_id,
                                                           ("m_user_status", "m_singer_status"))
                if status is not False:
                    continue
                node = self.c.app("music.favorSystemWrite.FavorSystem", "do_favor",
                                  {"reqtype": 1, "fav_type": 1, "vec_id": [str(book_id)]},
                                  ct=23, cv=0)
                if not self._behavior_app_ok(node):
                    continue
            except Exception as exc:                    # noqa: BLE001
                self.log.warn("收藏有声书 {} 失败：{}".format(book_id, redact(str(exc))[:60]))
                continue
            try:
                ready = self._wait_task_state(task.get("ID"))
            except Exception as exc:                    # noqa: BLE001
                ready = False
                self.log.warn("任务状态复查异常：{}".format(redact(str(exc))[:60]))
            try:
                self.c.app("music.favorSystemWrite.FavorSystem", "do_favor",
                           {"reqtype": 2, "fav_type": 1, "vec_id": [str(book_id)]},
                           ct=23, cv=0)
                cleaned = True
            except Exception as exc:                    # noqa: BLE001
                cleaned = False
                self.log.warn("撤销临时收藏有声书失败：{}".format(redact(str(exc))[:60]))
            note = "临时收藏已撤销" if cleaned else "临时收藏撤销失败，可能仍有残留"
            if ready:
                return True, "已自动完成：{}（{}）".format(_app_task_label(task), note)
            return False, "任务状态未更新（{}）".format(note)
        return False, "没找到可收藏的有声书"

    def _try_follow_singer(self, task):
        for mid in self._singer_candidates():
            try:
                node = self.c.app("music.concern.ConcernSystem", "cgi_qry_concern_status",
                                  {"vec_userinfo": [{"usertype": 1, "userid": mid}]},
                                  ct=1, cv=200605)
                if not self._behavior_app_ok(node):
                    continue
                status = self._behavior_follow_status(node.get("data") or {}, mid,
                                                           ("map_singer_status", "map_user_status"))
                if status is not False:
                    continue
                node = self.c.app("music.concern.ConcernSystem", "cgi_concern_user_v2", {
                    "bussinesstype": "", "source": 137, "opertype": 0, "bussinessid": "",
                    "userinfo": {"userid": mid, "usertype": 1},
                }, ct=23, cv=0)
                if not self._behavior_app_ok(node):
                    continue
            except Exception as exc:                    # noqa: BLE001
                self.log.warn("关注歌手 {} 失败：{}".format(mid, redact(str(exc))[:60]))
                continue
            try:
                ready = self._wait_task_state(task.get("ID"))
            except Exception as exc:                    # noqa: BLE001
                ready = False
                self.log.warn("任务状态复查异常：{}".format(redact(str(exc))[:60]))
            try:
                self.c.app("music.concern.ConcernSystem", "cgi_concern_user_v2", {
                    "bussinesstype": "", "source": 137, "opertype": 1, "bussinessid": "",
                    "userinfo": {"userid": mid, "usertype": 1},
                }, ct=23, cv=0)
                cleaned = True
            except Exception as exc:                    # noqa: BLE001
                cleaned = False
                self.log.warn("撤销临时关注歌手失败：{}".format(redact(str(exc))[:60]))
            note = "临时关注已撤销" if cleaned else "临时关注撤销失败，可能仍有残留"
            if ready:
                return True, "已自动完成：{}（{}）".format(_app_task_label(task), note)
            return False, "任务状态未更新（{}）".format(note)
        return False, "没找到可关注的歌手"

    def _try_behavior_task(self, task):
        kind = self._behavior_kind(task)
        if kind == "favorite_song":
            return self._try_favorite_song(task)
        if kind == "favorite_playlist":
            return self._try_favorite_playlist(task)
        if kind == "favorite_audiobook":
            return self._try_favorite_audiobook(task)
        if kind == "follow_singer":
            return self._try_follow_singer(task)
        return False, "不支持的行为类型"

    def app_task_report(self, check_only: bool = False) -> Result:
        """App 行为类任务：自动收藏歌曲/歌单/有声书、关注歌手，把 State 1 推成 2。"""
        name = MODULE_LABELS.get("app_task_report", "App行为任务")
        tasks = self.tasks()
        behavior = {str(k) for k in BEHAVIOR_TYPES}
        pending = [t for t in tasks
                   if t.get("State") in (1, "1") and str(t.get("Type")) in behavior]
        supported = [t for t in pending if self._behavior_kind(t)]
        if not supported:
            return self._pending_app_tasks("app_task_report", BEHAVIOR_TYPES)
        if check_only:
            labels = "、".join(str(_app_task_label(t)) for t in supported[:8])
            res = Result("app_task_report", name, True,
                         "体检：可自动完成 {} 项：{}；待在官方 App 完成 {} 项".format(
                             len(supported), labels, len(pending) - len(supported)),
                         skipped=True)
            return self._with_query_status(res, self._floor_failures, len(FLOOR_PAGES))

        done, fails = [], []
        for task in supported:
            try:
                ok, detail = self._try_behavior_task(task)
            except Exception as exc:                    # noqa: BLE001
                ok, detail = False, "异常：{}".format(redact(str(exc))[:80])
            if ok:
                done.append(str(_app_task_label(task)))
            else:
                fails.append("{}（{}）".format(_app_task_label(task), detail))

        res = Result("app_task_report", name, not fails, "")
        if done:
            res.detail = "已自动完成 {} 项：{}".format(len(done), "、".join(done[:8]))
        if fails:
            tail = "失败 {} 项：{}".format(len(fails), "、".join(fails[:4]))
            res.detail = "{}；{}".format(res.detail, tail) if res.detail else tail
        if not res.detail:
            res.detail = "没有可自动完成的 App 行为任务"
        left = sum(1 for t in self.tasks()
                   if t.get("State") in (1, "1") and str(t.get("Type")) in behavior
                   and self._behavior_kind(t))
        res.detail += "；仍待 App 完成 {} 项".format(left)
        return self._with_query_status(res, self._floor_failures, len(FLOOR_PAGES))

    # ---------------- App 任务动作上报（TaskActDataReport） ----------------
    # 实测（2026-12-27）：Type 1001（通知权限）、Type 8000（摇钱树/小组件/小程序听歌/翻卡）
    # 以及名称含「视频广告」的 Type 1003（听歌/听书领金币-视频广告）可以直接上报完成；
    # 听歌/听书时长、分享、集卡、下载等返回 100018「任务行为类型不支持上报」，静默跳过。
    REPORTABLE_ACT_TYPES = {1001, 8000}

    @classmethod
    def _act_reportable(cls, task):
        try:
            task_type = int(task.get("Type") or 0)
        except (TypeError, ValueError):
            task_type = 0
        if task_type in cls.REPORTABLE_ACT_TYPES:
            return True
        # Type 1003 里只有「听歌/听书领金币-视频广告」可上报；积分中心看视频广告任务需要广告 token
        return task_type == 1003 and "领金币-视频广告" in str(task.get("Name") or "")

    def app_task_act_report(self, check_only: bool = False) -> Result:
        """用 App 同款 TaskActDataReport 上报可上报的任务，随后由 app_task_claim 统一领奖。"""
        name = MODULE_LABELS.get("app_task_act_report", "App任务上报")
        tasks = list(self.tasks())
        try:
            daily, _ = Tasks(self.c, self.log)._fetch_daily_tasks()
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001 每日任务查询失败不影响楼层任务
            daily = []
            self.log.warn("每日任务查询失败：{}".format(redact(str(exc))[:80]))
        seen, candidates = set(), []
        for task in tasks + (daily or []):
            if task.get("State") not in (1, "1") or not self._act_reportable(task):
                continue
            task_id = task.get("ID")
            act_id = task.get("_actID") or task.get("ActID") or APP_TASK_ACT_ID
            identity = (str(act_id), str(task_id))
            if not task_id or identity in seen:
                continue
            seen.add(identity)
            candidates.append((task, act_id, task_id))
        if not candidates:
            res = Result("app_task_act_report", name, True, "没有可上报的任务", skipped=True)
            return self._with_query_status(res, self._floor_failures, len(FLOOR_PAGES))
        if check_only:
            labels = "、".join(str(_app_task_label(t)) for t, _, _ in candidates[:8])
            res = Result("app_task_act_report", name, True,
                         "体检：可尝试上报 {} 项：{}".format(len(candidates), labels), skipped=True)
            return self._with_query_status(res, self._floor_failures, len(FLOOR_PAGES))
        done, skipped = [], 0
        for task, act_id, task_id in candidates:
            try:
                node = self.c.app(MOD_ACT_TASK, "TaskActDataReport",
                                  {"actID": act_id, "taskID": task_id, "actData": 1},
                                  ct=23, cv=0, mesh="DevopsBase", cgi_key="TaskActDataReport")
            except LoginExpired:
                raise
            except QMError:
                skipped += 1
                continue
            except Exception as exc:                # noqa: BLE001 单个任务失败继续
                skipped += 1
                if getattr(self.log, "debug_enabled", False):
                    self.log.warn("上报 {} 失败：{}".format(_app_task_label(task), redact(str(exc))[:60]))
                continue
            info = _app_data(node).get("taskStatusInfo") or {}
            if str(info.get("State")) in ("2", "3"):
                done.append(str(_app_task_label(task)))
            else:
                skipped += 1
            sleep(random.uniform(0.4, 0.9))
        detail = "上报完成 {} 项".format(len(done))
        if done:
            detail += "：{}".format("、".join(done[:8]))
        if skipped:
            detail += "（{} 项不支持/跳过）".format(skipped)
        res = Result("app_task_act_report", name, True, detail, skipped=not done)
        return self._with_query_status(res, self._floor_failures, len(FLOOR_PAGES))

    # ---------------- 兑好礼任务（浏览商城 / 查看商品 / 金币兑换） ----------------
    # 金币中心 H5「兑好礼」Tab（PageID Zicb9v）的「商城任务模块」：
    #   浏览商城(1005) / 查看商品(1006)：H5 点按钮后走 TaskActDataReport(actData=1)，
    #     实测 HTTP 可直接上报完成，每天各 3 次（50×3 + 30×3 金币）。
    #   兑换商品(34)：真实兑换后服务端置为可领，只需领奖。
    # 新用户专享福利模块（Z1aOF3U）的「金币兑换任务」(30)：完成任意商品兑换后领 200 金币，
    #   必须真实下单一次（ark.tradecgi.TradeCgi/PlaceOrder，扣金币），所以默认关。

    def _task_module_tasks(self, module_id):
        """GetTaskModules 拉取指定任务模块，返回带 _actID 的任务列表。"""
        node = self.c.signed(MOD_ACT_TASK, "GetTaskModules", {
            "actID": APP_TASK_ACT_ID, "taskModuleIDs": [module_id],
        }, comm_extra=APP_TASK_COMM)
        mods = self._query_data(node).get("taskModules")
        mod = mods.get(module_id) if isinstance(mods, dict) else None
        if not isinstance(mod, dict) or not isinstance(mod.get("TaskList"), list):
            raise ValueError("任务模块 {} 缺少 TaskList".format(module_id))
        return [dict(task, _actID=task.get("_actID") or task.get("ActID") or APP_TASK_ACT_ID)
                for task in mod["TaskList"] if isinstance(task, dict)]

    def _task_info(self, act_id, task_id):
        """单任务状态查询（上报/领奖后刷新 State 与 TaskFinishTime）。"""
        node = self.c.signed(MOD_ACT_TASK, "GetTaskInfos", {
            "actID": act_id, "taskIDs": [task_id],
        }, comm_extra=APP_TASK_COMM)
        infos = _app_data(node).get("taskInfos")
        info = infos.get(task_id) if isinstance(infos, dict) else None
        return info if isinstance(info, dict) else {}

    def _report_act_data(self, act_id, task_id):
        """TaskActDataReport(actData=1)：H5 浏览型任务的同款上报，返回 taskStatusInfo。"""
        node = self.c.signed(MOD_ACT_TASK, "TaskActDataReport", {
            "actID": act_id, "taskID": task_id, "actData": 1,
        }, comm_extra=APP_TASK_COMM)
        data = _app_data(node)
        ret = _app_ret(node)
        if ret not in (0, "0", None):
            raise QMError("TaskActDataReport 返回业务码 {}".format(ret), ret)
        return data.get("taskStatusInfo") or {}

    @staticmethod
    def _exchange_candidates(floors):
        """从兑好礼楼层里找出可兑换商品（status=1 可兑、productID/skuID 有效），按金币升序。"""
        found = []

        def walk(obj):
            if isinstance(obj, dict):
                if "item" in obj and "cost" in obj and "productID" in obj:
                    found.append(obj)
                    return
                for value in obj.values():
                    walk(value)
            elif isinstance(obj, list):
                for value in obj:
                    walk(value)
            elif isinstance(obj, str) and obj.lstrip().startswith("{"):
                try:
                    walk(json.loads(obj))
                except ValueError:
                    pass

        walk(floors or [])
        out = []
        for it in found:
            try:
                product_id = str(it.get("productID") or "")
                sku_id = str(it.get("skuID") or "")
                cost = int(it.get("cost") or 0)
                status = int(it.get("status") or 0)
            except (TypeError, ValueError):
                continue
            # status: 0 未知 / 1 可兑换 / 2 已兑换 / 3 已抢光
            if product_id in ("", "0") or sku_id in ("", "0") or cost <= 0 or status != 1:
                continue
            item = it.get("item") if isinstance(it.get("item"), dict) else {}
            out.append({"productID": product_id, "skuID": sku_id, "cost": cost,
                        "name": clean_nick(str(item.get("name") or ""))})
        out.sort(key=lambda x: x["cost"])
        return out

    def _exchange_floors(self):
        node = self.c.signed(MOD_FLOOR, "GetFloors", {
            "Release": 1, "PageID": EXCHANGE_PAGE_ID, "PersonalityMode": 1,
        }, comm_extra=APP_COIN_COMM)
        return self._query_data(node).get("Floors") or []

    def mall_task(self, check_only: bool = False) -> Result:
        """兑好礼·商城任务：浏览商城/查看商品可上报完成（每日各 3 次），兑换商品只领奖。"""
        key, name = "mall_task", MODULE_LABELS["mall_task"]
        try:
            tasks = self._task_module_tasks(MALL_TASK_MODULE_ID)
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001
            return Result(key, name, False, "任务模块查询失败：{}".format(redact(str(exc))[:80]))

        reportable = [t for t in tasks if _task_type_num(t) in MALL_REPORT_TYPES]
        exchange_claims = [t for t in tasks if _task_type_num(t) == MALL_EXCHANGE_CLAIM_TYPE]

        if check_only:
            labels = []
            for t in reportable:
                state = str(t.get("State"))
                finished = int(t.get("TaskFinishTime") or 0)
                total = int(t.get("TaskMaxTimes") or 1)
                if state == "1" and finished < total:
                    labels.append("{} 可做（{}/{}）".format(_app_task_label(t), finished, total))
                elif state == "2":
                    labels.append("{} 可领".format(_app_task_label(t)))
            for t in exchange_claims:
                if str(t.get("State")) == "2":
                    labels.append("{} 可领".format(_app_task_label(t)))
            detail = "体检：" + ("可做/可领：" + "、".join(labels) if labels else "暂无可做的商城任务")
            return Result(key, name, True, detail, skipped=True)

        done, fails, coins = [], [], 0
        need_verify = 0

        def claim(task, act, tid):
            nonlocal coins, need_verify
            try:
                ret, gain, _ = self._award(act, tid)
            except LoginExpired:
                raise
            except Exception as exc:                # noqa: BLE001 领奖失败按模块失败记
                if _is_need_verify(exc):
                    need_verify += 1
                    return False
                fails.append("{}：{}".format(_app_task_label(task), redact(str(exc))[:60]))
                return False
            if ret in (CODE_COIN_TASK_CLAIMED, 14816772):
                return False
            if str(ret) == str(CODE_NEED_VERIFY):
                need_verify += 1
                return False
            if ret != 0:
                fails.append("{} ret={}".format(_app_task_label(task), ret))
                return False
            coins += gain
            done.append(str(_app_task_label(task)))
            return True

        for task in reportable:
            if need_verify:
                break
            act = task.get("_actID") or APP_TASK_ACT_ID
            tid = task.get("ID")
            if not tid:
                continue
            total = max(1, int(task.get("TaskMaxTimes") or 1))
            finished = int(task.get("TaskFinishTime") or 0)
            state = str(task.get("State"))
            for _ in range(total + 1):
                if state == "3" or finished >= total:
                    break
                if state == "1":
                    try:
                        info = self._report_act_data(act, tid)
                    except LoginExpired:
                        raise
                    except Exception as exc:        # noqa: BLE001
                        fails.append("{}：{}".format(_app_task_label(task), redact(str(exc))[:60]))
                        break
                    state = str(info.get("State") or "")
                if state != "2":
                    break
                if not claim(task, act, tid):
                    break
                fresh = self._task_info(act, tid)
                state = str(fresh.get("State") or "")
                finished = int(fresh.get("TaskFinishTime") or finished + 1)
                if state != "1":
                    break
                sleep(random.uniform(0.5, 1.0))

        for task in exchange_claims:
            if need_verify:
                break
            if str(task.get("State")) != "2":
                continue
            claim(task, task.get("_actID") or APP_TASK_ACT_ID, task.get("ID"))

        counts = {}
        for label in done:
            counts[label] = counts.get(label, 0) + 1
        if counts:
            detail = "完成 {} 次：{}".format(
                len(done), "、".join("{}×{}".format(k, v) if v > 1 else k for k, v in counts.items()))
            if coins:
                detail += "（+{} 金币）".format(coins)
        else:
            detail = "暂无可做的商城任务"
        if need_verify:
            detail += "；{} 项需在 App 内完成安全验证后领取".format(need_verify)
        if fails:
            detail += "；失败 {} 项：{}".format(len(fails), "、".join(fails[:4]))
        res = Result(key, name, not fails, detail, coins=coins, skipped=not done and not fails)
        return res

    def coin_exchange_task(self, check_only: bool = False) -> Result:
        """金币兑换任务：完成任意商品兑换后领 200 金币。默认关（会真实兑换扣金币）。"""
        key, name = "coin_exchange_task", MODULE_LABELS["coin_exchange_task"]
        try:
            tasks = self._task_module_tasks(NEW_USER_TASK_MODULE_ID)
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001
            return Result(key, name, False, "金币兑换任务查询失败：{}".format(redact(str(exc))[:80]))
        task = next((t for t in tasks if _task_type_num(t) == COIN_EXCHANGE_TASK_TYPE), None)
        if task is None:
            return Result(key, name, True, "当前无金币兑换任务（已完成或不在活动期）", skipped=True)
        act = task.get("_actID") or APP_TASK_ACT_ID
        tid = task.get("ID")
        state = str(task.get("State"))
        if state == "3":
            return Result(key, name, True, "金币兑换任务已完成", skipped=True)
        if state == "2":
            if check_only:
                return Result(key, name, True, "体检：兑换已完成，待领奖", skipped=True)
            try:
                ret, gain, _ = self._award(act, tid)
            except LoginExpired:
                raise
            except Exception as exc:                # noqa: BLE001
                if _is_need_verify(exc):
                    return Result(key, name, True, "需在 App 内完成安全验证后领取", skipped=True)
                return Result(key, name, False, "领奖失败：{}".format(redact(str(exc))[:80]))
            if ret == 0:
                return Result(key, name, True, "领取金币兑换任务奖励 +{} 金币".format(gain), coins=gain)
            if ret in (CODE_COIN_TASK_CLAIMED, 14816772):
                return Result(key, name, True, "金币兑换任务奖励已领过", skipped=True)
            if str(ret) == str(CODE_NEED_VERIFY):
                return Result(key, name, True, "需在 App 内完成安全验证后领取", skipped=True)
            return Result(key, name, False, "领奖失败 ret={}".format(ret))
        if state != "1":
            return Result(key, name, True, "金币兑换任务状态 {}，跳过".format(state), skipped=True)

        # State 1：需要真实兑换一件商品。挑最便宜的可兑商品，超过上限不做。
        try:
            candidates = self._exchange_candidates(self._exchange_floors())
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001
            return Result(key, name, False, "兑好礼商品查询失败：{}".format(redact(str(exc))[:80]))
        affordable = [c for c in candidates if c["cost"] <= EXCHANGE_MAX_COST]
        if not affordable:
            cheapest = "，最便宜 {} 金币".format(candidates[0]["cost"]) if candidates else ""
            return Result(key, name, True, "没有 {} 金币内可兑换的商品{}（QQMUSIC_EXCHANGE_MAX_COST 可调）".format(
                EXCHANGE_MAX_COST, cheapest), skipped=True)
        pick = affordable[0]
        label = "{}（{} 金币）".format(pick["name"] or pick["skuID"], pick["cost"])
        if check_only:
            return Result(key, name, True, "体检：将兑换 {} 并领 200 金币（--check 只读）".format(label),
                          skipped=True)
        try:
            self.c.signed("ark.tradecgi.TradeCgi", "PlaceOrder", {
                "items": [{"productID": pick["productID"], "skuID": pick["skuID"], "quantity": 1}],
                "totalAmount": 0, "points": pick["cost"],
            }, comm_extra=APP_EXCHANGE_COMM, cgi_key="PlaceOrder")
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001
            return Result(key, name, False, "兑换下单失败：{}".format(redact(str(exc))[:80]))
        info = self._task_info(act, tid)
        if str(info.get("State")) != "2":
            sleep(1.5)
            info = self._task_info(act, tid)
        if str(info.get("State")) != "2":
            return Result(key, name, False, "已兑换 {}，但任务状态未变为可领（State={}）".format(
                label, info.get("State") or "?"))
        try:
            ret, gain, _ = self._award(act, tid)
        except LoginExpired:
            raise
        except Exception as exc:                    # noqa: BLE001
            return Result(key, name, False, "已兑换 {}，但领奖异常：{}".format(label, redact(str(exc))[:60]))
        if ret == 0:
            return Result(key, name, True, "兑换 {} 后领取任务奖励{}".format(
                label, " +{} 金币".format(gain) if gain else ""), coins=gain)
        if ret in (CODE_COIN_TASK_CLAIMED, 14816772):
            return Result(key, name, True, "兑换 {} 后奖励已领过".format(label), skipped=True)
        return Result(key, name, False, "已兑换 {}，但领奖失败 ret={}".format(label, ret))

    def app_ad_task(self, check_only: bool = False) -> Result:
        return self._pending_app_tasks("app_ad_task", AD_TYPES)


# ==========================================================================
#  合并自 QQ音乐签到.py
# ==========================================================================

# QQ音乐 · 每日签到 + 做任务（青龙脚本）
#
# 环境变量
#   QQMUSIC_CK        必填。多账号换行，每行 `uin#qm_keyst`，可写成 `备注#uin#qm_keyst`。
#                     兼容旧变量 QM_KEY（多行 key）+ QM_UIN（单行 uin，仅单账号可靠）。
#   QQMUSIC_MODULES   选填。增量开关，如 `-vip_lottery,+coin_lottery_draw`。
#   QQMUSIC_MOD_XXX   选填。单模块开关键，如 QQMUSIC_MOD_COIN_LOTTERY_DRAW=1。
#   QQMUSIC_DATA_DIR  选填。续期缓存目录，默认 /ql/data/qqmusic（青龙持久卷）。
#   QQMUSIC_PUSH      选填。0 关闭推送，只打日志（兼容旧写法）。
#   QQMUSIC_NOTIFY    选填。true/false 是否推送，默认 true。
#   QQMUSIC_NOTIFY_ONLY_FAIL 选填。true 时全部成功不推送，默认 false。
#   QQMUSIC_PUSH_ALWAYS 选填。0 表示「全都没变化就不推送」，默认 1 每天推一条。
#   QQMUSIC_CHECK / QQMUSIC_DEBUG 选填。等价 --check / --debug。
#   QQMUSIC_TIMEOUT / QQMUSIC_PROXY 选填。请求超时（默认 20s）与代理（未设置时沿用全局代理）。
#
# 用法
#   python3 QQ音乐签到.py            # 正常跑（签到 + 做任务 + 推送）
#   python3 QQ音乐签到.py --check    # 只读体检：不签到、不领取、不推送
#   python3 QQ音乐签到.py --debug    # 额外打印每个接口的脱敏回包
#   python3 QQ音乐签到.py --only vip_sign,coin_sign   # 只跑指定模块
#   python3 QQ音乐签到.py --fresh     # 忽略本地缓存里的旧 key，强制用环境变量的
#   python3 QQ音乐签到.py login       # 扫码登录：生成二维码，手机 QQ 扫码后自动写入 ck
#
# 纯 HTTP、纯标准库、单文件；不需要抓包、不需要模拟器。
# 凭证续期失败时，用 login 子命令扫码重新登录即可。




# 执行顺序：签到在前，领奖在后（有的奖励要求当天已签）
MODULE_ORDER = [
    "fan_guard",
    "fan_auto",
    "fan_tasks",
    "fan_album",
    "app_task_report",
    "app_task_act_report",
    "app_task_claim",
    "app_ad_task",
    "task_center_sign",
    "vip_sign",
    "coin_sign",
    "coin_lottery_sign",
    "red_packet_rain",
    "coupon",
    "incentives",
    "month_milestone",
    "monthly_gift",
    "vip_lottery",
    "daily_task_claim",
    "coin_exchange_task",
    "mall_task",
    "meal_checkin",
    "sleep_checkin",
    "coin_lottery_draw",
]


# --------------------------------------------------------------------------
# 单账号执行
# --------------------------------------------------------------------------

def run_account(account, modules, args, log) -> dict:
    """跑一个账号，返回 {ok, name, lines, gained, coins, expired}。"""
    state = {"ok": True, "name": account.display, "lines": [], "gained": 0,
             "coins": 0, "expired": False, "results": [], "warnings": 0}
    client = QMClient(account, data_dir(), log=log, debug=args.debug, fresh=args.fresh)

    # 1) 探活：先判凭证还能不能用，别把一堆模块全跑成 2000
    try:
        info = client.profile(live=True)
    except LoginExpired:
        renewed = False
        if not args.check:
            log("账号", "{} 凭证已过期，尝试用旧 key 续期".format(account.display))
            try:
                renewed = client.refresh()
            except Exception as exc:                # noqa: BLE001 续期失败不算异常流程
                log("续期", "{} 续期异常：{}".format(account.display, redact(exc)[:80]))
        if renewed:
            try:
                info = client.profile(live=True)
            except LoginExpired:
                info = {}
        else:
            info = {}
        if not info and client.try_source_credential():
            try:
                info = client.profile(live=True)
            except LoginExpired:
                info = {}
            if info:
                log("凭证", "{} 原始凭证可用，已改用配置中的 key".format(account.display))
        if not info:
            state["ok"] = False
            state["expired"] = True
            state["lines"].append("❌ 凭证失效：qm_keyst 已过期且无法续期，需要重新抓取")
            log("账号", "{} 凭证失效：qm_keyst 已过期且无法续期".format(account.display))
            return state
    except QMError as exc:
        state["ok"] = False
        state["lines"].append("❌ 凭证校验失败：{}".format(str(exc)[:80]))
        return state

    nick = clean_nick(info.get("nick"))
    if nick:
        account.nick = nick
        state["name"] = account.display
    log("账号", "{}（uin={}）登录态正常{}".format(
        state["name"], mask(account.uin), "，昵称 " + nick if nick else ""))

    # 2) 单项隔离。
    box = Tasks(client, log)
    abox = AppTasks(client, log)
    keys = MODULE_ORDER
    for key in keys:
        if not modules.get(key):
            if args.debug:
                log("跳过", "{} 已关闭".format(MODULE_LABELS[key]))
            continue
        try:
            fn = getattr(box, key, None) or getattr(abox, key, None)
            if not fn:
                continue
            res = fn(check_only=args.check)
        except LoginExpired:
            state["ok"] = False
            state["expired"] = True
            state["lines"].append("❌ {}：登录态中途失效（需要重新抓 qm_keyst）".format(
                MODULE_LABELS[key]))
            break
        except QMError as exc:
            state["ok"] = False
            res = Result(key, MODULE_LABELS[key], False, "接口失败：{}".format(str(exc)[:80]))
        except Exception as exc:                    # noqa: BLE001 任何模块炸了都不影响别的
            state["ok"] = False
            res = Result(key, MODULE_LABELS[key], False, "异常：{}".format(str(exc)[:80]))
            if args.debug:
                log("异常", traceback.format_exc(limit=3))
        state["results"].append(res)
        if not res.ok:
            if key in OPTIONAL_MODULES:
                state["warnings"] += 1
            else:
                state["ok"] = False
        state["gained"] += res.gained
        state["coins"] += res.coins
        if res.ok:
            icon = "➖" if res.skipped else "✅"
        else:
            icon = "⚠️" if key in OPTIONAL_MODULES else "❌"
        log(MODULE_LABELS[key], "{} {}".format(icon, res.detail))
        state["lines"].append("{} {}：{}".format(icon, res.name, res.detail))

    # 3) 跑完再续一次，尽量把 72h 窗口往后推
    if not args.check and not state["expired"]:
        try:
            client.refresh()
        except Exception:                            # noqa: BLE001 续期失败无所谓
            pass
    return state


# --------------------------------------------------------------------------
# 汇总 / 推送
# --------------------------------------------------------------------------

def build_summary(states, args, modules) -> tuple:
    ok_cnt = len([s for s in states if s["ok"]])
    fail_cnt = len(states) - ok_cnt
    head = notify_title("QQ音乐体检" if args.check else "QQ音乐签到", ok_cnt, len(states))
    warn_total = sum(s.get("warnings", 0) for s in states)
    if warn_total:
        head += " · 警告 {}".format(warn_total)
    total_gain = sum(s["gained"] for s in states)
    total_coin = sum(s["coins"] for s in states)
    if total_gain or total_coin:
        head += " · 成长值 +{} · 金币 +{}".format(total_gain, total_coin)

    body = [head]
    for st in states:
        body.append("")
        body.append("👤 {}".format(st["name"]))
        body.extend(st["lines"] or ["（无输出）"])
        if st.get("expired"):
            body.append("   ↳ 重新抓法：QQ音乐 PC 端登录 → 抓包取 qm_keyst → 更新 QQMUSIC_CK")
    if args.check:
        body.append("")
        body.append("（--check 只读体检，未做任何签到/领取）")
    changed = any(not r.skipped for st in states for r in st["results"])
    return "\n".join(body), changed, fail_cnt


def notify_enabled() -> bool:
    """QQMUSIC_NOTIFY（默认 true）与旧 QQMUSIC_PUSH=0 任一关闭即不推送。"""
    if not env_bool("QQMUSIC_NOTIFY", True):
        return False
    return str(os.environ.get("QQMUSIC_PUSH", "1")).strip() != "0"


def notify_title(script_name: str, success_count: int, total: int) -> str:
    """三档通知标题：全部成功 / 部分成功 / 全部失败（与仓库其他脚本一致）。"""
    if total == 0:
        return "⚠️ %s 未执行（0/0）" % script_name
    if success_count == total:
        return "✅ %s 全部成功（%d/%d）" % (script_name, success_count, total)
    if success_count == 0:
        return "❌ %s 全部失败（0/%d）" % (script_name, total)
    return "⚠️ %s 部分成功（%d/%d）" % (script_name, success_count, total)


def _resolve_push_send():
    """按脚本目录 → 父目录 → 青龙默认目录回退查找 notify.py / sendNotify.py。"""
    here = Path(__file__).resolve().parent
    for directory in (str(here), str(here.parent), "/ql/data/scripts", "/ql/scripts"):
        if not os.path.isdir(directory):
            continue
        if directory not in sys.path:
            sys.path.insert(0, directory)
        for module_name in ("notify", "sendNotify"):
            try:
                module = __import__(module_name)
                return module.send, module_name
            except Exception:                       # noqa: BLE001
                continue
    return None, ""


def push(title: str, content: str, log) -> None:
    """推送分层：青龙自带 notify → 老 sendNotify，失败重试 3 次，找不到就只写日志。"""
    send, module_name = _resolve_push_send()
    if not send:
        log("推送", "未配置推送通道，结果只写日志")
        return
    for attempt in range(1, 4):
        try:
            send(title, content)
            log("推送", "已通过青龙 {} 发送".format(module_name))
            return
        except Exception as exc:                    # noqa: BLE001
            if attempt < 3:
                log("推送", "{} 第 {}/3 次失败：{}，3s 后重试".format(
                    module_name, attempt, str(exc)[:80]))
                sleep(3)
            else:
                log("推送", "{} 推送最终失败：{}".format(module_name, str(exc)[:80]))


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="QQ音乐每日签到 + 做任务")
    parser.add_argument("--check", action="store_true", help="只读体检，不签到不领取不推送（也可用 QQMUSIC_CHECK=true）")
    parser.add_argument("--debug", action="store_true", help="打印脱敏后的接口回包（也可用 QQMUSIC_DEBUG=true）")
    parser.add_argument("--quiet", action="store_true", help="只输出汇总，不打明细")
    parser.add_argument("--fresh", action="store_true", help="忽略本地缓存 key")
    parser.add_argument("--only", default="", help="只跑指定模块，逗号分隔")
    parser.add_argument("--no-push", action="store_true", help="本次不推送")
    args = parser.parse_args(argv)
    args.check = args.check or env_bool("QQMUSIC_CHECK")
    args.debug = args.debug or env_bool("QQMUSIC_DEBUG")

    log = Logger(data_dir() / "run.log", debug=args.debug)
    stamp = now_cn().strftime("%Y-%m-%d %H:%M:%S")
    log("启动", "{} · 模式：{}{}".format(stamp, "只读体检" if args.check else "签到",
                                        " · DEBUG" if args.debug else ""))
    proxy, proxy_source = resolve_proxy()
    log("网络", "{}（{}）".format(mask_proxy(proxy) if proxy else "直连", proxy_source))

    accounts = load_accounts(log)
    if not accounts:
        msg = "未配置 QQMUSIC_CK（格式 `uin#qm_keyst`，多账号换行）"
        log("配置", msg)
        if not args.check and not args.no_push and notify_enabled():
            push("【QQ音乐】未配置凭证", msg + "\n\n" + stamp, log)
        return 1
    log("配置", "读到 {} 个账号：{}".format(
        len(accounts), "、".join(mask(a.uin) for a in accounts)))

    modules = load_modules()
    if args.only:
        wanted = {t.strip().lower().replace("-", "_") for t in args.only.split(",") if t.strip()}
        unknown = wanted - set(modules)
        if unknown:
            log("配置", "忽略未知模块：{}".format("、".join(sorted(unknown))))
        for key in modules:
            modules[key] = key in wanted

    enabled = [MODULE_LABELS[k] for k, v in modules.items() if v]
    log("配置", "启用模块 {} 个：{}".format(len(enabled), "、".join(enabled)))

    states = []
    for account in accounts:
        log("账号", "===== 开始处理 {} =====".format(account.display))
        try:
            states.append(run_account(account, modules, args, log))
        except Exception as exc:                    # noqa: BLE001 单账号整体异常不影响别人
            log("异常", "{} 执行失败：{}".format(account.display, str(exc)[:100]))
            if args.debug:
                log("异常", traceback.format_exc(limit=4))
            states.append({"ok": False, "name": account.display,
                           "lines": ["❌ 执行异常：{}".format(str(exc)[:100])],
                           "gained": 0, "coins": 0, "expired": False, "results": []})

    summary, changed, fail_cnt = build_summary(states, args, modules)
    state_file = data_dir() / "state.json"
    prev = read_json(state_file, {}) or {}
    write_json(state_file, {
        "last_run": stamp,
        "date": now_cn().strftime("%Y-%m-%d"),
        "mode": "check" if args.check else "sign",
        "runs": int(prev.get("runs") or 0) + 1,
        "accounts": [{"uin": mask(a.uin), "name": s["name"], "ok": s["ok"]} for a, s in
                     zip(accounts, states)],
    })

    if not args.quiet:
        print("")
        print(summary)
    else:
        print(summary.splitlines()[0])

    # QQMUSIC_NOTIFY=false / QQMUSIC_PUSH=0 / --no-push：只打日志不推送
    push_off = args.no_push or not notify_enabled()
    only_fail = env_bool("QQMUSIC_NOTIFY_ONLY_FAIL", False)
    push_always = (not args.check) and (not push_off)
    if push_always and only_fail and fail_cnt == 0:
        log("推送", "QQMUSIC_NOTIFY_ONLY_FAIL=true 且本次全部成功，跳过推送")
    elif push_always and (changed or fail_cnt or
                          str(os.environ.get("QQMUSIC_PUSH_ALWAYS", "1")).strip() != "0"):
        push(notify_title("QQ音乐体检" if args.check else "QQ音乐签到",
                          len(states) - fail_cnt, len(states)), summary, log)

    expired = [s["name"] for s in states if s.get("expired")]
    if expired:
        log("提醒", "以下账号凭证失效，需要重新抓 qm_keyst：{}".format("、".join(expired)))
    # 退出码策略：全失败 exit(1)，部分失败/全成功 exit(0)（与仓库其他脚本一致）
    return 1 if fail_cnt == len(states) else 0


# --------------------------------------------------------------------------
# 扫码登录（纯标准库）：给二维码 → 手机 QQ 扫码确认 → 自动拿 qm_keyst 写 ck
# --------------------------------------------------------------------------

PTLOGIN_APPID = "716027609"
PTLOGIN_DAID = "383"
QQMUSIC_OAUTH_APPID = "100497308"
QQMUSIC_OAUTH_CALLBACK = "https://y.qq.com/portal/wx_redirect.html"
QQMUSIC_OAUTH_REDIRECT = QQMUSIC_OAUTH_CALLBACK + "?login_type=1&surl=https://y.qq.com/"


def _hash33(value: str, seed: int = 0) -> int:
    """QQ 二维码状态和授权表单使用不同的初始值。"""
    for ch in value:
        seed = (seed * 33 + ord(ch)) & 0x7FFFFFFF
    return seed


def _music_oauth_code(opener, jar, redirect: str, user_agent: str) -> str:
    """完成已在手机上确认的 QQ 音乐授权，返回一次性授权码。"""
    from uuid import uuid4

    target = urllib.parse.urlsplit(redirect)
    if (target.scheme != "https"
            or target.netloc not in {"ssl.ptlogin2.graph.qq.com", "ssl.ptlogin2.qq.com"}
            or target.path != "/check_sig"):
        raise ValueError("QQ 登录回调地址无法验证")
    headers = {"User-Agent": user_agent, "Referer": "https://xui.ptlogin2.qq.com/"}
    with opener.open(urllib.request.Request(redirect, headers=headers), timeout=15):
        pass

    session_key = next((item.value for item in jar if item.name == "p_skey"
                        and item.domain.lstrip(".") == "graph.qq.com"), "")
    if not session_key:
        raise ValueError("QQ 互联未建立授权会话")

    state = uuid4().hex
    form = urllib.parse.urlencode({
        "response_type": "code", "client_id": QQMUSIC_OAUTH_APPID,
        "redirect_uri": QQMUSIC_OAUTH_REDIRECT,
        "scope": "get_user_info,get_app_friends", "state": state,
        "switch": "", "from_ptlogin": "1", "src": "1", "update_auth": "1",
        "openapi": "1010_1030", "g_tk": _hash33(session_key, 5381),
        "auth_time": int(time.time() * 1000), "ui": str(uuid4()),
    }).encode("ascii")
    authorize = "https://graph.qq.com/oauth2.0/authorize"
    request = urllib.request.Request(authorize, data=form, headers={
        "User-Agent": user_agent, "Origin": "https://graph.qq.com", "Referer": authorize,
    })
    with opener.open(request, timeout=15) as response:
        location = response.headers.get("Location", "")
    callback = urllib.parse.urlsplit(location)
    if callback._replace(query="", fragment="").geturl() != QQMUSIC_OAUTH_CALLBACK:
        raise ValueError("QQ 互联未返回音乐授权回调，请确认手机授权结果")
    params = urllib.parse.parse_qs(callback.query)
    if params.get("state") != [state] or len(params.get("code", [])) != 1:
        raise ValueError("QQ 音乐授权回调校验失败")
    return params["code"][0]


def _exchange_music_code(opener, code: str, user_agent: str) -> Account:
    payload = {"comm": {"ct": 24, "cv": 0, "tmeLoginType": 2}, "req_1": {
        "module": "QQConnectLogin.LoginServer", "method": "QQLogin", "param": {"code": code},
    }}
    request = urllib.request.Request(
        "https://u.y.qq.com/cgi-bin/musicu.fcg", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": user_agent,
                 "Origin": "https://y.qq.com", "Referer": "https://y.qq.com/"},
    )
    with opener.open(request, timeout=15) as response:
        result = json.load(response)
    node = result.get("req_1") or {}
    if result.get("code") != 0 or node.get("code") != 0:
        status = node.get("code", result.get("code"))
        raise ValueError("QQ 音乐未发放凭证（状态 {}）".format(status if isinstance(status, int) else "未知"))
    data = node.get("data") or {}
    uin = str(data.get("musicid") or "")
    key = data.get("musickey") or ""
    if not re.fullmatch(r"[1-9][0-9]{4,14}", uin) or not re.fullmatch(r"Q_H_L_[A-Za-z0-9_+=/-]{14,}", key):
        raise ValueError("QQ 音乐登录返回的凭证格式异常")
    return Account(uin=uin, key=key)


def _update_ck_file(path: Path, account: Account) -> None:
    """替换同一账号的凭证，保留其他账号、备注及注释。"""
    from tempfile import NamedTemporaryFile

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    updated = []
    replaced = False
    for line in lines:
        parsed = _split_ck_line(line)
        if not parsed or parsed[1].lstrip("oO0") != account.uin:
            updated.append(line)
        elif not replaced:
            fields = [parsed[0], account.uin, account.key] if parsed[0] else [account.uin, account.key]
            updated.append("#".join(fields))
            replaced = True
    if not replaced:
        updated.append("{}#{}".format(account.uin, account.key))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write("\n".join(updated) + "\n")
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def login_cmd(argv=None) -> int:
    """扫码登录并写入 ck.txt。无需抓包、无需模拟器。

    用法： python QQ音乐签到.py login [--timeout 300]
    """
    import http.cookiejar

    class KeepRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

        def http_error_302(self, req, fp, code, msg, headers):
            return fp

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    ap = argparse.ArgumentParser(description="QQ音乐扫码登录，获取 qm_keyst")
    ap.add_argument("--timeout", type=int, default=300, help="等待扫码的秒数（默认 300）")
    ap.add_argument("--out", default="", help="二维码图片保存路径（默认 data/login_qr.png）")
    a = ap.parse_args(argv)
    if a.timeout <= 0:
        ap.error("--timeout 必须为正整数")

    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        proxy_handler(), urllib.request.HTTPCookieProcessor(cj), KeepRedirect())

    def get(url, referer="https://y.qq.com/"):
        req = urllib.request.Request(url, headers={
            "User-Agent": ua, "Referer": referer,
            "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"})
        try:
            with opener.open(req, timeout=15) as r:
                return r.read()
        except Exception:
            return b""

    def cookie(name):
        for c in cj:
            if c.name == name and c.value:
                return c.value
        return ""

    def poll_url(token):
        return ("https://ssl.ptlogin2.qq.com/ptqrlogin?u1=%s&ptqrtoken=%s&ptredirect=0"
                "&h=1&t=1&g=1&from_ui=1&ptlang=2052&action=0-0-%s&js_ver=20110301"
                "&js_type=1&login_sig=&pt_uistyle=40&aid=%s&daid=%s"
                "&pt_3rd_aid=100497308&has_onekey=1"
                % (urllib.parse.quote("https://graph.qq.com/oauth2.0/login_jump", safe=""),
                   token, int(time.time() * 1000), PTLOGIN_APPID, PTLOGIN_DAID))

    show = ("https://ssl.ptlogin2.qq.com/ptqrshow?appid=%s&e=2&l=M&s=3&d=200&v=4"
            "&t=%s&daid=%s&pt_3rd_aid=100497308"
            % (PTLOGIN_APPID, time.time(), PTLOGIN_DAID))

    out = Path(a.out) if a.out else (data_dir() / "login_qr.png")
    out.parent.mkdir(parents=True, exist_ok=True)

    def refresh_qr():
        png = get(show)
        qrsig = cookie("qrsig")
        if png[:8] != b"\x89PNG\r\n\x1a\n" or not qrsig:
            return None
        out.write_bytes(png)
        return qrsig

    qrsig = refresh_qr()
    if not qrsig:
        print("获取二维码失败，请检查网络后重试")
        return 1
    print("二维码已保存：{}".format(out))
    print("请用手机 QQ 扫描该二维码，并在手机上点确认登录（{} 秒内有效，过期会自动刷新）"
          .format(a.timeout))

    deadline = time.time() + a.timeout
    redirect = ""
    last_tip = ""
    while time.time() < deadline:
        body = get(poll_url(_hash33(qrsig)), referer="https://y.qq.com/").decode("utf-8", "replace")
        m = re.search(r"ptuiCB\('(\d+)','[^']*','([^']*)','[^']*','([^']*)'", body)
        if not m:
            time.sleep(2)
            continue
        code, url, _msg = m.group(1), m.group(2), m.group(3)
        if code == "0":
            redirect = url
            break
        if code == "65":
            qrsig_new = refresh_qr()
            if qrsig_new:
                qrsig = qrsig_new
                print("二维码已刷新：{}".format(out))
        elif code == "67" and last_tip != "67":
            print("已扫描，请在手机上确认登录…")
            last_tip = "67"
        time.sleep(2)
    else:
        print("等待超时，未完成登录（可重跑 login 换新二维码）")
        return 1

    stage = "QQ 互联授权"
    try:
        code = _music_oauth_code(opener, cj, redirect, ua)
        stage = "QQ 音乐凭证交换"
        account = _exchange_music_code(opener, code, ua)
        stage = "新凭证在线校验"
        directory = data_dir()
        client = QMClient(account, directory, log=SilentLog(), fresh=True)
        valid, _ = client.verify()
        if not valid:
            print("新凭证未通过在线校验，已保留旧配置")
            return 1
        stage = "保存账号"
        _update_ck_file(directory / "ck.txt", account)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, QMError) as exc:
        print("{}失败（{}），已保留旧配置".format(stage, type(exc).__name__))
        return 1
    print("登录完成，账号 {} 的新凭证已通过在线校验并保存。".format(mask(account.uin)))
    return 0


# 可选的真机/模拟器设备操作子命令（device / device-daily），主签到不需要。
# adb 命令默认从 PATH 解析；设备序列号必填（如 127.0.0.1:16384 或 adb devices 里的序列号）
ADB = os.environ.get("QQMUSIC_ADB") or "adb"
SERIAL = (os.environ.get("QQMUSIC_SERIAL") or "").strip()
PKG = "com.tencent.qqmusic"


def sh(*args, timeout=60):
    cmd = [ADB, "-s", SERIAL] + list(args)
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    return p.stdout or ""


def device_log(msg):
    print("[{}] {}".format(time.strftime("%H:%M:%S"), msg), flush=True)


def ensure_connected():
    if not SERIAL:
        raise SystemExit("未配置 QQMUSIC_SERIAL（adb devices 里的设备序列号，如 127.0.0.1:16384）")
    sh("connect", SERIAL)
    state = sh("get-state").strip()
    if state != "device":
        raise SystemExit("adb 未连上 {}（检查设备连接或模拟器是否启动）".format(SERIAL))


def wake():
    sh("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    sh("shell", "wm", "dismiss-keyguard")


def tree():
    """返回 [(text, desc, cls, bounds, clickable)]"""
    sh("shell", "uiautomator", "dump", "/sdcard/ui.xml", timeout=90)
    raw = sh("shell", "cat", "/sdcard/ui.xml", timeout=60)
    out = []
    try:
        root = ET.fromstring(raw[raw.find("<?xml"):])
    except Exception:
        return out
    for node in root.iter("node"):
        t = (node.get("text") or "").strip()
        d = (node.get("content-desc") or "").strip()
        cls = node.get("class") or ""
        b = node.get("bounds") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        out.append({"text": t, "desc": d, "cls": cls, "bounds": (x1, y1, x2, y2),
                    "center": ((x1 + x2) // 2, (y1 + y2) // 2),
                    "clickable": node.get("clickable") == "true"})
    return out


def tap(x, y):
    sh("shell", "input", "tap", str(x), str(y))


def find(nodes, *keys, cls=None, exact=False):
    for n in nodes:
        blob = n["text"] + " " + n["desc"]
        for k in keys:
            hit = (blob.strip() == k) if exact else (k in blob)
            if hit and (cls is None or cls in n["cls"]):
                return n
    return None


def tap_text(*keys, wait=1.0, exact=False, cls=None):
    nodes = tree()
    n = find(nodes, *keys, exact=exact, cls=cls)
    if not n:
        return False
    tap(*n["center"])
    time.sleep(wait)
    return True


def wait_text(*keys, timeout=20, interval=1.5):
    end = time.time() + timeout
    while time.time() < end:
        if find(tree(), *keys):
            return True
        time.sleep(interval)
    return False


def launch_app():
    wake()
    cur = sh("shell", "dumpsys", "window", "|", "grep", "mCurrentFocus")
    if PKG in cur:
        return
    sh("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(6)


def leave_ad(max_try=4):
    for _ in range(max_try):
        t = tree()
        if find(t, "点击跳转", "浏览8秒", "关闭广告") or (find(t, "广告") and not find(t, "看视频")):
            n = find(t, "关闭广告", "跳过", "×")
            if n:
                tap(*n["center"])
            else:
                sh("shell", "input", "keyevent", "KEYCODE_BACK")
            time.sleep(2)
            continue
        return True
    return False


COIN_MARKS = ("看视频", "金币收益", "赚金币", "兑换好礼")


def go_coin_page():
    """首页 -> 我的 -> 领现金 -> 金币中心。"""
    launch_app()
    leave_ad()
    close_popups()
    for _ in range(4):
        if find(tree(), *COIN_MARKS):
            return True
        # 底部「我的」tab
        if not find(tree(), "我的", exact=True):
            tap_text("我的", wait=2.2, exact=True)
        t = tree()
        n = find(t, "领现金", "领金币", "金币中心", cls=None)
        if n:
            tap(*n["center"])
            time.sleep(3.0)
            if find(tree(), *COIN_MARKS):
                return True
        # 兜底：直接点右上角领现金位置
        tap(808, 212)
        time.sleep(2.5)
        if find(tree(), *COIN_MARKS):
            return True
        time.sleep(1.0)
    return False


RISK_TEXTS = ("验证码", "安全验证", "拖动滑块", "操作频繁", "账号异常", "环境异常")


def risk_hit():
    t = tree()
    return bool(find(t, *RISK_TEXTS, exact=False))


def close_popups(max_try=3):
    """关掉签到弹窗/广告插屏。"""
    for _ in range(max_try):
        t = tree()
        n = find(t, "关闭", "跳过", "×", "我知道了", "以后再说", exact=False)
        if n:
            tap(*n["center"])
            time.sleep(1.2)
            continue
        return


def muted():
    return "1" if "mute" in sh("shell", "settings", "get", "system", "volume_music").lower() else None


def set_volume_zero():
    for s in ("music", "ring", "alarm", "notification"):
        sh("shell", "media", "volume", "--stream", "3", "--set", "0")


# ---------------------------------------------------------------- 看广告

AD_DONE_TEXTS = ("浏览时间不足", "恭喜获得", "金币已到账", "领取成功", "已获得")
AD_BAD_TEXTS = ("暂无广告", "广告加载失败", "没有更多", "已达上限")


def watch_one_ad() -> str:
    """点一次「看视频」，走完广告（点击跳转 -> 停留 8s -> 回退）。返回 ok/skip/fail。"""
    close_popups()
    if not tap_text("看视频", "看广告", wait=2.5):
        if find(tree(), *AD_BAD_TEXTS):
            return "skip"
        if not tap_text("领金币", wait=2.5):
            return "skip"
    # 广告页出现
    if not wait_text("浏览", "广告", "跳过", timeout=15):
        return "skip"
    # 按要求点「点击跳转后再浏览 8 秒」
    jumped = tap_text("点击跳转", "浏览8秒", "浏览 8 秒", wait=3)
    if not jumped:
        tap(*find(tree(), "广告").get("center", (450, 1300)))
        time.sleep(2)
    stay = 8 + random.randint(2, 4)
    device_log("    广告页停留 {}s".format(stay))
    time.sleep(stay)
    # 回 App
    for _ in range(2):
        sh("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(2)
        t = tree()
        if find(t, "看视频", "金币收益", "浏览时间不足"):
            break
    # 判定
    end = time.time() + 20
    while time.time() < end:
        t = tree()
        if find(t, *AD_DONE_TEXTS):
            time.sleep(1.5)
            close_popups(2)
            return "ok"
        if find(t, "看视频", "金币收益"):
            return "ok"
        time.sleep(2)
    close_popups(2)
    return "fail"


def cmd_ads(args):
    launch_app()
    if not go_coin_page():
        device_log("没找到金币中心页面，先手动打开一次再跑")
        return 1
    ok = skip = fail = 0
    for i in range(1, args.count + 1):
        r = watch_one_ad()
        device_log("第 {} 条广告：{}".format(i, r))
        if r == "ok":
            ok += 1
        elif r == "skip":
            skip += 1
            if skip >= 3:
                device_log("连续 3 次没拉到广告，停止（多为填充不足或当日次数用完）")
                break
        else:
            fail += 1
        time.sleep(random.uniform(3, 6))
    device_log("广告结束：成功 {} / 跳过 {} / 失败 {}".format(ok, skip, fail))
    return 0


# ---------------------------------------------------------------- 听歌

def cmd_listen(args):
    launch_app()
    set_volume_zero()
    # 首页第一条推荐直接播
    if not tap_text("推荐", "猜你喜欢", "每日推荐", wait=3):
        go_coin_page()
        tap_text("首页", wait=3)
        tap_text("推荐", "猜你喜欢", wait=3)
    nodes = tree()
    song = None
    for n in nodes:
        if n["clickable"] and n["bounds"][3] - n["bounds"][1] > 80 and n["bounds"][0] < 600:
            song = n
            break
    if song:
        tap(*song["center"])
        time.sleep(4)
    # 兜底：底部播放条里的播放入口
    if not find(tree(), "暂停", "正在播放"):
        tap_text("播放", wait=3)
    device_log("开始播放，静音，计时 {} 分钟".format(args.minutes))
    total = args.minutes * 60
    step = 300
    for _ in range(0, total, step):
        time.sleep(min(step, total))
        # 防止息屏/被广告打断：把音量压到 0 并确认还在播
        set_volume_zero()
        if not find(tree(), "暂停"):
            tap_text("播放", wait=2)
    device_log("听歌结束")
    return 0


# ---------------------------------------------------------------- 收藏 / 分享

def open_first_song_menu():
    launch_app()
    tap_text("首页", wait=2)
    tap_text("推荐", "猜你喜欢", wait=3)
    time.sleep(2)
    nodes = tree()
    # 找歌曲条目（高度适中的可点节点），长按弹菜单
    for n in nodes:
        x1, y1, x2, y2 = n["bounds"]
        if n["clickable"] and 90 < (y2 - y1) < 220 and x1 < 200:
            sh("shell", "input", "swipe", str(n["center"][0]), str(n["center"][1]),
               str(n["center"][0]), str(n["center"][1]), "900")
            time.sleep(2)
            return True
    return False


def cmd_fav(args):
    if not open_first_song_menu():
        device_log("没定位到歌曲条目（界面变了），跳过")
        return 1
    on = find(tree(), "已收藏", "取消收藏")
    if on:
        tap(*on["center"])
        device_log("原本已收藏 -> 取消（保持原状）")
        time.sleep(1.5)
        tap(*find(tree(), "已收藏", "取消收藏")["center"]) if find(tree(), "已收藏", "取消收藏") else None
        return 0
    n = find(tree(), "收藏")
    if not n:
        device_log("菜单里没有收藏项，关闭菜单")
        sh("shell", "input", "keyevent", "KEYCODE_BACK")
        return 1
    tap(*n["center"])
    time.sleep(2)
    device_log("已收藏（任务计数）")
    sh("shell", "input", "keyevent", "KEYCODE_BACK")
    # 恢复：再点一次取消收藏
    time.sleep(1)
    if open_first_song_menu():
        n2 = find(tree(), "已收藏", "取消收藏")
        if n2:
            tap(*n2["center"])
            device_log("已取消收藏（恢复原状）")
        sh("shell", "input", "keyevent", "KEYCODE_BACK")
    return 0


def cmd_share(args):
    if not open_first_song_menu():
        device_log("没定位到歌曲条目，跳过")
        return 1
    n = find(tree(), "分享")
    if not n:
        device_log("菜单里没有分享项")
        sh("shell", "input", "keyevent", "KEYCODE_BACK")
        return 1
    tap(*n["center"])
    time.sleep(3)
    # 到分享面板即算完成，直接退回来（不真的发给别人）
    device_log("已打开分享面板（任务计数），关闭")
    for _ in range(3):
        sh("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1)
    return 0



# ---------------------------------------------------------------- 金币中心广告连点

def coin_value(nodes):
    for n in nodes:
        t = n["text"] + n["desc"]
        m = re.search(r"金币收益[:：]\s*(\d+)", t)
        if m:
            return int(m.group(1))
    return None


def open_coin_center():
    """我的 -> 领现金/金币 -> 金币中心页"""
    launch_app()
    leave_ad()
    for _ in range(3):
        t = tree()
        if coin_value(t) is not None:
            return True
        if tap_text("我的", wait=3):
            t = tree()
            n = find(t, "领现金", "金币", "金币中心")
            if n:
                tap(*n["center"])
                time.sleep(5)
                continue
        time.sleep(1)
    return coin_value(tree()) is not None


def tap_watch_button():
    t = tree()
    anchor = find(t, "看视频领金币", "看视频得金币", "看视频")
    if anchor:
        x1, y1, x2, y2 = anchor["bounds"]
        # 按钮在该行右侧
        tap(x2 - 60, (y1 + y2) // 2)
        return True
    if find(t, "已达上限", "今日次数已用完", "暂无广告"):
        return False
    tap(744, 1300)  # 兜底坐标
    return True


def cmd_coin_ads(args):
    """在金币中心循环「看视频 -> 浏览5秒翻倍」，靠金币余额变化判成败。"""
    if not open_coin_center():
        device_log("没进入金币中心，退出（常见原因：被「领0.3元提现卡/去下载」浮层挡住，需人工关一次）")
        return 1
    start = coin_value(tree())
    device_log("起始金币 {}".format(start))
    ok = fail = 0
    for i in range(1, args.count + 1):
        if risk_hit():
            device_log("检测到风控/验证提示，立即停止")
            return 2
        before = coin_value(tree())
        if not tap_watch_button():
            device_log("没有可看的广告了")
            break
        time.sleep(4)
        # 奖励弹窗里的「浏览X秒再领N金币」
        got = tap_text("浏览5秒再领", "浏览 5 秒再领", "再领", wait=1.5)
        if not got:
            # 弹窗按钮位置固定（900x1600 下 x=450,y=830），webview 文本偶尔不暴露
            tap(450, 830)
            time.sleep(2)
        if True:
            time.sleep(7)
            sh("shell", "input", "keyevent", "KEYCODE_BACK")
            time.sleep(2.5)
            # 关掉落地页残留
            t = tree()
            n = find(t, "关闭", "×", "关闭广告")
            if n and coin_value(t) is None:
                tap(*n["center"])
                time.sleep(1.5)
        else:
            device_log("  没找到翻倍按钮（可能是纯发放弹窗）")
        after = coin_value(tree())
        gained = (after - before) if (after is not None and before is not None) else None
        device_log("第 {} 轮：金币 {} -> {}（+{}）".format(i, before, after, gained))
        if gained and gained > 0:
            ok += 1
        else:
            fail += 1
            if fail >= 2:
                device_log("连续没涨金币，停止")
                break
        # 弹窗关闭
        t = tree()
        n = find(t, "关闭", "×", "我知道了")
        if n and coin_value(t) is None:
            tap(*n["center"])
            time.sleep(1.2)
        time.sleep(random.uniform(2, 4))
    end = coin_value(tree())
    device_log("结束金币 {}，本次共 +{}，成功 {} 轮".format(end, (end - start) if (end and start) else None, ok))
    return 0


def cmd_daily(args):
    rc = cmd_listen(args)
    close_popups(3)
    cmd_fav(args)
    close_popups(3)
    cmd_share(args)
    close_popups(3)
    cmd_ads(args)
    return rc


def device_main(argv):
    ap = argparse.ArgumentParser(description="MuMu 里 QQ音乐真实行为自动化")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tree")
    p = sub.add_parser("ads"); p.add_argument("--count", type=int, default=5); p.set_defaults(fn=cmd_ads)
    p = sub.add_parser("listen"); p.add_argument("--minutes", type=int, default=30); p.set_defaults(fn=cmd_listen)
    p = sub.add_parser("fav"); p.set_defaults(fn=cmd_fav)
    p = sub.add_parser("share"); p.set_defaults(fn=cmd_share)
    p = sub.add_parser("coinads"); p.add_argument("--count", type=int, default=10); p.set_defaults(fn=cmd_coin_ads)
    p = sub.add_parser("daily"); p.add_argument("--count", type=int, default=5)
    p.add_argument("--minutes", type=int, default=30); p.set_defaults(fn=cmd_daily)
    args = ap.parse_args(argv)

    ensure_connected()
    if args.cmd == "tree":
        for n in tree():
            if n["text"] or n["desc"]:
                print("{:<28} {:<28} {}".format(n["text"][:26], n["desc"][:26], n["bounds"]))
        return 0
    return args.fn(args)

HERE = Path(__file__).resolve().parent
# MuMu 模拟器安装目录（可选，仅 device-daily 用）；未配置时跳过模拟器启动
MUMU = (os.environ.get("QQMUSIC_MUMU_DIR") or "").strip()
MANAGER = Path(MUMU) / "nx_main" / "MuMuManager.exe" if MUMU else None
# device-daily 领奖步骤用的凭证文件；留空时使用 data_dir()/ck.txt
CK_FILE = (os.environ.get("QQMUSIC_CK_FILE") or "").strip()
QL_SCRIPT = Path(__file__).resolve()
LOG_DIR = HERE / "logs"




def device_daily_log(msg):
    line = "[{}] {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    LOG_DIR.mkdir(exist_ok=True)
    with open(LOG_DIR / "daily-{}.log".format(time.strftime("%Y%m%d")), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def adb(*args, timeout=120):
    p = subprocess.run([str(ADB), "-s", SERIAL] + list(args), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return (p.stdout or "").strip()


def ensure_emulator() -> bool:
    if not SERIAL:
        device_daily_log("未配置 QQMUSIC_SERIAL，跳过模拟器启动")
        return False
    if not MANAGER or not MANAGER.exists():
        device_daily_log("未配置 QQMUSIC_MUMU_DIR（MuMu 安装目录，含 nx_main/MuMuManager.exe），跳过模拟器启动")
        return False
    try:
        out = subprocess.run([str(MANAGER), "info", "-v", "0"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60).stdout or ""
    except Exception as e:
        device_daily_log("MuMuManager 调用失败: {}".format(e))
        return False
    if '"player_state":"started"' in out.replace(" ", "") or "started" in out:
        device_daily_log("模拟器已在运行")
    else:
        device_daily_log("启动模拟器实例 0")
        subprocess.run([str(MANAGER), "control", "-v", "0", "launch"], capture_output=True, timeout=120)
        time.sleep(35)
    for _ in range(10):
        adb("connect", SERIAL)
        if adb("get-state") == "device":
            device_daily_log("adb 已连接")
            return True
        time.sleep(5)
    device_daily_log("adb 连不上")
    return False


def ensure_proxy(on=True):
    if on:
        adb("shell", "settings", "put", "global", "http_proxy", "127.0.0.1:8081")
    else:
        adb("shell", "settings", "put", "global", "http_proxy", ":0")


def device_daily_main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--ads", type=int, default=8, help="看视频广告轮数")
    ap.add_argument("--listen", type=int, default=30, help="听歌分钟数")
    ap.add_argument("--no-fav", action="store_true")
    ap.add_argument("--no-share", action="store_true")
    ap.add_argument("--no-claim", action="store_true")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)

    device_daily_log("=== 开始 ===")
    if not ensure_emulator():
        device_daily_log("模拟器不可用，退出")
        return 2
    adb("shell", "svc", "power", "stayon", "true")



    rc = 0
    if args.ads > 0:
        device_daily_log("--- 看广告 {} 轮 ---".format(args.ads))
        try:
            cmd_coin_ads(argparse.Namespace(count=args.ads))
        except Exception as e:
            device_daily_log("广告步骤异常: {}".format(e))
            rc = 1
    if args.listen > 0:
        device_daily_log("--- 听歌 {} 分钟 ---".format(args.listen))
        try:
            cmd_listen(argparse.Namespace(minutes=args.listen))
        except Exception as e:
            device_daily_log("听歌步骤异常: {}".format(e))
            rc = 1
    if not args.no_fav:
        device_daily_log("--- 收藏/取消收藏 ---")
        try:
            cmd_fav(argparse.Namespace())
        except Exception as e:
            device_daily_log("收藏步骤异常: {}".format(e))
    if not args.no_share:
        device_daily_log("--- 分享面板 ---")
        try:
            cmd_share(argparse.Namespace())
        except Exception as e:
            device_daily_log("分享步骤异常: {}".format(e))

    if not args.no_claim:
        device_daily_log("--- 领取 App 端已完成奖励 ---")
        ck_path = Path(CK_FILE) if CK_FILE else (data_dir() / "ck.txt")
        ck = ck_path.read_text(encoding="utf-8").strip() if ck_path.exists() else ""
        if not ck:
            device_daily_log("没有凭证文件，跳过领奖")
        else:
            env = dict(os.environ, QQMUSIC_CK=ck, QQMUSIC_PUSH="0")
            p = subprocess.run([sys.executable, str(QL_SCRIPT), "--only", "app_task_claim",
                                "--debug" if args.debug else "--quiet"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               env=env, cwd=str(QL_SCRIPT.parent), timeout=900)
            for line in (p.stdout or "").splitlines():
                if line.strip():
                    device_daily_log("  " + line.rstrip())

    device_daily_log("=== 结束 rc={} ===".format(rc))
    return rc



if __name__ == "__main__":
    mode = sys.argv[1:2]
    if mode == ["login"]:
        sys.exit(login_cmd(sys.argv[2:]))
    if mode == ["device"]:
        sys.exit(device_main(sys.argv[2:]))
    if mode == ["device-daily"]:
        sys.exit(device_daily_main(sys.argv[2:]))
    sys.exit(main())
