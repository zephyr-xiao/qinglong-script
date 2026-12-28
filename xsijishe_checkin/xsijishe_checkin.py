# -*- coding: utf-8 -*-
"""
new Env('司机社签到');
cron: 10 9,20 * * *

司机社（多镜像域名，域名列表见 KNOWN_HOSTS）自动签到脚本。
支持双模式：Cookie 直接签到 或 邮箱密码 + 本地 OCR 验证码登录。
适配青龙面板，多账号串行签到，Cookie 自动缓存复用。
OCR 使用本地 ddddocr 库，无需部署外部服务。

域名发现：SIJISHE_HOST 手动锁定 > 内置实测可用域名列表；
两者都失败时才用 Playwright 渲染发布页兜底（可选依赖，非必需）。
本次运行中首个签到成功的域名会被提升为后续账号的首选，减少无效重试。

环境变量：
  SIJISHE_ACCOUNTS         必填，账号列表，支持三种格式：
                              1) 邮箱&密码：user@mail.com&mypassword
                              2) Cookie 字符串：直接填入浏览器抓取的完整 Cookie
                              3) 混合模式：不同行可以不同格式
                              ★ 多账号用换行分隔
  SIJISHE_NOTIFY           true/false  默认 true，是否调用青龙 notify.py 推送
  SIJISHE_NOTIFY_ONLY_FAIL true/false  默认 false，全部成功时静默
  SIJISHE_PROXY            代理地址    默认空，如 http://172.17.0.1:7890；
                             留空时自动回退青龙全局代理（HTTPS_PROXY/HTTP_PROXY/ALL_PROXY）
  SIJISHE_HOST             可选，手动锁定签到域名（如 xsijishe.net）；
                             留空则使用内置实测可用域名列表，
                             全部失败时再用 Playwright 渲染发布页兜底
  SIJISHE_DEBUG            true/false  默认 false，输出接口响应细节用于排错

依赖：requests, beautifulsoup4, curl_cffi；ddddocr（仅验证码防御路径需要）；
      playwright（可选，仅域名发现兜底需要，需额外安装 chromium）
      curl_cffi 用于模拟浏览器 TLS 指纹规避 Cloudflare 挑战页，缺失时回退 requests

定时建议：一天两次（9:00 和 20:00），避免签到遗漏
cron: 10 9,20 * * *

作者: zephyr_xiao
"""

import json
import os
import re
import sys
import time
import random
import base64
import traceback
import urllib.parse
from datetime import datetime
from pathlib import Path

# ❶ UTF-8 强制重配（解决 Windows GBK / 部分容器 locale 问题）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ❷ 依赖检查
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

# ❸ HTTP 后端选择：优先 curl_cffi 模拟 Chrome 的 TLS/HTTP2 指纹。
# 站点前置 Cloudflare 会按 TLS 指纹判定 bot：容器里标准 requests（OpenSSL 3.0 指纹）
# 会收到 Managed Challenge（403 + cf-mitigated: challenge 的 JS 挑战页，重试无法通过）；
# curl_cffi 指纹下 CF 只给普通 cookie 门槛，同 session 重试即 200。
# 未安装 curl_cffi 时回退 requests，脚本仍可运行，但可能被 Cloudflare 挑战。
try:
    from curl_cffi import requests as curl_requests
    _SESSION_CLS = curl_requests.Session
    _SSL_ERROR_CLS = curl_requests.exceptions.SSLError
    HTTP_BACKEND = "curl_cffi"
except Exception:
    # ImportError 之外还可能是动态库加载失败（OSError），一律回退 requests
    curl_requests = None
    _SESSION_CLS = requests.Session
    _SSL_ERROR_CLS = requests.exceptions.SSLError
    HTTP_BACKEND = "requests"

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("❌ 缺少 beautifulsoup4 库，请在青龙面板「依赖管理」-「Python」中安装 beautifulsoup4")
    sys.exit(1)

# ddddocr 延迟导入：仅邮箱密码模式需要，纯 Cookie 模式无需安装
# （与 README"仅邮箱密码模式需要"的说明保持一致）
_ocr = None


def get_ocr():
    """惰性初始化 ddddocr 单例（避免反复初始化）。纯 Cookie 模式永不触发。"""
    global _ocr
    if _ocr is None:
        try:
            import ddddocr
        except ImportError:
            print("❌ 缺少 ddddocr 库，请在青龙面板「依赖管理」-「Python」中安装 ddddocr")
            sys.exit(1)
        _ocr = ddddocr.DdddOcr(old=False)
    return _ocr

# Playwright 可选导入（用于绕过 Cloudflare 获取最新域名）
_sync_playwright = None
try:
    from playwright.sync_api import sync_playwright as _sync_playwright
except ImportError:
    pass

# ❸ notify.py 兼容（青龙运行时自动注入 sys.path）
_qinglong_send = None
try:
    from notify import send as _qinglong_send  # type: ignore
except Exception:
    _scripts_dir = "/ql/data/scripts"
    if os.path.isdir(_scripts_dir) and _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
        try:
            from notify import send as _qinglong_send  # type: ignore
        except Exception:
            _qinglong_send = None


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


# ============================ 配置常量 ============================

GUIDE_URL = "https://47447.net/"          # 发布页（返回 403 + Cloudflare 挑战，只能 Playwright 渲染）
SCRIPT_DIR = Path(__file__).resolve().parent
COOKIE_FILE = SCRIPT_DIR / "xsijishe_cookie.json"   # Discuz 登录 Cookie 缓存
# Cloudflare 放行 Cookie（cf_clearance + 对应 UA）。站点 CF 安全级别提高后，需要用
# 真实浏览器在「同一出口 IP」过一遍 Turnstile 人机验证，把 cf_clearance 与浏览器 UA
# 存到这里，脚本随后用 curl_cffi 携带它们访问即可免挑战（cf_clearance 绑定出口 IP
# 与 UA；出口 IP 变化或 Cookie 过期后需重新获取）
CF_CLEARANCE_FILE = SCRIPT_DIR / "xsijishe_cf_cookie.json"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36 Edg/137.0.0.0"
)


def _cf_client_hints(user_agent: str) -> dict:
    """按放行 Cookie 的浏览器 UA 生成一致的 Sec-Ch-Ua 系列请求头。

    curl_cffi 的 impersonate 默认带的是其内置 Chrome 版本的 Client Hints（如
    macOS Chrome 150），只覆盖 User-Agent 会让 UA 与 CH 自相矛盾（Cloudflare 可据此
    判 bot）。从 UA 解析主版本与平台同步覆盖；无法解析时返回空 dict 沿用默认值。
    """
    ua = user_agent or ""
    m_chrome = re.search(r"Chrome/(\d+)", ua)
    m_edge = re.search(r"Edg/(\d+)", ua)
    if not m_chrome and not m_edge:
        return {}
    major = (m_edge or m_chrome).group(1)
    if "Android" in ua:
        platform, mobile = "Android", "?1"
    elif "iPhone" in ua or "iPad" in ua or "iPod" in ua:
        platform, mobile = "iOS", "?1"
    elif "Windows" in ua:
        platform, mobile = "Windows", "?0"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        platform, mobile = "macOS", "?0"
    elif "Linux" in ua:
        platform, mobile = "Linux", "?0"
    else:
        platform, mobile = "", "?0"
    brand = "Microsoft Edge" if m_edge else "Google Chrome"
    headers = {
        "sec-ch-ua": f'"Not;A=Brand";v="8", "Chromium";v="{major}", "{brand}";v="{major}"',
        "sec-ch-ua-mobile": mobile,
    }
    if platform:
        headers["sec-ch-ua-platform"] = f'"{platform}"'
    return headers


def _build_headers(session=None, extra: dict | None = None) -> dict:
    """构造请求头。

    优先级：会话携带的 CF 放行 UA（必须与 cf_clearance 签发时的浏览器 UA 一致）
    > requests 回退后端补 DEFAULT_UA > curl_cffi impersonate 自带的 UA。
    curl_cffi 默认不覆盖 User-Agent：impersonate 会生成与 TLS 指纹一致的
    UA / Sec-Ch-Ua，强行覆盖成另一套浏览器的 UA 会造成指纹不一致；只有携带
    cf_clearance 时才按放行 Cookie 的绑定要求覆盖成对应的浏览器 UA，并同步覆盖
    Sec-Ch-Ua 系列头保持一致。
    """
    headers = {}
    cf_ua = getattr(session, "cf_user_agent", "") if session is not None else ""
    if cf_ua:
        headers["User-Agent"] = cf_ua
        headers.update(_cf_client_hints(cf_ua))
    elif curl_requests is None:
        headers["User-Agent"] = DEFAULT_UA
    if extra:
        headers.update(extra)
    return headers


