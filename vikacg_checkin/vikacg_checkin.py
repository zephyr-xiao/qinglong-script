# -*- coding: utf-8 -*-
"""
new Env('维咔VikACG签到');
cron: 23 8 * * *

维咔VikACG（主站 www.vikacg.com，V站；主站被 Cloudflare 挑战时自动回退首选备胎 www.vikacg.work）每日钱包签到领积分，纯 API 免验证码。
流程：首页预热拿 Cookie → 账密登录换 JWT 双 token（30 天）→ 每日签到（userMission）→ 青龙 notify.py 推送。
登录态（token + 设备指纹）按账号本地缓存复用：缓存有效直接签到；401 先用 refreshToken
静默续期、失败才重新账密登录（缓存只存凭证不存密码，原子写 + 0600 收口）。设备指纹
（X-Device-Code）与 token 绑定且随缓存持久化，重登时也复用旧指纹，避免换设备触发风控。
请求前先以文档导航方式访问首页，让 Cloudflare/站点 Cookie 正常落入同一会话；请求头
由 curl_cffi 的 Chrome impersonate 统一提供，保证 UA / Client Hints / TLS 指纹版本一致；
预热与接口请求之间带随机停顿，避免机械节奏。
连接类网络异常（超时/被掐/代理失败）与 Cloudflare 人机校验页自动重试 2 次并分类报错；
业务 4xx/5xx 不重试；403 且命中封禁文案时直接判定账号被封禁，不续期、不重登。

为什么用 curl_cffi（2026-11-29 实测结论，推翻了此前「出口 IP 被风控」的判断）：
同一个代理出口 IP 下，requests 20/20 全 403「Just a moment...」，curl_cffi(chrome) 45/45
全 200；直连时 requests 9/20、curl_cffi 约 50%（失败是成片 SSLError）。出口 IP 没变、
只换客户端 TLS 指纹就通，说明 CF 判定依据是 TLS 指纹而非出口 IP。因此请求栈必须用
curl_cffi 的 Chrome 指纹；未安装时回退 requests，但代理路由会退回 100% 403，只作兜底。

接口探测结论（2026-10-07 初探 + 2026-12-19 前端 bundle 复核）：
  POST /api/vikacg/v1/login          {"account","password","platform":"web"} → data.token/refreshToken
  POST /api/vikacg/v1/userMission    {} + Bearer → 200 签到成功 / 409「用户今天已签到」（幂等）
                                     幂等判定为双门槛：HTTP 409 且命中已签关键词才算已签，
                                     避免未来成功文案含「已签」时被误判（关键词只做辅助证据）
  POST /api/vikacg/v1/refreshToken   {"refreshToken":...} → 换发新双 token
  服务端校验浏览器特征头（Sec-Fetch-* 等），缺失报「非法的客户端，请下载官方版本」——
  因此请求头必须完整模拟浏览器（含 Sec-Fetch-Site/Mode/Dest、Sec-Ch-Ua*、X-Client-Name 等）。
  前端 X-Device-Code 取 FingerprintJS visitorId（32 位十六进制，取不到回退 UUIDv4），
  X-Client-Code 为持久化 UUIDv4；两者由前端 personaStore 缓存在本地并随每次请求发送。

环境变量：
  VIKACG_ACCOUNTS        账号：邮箱#密码（多账号用 & 或换行分隔）
  VIKACG_NOTIFY          true/false 是否推送，默认 true
  VIKACG_NOTIFY_ONLY_FAIL true/false 仅失败时推送，默认 false
  VIKACG_TIMEOUT         HTTP 超时秒数，默认 30
  VIKACG_DEBUG           true/false 输出调试细节，默认 false
  VIKACG_PROXY           可选代理，如 http://172.17.0.1:7890。默认走环境里的
                         HTTPS_PROXY 等全局代理（curl_cffi 下实测 100% 通），没配全局
                         代理才直连；设 none/direct 表示强制直连。直连路由在 curl_cffi 下
                         约 50% 成功率（成片 SSLError），所以代理优先、直连兜底
  VIKACG_INSECURE        true/false 跳过 TLS 证书校验（自签代理场景），默认 false
  VIKACG_RANDOM_DELAY    设为 0/off/false/none 可跳过启动随机延迟（默认随机 2~30 分钟）
  VIKACG_BASE_URL        站点地址；不设时默认先试主站 https://www.vikacg.com，
                         被 Cloudflare 挑战/不可用时自动回退 https://www.vikacg.work
作者: zephyr_xiao
"""
import base64
import json
import os
import random
import re
import socket
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

# 1. UTF-8 强制重配（解决 Windows GBK / 部分容器 locale 问题）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 2. requests 缺失友好提示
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

# 3. curl_cffi：站点前置 Cloudflare 的判定依据是客户端 TLS 指纹，普通 requests 的
#    OpenSSL 指纹会被挑战（实测同一出口 IP 下 requests 100% 403、curl_cffi 100% 200）。
#    已装时优先用它，未装回退 requests（可用性优先，但成功率会掉到约 50%）。
try:
    from curl_cffi import requests as cffi_requests

    HTTP_IMPERSONATE = "chrome"
except ImportError:
    cffi_requests = None
    HTTP_IMPERSONATE = None

