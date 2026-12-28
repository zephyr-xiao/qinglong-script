# -*- coding: utf-8 -*-
"""
美团脚本共用模块（meituan_daily.py 使用）。

来源：https://github.com/Wzhuaboy/qinglong（meituan/ 目录，原作者 Wzhuaboy）。
按青龙面板规范适配：设备指纹支持环境变量覆盖、uuid 未填时按 uid 稳定派生、
统一通知与日志、提供停止信号处理。

作者: zephyr_xiao（基于 Wzhuaboy 脚本适配）
"""

import hashlib
import os
import random
import string
import signal
import sys
import time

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


# ============================ 环境变量工具 ============================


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


# ============================ 设备指纹配置 ============================
# 默认值来自原作者抓包设备（一加 15 / Android 15 / 美团 App 12.70.402）。
# 美团接口会校验 UA、版本号、pragma-os 成套，换设备请整套覆盖对应环境变量，不要只改一项。

DEFAULT_APP_UA = (
    "AiMeiTuan /OnePlus-15-PGP110-2257-1080-480-12.70.402-1200700402-"
    "0b8bcc285b3249c48654c61e404fc066a179651021161753811-Oppo1"
)
DEFAULT_WEB_UA = (
    "Mozilla/5.0 (Linux; Android 15; PGP110 Build/AP3A.240617.008; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/134.0.6998.135 "
    "Mobile Safari/537.36 TitansX/13.0.18 KNB/1.2.0 android/15 "
    "mt/com.sankuai.meituan/12.70.402 App/10120/12.70.402 MeituanGroup/12.70.402"
)

APP_UA = (os.getenv("MT_APP_UA") or "").strip() or DEFAULT_APP_UA
WEB_UA = (os.getenv("MT_WEB_UA") or "").strip() or DEFAULT_WEB_UA
APP_VERSION = (os.getenv("MT_APP_VERSION") or "").strip() or "12.70.402"
OS_VERSION = (os.getenv("MT_OS_VERSION") or "").strip() or "15"
PRAGMA_OS = (os.getenv("MT_PRAGMA_OS") or "").strip() or (
    "MApi 1.1 com.sankuai.meituan %s Oppo1 PGP110; Android %s" % (APP_VERSION, OS_VERSION)
)
YODA_VERSION = (os.getenv("MT_YODA_VERSION") or "").strip() or "1.18.0.394"
LOCATION = (os.getenv("MT_LOCATION") or "").strip() or "0_0"
TIMEOUT = env_int("MT_TIMEOUT", 20)


# ============================ 日志 ============================


def log_info(message: str):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), message), flush=True)


def log_ok(message: str):
    log_info("✅ " + message)


def log_warn(message: str):
    log_info("⚠️ " + message)


def log_error(message: str):
    log_info("❌ " + message)


# ============================ 停止信号 ============================

_stop_requested = False


def request_stop(signum=None, frame=None):
    """收到 SIGTERM/SIGINT（青龙手动停任务）时置位，由主循环检查后优雅收尾。"""
    global _stop_requested
    if not _stop_requested:
        log_warn("收到停止信号，本轮结束后收尾退出…")
    _stop_requested = True


def stop_requested() -> bool:
    return _stop_requested


def reset_stop():
    global _stop_requested
    _stop_requested = False


def install_signal_handlers():
    """挂 SIGTERM/SIGINT 处理器：只置位不抛异常，避免任务被直接杀掉丢未入账金币。"""
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass


# ============================ 脱敏 ============================


def mask(value) -> str:
    """脱敏：保留前 2 后 2，过短全打码（token / uid 不进日志明文）。"""
    text = str(value or "")
    if not text:
        return "****"
    if len(text) <= 4:
        return text[:1] + "*" * (len(text) - 1)
    return text[:2] + "*" * max(1, len(text) - 4) + text[-2:]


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


# ============================ 代理与会话 ============================


def resolve_proxy(account_proxy: str = "") -> str:
    """代理优先级：账号专属代理 > 全局 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY > 直连。

    账号专属填 none/direct/off 可强制直连；返回空串表示直连。
    """
    proxy = (account_proxy or "").strip()
    if proxy:
        if proxy.lower() in ("none", "direct", "off"):
            return ""
        return proxy
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def build_session(proxy: str = "") -> requests.Session:
    """建会话：关闭 trust_env 避免系统/注册表代理静默劫持，代理只认解析后的值。"""
    session = requests.Session()
    session.trust_env = False
    resolved = resolve_proxy(proxy)
    if resolved:
        session.proxies.update({"http": resolved, "https": resolved})
    return session


# ============================ 青龙 notify.py 兼容 ============================