# Discuz! 登录关键 URL 模板（host 动态替换）
URL_LOGIN_PARAM = "/member.php?mod=logging&action=login&infloat=yes&frommessage&inajax=1&ajaxtarget=messagelogin"
URL_SECCODE_IMG = "/misc.php?mod=seccode&update={update}&idhash={seccodehash}"
URL_SECCODE_CHECK = "/misc.php?mod=seccode&action=check&inajax=1&modid=member::logging&idhash={seccodehash}&secverify={captcha}"
URL_LOGIN_DO = "/member.php?mod=logging&action=login&loginsubmit=yes&loginhash={loginhash}&inajax=1"
URL_CHECK_COOKIE = "/home.php?mod=space"
URL_SIGN_PAGE = "/k_misign-sign.html"
# 新版签到插件：签到页表单 POST 到 plugin.php?id=k_misign:sign&operation=qiandao，
# 请求体只带 formhash，响应为 JSON（见 do_signin）
URL_SIGN_DO = "/plugin.php?id=k_misign:sign&operation=qiandao"

# OCR 验证码重试次数
MAX_CAPTCHA_RETRY = 3

# 同一账号连续登录失败多少次就中止重试。
# Discuz 的 seccode 是按登录失败次数触发的，连续失败会把账号推进验证码流程，
# 因此失败两次即停，不再继续遍历备用域名。
MAX_LOGIN_FAILURES = 2

# 瞬时故障状态码：同一域名重试即可恢复，既不算登录失败，也不该删 Cookie 缓存。
# 403 是站点/Cloudflare 的 cookie 门槛（首个请求 403 并下发 cookie，同 session 再请求即 200）；
# 429 是限流；5xx（含 Cloudflare 的 520~524）是边缘或源站抖动。
_TRANSIENT_HTTP_STATUS = frozenset({403, 429, 500, 502, 503, 504,
                                    520, 521, 522, 523, 524})
# 会话层自动重试的状态码：不含 500。站点现在对登录成功响应和登录态页面也返回 HTTP 500，
# 重试会把一次成功的登录变成多次重复请求（实测后续请求返回 503 System Error）。
_RETRY_HTTP_STATUS = frozenset({403, 429, 502, 503, 504,
                                520, 521, 522, 523, 524})
MAX_TRANSIENT_RETRY = 3                # 单个请求最多尝试次数（含首次）
TRANSIENT_RETRY_DELAY = (0.8, 1.6)     # 重试前随机退避区间（秒）

# 青龙面板「配置文件 / 环境变量」里配置的全局代理变量（大小写都认）
GLOBAL_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                     "ALL_PROXY", "all_proxy")


# ============================ 通用工具函数 ============================

class LoginParamError(Exception):
    """登录/签到参数提取失败，疑似域名失效或反爬拦截，应切换备用域名重试。"""


class HostLevelError(Exception):
    """主机级故障（域名跨主机跳转等），应切换备用域名，不能误判为 Cookie 失效。"""


class LoginLockedError(Exception):
    """站点提示密码错误次数过多，账号/IP 被临时锁定，继续换域名只会重复撞墙。"""


def env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


def resolve_proxy(*specific_keys: str) -> tuple[str, str]:
    """
    解析代理地址，返回 (代理地址, 来源变量名)，两者均可能为空字符串。

    优先级：脚本专属变量 > 青龙全局代理变量 > 空（直连）。
    session 的 trust_env 是关闭的，requests 不会自己读环境变量，故必须在这里取值。
    """
    for name in (*specific_keys, *GLOBAL_PROXY_KEYS):
        value = (os.getenv(name) or "").strip()
        if value:
            return value, name
    return "", ""


def mask_proxy(proxy: str) -> str:
    """代理 URL 脱敏：隐藏 user:pass@ 中的凭据（全局代理常带账号密码）。"""
    if not proxy:
        return ""
    return re.sub(r"://[^@/]+@", "://***@", proxy)


def mask_email(email: str) -> str:
    """邮箱脱敏：保留首字符和域名，中间打码。"""
    if not email or "@" not in email:
        return email or "未知"
    user, domain = email.split("@", 1)
    if len(user) <= 2:
        return f"{user[0]}*@{domain}"
    return f"{user[0]}***{user[-1]}@{domain}"


def rand_sleep(min_ms: int, max_ms: int):
    """随机休眠（毫秒），用于多账号间隔和风控对抗。"""
    ms = random.randint(min_ms, max_ms)
    time.sleep(ms / 1000.0)


def _redirected_to_other_host(resp, host: str) -> bool:
    """判断响应是否被重定向到其他主机（如失效域名 301 到发布页）。"""
    final_url = getattr(resp, "url", "") or ""
    if not isinstance(final_url, str) or not final_url:
        return False
    try:
        final_host = (urllib.parse.urlparse(final_url).hostname or "").lower()
    except Exception:
        return False
    return bool(final_host) and final_host != host.lower()


def _is_discuz_xml_response(resp) -> bool:
    """Discuz 的登录成功/失败响应是 HTTP 500 + XML CDATA，属业务结果，不能重试。"""
    headers = getattr(resp, "headers", None) or {}
    try:
        ctype = str(headers.get("content-type", "")).lower()
    except Exception:
        ctype = ""
    if "text/xml" in ctype or "application/xml" in ctype:
        return True
    text = getattr(resp, "text", "")
    return isinstance(text, str) and "<![CDATA[" in text


def _is_discuz_system_error(resp) -> bool:
    """Discuz System Error 页面（本站返回 HTTP 503），重试同一个请求不会恢复。"""
    text = getattr(resp, "text", "")
    return isinstance(text, str) and "System Error" in text and "<title>" in text


# 访客页面的登录提示标记；已登录页面不会出现这些文案
_GUEST_PAGE_MARKERS = ("请先登录", "游客您好", "登陆账号")


def _is_guest_page(text: str) -> bool:
    """根据页面文案判断是否处于未登录（访客）状态。"""
    if any(marker in text for marker in _GUEST_PAGE_MARKERS):
        return True
    # Discuz 登录弹窗（签到接口未登录时返回的登录表单）
    return "用户登录" in text and "loginform" in text


# ============================ 账号解析 ============================

def parse_accounts(raw: str) -> list[dict]:
    """
    解析 SIJISHE_ACCOUNTS 环境变量。
    支持格式：
      - 邮箱&密码  → {"type": "credential", "email": ..., "password": ..., "label": ...}
      - Cookie     → {"type": "cookie", "cookie": ..., "label": ...}
    多账号用换行分隔，空行自动跳过。

    判定规则：Cookie 串必带分隔符（`;` 或 `=`），故先按「含 ; 或 =」判为 Cookie，
    否则才按「含 @ 且含 &」判为邮箱密码——避免含 @ 的 Cookie 值被误判成凭据账号。
    """
    if not raw or not raw.strip():
        return []

    # 按换行切分
    lines = [line.strip() for line in raw.strip().split("\n") if line.strip()]
    accounts = []

    for i, line in enumerate(lines):
        looks_like_cookie = (";" in line) or ("=" in line)
        # 不含 Cookie 分隔符、且同时含 @ 与 & → 邮箱密码模式
        if (not looks_like_cookie) and ("@" in line) and ("&" in line):
            parts = line.split("&", 1)
            email = parts[0].strip()
            password = parts[1].strip() if len(parts) > 1 else ""
            accounts.append({
                "type": "credential",
                "email": email,
                "password": password,
                "label": f"账号 {i + 1} [{mask_email(email)}]",
            })
        else:
            # 其他情况视为纯 Cookie
            accounts.append({
                "type": "cookie",
                "cookie": line.strip(),
                "label": f"账号 {i + 1} [Cookie]",
            })

    return accounts


# ============================ 域名获取 ============================

# 内置候选域名（2026-12-22 实测：均能返回 Discuz 登录参数页，formhash/loginhash 齐全）
# 顺序按实测稳定性排列：主域名优先，其余作为备用。
KNOWN_HOSTS = [
    "xsijishe.net",
    "sjsdd.com",
    "sjsdd.net",
    "sjs66.net",
    "xsijishe.com",
]

# 已失效域名（勿再加入候选，切到它们只会浪费一轮请求）：
#   sjs96.com / sjs66.com  301 跳转到发布页 47447.net，站点已不在这两个域名上
#   dlsjs.com              TLS 握手直接 EOF，连不到站点
#   dlsjs.net              2026-12-22 实测 301 跳转到发布页 47447.net
#   xsijishe.ink / sjslt.cc 已变成 JS 跳转页，不再提供 Discuz 页面
#   sjs47.com              DNS 解析与 SSL 握手均失败
DEAD_HOSTS = [
    "sjs96.com",
    "sjs66.com",
    "dlsjs.com",
    "dlsjs.net",
    "xsijishe.ink",
    "sjslt.cc",
    "sjs47.com",
]