# 4. 两套库的异常体系互不继承，重试与容错必须同时覆盖；漏掉 curl_cffi 的异常会让
#    重试逻辑失效并直接崩栈（ZodGame 踩过）
NETWORK_ERRORS = (requests.RequestException,)
if cffi_requests is not None:
    NETWORK_ERRORS += (cffi_requests.errors.RequestsError,)

# 5. notify.py 兼容（青龙运行时把 notify.py 加入 sys.path；本地干跑找不到不报错）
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


# ============ 常量与环境变量 ============

# 站点是多域名架构：主站 www.vikacg.com，首选备胎 www.vikacg.work（大屏版「寻路指示牌」）。
# 主站经代理访问可能触发 Cloudflare Managed Challenge（403 + Cf-Mitigated: challenge），
# 此时自动回退到备胎站；两个域名跨域跳转会剥离 Authorization 头，所以必须直接用选定域名，
# 不能依赖 308 重定向。
PRIMARY_BASE_URL = "https://www.vikacg.com"
BACKUP_BASE_URL = "https://www.vikacg.work"
BASE_URL_CANDIDATES = (PRIMARY_BASE_URL, BACKUP_BASE_URL)
BASE_URL = os.getenv("VIKACG_BASE_URL", PRIMARY_BASE_URL).rstrip("/")
API_BASE = BASE_URL + "/api/vikacg/v1"
TOKEN_CACHE_FILE = Path(__file__).resolve().parent / "vikacg_token.json"


def set_base_url(url: str):
    """切换当前站点并同步 API 前缀；Referer/Origin 在请求时读取 BASE_URL。"""
    global BASE_URL, API_BASE
    BASE_URL = url.rstrip("/")
    API_BASE = BASE_URL + "/api/vikacg/v1"

# 路由：代理优先、直连兜底。
# 依据 2026-11-29 实测——curl_cffi+代理 45/45 全 200，curl_cffi 直连约 50%（成片 SSLError，
# 大陆到 Cloudflare 的 reset 是成片出现的）。直连兜底仍然保留：代理挂了任务还能靠重试自愈。
DIRECT_ALIASES = ("none", "direct", "off", "0", "false")
GLOBAL_PROXY_KEYS = (
    "HTTPS_PROXY", "https_proxy",
    "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy",
)
# 静态浏览器头仅用于 requests 回退路径（无 TLS 指纹模拟，CF 会挑战，只作兜底）。
# 版本号与 curl_cffi 0.16.3 的 chrome 别名（Chrome 150）保持一致；curl_cffi 路径
# 不覆盖 UA/Sec-Ch-Ua，由 impersonate 自动提供与 TLS 指纹匹配的头。
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
STATIC_BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Sec-Ch-Ua": '"Chromium";v="150", "Not?A_Brand";v="24", "Google Chrome";v="150"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
}

# 预热与首个接口请求之间的随机停顿（秒）：真实浏览器不会页面刚打开就立刻发 XHR
WARMUP_TO_API_DELAY = (1.5, 4.0)

# 启动后随机等待区间（秒）：2~30 分钟，避开每天固定时刻请求接口
STARTUP_DELAY_RANGE = (120, 1800)
DELAY_DISABLE_VALUES = ("0", "off", "false", "none")

# 403 命中这些关键词说明是账号级封禁，而非客户端/令牌问题
BANNED_KEYWORDS = (
    "封禁", "被封", "停止为您提供服务", "banned", "suspended",
)

ALREADY_SIGNED_IN_KEYWORDS = [
    "已签到", "已经签到", "今日已签", "您已签到", "您今日已",
    "签到过", "重复签到",
    "already signed", "already checked",
]
# ⚠️ 不要把"签到成功""签到完成"放入此列表（首次成功标志，不是幂等提示）；
#    英文关键词用组合词，避免裸 "signed in" 误伤英文成功文案


def env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except Exception:
        return default


def parse_credentials(env_value: str):
    """解析 'a#b&c#d' / 多行 -> [(user, pwd), ...]，密码含 # 按首个 # 切分"""
    if not env_value:
        return []
    parts = re.split(r"[&\n]+", env_value.strip())
    accounts = []
    for raw in parts:
        raw = raw.strip()
        if not raw or "#" not in raw:
            continue
        u, p = raw.split("#", 1)
        u, p = u.strip(), p.strip()
        if u and p:
            accounts.append((u, p))
    return accounts


def resolve_proxy() -> tuple:
    """解析主路由，返回 (代理地址, 来源说明)。代理优先、直连兜底。

    顺序：显式 VIKACG_PROXY → 环境里的 HTTPS_PROXY 等 → 直连。
    显式设 none/direct/off 表示强制直连（不读全局代理变量，也不配兜底代理）。
    依据：curl_cffi 下代理路由 100% 通、直连约 50%，所以默认优先用环境里的全局代理。
    """
    value = (os.getenv("VIKACG_PROXY") or "").strip()
    if value.lower() in DIRECT_ALIASES:
        return "", "直连（VIKACG_PROXY 显式指定）"
    if value:
        return value, "VIKACG_PROXY"
    env_proxy, env_name = resolve_env_proxy()
    if env_proxy:
        return env_proxy, env_name
    return "", "直连"