def _load_notify():
    """按脚本目录 → 父目录 → 青龙默认目录逐个回退，子目录运行时也能找到 notify.py。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for directory in (here, os.path.dirname(here), "/ql/data/scripts", "/ql/scripts"):
        if not os.path.isdir(directory):
            continue
        if directory not in sys.path:
            sys.path.insert(0, directory)
        try:
            from notify import send as _send  # type: ignore
            return _send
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


def should_send_notify(fail_count: int) -> bool:
    """按 MT_NOTIFY / MT_NOTIFY_ONLY_FAIL 决定本次是否推送。"""
    if not env_bool("MT_NOTIFY", True):
        print("ℹ️ MT_NOTIFY=false，跳过推送")
        return False
    if env_bool("MT_NOTIFY_ONLY_FAIL", False) and fail_count == 0:
        print("ℹ️ MT_NOTIFY_ONLY_FAIL=true 且全部成功，跳过推送")
        return False
    return True


def notify_title(script_name: str, success_count: int, total: int) -> str:
    """三档通知标题：全部成功 / 部分成功 / 全部失败（与仓库其他脚本一致）。"""
    if total == 0:
        return "⚠️ %s 未执行（0/0）" % script_name
    if success_count == total:
        return "✅ %s 全部成功（%d/%d）" % (script_name, success_count, total)
    if success_count == 0:
        return "❌ %s 全部失败（0/%d）" % (script_name, total)
    return "⚠️ %s 部分成功（%d/%d）" % (script_name, success_count, total)


# ============================ 账号 ============================


def derive_uuid(uid: str) -> str:
    """MT_UUID 未填时按 uid 派生固定的 64 位设备号（大写 hex）。

    设备标识必须稳定：每次随机变化会让设备指纹漂移、更容易被风控，
    按 uid 派生保证同一账号每次运行得到同一个值。
    能拿到手机里的真实 uuid（.meituan.com cookie 的 uuid）时优先填 MT_UUID。
    """
    return hashlib.sha256(("meituan-csecuuid:%s" % uid).encode("utf-8")).hexdigest().upper()


class Account:
    """美团账号：token（请求头 token）、uid（userid）、uuid（csecuuid 设备标识）、proxy。"""

    def __init__(self, name: str, token: str, uid: str, uuid: str = "", proxy: str = ""):
        self.name = name or str(uid) or "账号"
        self.token = token.strip()
        self.uid = str(uid).strip()
        self.uuid = uuid.strip() or derive_uuid(self.uid)
        self.proxy = proxy.strip()
        self.summary = {}

    def session(self) -> requests.Session:
        return build_session(self.proxy)


def _build_account(name, token, uid, uuid="", proxy=""):
    """构造账号并校验 uid 必须是纯数字（币中心接口要 int(uid)）；不合格返回 None。"""
    uid = str(uid).strip()
    if not uid.isdigit():
        log_warn("账号 %s 的 uid 不是纯数字（%s），已跳过" % (name or "未命名", mask(uid)))
        return None
    return Account(name, token, uid, uuid, proxy)


def load_accounts():
    """读取账号：MT_ACCOUNTS（多行，备注|token|uid|uuid|代理）优先，否则单账号 MT_TOKEN 等。"""
    raw = os.getenv("MT_ACCOUNTS", "").strip()
    accounts = []
    if raw:
        for line_no, line in enumerate(raw.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            if len(parts) < 3:
                # 不打印原始行内容，避免把 token 前缀带进日志
                log_warn("MT_ACCOUNTS 第 %d 行格式不对（需要 备注|token|uid|uuid|代理，当前 %d 段），已跳过"
                         % (line_no, len(parts)))
                continue
            account = _build_account(
                parts[0], parts[1], parts[2],
                parts[3] if len(parts) > 3 else "",
                parts[4] if len(parts) > 4 else "",
            )
            if account:
                accounts.append(account)
        return accounts
    token = os.getenv("MT_TOKEN", "").strip()
    uid = os.getenv("MT_USER_ID", "").strip()
    uuid = os.getenv("MT_UUID", "").strip()
    if token and uid:
        account = _build_account("主号", token, uid, uuid, os.getenv("MT_PROXY", ""))
        if account:
            accounts.append(account)
    return accounts


def is_check_mode() -> bool:
    """只读自检：--check 命令行参数或 MT_CHECK=true（兼容原脚本的 MT_DRYRUN 与 MT_DRY_RUN）。"""
    if "--check" in sys.argv:
        return True
    return (env_bool("MT_CHECK", False)
            or env_bool("MT_DRYRUN", False)
            or env_bool("MT_DRY_RUN", False))


def nonce(length: int = 16) -> str:
    """随机小写字母数字串（币中心登录接口的 nonceStr）。"""
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(length))