def _fetch_hosts_via_playwright() -> list[str]:
    """
    使用 Playwright 真浏览器渲染发布页，绕过 Cloudflare 获取最新域名列表。
    仅在「内置候选域名全部失败」时作为兜底调用一次（未安装 Playwright 时直接返回空）。
    返回域名列表，失败返回空列表。
    """
    if not _sync_playwright:
        return []
    try:
        print("[域名加载] 🎭 使用 Playwright 渲染发布页获取最新域名...")
        with _sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page()
                page.goto(GUIDE_URL, wait_until="domcontentloaded", timeout=15000)
                # 等待 Cloudflare JS 挑战完成 + "正在检测最快地址" 完成
                page.wait_for_timeout(8000)
                html = page.content()

                soup = BeautifulSoup(html, "html.parser")
                hosts = []
                for link in soup.find_all("a"):
                    href = link.get("href", "").strip()
                    if href.startswith("http"):
                        h = href.split("//")[1].split("/")[0]
                        # 过滤发布页自身
                        if h in ("47447.net", "www.47447.net"):
                            continue
                        if h not in hosts:
                            hosts.append(h)
                if hosts:
                    print(f"[域名加载] 🎉 Playwright 获取到 {len(hosts)} 个活跃域名: {', '.join(hosts)}")
                    return hosts
                print("[域名加载] ⚠️ Playwright 渲染完成但未找到域名链接")
            finally:
                browser.close()
    except Exception as e:
        print(f"[域名加载] ⚠️ Playwright 获取域名异常: {e}")
    return []


def get_hosts(debug: bool) -> tuple[list[str], str]:
    """
    获取候选签到域名列表（按优先级排序），并返回来源说明。

    优先级：SIJISHE_HOST 手动锁定 > 内置实测可用列表。
    Playwright 不再每次启动就渲染发布页（成本高、青龙需装 chromium），
    只在「所有候选域名都失败」时由 run_one_account 兜底调用一次。
    """
    manual_host = (os.getenv("SIJISHE_HOST") or "").strip()
    if manual_host:
        print(f"[域名加载] 使用手动指定的域名: {manual_host}")
        return [manual_host], "手动指定（SIJISHE_HOST）"

    print(f"[域名加载] 使用内置实测可用域名列表（{len(KNOWN_HOSTS)} 个候选）")
    return list(KNOWN_HOSTS), "内置列表"


def _order_hosts(hosts: list[str], preferred: str | None) -> list[str]:
    """把本次运行已确认可用的域名提到最前，避免每个账号都从头重试一遍。

    preferred 不在候选列表时也插到最前：CF 放行 Cookie 可能签发自新镜像域名，
    静默丢弃会导致放行 Cookie 形同虚设。
    """
    if preferred:
        return [preferred] + [h for h in hosts if h != preferred]
    return list(hosts)


# ============================ Cookie 缓存 ============================

def read_cookie_cache() -> dict:
    """读取本地 Cookie 缓存文件。返回 {email: {cookies, update_time}, ...} 或 {}。"""
    try:
        if COOKIE_FILE.exists():
            with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("accounts", {})
    except Exception as e:
        print(f"⚠️ 读取 Cookie 缓存异常: {e}")
    return {}