def resolve_fallback_proxy(primary_proxy: str) -> tuple:
    """按主路由决定备用路由，返回 (代理地址, 描述)。

    主路由是代理 → 备用直连（空串）；主路由是直连 → 备用环境代理（有就配）。
    显式 VIKACG_PROXY=none 时主路由是直连，但用户明确要求不走代理，此时不配兜底，
    否则「强制直连」会被兜底代理悄悄绕过。
    """
    if primary_proxy:
        return "", "直连"
    if (os.getenv("VIKACG_PROXY") or "").strip().lower() in DIRECT_ALIASES:
        return "", ""
    env_proxy, env_source = resolve_env_proxy()
    if env_proxy:
        return env_proxy, f"代理 {env_proxy}（来源 {env_source}）"
    return "", ""


def resolve_env_proxy() -> tuple:
    """读取环境里的全局代理，返回 (代理地址, 变量名)；没配返回空串。"""
    for name in GLOBAL_PROXY_KEYS:
        value = (os.getenv(name) or "").strip()
        if value:
            return value, name
    return "", ""


def force_ipv4():
    """requests 回退路径专用：只解析 IPv4（AAAA 记录在大陆常被 reset）。

    注意：它替换的是 urllib3 的 allowed_gai_family，对 curl_cffi 完全无效——curl_cffi
    走自己的 libcurl 解析，必须在构造 Session 时传 curl_options={CurlOpt.IPRESOLVE: 1}。
    """
    try:
        from urllib3.util import connection as urllib3_connection
        urllib3_connection.allowed_gai_family = lambda: socket.AF_INET
    except Exception:
        pass


def mask(s: str) -> str:
    """账号脱敏：保留前 2 后 2，邮箱保留 @ 之后。"""
    if not s:
        return ""
    if "@" in s:
        head, tail = s.split("@", 1)
        if len(head) <= 2:
            return head[0] + "*@" + tail
        return head[:2] + "*" * (len(head) - 2) + "@" + tail
    if len(s) <= 2:
        return s[0] + "*"
    if len(s) <= 4:
        # 短串头尾切片会重叠导致字符重复出现，直接中间打码
        return s[0] + "*" * (len(s) - 1)
    return s[:2] + "*" * (len(s) - 4) + s[-2:]


def _is_already_signed_in(msg: str) -> bool:
    if not msg:
        return False
    return any(kw.lower() in msg.lower() for kw in ALREADY_SIGNED_IN_KEYWORDS)


def _is_banned_message(msg: str) -> bool:
    if not msg:
        return False
    return any(kw.lower() in msg.lower() for kw in BANNED_KEYWORDS)


def _banned_error_text(msg: str) -> str:
    return (f"账号已被封禁 (HTTP 403): {msg}"
            f"（永久封禁无法通过脚本解除，请走站内申诉）")


def jwt_exp(token: str) -> int:
    """解析 JWT payload 的 exp（Unix 秒）。非标准 JWT / 解析失败返回 0，由调用方回退 TTL。"""
    try:
        parts = (token or "").split(".")
        if len(parts) != 3:
            return 0
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return int(data.get("exp") or 0)
    except Exception:
        return 0


# ============ 请求层 ============

class NetworkError(RuntimeError):
    """网络请求重试耗尽后的失败，message 已含分类与排查指引。"""


class BannedAccountError(RuntimeError):
    """续期接口返回 403 封禁：账号级永久封禁，不应再尝试重登。"""


# 重试间隔（秒）：连接类异常与 CF 挑战页/网关页共用；正常业务响应（含 4xx/5xx）不重试
NETWORK_RETRY_DELAYS = (3, 6)


def describe_network_error(e: Exception) -> str:
    """把请求异常翻译成可排查的人话。

    判断顺序必须从特殊到一般：ConnectTimeout/ProxyError/SSLError 都是 ConnectionError
    的子类（curl_cffi 里 SSLError 也继承 ConnectionError），反着判会被吞成笼统的
    「连接失败」。requests 与 curl_cffi 两套异常互不继承，逐个 isinstance 判。

    注意 curl_cffi 的具体异常类在 requests.exceptions 下，requests.errors 只有 4 个
    基类（RequestsError 等），拿它查 SSLError/Timeout 会全部落空。
    """
    exc_modules = [requests.exceptions]
    if cffi_requests is not None:
        exc_modules.append(cffi_requests.exceptions)

    def is_kind(name):
        """任一异常栈命中该类即算命中（两套库互不继承）。"""
        for mod in exc_modules:
            cls = getattr(mod, name, None)
            if cls is not None and isinstance(e, cls):
                return True
        return False

    if is_kind("ConnectTimeout"):
        return "连接超时"
    if is_kind("ReadTimeout") or is_kind("Timeout"):
        return "响应超时"
    if is_kind("ProxyError"):
        return "代理连接失败（检查 VIKACG_PROXY / HTTPS_PROXY 是否可用）"
    if is_kind("SSLError"):
        # curl_cffi 下 SSLError 基本只出现在直连（TLS 指纹/握手被 CF 拦），代理路由极少见
        return "TLS 握手被拦（直连常见，改走代理）"
    if is_kind("ConnectionError"):
        return "连接失败（直连与代理均不可达，检查网络或 VIKACG_PROXY / HTTPS_PROXY）"
    return str(e) or type(e).__name__


def clean_error_text(text: str, limit: int = 200) -> str:
    """非 JSON 响应的错误文本清洗：去标签、压空白、截断，避免拦截页 HTML 原文进推送。"""
    if not text:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", text)
    collapsed = re.sub(r"\s+", " ", no_tags).strip()
    if len(collapsed) > limit:
        collapsed = collapsed[:limit] + "…"
    return collapsed


def looks_like_intercept_page(text: str) -> bool:
    """检测 Cloudflare 挑战页 / 网关错误页特征，命中时给用户明确提示而非一坨 HTML。"""
    if not text:
        return False
    head = text[:2000].lower()
    markers = (
        "just a moment", "cloudflare", "cf-browser-verification", "cf_chl",
        "attention required", "checking your browser",
        "bad gateway", "gateway timeout", "service temporarily unavailable",
    )
    return any(m in head for m in markers)


def is_cf_challenge(resp) -> bool:
    """是否命中 Cloudflare 人机校验（站点被挑战时整站返回该响应头）。"""
    return (resp.headers.get("Cf-Mitigated") or "").strip().lower() == "challenge"


def is_transient_intercept(resp) -> bool:
    """响应是否是 CF 人机校验页 / 网关错误页（换连接重试有意义的那一类）。

    挑战由出口 IP 风控触发，整站（含 API）都会返回 403 HTML；代理组有多个节点/IP 时，
    重连可能换个出口就通，所以这类响应值得重试，而业务 4xx/5xx 不该重试。
    判定顺序：CF 专属响应头（最准）→ Content-Type 是 JSON 直接排除 → 正文特征兜底。
    """
    if is_cf_challenge(resp):
        return True
    if "application/json" in (resp.headers.get("Content-Type") or "").lower():
        return False
    body = getattr(resp, "text", "") or ""
    return isinstance(body, str) and looks_like_intercept_page(body)


# 服务端校验浏览器特征头（Sec-Fetch-* 等），缺失报「非法的客户端」，
# 因此必须完整模拟 Chrome 浏览器请求；X-Client-Name/Architecture 来自前端 bundle 硬编码。
# UA / Sec-Ch-Ua* 不在这里写死：curl_cffi 路径由 impersonate 自动生成与 TLS 指纹匹配的值；
# requests 回退路径在 make_session() 里用 STATIC_BROWSER_HEADERS 挂到 session 上。
BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "X-Client-Name": "VikACG Moonlight",
    "Architecture": "AixPot",
    "Referer": BASE_URL + "/",
    "Origin": BASE_URL,
}