def _chmod_private(path: Path):
    """把缓存文件权限收紧到仅属主可读写（Windows 等非 POSIX 环境静默跳过）。"""
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def read_cf_clearance() -> dict:
    """读取 Cloudflare 放行 Cookie 缓存（cf_clearance + 签发时的浏览器 UA + 域名）。

    文件不存在或缺少关键字段时返回 {}。cf_clearance 绑定出口 IP 与签发时的浏览器
    UA，因此必须把当时的 UA 一起保存并在请求时带上，否则 CF 仍会下发挑战页。
    """
    try:
        if CF_CLEARANCE_FILE.exists():
            with open(CF_CLEARANCE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                print("⚠️ Cloudflare 放行 Cookie 缓存格式异常（应为 JSON 对象），已忽略")
                return {}
            value = str(data.get("cf_clearance") or "").strip()
            ua = str(data.get("user_agent") or "").strip()
            if value and ua:
                _chmod_private(CF_CLEARANCE_FILE)
                return {
                    "cf_clearance": value,
                    "user_agent": ua,
                    "host": str(data.get("host") or "").strip(),
                    "update_time": str(data.get("update_time") or "").strip(),
                }
            print("⚠️ Cloudflare 放行 Cookie 缓存缺少 cf_clearance 或 user_agent，已忽略")
    except Exception as e:
        print(f"⚠️ 读取 Cloudflare 放行 Cookie 缓存异常: {e}")
    return {}


def write_cookie_cache(email: str, cookie_str: str):
    """写入/更新指定账号的 Cookie 缓存，并把文件权限收紧到 0600。"""
    try:
        existing = {}
        if COOKIE_FILE.exists():
            with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
        existing["site"] = "司机社"
        existing["update_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if "accounts" not in existing:
            existing["accounts"] = {}
        existing["accounts"][email] = {
            "cookies": cookie_str,
            "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        _chmod_private(COOKIE_FILE)
    except Exception as e:
        print(f"⚠️ 写入 Cookie 缓存异常: {e}")


def remove_cached_cookie(email: str):
    """只清除指定账号的 Cookie 缓存，保留其它账号（缓存确认失效时调用）。"""
    try:
        if not COOKIE_FILE.exists():
            return
        with open(COOKIE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        accounts = data.get("accounts") or {}
        if email not in accounts:
            return
        del accounts[email]
        data["accounts"] = accounts
        data["update_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        _chmod_private(COOKIE_FILE)
        print(f"🗑️ 已清除账号 {mask_email(email)} 的失效 Cookie 缓存")
    except Exception as e:
        print(f"⚠️ 删除账号 Cookie 缓存异常: {e}")


def _is_cf_cookie_name(name: str) -> bool:
    """Cloudflare 自己下发的 Cookie（cf_clearance / cf_chl_* / __cf*）。

    这类 Cookie 不能写进 Discuz 登录 Cookie 缓存，也不能从账号 Cookie 缓存恢复：
    cf_clearance 由 xsijishe_cf_cookie.json 单独管理，旧缓存值若覆盖新值会导致
    更新放行 Cookie 后仍然持续被挑战。
    """
    n = (name or "").strip().lower()
    return n == "cf_clearance" or n.startswith("cf_chl_") or n.startswith("__cf")


def apply_cookies(session: requests.Session, cookie_str: str) -> None:
    """将 Cookie 字符串注入 session（跳过 Cloudflare 自己下发的 Cookie）。"""
    for item in cookie_str.split(";"):
        item = item.strip()
        if "=" in item:
            key, value = item.split("=", 1)
            key = key.strip()
            if _is_cf_cookie_name(key):
                continue
            session.cookies.set(key, value.strip())


def get_session_cookies_str(session: requests.Session) -> str:
    """从 session 提取 Cookie 字符串用于缓存（排除 Cloudflare 下发的 Cookie）。

    requests 的 RequestsCookieJar 与 curl_cffi 的 Cookies 都支持 items()；
    直接迭代 curl_cffi 的 Cookies 产出的是字符串而非 Cookie 对象。
    """
    parts = [f"{name}={value}" for name, value in session.cookies.items()
             if not _is_cf_cookie_name(name)]
    return "; ".join(parts)


# ============================ 登录流程 ============================

def fetch_login_params(host: str, session: requests.Session, debug: bool) -> tuple[str, str | None, str]:
    """
    GET 登录页，提取 formhash、seccodehash、loginhash。
    返回 (formhash, seccodehash, loginhash)；seccodehash 为 None 属正常
    （当前无需验证码，或验证码由 JS 动态加载），不影响登录。

    任何失败都抛 LoginParamError 交给上层切换域名：拿不到 loginhash 还继续发登录
    请求，只会换来站点的 System Error 页面，并被误记成一次「登录失败」。
    """
    try:
        url = f"https://{host}{URL_LOGIN_PARAM}"
        resp = session.get(
            url,
            headers=_build_headers(session),
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise LoginParamError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text
        if debug:
            print(f"   [DEBUG] 登录参数页 HTTP {resp.status_code}, 长度 {len(text)}")
            # 提取所有疑似 hash 的内容
            hashes = re.findall(r'[a-zA-Z0-9]{5,10}', text)
            print(f"   [DEBUG] 疑似 hash: {list(set(hashes))[:20]}")

        # formhash: 8 位字母数字
        m = re.search(r'name="formhash"\s+value="([a-zA-Z0-9]{8})"', text)
        formhash = m.group(1) if m else None
        if not formhash:
            # 尝试更宽松的匹配
            m = re.search(r'formhash["\']?\s*[=:]\s*["\']?([a-zA-Z0-9]{8})', text)
            formhash = m.group(1) if m else None
        if not formhash and debug:
            print(f"   [DEBUG] formhash 缺失，响应片段: {text[:500]}")

        # seccodehash: seccode_ 后跟 5-8 位字母数字
        m = re.search(r"seccode_([a-zA-Z0-9]{5,8})", text)
        seccodehash = m.group(1) if m else None
        if not seccodehash:
            # 不是错误——可能当前不需要验证码，或者验证码由 JS 动态加载
            if debug:
                print("   [DEBUG] 未找到 seccodehash（可能无需验证码或 JS 动态加载）")

        # loginhash: main_messaqge_ 后跟 5 位字母数字（Discuz! 源码拼写如此）
        m = re.search(r"main_messaqge_([a-zA-Z0-9]{5})", text)
        loginhash = m.group(1) if m else None
        if not loginhash:
            # 尝试其他可能的 hash 格式
            m = re.search(r'loginhash["\']?\s*[=:]\s*["\']?([a-zA-Z0-9]{5,8})', text)
            loginhash = m.group(1) if m else None
        if not loginhash and debug:
            print(f"   [DEBUG] loginhash 缺失，响应片段: {text[:500]}")

        # formhash/loginhash 任一缺失 → 疑似域名失效或被反爬拦截
        if not formhash or not loginhash:
            # 内容不可用时才看 HTTP 状态（403/5xx 由这里抛出，交给上层按主机级故障处理）
            resp.raise_for_status()
            raise LoginParamError(
                f"无法提取登录参数（formhash={'有' if formhash else '无'}，"
                f"loginhash={'有' if loginhash else '无'}），疑似域名或反爬问题"
            )

        if debug:
            print(f"   [DEBUG] formhash={formhash}, seccodehash={seccodehash}, loginhash={loginhash}")

        return formhash, seccodehash, loginhash
    except LoginParamError:
        raise
    except Exception as e:
        print(f"❌ [获取参数] 失败: {e}")
        raise LoginParamError(f"获取登录参数失败: {e}") from e


def fetch_captcha_image(host: str, seccodehash: str, session: requests.Session) -> str | None:
    """
    获取验证码图片并返回 base64 编码字符串。
    """
    try:
        update_id = random.randint(10000, 99999)
        url = f"https://{host}{URL_SECCODE_IMG.format(update=update_id, seccodehash=seccodehash)}"
        resp = session.get(
            url,
            headers=_build_headers(session, {
                "Referer": f"https://{host}/member.php?mod=logging&action=login",
            }),
            timeout=15,
        )
        # 403 挑战页 / 5xx 不能当验证码图片交给 OCR，按主机级故障上抛
        resp.raise_for_status()
        img_b64 = base64.b64encode(resp.content).decode("utf-8")
        return img_b64
    except Exception as e:
        # 主机级故障上抛（上层切换域名重试）；其余按获取失败处理（外层会重试）
        if _is_host_level_error(e):
            raise
        print(f"❌ [获取验证码] 异常: {e}")
        return None


def ocr_captcha(img_base64: str) -> str | None:
    """
    使用本地 ddddocr 库识别验证码文字。
    返回识别结果字符串，失败返回 None。
    """
    try:
        img_bytes = base64.b64decode(img_base64)
        result = get_ocr().classification(img_bytes)
        if result:
            return result.strip()
        print("❌ [OCR识别] ddddocr 返回空结果")
        return None
    except Exception as e:
        print(f"❌ [OCR识别] 异常: {e}")
        return None


def verify_captcha(host: str, captcha: str, seccodehash: str, session: requests.Session) -> bool:
    """
    向服务器校验验证码是否正确。
    """
    try:
        url = f"https://{host}{URL_SECCODE_CHECK.format(seccodehash=seccodehash, captcha=captcha)}"
        resp = session.get(
            url,
            headers=_build_headers(session, {
                "Referer": f"https://{host}/member.php?mod=logging&action=login",
            }),
            timeout=15,
        )
        resp.raise_for_status()
        m = re.search(r"<!\[CDATA\[(.*?)\]\]>", resp.text)
        if m and "succeed" in m.group(1):
            return True
        return False
    except Exception as e:
        # 主机级故障上抛（上层切换域名重试）；其余按校验失败处理（外层会重试）
        if _is_host_level_error(e):
            raise
        print(f"❌ [校验验证码] 异常: {e}")
        return False


def parse_login_welcome(inner: str) -> str:
    """
    从登录成功响应里提取「等级 / 昵称」用于展示，提取不到返回空串。

    站点模板会改字体色值（实测已从 #00FFCC 变为 #2B8BD6），因此不写死色值；
    提取结果里的 HTML 标签一并剔除，避免把标签打进日志与通知。
    """
    m = re.search(r'<font color="#[0-9A-Fa-f]{6}">(.*?)</font>\s*([^<，,]*)', inner)
    if m:
        level = m.group(1).strip()
        nickname = m.group(2).strip()
        return f"等级: {level}，昵称: {nickname}" if nickname else f"等级: {level}"
    # 兜底：欢迎语里没有等级标签时，只取昵称
    m = re.search(r"欢迎您回来，([^，]*)", inner)
    if m:
        return re.sub(r"<[^>]+>", "", m.group(1)).strip()
    return ""


def do_login(
    host: str,
    email: str,
    password: str,
    formhash: str,
    loginhash: str,
    session: requests.Session,
    seccodehash: str | None = None,
    captcha: str | None = None,
) -> bool:
    """
    执行 Discuz! 登录。
    如果 seccodehash 和 captcha 为 None，则跳过验证码字段。
    返回 True 表示登录成功。
    """
    try:
        url = f"https://{host}{URL_LOGIN_DO.format(loginhash=loginhash)}"
        # 构造登录表单（loginfield=email 表示用邮箱登录）
        raw_payload = (
            f"formhash={formhash}"
            f"&referer=https://{host}/home.php?mod=spacecp&ac=credit&showcredit=1"
            f"&loginfield=email"
            f"&username={email}"
            f"&password={password}"
            f"&questionid=0"
            f"&answer="
        )
        # 仅当有验证码时才附加验证码字段
        if seccodehash and captcha:
            raw_payload += (
                f"&seccodehash={seccodehash}"
                f"&seccodemodid=member::logging"
                f"&seccodeverify={captcha}"
            )
        raw_payload += "&cookietime=2592000"
        # URL 编码（保留 = 和 &）
        payload = urllib.parse.quote(raw_payload, safe="=&")

        resp = session.post(
            url,
            headers=_build_headers(session, {
                "Referer": f"https://{host}/home.php?mod=spacecp&ac=credit&showcredit=1",
                "Content-Type": "application/x-www-form-urlencoded",
            }),
            data=payload,
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise LoginParamError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text

        # Discuz! AJAX 登录返回 CDATA 包裹的 JavaScript。
        # 站点现在登录成功/失败都返回 HTTP 500，必须先解析 CDATA 再看状态码，
        # 否则成功登录会被 raise_for_status 误判成主机级故障。
        m = re.search(r"<!\[CDATA\[(.*?)\]\]>", text)
        if not m:
            # 没有 CDATA 说明拿到的不是登录应答（CF 挑战页 / Discuz System Error），
            # 属主机级故障：既不是密码错误，也不该计入登录失败熔断
            resp.raise_for_status()
            print(f"❌ [登录] 响应格式异常（疑似拦截页）: {text[:200]}")
            raise LoginParamError("登录响应不是 Discuz 应答，疑似被拦截")

        inner = m.group(1)
        if "欢迎您回来" in inner:
            # 等级/昵称随站点模板变化，交给 parse_login_welcome 统一提取
            who = parse_login_welcome(inner)
            print(f"✅ [登录] 登录成功！{who}" if who else "✅ [登录] 登录成功！")
            return True
        if "密码错误次数过多" in inner or "分钟后重新登录" in inner:
            raise LoginLockedError("密码错误次数过多，请 15 分钟后重新登录")

        print(f"❌ [登录] 登录失败，响应: {inner[:200]}")
        return False
    except (LoginParamError, LoginLockedError):
        raise
    except Exception as e:
        # 主机级故障上抛（上层切换域名重试）；其余按登录失败处理
        if _is_host_level_error(e):
            raise
        print(f"❌ [登录] 异常: {e}")
        return False


def login_with_retry(
    host: str,
    email: str,
    password: str,
    session: requests.Session,
    debug: bool,
) -> bool:
    """
    完整登录流程。seccodehash 不存在时跳过验证码；存在时执行 OCR 识别与重试。
    返回 True 表示登录成功，session 中已包含有效 Cookie。
    """
    # 步骤 1：获取登录页参数
    print("   📋 获取登录参数...")
    # 提取失败会抛 LoginParamError（由上层切换到备用域名重试），此处返回时必含 formhash/loginhash
    formhash, seccodehash, loginhash = fetch_login_params(host, session, debug)

    captcha_text = None

    # 步骤 2：验证码（防御路径）
    # 2026-10-10 实测：登录页不返回 seccodehash（页面内 seccode/verify 关键字出现 0 次），
    # 正常登录无需验证码。但 Discuz 的 seccode 按登录失败次数触发，账号一旦被推进
    # 验证码流程就会走到这里，因此保留 OCR 链路（ddddocr 惰性导入，纯 Cookie 模式不触发）。
    if seccodehash:
        print("   🔐 需要验证码，开始 OCR 识别...")
        for attempt in range(1, MAX_CAPTCHA_RETRY + 1):
            print(f"   🔐 验证码识别 第 {attempt}/{MAX_CAPTCHA_RETRY} 次...")

            img_b64 = fetch_captcha_image(host, seccodehash, session)
            if not img_b64:
                continue

            captcha_text = ocr_captcha(img_b64)
            if not captcha_text:
                print(f"   ⚠️ OCR 识别失败，重试...")
                rand_sleep(2000, 4000)
                continue
            print(f"   🔤 识别结果: {captcha_text}")

            if verify_captcha(host, captcha_text, seccodehash, session):
                print(f"   ✅ 验证码校验通过")
                break
            else:
                print(f"   ⚠️ 验证码校验不通过")
                if attempt < MAX_CAPTCHA_RETRY:
                    rand_sleep(3000, 6000)
        else:
            print("   ❌ 验证码识别重试耗尽，登录失败")
            return False
    else:
        print("   ℹ️ 无需验证码，直接登录")
        captcha_text = None

    # 步骤 3：执行登录
    print("   🔑 执行登录...")
    if not do_login(host, email, password, formhash, loginhash, session, seccodehash, captcha_text):
        return False

    # 步骤 4：缓存 Cookie
    cookie_str = get_session_cookies_str(session)
    if cookie_str:
        write_cookie_cache(email, cookie_str)
        print("   💾 Cookie 已缓存")

    return True


# ============================ Cookie 有效性 ============================

def check_cookie_valid(host: str, session: requests.Session) -> bool:
    """
    访问个人空间页检测 Cookie 是否仍有效。

    站点现在对登录态页面也返回 HTTP 500，因此先按页面内容判断：
    访客标记 → 失效；已登录页面含退出链接 action=logout → 有效；
    内容无法判断时再按 HTTP 状态抛主机级错误或视为失效。
    """
    try:
        url = f"https://{host}{URL_CHECK_COOKIE}"
        resp = session.get(
            url,
            headers=_build_headers(session),
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise HostLevelError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text
        if _is_guest_page(text):
            return False
        if "action=logout" in text:
            return True
        resp.raise_for_status()
        return False
    except Exception as e:
        # 主机级故障上抛（上层会切换域名重试），避免把 403/5xx 误判成 Cookie 失效而删缓存
        if _is_host_level_error(e):
            raise
        print(f"⚠️ [Cookie检测] 异常: {e}")
        return False


# ============================ 签到流程 ============================

def fetch_sign_hash(host: str, session: requests.Session, debug: bool) -> str | None:
    """
    GET 签到页面，提取新版签到表单的 formhash。

    登录态页面返回 HTTP 500 但 HTML 正常，故先按内容判断登录态与提取 formhash；
    访客页（游客您好）返回 None 让上层按 Cookie 失效处理。
    """
    try:
        url = f"https://{host}{URL_SIGN_PAGE}"
        resp = session.get(
            url,
            headers=_build_headers(session, {
                "X-Requested-With": "XMLHttpRequest",
            }),
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise HostLevelError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text
        if debug:
            print(f"   [DEBUG] 签到页 HTTP {resp.status_code}, 长度 {len(text)}")

        if _is_guest_page(text):
            print("   ❌ [签到参数] 未登录，Cookie 已失效")
            return None

        # 新版签到页：<form ... data-sign-form> 里的 formhash；已签到页面没有表单，
        # 回退到页面内通用 formhash（搜索栏/退出链接里的会话 formhash 相同）
        m = re.search(
            r'<form[^>]*data-sign-form[^>]*>.*?name="formhash"\s+value="([a-zA-Z0-9]{8})"',
            text, re.DOTALL)
        if not m:
            m = re.search(r'name="formhash"\s+value="([a-zA-Z0-9]{8})"', text)
        if not m:
            m = re.search(r"formhash=([a-zA-Z0-9]{8})", text)
        if m:
            sign_hash = m.group(1)
            if debug:
                print(f"   [DEBUG] 签到 formhash={sign_hash}")
            return sign_hash

        # 无 formhash：HTTP 状态异常（503 System Error 等）按主机级故障处理，否则判域名异常
        resp.raise_for_status()
        print("   ⚠️ [签到参数] 无法提取签到 formhash，疑似域名问题，尝试切换备用域名")
        raise LoginParamError("无法提取签到 formhash")
    except (LoginParamError, HostLevelError):
        raise
    except Exception as e:
        # 主机级故障上抛（上层切换域名重试）；解析类异常返回 None 按业务失败处理
        if _is_host_level_error(e):
            raise
        print(f"   ❌ [签到参数] 解析异常: {e}")
        return None


def _format_sign_stats(data: dict) -> str:
    """从新版签到接口的 JSON 响应提取统计文案。"""
    parts = []
    lasted = data.get("lasted")
    days = data.get("days")
    mdays = data.get("mdays")
    rank = data.get("rank")
    if isinstance(lasted, int) and lasted >= 0:
        parts.append(f"连续 {lasted} 天")
    if isinstance(days, int) and days >= 0:
        parts.append(f"累计 {days} 天")
    if isinstance(mdays, int) and mdays >= 0:
        parts.append(f"本月 {mdays} 天")
    if isinstance(rank, int) and rank > 0:
        parts.append(f"今日第 {rank} 名")
    return "  │  ".join(parts)


def do_signin(host: str, sign_hash: str, session: requests.Session, debug: bool) -> dict:
    """
    执行新版签到请求。返回 {"status": ..., "message": ...}

    status 取值：
      success       — 签到成功，获得奖励
      already       — 今日已签到（幂等成功）
      not_logged_in — 登录态已失效（调用方应清缓存重登）
      fail          — 签到失败
    """
    try:
        url = f"https://{host}{URL_SIGN_DO}"
        resp = session.post(
            url,
            headers=_build_headers(session, {
                "Referer": f"https://{host}{URL_SIGN_PAGE}",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            }),
            data=f"formhash={sign_hash}",
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise HostLevelError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text
        # 响应原文完整落日志（不截断）：站点会改签到面板文案，
        # 保留原文便于事后核对解析规则是否失效（见 README「已知限制」）。
        print(f"   📥 [签到响应] HTTP {resp.status_code} 原文: {text}")

        # 新版接口返回 JSON（即使 HTTP 状态异常也先按内容解析，与登录响应同理）
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if isinstance(data, dict) and isinstance(data.get("code"), str):
            code = data.get("code")
            signed = bool(data.get("signed"))
            message = str(data.get("message") or "").strip()
            if signed and code in ("ok", "already"):
                status = "success" if code == "ok" else "already"
                msg = message or ("签到成功" if status == "success" else "今日已签到")
                stats = _format_sign_stats(data)
                if not stats:
                    stats = fetch_sign_stats(host, session, debug)
                if stats:
                    msg += f"\n      📊 {stats}"
                return {"status": status, "message": msg}
            snippet = message or re.sub(r"\s+", " ", text).strip()[:100] or "空响应"
            return {"status": "fail", "message": f"签到失败: {snippet}"}

        # 非 JSON：登录表单说明 Cookie 失效；其余按 HTTP 状态区分主机级故障
        if _is_guest_page(text):
            return {"status": "not_logged_in", "message": "Cookie 已失效"}
        resp.raise_for_status()
        snippet = re.sub(r"\s+", " ", text).strip()[:100] or "空响应"
        return {"status": "fail", "message": f"签到失败: {snippet}"}

    except (HostLevelError, LoginLockedError):
        raise
    except Exception as e:
        # 主机级故障上抛（上层切换域名重试）；其余按签到失败处理
        if _is_host_level_error(e):
            raise
        return {"status": "fail", "message": f"签到请求异常: {e}"}


def fetch_sign_stats(host: str, session: requests.Session, debug: bool) -> str:
    """
    签到后访问签到页，提取签到统计数据用于展示（JSON 缺字段时兜底）。
    新版页面用 data-sign-lasted / data-sign-days / data-sign-mdays / data-sign-level；
    旧版页面用 #lxdays / #lxlevel / #lxreward / #lxtdays，保留兼容。
    """
    try:
        url = f"https://{host}{URL_SIGN_PAGE}"
        resp = session.get(
            url,
            headers=_build_headers(session, {
                "X-Requested-With": "XMLHttpRequest",
            }),
            timeout=15,
        )
        if _redirected_to_other_host(resp, host):
            raise HostLevelError(f"域名 {host} 跳转到 {resp.url}，疑似已失效")
        text = resp.text

        parts = []
        # 新版签到页
        m = re.search(r"data-sign-lasted[^>]*>\s*(\d+)", text)
        if m:
            parts.append(f"连续 {m.group(1)} 天")
        m = re.search(r"data-sign-level[^>]*>\s*([^<]+)", text)
        if m:
            parts.append(m.group(1).strip())
        m = re.search(r"data-sign-days[^>]*>\s*(\d+)", text)
        if m:
            parts.append(f"累计 {m.group(1)} 天")
        m = re.search(r"data-sign-mdays[^>]*>\s*(\d+)", text)
        if m:
            parts.append(f"本月 {m.group(1)} 天")
        # 旧版签到页回退
        if not parts:
            m = re.search(r'id="lxdays"\s+value="(\d+)"', text)
            if m:
                parts.append(f"连续 {m.group(1)} 天")
            m = re.search(r'id="lxlevel"\s+value="(\d+)"', text)
            if m:
                parts.append(f"Lv.{m.group(1)}")
            m = re.search(r'id="lxreward"\s+value="(\d+)"', text)
            if m:
                parts.append(f"积分 {m.group(1)}")
            m = re.search(r'id="lxtdays"\s+value="(\d+)"', text)
            if m:
                parts.append(f"累计 {m.group(1)} 天")

        if parts:
            stats = "  │  ".join(parts)
            if debug:
                print(f"   [DEBUG] 签到统计: {stats}")
            return stats
    except Exception as e:
        if debug:
            print(f"   [DEBUG] 获取签到统计异常: {e}")
    return ""


# ============================ 单账号执行 ============================

# SSL/连接类错误关键词（切换域名可恢复）。统一小写做大小写不敏感匹配：
# urllib3/requests 的异常消息大小写不定（如 ReadTimeout 与 "Read timed out"）；
# 后半段是 curl_cffi（BoringSSL/curl）异常消息的特征，如
# "Failed to perform, curl: (35) BoringSSL SSL_connect: ... (SSL_ERROR_SYSCALL...)"。
_NETWORK_ERR_KEYWORDS = ("sslerror", "ssleoferror", "connectionerror", "maxretryerror",
                         "timeout", "timed out", "connection refused",
                         "eof occurred", "unexpected_eof", "connection aborted",
                         "filenotfounderror", "getaddrinfo failed", "connection reset",
                         "remotedisconnected",
                         "failed to perform", "ssl_error", "ssl connect error",
                         "connection closed abruptly", "could not resolve host",
                         "failed to connect", "recv failure", "send failure",
                         "connection was reset")


def _is_network_error(err: Exception) -> bool:
    """判断是否为网络/SSL 类错误（切换域名可能恢复），而非业务逻辑错误。"""
    msg = str(err).lower()
    return any(kw in msg for kw in _NETWORK_ERR_KEYWORDS)


def _is_cf_challenge(resp) -> bool:
    """判断响应是否为 Cloudflare Managed Challenge（JS 挑战页）。

    这种 403 是浏览器/TLS 指纹被判定为 bot 后下发的 JS 挑战页，同 session 重试
    无法通过；要与「403 cookie 门槛」（下发 cookie 后同 session 再请求即 200）区分。
    """
    headers = getattr(resp, "headers", None) or {}
    try:
        return str(headers.get("cf-mitigated", "")).lower() == "challenge"
    except Exception:
        return False


def _is_transient_http_error(err: Exception) -> bool:
    """判断是否为可重试的 HTTP 状态错误（cookie 门槛/限流/边缘抖动）。

    与 _is_network_error 互补：后者看异常文本，这里看响应状态码。
    """
    response = getattr(err, "response", None)
    return getattr(response, "status_code", None) in _TRANSIENT_HTTP_STATUS


def _is_host_level_error(err: Exception) -> bool:
    """主机级故障：换域名或稍后重试可能恢复，不能记成账号登录失败。"""
    return (isinstance(err, HostLevelError)
            or _is_network_error(err)
            or _is_transient_http_error(err))


def _result(success: bool, reason: str, message: str, label: str, host: str) -> dict:
    """
    统一构造账号结果。

    reason 供上层区分「可重试的登录失败」与「业务失败」，取值：
      ok              签到成功或今日已签
      login_failed    登录失败（连续 2 次即熔断，避免触发站点验证码）
      login_locked    密码错误次数过多被临时锁定（立即中止，不再换域名）
      cf_challenge    命中 Cloudflare 人机验证挑战页（当前出口无法自动通过）
      cookie_invalid  提供的 Cookie 已失效
      sign_param_failed  拿不到签到 formhash
      sign_failed     签到接口明确返回失败
      unknown_type    账号类型无法识别
    """
    return {"success": success, "reason": reason, "message": message,
            "label": label, "host": host}


def _new_session(proxy: str = "", cf_clearance: dict | None = None) -> requests.Session:
    """构建会话：浏览器 TLS 指纹（curl_cffi）+ TLS 默认校验证书 + trust_env 关闭 +
    瞬时故障同域名重试。

    优先用 curl_cffi 模拟 Chrome 的 TLS/HTTP2 指纹：站点前置 Cloudflare，容器里
    标准 requests（OpenSSL 3.0）的指纹会被判定为 bot 并下发 JS 挑战页
    （cf-mitigated: challenge），重试无法通过；curl_cffi 指纹下 CF 通常只给普通
    cookie 门槛，同 session 重试即放行。站点提高安全级别时会改对所有非浏览器客户端
    下发 Turnstile 人机验证，此时可用真实浏览器在同一出口 IP 过验证后保存的
    cf_clearance + UA（cf_clearance 参数）注入会话免挑战；未提供或失效时仍会标记
    cf_challenged 供上层给出明确失败原因。未安装 curl_cffi 时回退 requests。

    trust_env 关闭后 requests 不再静默读系统环境/注册表代理（Windows 上会击穿
    SIJISHE_PROXY > 青龙全局代理 > 直连的优先级链）；仅当确系 SSL 握手失败时
    降级为不校验并告警一次（站点边缘证书异常的兜底）。

    站点与 Cloudflare 会在首个请求返回 403 并下发 cookie，同一会话再请求即放行；
    429/5xx 多为边缘抖动。这类故障在域名内重试比切域名更快恢复，因此统一在会话层
    处理，业务层只会拿到「可用响应」或「确实不可用」。"""
    if curl_requests is not None:
        session = curl_requests.Session(impersonate="chrome")
    else:
        session = requests.Session()
    session.trust_env = False
    session.verify = True
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    cf_value = str((cf_clearance or {}).get("cf_clearance") or "").strip()
    session.cf_user_agent = ""
    if cf_value:
        # cf_clearance 绑定出口 IP + 签发时的浏览器 UA：Cookie 与 UA 必须成对使用
        session.cf_user_agent = str((cf_clearance or {}).get("user_agent") or "").strip()
        session.cookies.set("cf_clearance", cf_value)
    _orig_request = session.request
    state = {"downgraded": False, "challenge_warned": False}
    # 标记本会话是否收到过 CF 挑战页：上层据此把失败原因从「网络不可用」改报为
    # 「Cloudflare 人机验证拦截」，避免误导排查方向
    session.cf_challenged = False

    def _request(method, url, **kwargs):
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = _orig_request(method, url, **kwargs)
            except _SSL_ERROR_CLS:
                # 证书/握手失败只降级一次，且重试次数用尽时仍要把异常抛给上层
                if state["downgraded"] or attempt >= MAX_TRANSIENT_RETRY:
                    raise
                state["downgraded"] = True
                session.verify = False
                print("   ⚠️ TLS 证书校验失败，已自动降级为不校验继续"
                      "（如非预期请核查站点证书/代理）")
                try:
                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                except Exception:
                    pass
                continue
            if _is_cf_challenge(resp):
                # JS 挑战页重试无意义，直接返回交给上层按主机级故障处理；
                # 无论第几次尝试、状态码是否在重试集合内都要识别并打标
                session.cf_challenged = True
                if not state["challenge_warned"]:
                    state["challenge_warned"] = True
                    hint = ("可能是站点启用了更严格的人机验证（Turnstile），"
                            "也可能是出口 IP 或 curl_cffi 指纹被识别；"
                            "请更换 SIJISHE_PROXY/全局代理出口，并确认 curl_cffi 版本"
                            if curl_requests is not None
                            else "请安装 curl_cffi 并确认出口代理可用")
                    print(f"   ⚠️ 收到 Cloudflare 挑战页（cf-mitigated: challenge），"
                          f"当前 HTTP 后端: {HTTP_BACKEND}；{hint}")
                return resp
            if resp.status_code in _RETRY_HTTP_STATUS and attempt < MAX_TRANSIENT_RETRY:
                # Discuz 业务响应（登录 XML / System Error 页）重试不会恢复，
                # 反而会把一次成功的登录变成多次重复请求
                if _is_discuz_xml_response(resp) or _is_discuz_system_error(resp):
                    return resp
                time.sleep(random.uniform(*TRANSIENT_RETRY_DELAY))
                continue
            return resp

    session.request = _request
    return session


def _host_level_result(session, label: str, host: str) -> dict | None:
    """主机级失败结果：会话命中过 CF 挑战页时返回明确原因，否则 None 交给上层换域名。"""
    if getattr(session, "cf_challenged", False):
        return _result(
            False, "cf_challenge",
            f"⚠️ [{host}] 站点 Cloudflare 人机验证拦截"
            "（当前出口无法自动通过：可更换代理出口、稍后重试，或重新获取放行 Cookie）",
            label, host)
    return None


def _try_signin_with_host(
    account: dict,
    host: str,
    cookie_cache: dict,
    debug: bool,
    proxy: str,
    cf_clearance: dict | None = None,
) -> dict | None:
    """
    在指定 host 上尝试完成签到。

    返回结果 dict；未命中 CF 挑战的主机级异常（含登录参数提取失败）返回 None
    （由上层换域名重试），命中过 Cloudflare 挑战页则返回 reason=cf_challenge。
    """
    label = account["label"]

    session = _new_session(proxy, cf_clearance)

    # ---- 方式 A：Cookie 模式 ----
    if account["type"] == "cookie":
        cookie_str = account["cookie"]
        apply_cookies(session, cookie_str)

        try:
            if not check_cookie_valid(host, session):
                print(f"   ❌ [{host}] Cookie 已失效，请重新获取")
                return _result(False, "cookie_invalid", "❌ Cookie 已失效，请重新获取", label, host)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] Cookie 检测站点异常: {e}")
                return _host_level_result(session, label, host)  # 未命中挑战时返回 None 换域名
            raise

        print(f"   ✅ [{host}] Cookie 有效")

        try:
            sign_hash = fetch_sign_hash(host, session, debug)
        except LoginParamError as e:
            print(f"   ⚠️ [{host}] {e}，尝试切换备用域名...")
            return _host_level_result(session, label, host)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] 获取签到参数站点异常: {e}")
                return _host_level_result(session, label, host)
            raise

        if not sign_hash:
            print(f"   ❌ [{host}] Cookie 已失效，请重新获取")
            return _result(False, "cookie_invalid", "❌ Cookie 已失效，请重新获取", label, host)

        try:
            result = do_signin(host, sign_hash, session, debug)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] 签到请求站点异常: {e}")
                return _host_level_result(session, label, host)
            raise

        if result["status"] == "not_logged_in":
            print(f"   ❌ [{host}] Cookie 已失效，请重新获取")
            return _result(False, "cookie_invalid", "❌ Cookie 已失效，请重新获取", label, host)

        success = result["status"] in ("success", "already")
        emoji = "✅" if success else "❌"
        print(f"   {emoji} {result['message']}")
        return _result(success, "ok" if success else "sign_failed",
                       f"{emoji} {result['message']}", label, host)

    # ---- 方式 B：邮箱密码模式 ----
    if account["type"] == "credential":
        email = account["email"]
        password = account["password"]

        # 先检查 Cookie 缓存
        cached = cookie_cache.get(email)
        if cached:
            cached_cookie = cached.get("cookies", "")
            if cached_cookie:
                print("   📦 发现 Cookie 缓存，尝试复用...")
                apply_cookies(session, cached_cookie)
                cache_invalid = False
                try:
                    if check_cookie_valid(host, session):
                        print(f"   ✅ [{host}] 缓存 Cookie 有效，直接签到")
                        sign_hash = fetch_sign_hash(host, session, debug)
                        if sign_hash:
                            result = do_signin(host, sign_hash, session, debug)
                            if result["status"] == "not_logged_in":
                                print("   ❌ [签到] 登录状态已失效，尝试重新登录...")
                                cache_invalid = True
                            else:
                                success = result["status"] in ("success", "already")
                                emoji = "✅" if success else "❌"
                                print(f"   {emoji} {result['message']}")
                                return _result(success, "ok" if success else "sign_failed",
                                               f"{emoji} {result['message']}", label, host)
                        else:
                            # 签到页提示未登录 → 缓存确已失效
                            cache_invalid = True
                    else:
                        cache_invalid = True
                except LoginParamError as e:
                    # 签到参数提取失败疑似域名异常 → 直接切换备用域名，无需在同一域名上重新登录
                    print(f"   ⚠️ [{host}] {e}，尝试切换备用域名...")
                    return _host_level_result(session, label, host)
                except Exception as e:
                    if getattr(session, "cf_challenged", False):
                        print(f"   ⚠️ [{host}] 缓存 Cookie 检测命中 Cloudflare 挑战页，跳过重新登录")
                        return _host_level_result(session, label, host)
                    if isinstance(e, HostLevelError):
                        print(f"   ⚠️ [{host}] {e}，尝试切换备用域名...")
                        return _host_level_result(session, label, host)
                    if _is_host_level_error(e):
                        print(f"   ⚠️ [{host}] 缓存 Cookie 检测站点异常，尝试重新登录...")
                    else:
                        print(f"   ⚠️ [{host}] 缓存 Cookie 检测异常，尝试重新登录...")

                # 缓存确认失效才清（主机级故障时缓存未必失效，保留它）；
                # 同时弹出内存缓存，避免后续域名继续复用同一份失效 Cookie
                if cache_invalid:
                    remove_cached_cookie(email)
                    cookie_cache.pop(email, None)
                # 缓存 Cookie 失效或网络错误 → 继续走登录流程

        # 执行登录
        print(f"   🔐 [{host}] 使用邮箱密码登录...")
        try:
            login_ok = login_with_retry(host, email, password, session, debug)
        except LoginLockedError as e:
            print(f"   🛑 [{host}] {e}")
            return _result(False, "login_locked", f"❌ {e}", label, host)
        except LoginParamError as e:
            print(f"   ⚠️ [{host}] {e}，尝试切换备用域名...")
            return _host_level_result(session, label, host)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] 登录站点异常: {e}")
                return _host_level_result(session, label, host)
            raise

        if not login_ok:
            # 验证码链路等路径可能已命中挑战页，优先报 cf_challenge 而非 login_failed
            if getattr(session, "cf_challenged", False):
                return _host_level_result(session, label, host)
            return _result(False, "login_failed", "❌ 登录失败", label, host)

        # 签到
        try:
            sign_hash = fetch_sign_hash(host, session, debug)
        except LoginParamError as e:
            print(f"   ⚠️ [{host}] {e}，尝试切换备用域名...")
            return _host_level_result(session, label, host)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] 获取签到参数站点异常: {e}")
                return _host_level_result(session, label, host)
            raise

        if not sign_hash:
            return _result(False, "sign_param_failed", "❌ 获取签到参数失败", label, host)

        try:
            result = do_signin(host, sign_hash, session, debug)
        except Exception as e:
            if _is_host_level_error(e):
                print(f"   ⚠️ [{host}] 签到请求站点异常: {e}")
                return _host_level_result(session, label, host)
            raise

        success = result["status"] in ("success", "already")
        emoji = "✅" if success else "❌"
        print(f"   {emoji} {result['message']}")
        return _result(success, "ok" if success else "sign_failed",
                       f"{emoji} {result['message']}", label, host)

    return _result(False, "unknown_type", "❌ 未知账号类型", label, host)


def run_one_account(
    account: dict,
    hosts: list[str],
    cookie_cache: dict,
    debug: bool,
    proxy: str,
    run_state: dict | None = None,
    cf_clearance: dict | None = None,
) -> dict:
    """
    对单个账号执行签到完整流程，支持多域名容错切换。

    run_state 为本次运行的跨账号共享状态：
      preferred_host   本次运行已确认可用的域名，会提升为后续账号的首选（运行时学习）
      playwright_tried 是否已用 Playwright 兜底找过新域名（每次运行只做一次）
      allow_fallback   是否允许 Playwright 兜底（手动锁定 SIJISHE_HOST 时为 False）

    返回 {"success": bool, "reason": str, "message": str, "label": str, "host": str}
    """
    run_state = run_state if run_state is not None else {}
    run_state.setdefault("playwright_tried", False)
    run_state.setdefault("preferred_host", None)
    run_state.setdefault("allow_fallback", not bool((os.getenv("SIJISHE_HOST") or "").strip()))

    label = account["label"]
    print(f"\n{'─' * 50}")
    print(f"▶ {label} 开始处理...")
    print(f"{'─' * 50}")
    if debug:
        print(f"   [DEBUG] 代理: {proxy or '无'}")
        print(f"   [DEBUG] 候选域名: {hosts}")

    ordered = _order_hosts(hosts, run_state.get("preferred_host"))
    login_failures = 0
    last_result = None
    cf_seen = None

    while True:
        for idx, host in enumerate(ordered):
            if idx > 0:
                print(f"   🔄 切换域名: {host}")
            try:
                result = _try_signin_with_host(account, host, cookie_cache, debug,
                                               proxy, cf_clearance)
            except Exception as e:
                # 非网络类的未知异常，也尝试换域名
                print(f"   ⚠️ [{host}] 未知异常: {e}")
                last_result = _result(False, "exception", f"❌ [{host}] {e}", label, host)
                continue

            if result is None:
                # 网络/域名异常（含登录参数提取失败），换下一个备用域名
                last_result = _result(False, "host_unreachable", f"⚠️ [{host}] 网络或域名不可用", label, host)
                continue

            if result.get("success"):
                # 运行时学习：记录可用域名，后续账号直接优先使用
                run_state["preferred_host"] = host
                return result

            if result.get("reason") == "login_locked":
                # 密码错误次数过多：所有镜像共用同一后端与出口 IP，换域名只会继续撞锁
                return result

            if result.get("reason") == "cf_challenge":
                # 站点 Cloudflare 挑战页：换域名也一样被拦，先试完所有镜像再给明确原因
                cf_seen = result
                last_result = result
                continue

            if result.get("reason") == "login_failed":
                login_failures += 1
                last_result = result
                if login_failures >= MAX_LOGIN_FAILURES:
                    print(f"   🛑 连续 {login_failures} 次登录失败，中止该账号重试"
                          f"（避免把账号推进站点验证码流程）")
                    aborted = dict(result)
                    aborted["reason"] = "login_aborted"
                    aborted["message"] = (f"❌ 连续 {login_failures} 次登录失败，已中止重试"
                                          f"（避免触发站点验证码）")
                    return aborted
                continue

            # 其它业务失败（Cookie 失效、签到接口明确失败等）→ 换域名无意义，直接返回
            return result

        # 所有候选域名都试过：必要时用 Playwright 兜底找一次新域名。
        # 已确认是 Cloudflare 人机验证拦截时换域名/找新域名都无效，跳过兜底省时间
        cf_blocked = bool(cf_seen or (last_result and last_result.get("reason") == "cf_challenge"))
        if (run_state.get("allow_fallback") and not run_state.get("playwright_tried")
                and not cf_blocked):
            run_state["playwright_tried"] = True
            fresh_hosts = _fetch_hosts_via_playwright()
            new_hosts = [h for h in fresh_hosts if h not in ordered]
            if new_hosts:
                print(f"   🎭 候选域名全部不可用，Playwright 兜底取得新域名: {', '.join(new_hosts)}")
                ordered = new_hosts
                continue
        break

    # 混合失败时保留已观测到的 CF 拦截信息，不被后续「网络不可用」覆盖
    if cf_seen and (last_result is None
                    or last_result.get("reason") in ("host_unreachable", "exception")):
        return cf_seen
    if last_result:
        return last_result
    return _result(False, "all_hosts_failed", "❌ 所有域名均不可达", label,
                   hosts[0] if hosts else "")


# ============================ 主入口 ============================

def main():
    title = "司机社签到"

    NOTIFY_ENABLED = env_bool("SIJISHE_NOTIFY", True)
    NOTIFY_ONLY_FAIL = env_bool("SIJISHE_NOTIFY_ONLY_FAIL", False)
    DEBUG = env_bool("SIJISHE_DEBUG", False)
    PROXY, PROXY_SOURCE = resolve_proxy("SIJISHE_PROXY")

    print("=" * 60)
    print(f"🚀 {title}  开始执行  {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 60)
    if PROXY:
        source_desc = "SIJISHE_PROXY" if PROXY_SOURCE == "SIJISHE_PROXY" else f"青龙全局代理 {PROXY_SOURCE}"
        print(f"🌐 代理: {mask_proxy(PROXY)}（来源: {source_desc}）")
    else:
        print("🌐 代理: 未配置，直连（站点需要代理时请设置 SIJISHE_PROXY）")
    backend_desc = HTTP_BACKEND
    if curl_requests is None:
        backend_desc += "（未安装 curl_cffi，可能被 Cloudflare 挑战页拦截）"
    print(f"🧬 HTTP 后端: {backend_desc}")

    # 解析账号
    raw_accounts = (os.getenv("SIJISHE_ACCOUNTS") or "").strip()
    if not raw_accounts:
        print("❌ 未配置环境变量 SIJISHE_ACCOUNTS")
        print("   支持格式：邮箱&密码 或 Cookie，多账号用换行分隔")
        sys.exit(1)

    accounts = parse_accounts(raw_accounts)
    if not accounts:
        print("❌ SIJISHE_ACCOUNTS 解析后无有效账号")
        sys.exit(1)

    cred_count = sum(1 for a in accounts if a["type"] == "credential")
    cookie_count = sum(1 for a in accounts if a["type"] == "cookie")
    print(f"📋 共解析到 {len(accounts)} 个账号（邮箱密码: {cred_count}，Cookie: {cookie_count}）")

    # 加载 Cookie 缓存
    cookie_cache = read_cookie_cache()
    if cookie_cache:
        print(f"📦 已加载 {len(cookie_cache)} 条 Cookie 缓存")

    # 加载 Cloudflare 放行 Cookie（真实浏览器签发，绑定出口 IP 与签发时的浏览器 UA）
    cf_clearance = read_cf_clearance()
    if cf_clearance:
        print(f"📦 已加载 Cloudflare 放行 Cookie（签发域名: {cf_clearance['host'] or '未知'}，"
              f"更新: {cf_clearance['update_time'] or '未知'}）")

    # 获取候选域名列表；有放行 Cookie 时把它签发的域名排到最前
    hosts, host_source = get_hosts(DEBUG)
    hosts = _order_hosts(hosts, cf_clearance.get("host"))
    print(f"\n▶ 本次签到域名: {hosts[0]}（共 {len(hosts)} 个候选，来源: {host_source}）\n")

    # 串行签到
    results = []
    success_cnt = 0
    # 跨账号共享状态：域名排序学习 + Playwright 兜底只做一次
    run_state = {"preferred_host": None, "playwright_tried": False}

    for i, acc in enumerate(accounts):
        t0 = time.time()
        try:
            result = run_one_account(acc, hosts, cookie_cache, DEBUG, PROXY,
                                     run_state, cf_clearance)
        except Exception:
            traceback.print_exc()
            result = _result(False, "script_error",
                             f"❌ 脚本异常: {traceback.format_exc(limit=1)}",
                             acc["label"], hosts[0] if hosts else "")
        cost = time.time() - t0
        if DEBUG:
            print(f"   ⏱️ 耗时 {cost:.1f}s")
        if result.get("success"):
            success_cnt += 1
        results.append(result)

        # 多账号间隔（2-6 秒随机）
        if i < len(accounts) - 1:
            gap_s = random.randint(2, 6)
            if DEBUG:
                print(f"\n⏳ 账号间隔 {gap_s}s...")
            time.sleep(gap_s)

    # 汇总报告
    total = len(accounts)
    fail_cnt = total - success_cnt

    if success_cnt == total:
        report_title = f"✅ {title} 全部成功（{success_cnt}/{total}）"
    elif success_cnt == 0:
        report_title = f"❌ {title} 全部失败（0/{total}）"
    else:
        report_title = f"⚠️ {title} 部分失败（{success_cnt}/{total}）"

    # 构造通知正文（Markdown）
    ok_lines = [
        f"- **[{r['label']}]** {r['message']}"
        for r in results if r["success"]
    ]
    fail_lines = [
        f"- **[{r['label']}]** {r['message']}"
        for r in results if not r["success"]
    ]

    lines = [f"# {report_title} - 执行报告", ""]
    lines.append(f"⏰ 执行时间: {datetime.now():%Y-%m-%d %H:%M:%S}")
    used_host = run_state.get("preferred_host") or (hosts[0] if hosts else "未知")
    lines.append(f"🌐 签到域名: `{used_host}`")
    lines.append(f"📊 总计 {total} 个账号，✅ 成功 {success_cnt}，❌ 失败 {fail_cnt}")
    lines.append("")
    if ok_lines:
        lines.append("## ✅ 成功")
        lines.extend(ok_lines)
        lines.append("")
    if fail_lines:
        lines.append("## ❌ 失败")
        lines.extend(fail_lines)
        lines.append("")
    report = "\n".join(lines).strip()

    print("\n" + report)

    # 推送
    if NOTIFY_ENABLED:
        if NOTIFY_ONLY_FAIL and fail_cnt == 0:
            print("ℹ️ SIJISHE_NOTIFY_ONLY_FAIL=true 且本次全部成功，跳过推送")
        else:
            send_notify(report_title, report)
    else:
        print("ℹ️ SIJISHE_NOTIFY=false，已禁用推送")

    sys.exit(0 if success_cnt > 0 else 1)


if __name__ == "__main__":
    main()