# 首页预热用文档导航头；curl_cffi 的 impersonate 默认已带导航头，这里显式写全
# 是为了让 requests 回退路径也保持同样的页面访问特征。
WARMUP_HEADERS = {
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def build_headers(device_code: str, client_code: str, token: str = "") -> dict:
    headers = dict(BASE_HEADERS)
    if cffi_requests is not None:
        # curl_cffi 的 impersonate 默认会带导航专属头（Sec-Fetch-User、
        # Upgrade-Insecure-Requests、Cache-Control），XHR/fetch 请求不该出现它们；
        # 传 None 让 curl_cffi 从默认头里删掉对应项。
        headers.update({
            "Sec-Fetch-User": None,
            "Upgrade-Insecure-Requests": None,
            "Cache-Control": None,
        })
    headers["X-Device-Code"] = device_code
    headers["X-Client-Code"] = client_code
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def warmup_session(session, timeout: int, base_url: str = "") -> bool:
    """签到前以文档导航方式访问首页，让 CF/站点 Cookie 落入同一 Session。

    真实浏览器总是先加载页面再触发 XHR；失败不阻断后续签到（站点可能不要求 Cookie），
    但会打印告警方便排查。返回是否预热成功。
    """
    target = (base_url or BASE_URL).rstrip("/")
    try:
        resp = session.get(target + "/", headers=WARMUP_HEADERS, timeout=timeout)
    except NETWORK_ERRORS as e:
        print(f"⚠️ 首页预热失败（{describe_network_error(e)}），继续尝试后续流程")
        return False
    except Exception as e:
        print(f"⚠️ 首页预热异常（{type(e).__name__}: {e}），继续尝试后续流程")
        return False
    if resp.status_code >= 400:
        if is_transient_intercept(resp):
            print(f"⚠️ 首页预热命中 Cloudflare 校验/网关拦截页（HTTP {resp.status_code}），"
                  f"继续尝试后续流程")
        else:
            print(f"⚠️ 首页预热返回 HTTP {resp.status_code}，继续尝试后续流程")
        return False
    print("🌐 首页预热完成，已建立浏览器会话")
    return True


def choose_base_url(session, timeout: int, explicit_url: str = ""):
    """选定并预热站点：未显式指定时先试主站 .com，失败自动切首选备胎 .work。

    .com 是主站，但经代理访问可能被 Cloudflare 挑战；备胎 .work 实测可直接 200。
    显式设置 VIKACG_BASE_URL 时只使用该地址，不自动回退。
    """
    if explicit_url:
        set_base_url(explicit_url)
        warmup_session(session, timeout)
        return
    for candidate in BASE_URL_CANDIDATES:
        set_base_url(candidate)
        if warmup_session(session, timeout):
            return
        print(f"⚠️ 站点 {candidate} 预热未通过，尝试下一个站点")
    # 全部失败时回到主站，让后续 API 请求按原逻辑给出明确错误
    set_base_url(PRIMARY_BASE_URL)


def pause_between_warmup_and_api():
    """预热后随机停顿，避免页面加载与接口请求零间隔的机械节奏。"""
    time.sleep(random.uniform(*WARMUP_TO_API_DELAY))


def random_startup_delay() -> int:
    """启动后随机等待 2~30 分钟再发请求，避免每天固定时刻访问接口。

    环境变量 VIKACG_RANDOM_DELAY 设为 0/off/false/none 可跳过等待（调试用）。
    返回实际等待秒数。
    """
    raw = (os.getenv("VIKACG_RANDOM_DELAY") or "").strip().lower()
    if raw in DELAY_DISABLE_VALUES:
        print("⏳ 已跳过随机启动延迟（VIKACG_RANDOM_DELAY）")
        return 0
    delay = random.randint(*STARTUP_DELAY_RANGE)
    print(f"⏳ 随机延迟 {delay} 秒（约 {delay / 60:.1f} 分钟）后开始请求，避开固定时刻")
    time.sleep(delay)
    return delay


def api_post(session, path: str, payload: dict, device_code: str,
             client_code: str, token: str = "", timeout: int = 30) -> dict:
    """POST JSON 并返回 {http_code, json}。

    两类情况按 NETWORK_RETRY_DELAYS 重试，耗尽后抛 NetworkError（连接类异常）或
    返回带拦截提示的失败 JSON（挑战页）：连接类网络异常，以及 CF 人机校验/网关拦截页。
    其余 HTTP 响应（含业务 4xx/5xx）不重试，交由调用方按业务语义处理。
    """
    for attempt in range(1 + len(NETWORK_RETRY_DELAYS)):
        try:
            resp = session.post(
                API_BASE + path,
                json=payload,
                headers=build_headers(device_code, client_code, token),
                timeout=timeout,
            )
        except NETWORK_ERRORS as e:
            if attempt >= len(NETWORK_RETRY_DELAYS):
                raise NetworkError(f"网络请求失败：{describe_network_error(e)}") from e
            delay = NETWORK_RETRY_DELAYS[attempt]
            print(f"           ⚠️ 网络异常（{describe_network_error(e)}），"
                  f"{delay}s 后重试（{attempt + 1}/{len(NETWORK_RETRY_DELAYS)}）")
            time.sleep(delay)
            continue
        # 挑战页重试：新连接可能落到代理组里另一个没被风控的出口
        if attempt < len(NETWORK_RETRY_DELAYS) and is_transient_intercept(resp):
            delay = NETWORK_RETRY_DELAYS[attempt]
            print(f"           ⚠️ 命中 Cloudflare 人机校验/网关拦截页，"
                  f"{delay}s 后换连接重试（{attempt + 1}/{len(NETWORK_RETRY_DELAYS)}）")
            time.sleep(delay)
            continue
        break
    try:
        data = resp.json()
        is_json = True
    except Exception:
        raw = resp.text or ""
        if is_cf_challenge(resp):
            hint = ("Cloudflare 人机校验拦截（TLS 指纹被识别；确认已装 curl_cffi，"
                    "并检查 VIKACG_PROXY / HTTPS_PROXY 代理路由是否可用）")
        elif looks_like_intercept_page(raw):
            hint = "疑似 CF/网关拦截页"
        else:
            hint = "非 JSON 响应"
        data = {"status": "fail", "message": f"[{hint}] {clean_error_text(raw)}"}
        is_json = False
    return {"http_code": resp.status_code,
            "json": data if isinstance(data, dict) else {},
            "is_json": is_json}


# ============ 会话与双路由 ============

def make_session(proxy: str = ""):
    """构造会话：装了 curl_cffi 用 Chrome TLS 指纹（过 CF 的关键），否则回退 requests。

    proxy 为空即直连。直连在 curl_cffi 下用 IPRESOLVE=IPv4 强制 A 记录（AAAA 在大陆常被
    reset）；回退 requests 时用 force_ipv4()（改 urllib3，对 curl_cffi 无效）。
    trust_env 一律关闭，代理只由入参决定，避免 requests/curl_cffi 自己从环境变量里读代理
    绕过主/备路由设计。
    """
    verify = not env_bool("VIKACG_INSECURE", False)
    if cffi_requests is not None:
        kwargs = {"impersonate": HTTP_IMPERSONATE, "verify": verify, "trust_env": False}
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        else:
            from curl_cffi.const import CurlOpt
            kwargs["curl_options"] = {CurlOpt.IPRESOLVE: 1}
        session = cffi_requests.Session(**kwargs)
        # 不覆盖 User-Agent / Sec-Ch-Ua：让 impersonate 自带的头与 TLS 指纹同源，
        # 避免 UA/Client Hints 与 TLS 指纹的 Chrome 版本不一致。
        return session

    session = requests.Session()
    session.headers.update(STATIC_BROWSER_HEADERS)
    session.verify = verify
    session.trust_env = False
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    else:
        force_ipv4()
    return session


def request_stack_label() -> str:
    """请求栈标识，用于日志首行（排查时一眼看出走的是哪个指纹）。"""
    if cffi_requests is not None:
        return f"curl_cffi/{HTTP_IMPERSONATE}"
    return "requests（未装 curl_cffi，CF 会挑战，成功率约 50%）"


class FailoverSession:
    """主路由优先、连接类失败自动切备用路由的会话包装。

    主路由默认代理（curl_cffi 下 100% 通），备用路由直连（约 50%，靠重试自愈）；
    显式 VIKACG_PROXY=none 时只有直连、无备用。代理临时挂掉时切直连，避免整轮任务失败。
    接管 post()/get()，其余行为由内层 Session 决定。
    """

    def __init__(self, primary, fallback=None, primary_desc: str = "", fallback_desc: str = ""):
        self.primary = primary
        self.fallback = fallback
        self.primary_desc = primary_desc
        self.fallback_desc = fallback_desc
        self.switched = False

    def _send(self, method: str, url, **kwargs):
        if self.switched and self.fallback is not None:
            return getattr(self.fallback, method)(url, **kwargs)
        try:
            return getattr(self.primary, method)(url, **kwargs)
        except NETWORK_ERRORS:
            if self.fallback is None:
                raise
            self.switched = True
            print(f"           🔀 {self.primary_desc}不可用，本次运行改用{self.fallback_desc}")
            return getattr(self.fallback, method)(url, **kwargs)

    def post(self, url, **kwargs):
        return self._send("post", url, **kwargs)

    def get(self, url, **kwargs):
        return self._send("get", url, **kwargs)


# ============ 凭证缓存（只存凭证与设备指纹，绝不存密码） ============

def read_token_cache() -> dict:
    if not TOKEN_CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
        return data.get("accounts", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_token_cache(account: str, entry: dict):
    """写入/更新指定账号的凭证缓存。entry 需含 token/refreshToken/deviceCode/clientCode。

    原子写：先落 .tmp 再 os.replace，写一半崩溃不会留下一份损坏缓存；
    权限收紧到 0600（token 是 30 天有效凭证）。
    """
    data = {"accounts": {}}
    if TOKEN_CACHE_FILE.exists():
        try:
            data = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {"accounts": {}}
    accounts = data.setdefault("accounts", {})
    entry["update_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    accounts[account] = entry
    tmp_file = TOKEN_CACHE_FILE.with_suffix(".json.tmp")
    tmp_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp_file, 0o600)
    except Exception:
        pass  # Windows 上 chmod 语义不同，青龙（Linux）下才真正生效
    os.replace(tmp_file, TOKEN_CACHE_FILE)


def cached_token_usable(entry: dict) -> bool:
    """缓存 token 是否可直接复用：设备指纹必须完整，优先 JWT exp（留 12h 余量），
    解不出按 14 天 TTL 兜底。"""
    token = entry.get("token") or ""
    if not token:
        return False
    # 缺设备指纹的缓存带空 X-Device-Code 请求必吃 403「非法的客户端」，
    # 直接判无效，走续期/重登链补齐
    if not entry.get("deviceCode") or not entry.get("clientCode"):
        return False
    exp = jwt_exp(token)
    if exp > 0:
        return time.time() < exp - 12 * 3600
    saved = entry.get("update_time") or ""
    try:
        saved_ts = datetime.strptime(saved, "%Y-%m-%d %H:%M:%S").timestamp()
        return time.time() - saved_ts < 14 * 24 * 3600
    except Exception:
        return False


# ============ 认证链 ============

def new_device_identity() -> tuple:
    """生成新设备指纹：deviceCode 仿 FingerprintJS visitorId（32 位十六进制），
    clientCode 为 UUIDv4（与站点前端 personaStore 的两种标识格式一致）。"""
    return uuid.uuid4().hex, str(uuid.uuid4())


def do_login(session, account: str, password: str, timeout: int,
             device_code: str = "", client_code: str = "") -> dict:
    """账密登录。成功返回缓存 entry，失败返回 {"error": ...}（含网络重试耗尽）。

    传入已有 device_code/client_code 时复用旧设备指纹：同一账号反复重登却换设备
    是典型的风控信号；只有缓存里没有指纹时才生成新的一对。
    """
    if not device_code or not client_code:
        device_code, client_code = new_device_identity()
    try:
        r = api_post(session, "/login",
                     {"account": account, "password": password, "platform": "web"},
                     device_code, client_code, timeout=timeout)
    except NetworkError as e:
        return {"error": str(e)}  # e 的 message 已含「网络请求失败：」前缀，别再叠加
    data = r["json"]
    if r["http_code"] == 200 and data.get("status") == "success" and (data.get("data") or {}).get("token"):
        d = data["data"]
        return {
            "token": d["token"],
            "refreshToken": d.get("refreshToken") or "",
            "deviceCode": device_code,
            "clientCode": client_code,
            "nickname": ((d.get("user") or {}).get("name") or ""),
        }
    msg = data.get("message") or data.get("statusMessage") or ""
    if r["http_code"] == 403 and r.get("is_json", True) and _is_banned_message(msg):
        return {"error": _banned_error_text(msg)}
    return {"error": f"登录失败 (HTTP {r['http_code']}): {msg or str(data)[:200]}"}


def do_refresh(session, entry: dict, timeout: int) -> dict:
    """用 refreshToken 静默续期。成功返回更新后的 entry，业务失败返回 None。

    网络重试耗尽的 NetworkError 上抛：同一 session 同一站点，网络不可达时
    重登也必然失败，让调用方快速失败而不是再白跑一轮登录重试。
    """
    refresh_token = entry.get("refreshToken") or ""
    device_code = entry.get("deviceCode") or ""
    client_code = entry.get("clientCode") or ""
    if not refresh_token or not device_code or not client_code:
        return None  # 指纹任一缺失都会带空头吃 403，直接短路走重登
    try:
        r = api_post(session, "/refreshToken", {"refreshToken": refresh_token},
                     device_code, client_code, timeout=timeout)
    except NetworkError:
        raise
    except Exception:
        return None
    data = r["json"]
    msg = data.get("message") or data.get("statusMessage") or ""
    if r["http_code"] == 403 and r.get("is_json", True) and _is_banned_message(msg):
        raise BannedAccountError(_banned_error_text(msg))
    if r["http_code"] == 200 and data.get("status") == "success" and (data.get("data") or {}).get("token"):
        d = data["data"]
        entry["token"] = d["token"]
        entry["refreshToken"] = d.get("refreshToken") or refresh_token
        return entry
    return None


def ensure_token(session, account: str, password: str, timeout: int) -> dict:
    """三级降级链：缓存 token → refreshToken 续期 → 重新账密登录。返回 {"token",...} 或 {"error"}。"""
    cache = read_token_cache()
    entry = cache.get(account) or {}
    if cached_token_usable(entry):
        return {**entry, "from": "cache"}

    # 缓存过期 → 先尝试 refreshToken 静默续期（不触碰登录流程，对风控友好）；
    # 网络不可达时直接快速失败，不再走重登白跑一轮重试
    if entry.get("refreshToken"):
        try:
            refreshed = do_refresh(session, entry, timeout)
        except (NetworkError, BannedAccountError) as e:
            return {"error": str(e)}
        if refreshed:
            refreshed.pop("from", None)
            write_token_cache(account, refreshed)
            return {**refreshed, "from": "refresh"}

    # 续期失败 / 无缓存 → 完整账密登录（带上缓存里的旧设备指纹，避免换设备）
    result = do_login(session, account, password, timeout,
                      device_code=entry.get("deviceCode") or "",
                      client_code=entry.get("clientCode") or "")
    if result.get("error"):
        return result
    write_token_cache(account, result)
    return {**result, "from": "login"}


# ============ 签到执行 ============

def run_one_task(session, account: str, password: str, timeout: int, debug: bool) -> dict:
    """单账号签到：取 token → userMission（401 续期/重登后仅重试一次）→ 解析结果。

    幂等判定为双门槛（HTTP 409 且命中关键词），关键词不做全局匹配：
    实测站点契约为 409+「用户今天已签到」，全局关键词匹配会在未来成功文案
    含「已签」字样时误判成已签、丢失余额等数据。
    """
    auth = ensure_token(session, account, password, timeout)
    if auth.get("error"):
        return {"success": False, "error": auth["error"]}
    if debug:
        print(f"           🔍 token 来源: {auth.get('from')}")

    def do_mission(token: str):
        return api_post(session, "/userMission", {},
                        auth.get("deviceCode") or "", auth.get("clientCode") or "",
                        token=token, timeout=timeout)

    try:
        result = do_mission(auth["token"])
    except NetworkError as e:
        return {"success": False, "error": str(e)}
    data = result["json"]

    # token 失效 → 走续期/重登链路后重试一次（防 401 死循环，只重试一次）
    # 注意：403 不进降级链——它通常是「非法的客户端」这类头校验拒绝，重登必然同样失败
    if result["http_code"] == 401:
        print("           🔄 登录态失效，尝试续期/重新登录...")
        try:
            refreshed = do_refresh(session, auth, timeout)
        except (NetworkError, BannedAccountError) as e:
            return {"success": False, "error": str(e)}
        if refreshed:
            refreshed.pop("from", None)
            write_token_cache(account, refreshed)
            auth = refreshed
        else:
            auth = do_login(session, account, password, timeout,
                            device_code=auth.get("deviceCode") or "",
                            client_code=auth.get("clientCode") or "")
            if auth.get("error"):
                return {"success": False, "error": "续期失败且重登失败: " + auth["error"]}
            write_token_cache(account, auth)
        try:
            result = do_mission(auth["token"])
        except NetworkError as e:
            return {"success": False, "error": str(e)}
        data = result["json"]

    http_code = result["http_code"]
    message = data.get("message") or data.get("statusMessage") or ""

    # 幂等双门槛：HTTP 409 且命中已签关键词（见函数 docstring）
    if http_code == 409 and _is_already_signed_in(message):
        return {"success": True, "message": f"今日已签到（{message}）"}

    if http_code == 200 and data.get("status") == "success":
        d = data.get("data") or {}
        balance = d.get("count")
        sign_days = d.get("sign_days")
        sign_count = d.get("sign_count")
        parts = []
        if sign_days is not None:
            parts.append(f"连续签到 {sign_days} 天")
        if sign_count is not None:
            parts.append(f"累计 {sign_count} 次")
        if balance is not None:
            parts.append(f"积分余额 {balance}")
        nickname = auth.get("nickname") or ""
        summary = "，".join(parts) if parts else ""
        who = f"（{nickname}）" if nickname else ""
        # 成功文案自带已签语义时（如「今日已签到，连续 3 天」）如实呈现，不冒充首次成功
        verdict = "今日已签到" if _is_already_signed_in(message) else "签到成功"
        return {"success": True, "message": verdict + who + ("：" + summary if summary else "")}

    if http_code == 403 and result.get("is_json", True) and _is_banned_message(message):
        return {"success": False, "error": _banned_error_text(message)}
    if http_code == 401:
        return {"success": False, "error": "未登录或登录已过期 (HTTP 401)"}
    if http_code >= 500:
        return {"success": False, "error": f"服务器内部错误 (HTTP {http_code})"}
    return {"success": False, "error": f"签到失败 (HTTP {http_code}): {message or str(data)[:200]}"}


# ============ 主流程 ============

def main():
    title = "维咔VikACG签到"
    notify_enabled = env_bool("VIKACG_NOTIFY", True)
    notify_only_fail = env_bool("VIKACG_NOTIFY_ONLY_FAIL", False)
    timeout = env_int("VIKACG_TIMEOUT", 30)
    debug = env_bool("VIKACG_DEBUG", False)

    proxy, proxy_source = resolve_proxy()

    print("=" * 60)
    print(f"🚀 {title}  开始执行  {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 60)
    print(f"🧩 请求栈: {request_stack_label()}")
    if proxy:
        print(f"🌐 主路由: 代理 {proxy} （来源: {proxy_source}），直连兜底")
    elif (os.getenv("VIKACG_PROXY") or "").strip().lower() in DIRECT_ALIASES:
        print("🌐 主路由: 直连（VIKACG_PROXY 显式强制，不配兜底代理）")
    else:
        print("🌐 主路由: 直连（约 50% 成功率，成片 SSLError 靠重试自愈）；"
              "配 HTTPS_PROXY 或 VIKACG_PROXY 可改走代理")

    accounts = parse_credentials(os.getenv("VIKACG_ACCOUNTS", ""))
    if not accounts:
        print("⚠️ 未配置任何账号，请设置 VIKACG_ACCOUNTS（格式：邮箱#密码，多账号 & 或换行分隔）")
        # 配置缺失按失败处理：退出码 1 + 推送提醒，避免青龙任务显示绿色"成功"掩盖问题
        msg = "⚠️ 维咔VikACG签到：未配置 VIKACG_ACCOUNTS，任务未执行"
        if notify_enabled:
            send_notify("❌ 维咔VikACG签到 未配置账号", msg)
        sys.exit(1)

    print(f"📋 共发现 {len(accounts)} 个账号\n")
    # 启动随机延迟：在真正发请求前打散固定时刻特征（账号校验通过后再等待）
    random_startup_delay()
    # 主路由优先、备用路由兜底；备用为空则不切换（如显式强制直连）
    fallback_proxy, fallback_desc = resolve_fallback_proxy(proxy)
    if proxy:
        primary_desc = f"代理 {proxy}"
    else:
        primary_desc = "直连"
    fallback = make_session(fallback_proxy) if fallback_proxy else None
    session = FailoverSession(make_session(proxy), fallback, primary_desc, fallback_desc)
    # 先访问首页建立浏览器会话（Cookie 落入同一 Session），再按拟人节奏进入签到；
    # 未显式指定站点时先试主站 .com，遇 CF 挑战自动切首选备胎 .work
    explicit_base = (os.getenv("VIKACG_BASE_URL") or "").strip()
    choose_base_url(session, timeout, explicit_base)
    print(f"🌐 当前站点: {BASE_URL}")
    pause_between_warmup_and_api()

    results, success_cnt = [], 0
    for idx, (account, password) in enumerate(accounts, 1):
        print(f"[{idx}/{len(accounts)}] 🔄 维咔VikACG [{mask(account)}] ...")
        t0 = time.time()
        try:
            result = run_one_task(session, account, password, timeout, debug)
        except Exception:
            traceback.print_exc()
            result = {"success": False, "error": "脚本异常（网络或依赖问题）"}
        cost = time.time() - t0

        if result.get("success"):
            success_cnt += 1
            print(f"           ✅ {result.get('message', '签到成功')} ({cost:.1f}s)")
        else:
            print(f"           ❌ {result.get('error', '未知错误')} ({cost:.1f}s)")
        results.append({"label": mask(account), **result})

        # 风控间隔：多账号别一把梭
        if idx < len(accounts):
            time.sleep(2)

    total = len(accounts)
    if success_cnt == total:
        notify_title = f"✅ {title} 全部成功（{success_cnt}/{total}）"
    elif success_cnt == 0:
        notify_title = f"❌ {title} 全部失败（0/{total}）"
    else:
        notify_title = f"⚠️ {title} 部分失败（{success_cnt}/{total}）"

    ok_lines = [f"- **[{r.get('label', '')}]** {r.get('message') or r.get('error', '')}"
                for r in results if r.get("success")]
    fail_lines = [f"- **[{r.get('label', '')}]** {r.get('message') or r.get('error', '')}"
                  for r in results if not r.get("success")]

    lines = [f"# {notify_title} - 执行报告", ""]
    lines.append(f"⏰ 执行时间: {datetime.now():%Y-%m-%d %H:%M:%S}")
    lines.append(f"📊 总计 {total} 个账号，✅ 成功 {success_cnt}，❌ 失败 {total - success_cnt}")
    lines.append("")
    if ok_lines:
        lines.append("## 成功")
        lines.extend(ok_lines)
        lines.append("")
    if fail_lines:
        lines.append("## 失败")
        lines.extend(fail_lines)
        lines.append("")
    report = "\n".join(lines).strip()
    print("\n" + report)

    if notify_enabled:
        if notify_only_fail and success_cnt == total:
            print("ℹ️ VIKACG_NOTIFY_ONLY_FAIL=true 且本次全部成功，跳过推送")
        else:
            send_notify(notify_title, report)
    else:
        print("ℹ️ VIKACG_NOTIFY=false，已禁用推送")

    # 全失败 exit(1)（青龙红色标记）；部分失败仍 exit(0)，详情看推送
    sys.exit(0 if success_cnt > 0 else 1)


if __name__ == "__main__":
    main()
