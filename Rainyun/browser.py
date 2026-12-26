"""Playwright 浏览器层：Xvfb 虚拟显示 + 有头 Chromium。

雨云签到提交强制走 Cap（cap.rainyun.cn）人机验证，服务端会校验 instrumentation
采集到的浏览器行为数据。实测结论：
- headless 浏览器会被 Cap 判为自动化（headless_token / SwiftShader / webdriver）
- Selenium 的合成点击无指针轨迹，行为分不足
- Playwright + Xvfb 有头 Chromium 可以正常通过
- 不要在 navigator 上定义任何自有属性：Cap 会扫描
  Object.getOwnPropertyNames(navigator)，命中 webdriver/languages/hardwareConcurrency
  等名字即判 automated_browser；window 上的 Playwright 标记（__pwInitScripts 等）同理
- 不要用 Playwright 的 locale 覆盖：它只作用于主框架，Worker 仍报系统默认语言，
  Cap 的 worker_mismatch（阻塞级）会因主页面与 Worker 语言不一致判自动化
- 不要用固定 viewport：Playwright 会把 window.screen 伪装成视口尺寸，Cap 的
  viewport_override（阻塞级）会判自动化；Xvfb 屏幕要略大于浏览器窗口

因此本模块统一负责浏览器生命周期，main.py 只依赖 page/context 对象。
"""
import atexit
import math
import os
import random
import re
import shutil
import subprocess
import time
from urllib.parse import unquote, urlsplit

from playwright.sync_api import sync_playwright

# Xvfb 虚拟显示器编号：避开常见的 :0（真实桌面）
XVFB_DISPLAY = ":99"
# 分辨率要比浏览器窗口（--window-size=1280,720）大：Cap 会检查
# innerHeight === screen.height 且 outerHeight > innerHeight（固定 viewport 的特征），
# 屏幕和视口一样高会被判自动化；1280x800 同时保持渲染开销可控
XVFB_SCREEN = "1280x800x24"

# 候选浏览器二进制：Playwright 自带 Chromium 优先，其次系统 Chrome
CHROMIUM_BINARY_CANDIDATES = [
    "/ql/data/.cache/ms-playwright",   # 青龙数据卷持久化（重建容器不丢）
    "/home/qinglong/.cache/ms-playwright",
    os.path.expanduser("~/.cache/ms-playwright"),
]
CHROME_BINARY_PATHS = [
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/google/chrome/chrome",
]

_xvfb_proc = None


def _detect_playwright_chromium() -> str:
    """在 Playwright 浏览器缓存目录里找最新版本的 chromium 可执行文件。

    目录形如 chromium-1248/chrome-linux64/chrome。必须按版本号数字排序而不是
    字符串排序：字典序下 "chromium-998" > "chromium-1248"，Playwright 升级后
    旧目录不删，会静默选到旧版浏览器。
    """
    candidates = []
    for base in CHROMIUM_BINARY_CANDIDATES:
        if not os.path.isdir(base):
            continue
        for entry in os.listdir(base):
            match = re.match(r"^chromium-(\d+)$", entry)
            if not match:
                continue
            for rel in ("chrome-linux64/chrome", "chrome-linux/chrome"):
                candidate = os.path.join(base, entry, rel)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    candidates.append((int(match.group(1)), candidate))
                    break
    if not candidates:
        return ""
    # 取版本号最大的
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _detect_chrome_binary() -> str:
    """探测可用的浏览器二进制：Playwright 自带优先，其次系统 Chrome。"""
    path = _detect_playwright_chromium()
    if path:
        return path
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for path in CHROME_BINARY_PATHS:
        if os.path.isfile(path):
            return path
    return ""


def _browser_major_version(binary: str) -> str:
    """取浏览器主版本号，用于构造一致的 UA。"""
    try:
        out = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=10
        ).stdout
        match = re.search(r"(\d+)\.", out)
        return match.group(1) if match else ""
    except Exception:
        return ""


def start_xvfb() -> None:
    """启动 Xvfb 虚拟显示器；已有 DISPLAY 或已在运行时跳过。

    有头浏览器需要显示器，容器里没有物理显示设备，必须用 Xvfb 提供虚拟屏。
    """
    global _xvfb_proc
    if os.getenv("DISPLAY"):
        return
    # 复用已在跑的实例，避免多账号重复启动
    try:
        result = subprocess.run(
            ["pgrep", "-f", f"Xvfb {XVFB_DISPLAY}"], capture_output=True, timeout=5
        )
        if result.returncode == 0:
            os.environ["DISPLAY"] = XVFB_DISPLAY
            return
    except Exception:
        pass

    _xvfb_proc = subprocess.Popen(
        ["Xvfb", XVFB_DISPLAY, "-screen", "0", XVFB_SCREEN, "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.environ["DISPLAY"] = XVFB_DISPLAY
    atexit.register(stop_xvfb)
    # 等 X socket 就绪，否则浏览器启动会报 "Missing X server"
    for _ in range(30):
        if os.path.exists(f"/tmp/.X11-unix/X{XVFB_DISPLAY.lstrip(':')}"):
            return
        time.sleep(0.2)


def stop_xvfb() -> None:
    """结束本进程启动的 Xvfb。"""
    global _xvfb_proc
    if _xvfb_proc is None:
        return
    try:
        _xvfb_proc.terminate()
        _xvfb_proc.wait(timeout=5)
    except Exception:
        pass
    _xvfb_proc = None


class BrowserSession:
    """一次浏览器会话：持有 playwright/browser/context/page，统一负责清理。"""

    def __init__(self, playwright, browser, context, page, binary):
        self.playwright = playwright
        self.browser = browser
        self.context = context
        self.page = page
        self.binary = binary

    def close(self) -> None:
        """按 page → context → browser → playwright 顺序释放。"""
        for closer in (
            lambda: self.context.close(),
            lambda: self.browser.close(),
            lambda: self.playwright.stop(),
        ):
            try:
                closer()
            except Exception:
                pass


def build_playwright_proxy(proxy_url: str):
    """把账号代理 URL 解析成 Playwright proxy 配置；空串返回 None。

    支持 http/https 代理（可带账号密码）。Chromium 不支持带账号密码的 SOCKS5
    （Playwright 会直接报 Browser does not support socks5 proxy authentication），
    因此 socks5 仅允许无认证；需要认证时请改用 HTTP 代理。
    """
    proxy_url = (proxy_url or "").strip()
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https", "socks5"):
        raise ValueError(
            f"不支持的代理协议: {scheme or '空'}（仅支持 http/https/socks5）"
        )
    try:
        port = parsed.port
    except ValueError:
        # 端口段解析失败时不要把原始 URL 片段带进异常（可能含未编码的密码）
        port = None
    if not parsed.hostname or not port:
        raise ValueError(
            "代理地址格式应为 协议://[账号:密码@]主机:端口（账号密码中的特殊字符需 URL 编码）"
        )
    host = parsed.hostname
    if ":" in host:  # IPv6 字面量需要方括号
        host = f"[{host}]"
    server = f"{scheme}://{host}:{port}"
    username = unquote(parsed.username) if parsed.username else ""
    password = unquote(parsed.password) if parsed.password else ""
    if scheme == "socks5" and (username or password):
        raise ValueError("Chromium 不支持带账号密码的 SOCKS5 代理，请改用 HTTP 代理")
    settings = {"server": server}
    if username or password:
        settings["username"] = username
        settings["password"] = password
    return settings


def init_browser(config: dict, proxy: str = "") -> BrowserSession:
    """启动有头 Chromium 并完成反检测注入。

    有头（headless=False）是刻意选择：Cap 会检测 headless 特征，无头浏览器
    即使 PoW 算对也会被 instrumentation 判为自动化。use_xvfb=False 仅供调试
    （无显示器时用 headless 能跑通页面流程，但过不了 Cap）。

    proxy 为该账号专用的出口代理 URL（空串=直连）。雨云同一出口 IP 每天只能
    领一次签到奖励，多账号场景需要给部分账号配置不同出口，否则后签的账号会
    被服务端以 30107「今天的签到奖励已经领取过了」拒绝。
    """
    proxy_settings = build_playwright_proxy(proxy)
    binary = config.get("chrome_binary_path") or _detect_chrome_binary()
    if not binary:
        raise RuntimeError(
            "未找到可用的 Chromium。请执行 playwright install chromium，"
            "或通过 RAINYUN_CONFIG.chrome_binary_path 指定路径"
        )

    use_xvfb = config.get("use_xvfb", True)
    headless = not use_xvfb
    if use_xvfb:
        start_xvfb()

    major = _browser_major_version(binary)
    # UA 只在与真实浏览器版本一致时才伪造；探测失败就留空让浏览器用自己的，
    # 否则 UA 声称的版本与内核不符，本身就是指纹矛盾信号
    user_agent = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        if major else None
    )

    launch_kwargs = {}
    if proxy_settings:
        # 通过 launch(proxy=...) 传入，Playwright 会自带代理认证处理并覆盖环境变量代理
        launch_kwargs["proxy"] = proxy_settings

    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.launch(
            headless=headless,
            executable_path=binary,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,720",
                "--lang=zh-CN",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
                # 降渲染开销：容器里 Cap 的 20 秒采集窗口很紧，省下的算力留给它
                "--disable-software-rasterizer",
                "--disable-features=Translate,BackForwardCache,AcceptCHFrame",
            ],
            **launch_kwargs,
        )
        # 不要设置 locale：Playwright 的 locale 覆盖只作用于主框架，Worker 仍报
        # 系统默认语言，Cap 的 worker_mismatch（阻塞级）会因此判 automated_browser。
        # 保持浏览器原生语言（en-US），主页面与 Worker 才能一致。
        # no_viewport=True：固定 viewport 会把 window.screen 也伪装成视口尺寸，
        # Cap 的 viewport_override（阻塞级）会因 innerHeight === screen.height
        # 且 outerHeight 更大而判自动化；改用真实窗口尺寸。
        context = browser.new_context(
            no_viewport=True,
            timezone_id="Asia/Shanghai",
            user_agent=user_agent,
        )
        # 刻意不注入任何 add_init_script：Cap 会扫描 navigator 的自有属性与
        # window 上的 Playwright 标记（__pwInitScripts 等），任何指纹补丁都会
        # 命中 automated_browser。webdriver 由启动参数
        # --disable-blink-features=AutomationControlled 处理，语言保持浏览器原生值。
        if config.get("use_stealth_js", False):
            # 仅供调试：stealth.min.js 的原型链改写同样会被 Cap 判为篡改
            stealth_path = config.get("stealth_js_path", "./stealth.min.js")
            script_dir = os.path.dirname(os.path.abspath(__file__))
            stealth_abs = os.path.abspath(os.path.join(script_dir, stealth_path))
            if os.path.isfile(stealth_abs):
                context.add_init_script(path=stealth_abs)

        page = context.new_page()
        return BrowserSession(playwright, browser, context, page, binary)
    except Exception:
        try:
            playwright.stop()
        except Exception:
            pass
        raise


# 最后一次发送给页面的指针坐标，用于让多次点击的轨迹保持连续
_pointer_pos = None


def _viewport_size(page):
    """取视口尺寸（no_viewport 模式下即窗口内容区）。"""
    try:
        size = page.evaluate("() => [window.innerWidth, window.innerHeight]")
        if isinstance(size, (list, tuple)) and len(size) == 2:
            return float(size[0]), float(size[1])
    except Exception:
        pass
    return 1280.0, 720.0


def _clamp(value, low, high):
    return max(low, min(high, value))


def _pick_far_point(target_x, target_y, vw, vh, min_dist, max_dist):
    """在视口内取一个距目标 min_dist~max_dist 的随机点，取不到返回 None。"""
    margin = 12.0
    for _ in range(16):
        angle = random.uniform(0, math.tau)
        dist = random.uniform(min_dist, max_dist)
        px = target_x + math.cos(angle) * dist
        py = target_y + math.sin(angle) * dist
        if margin <= px <= vw - margin and margin <= py <= vh - margin:
            return px, py
    return None


def _bezier_point(p0, p1, p2, p3, t):
    mt = 1 - t
    x = mt ** 3 * p0[0] + 3 * mt ** 2 * t * p1[0] + 3 * mt * t ** 2 * p2[0] + t ** 3 * p3[0]
    y = mt ** 3 * p0[1] + 3 * mt ** 2 * t * p1[1] + 3 * mt * t ** 2 * p2[1] + t ** 3 * p3[1]
    return x, y


def human_mouse_move(page, start, end):
    """沿弧形轨迹、缓入缓出地把指针从 start 移到 end。

    为什么不用 page.mouse.move(..., steps=N)：那是直线线性插值，且事件在
    极短时间内连续发出，Cap 的 behavior scoring 会把直线指针路径判成
    automated（阈值 0.75）。这里按约 12-18ms 的采样间隔逐点发送 pointermove，
    叠加贝塞尔弧度、缓入缓出速度曲线、法向微抖与接近目标时的轻微过冲回拉，
    让轨迹形状与事件节奏接近真实鼠标。
    """
    x0, y0 = start
    x1, y1 = end
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    if distance < 1:
        page.mouse.move(x1, y1)
        return

    # 真人移动速度约 550-1300 px/s；距离越远耗时越长，但封顶避免拖沓
    duration = _clamp(distance / random.uniform(550, 1300), 0.22, 1.15)
    steps = int(_clamp(duration / random.uniform(0.012, 0.018), 12, 95))

    # 垂直于移动方向的弧度：真人手腕/手臂轨迹不会是一条直线
    ux, uy = dx / distance, dy / distance
    nx, ny = -uy, ux
    bend = distance * random.uniform(0.06, 0.18) * random.choice((-1, 1))
    c1 = (x0 + dx * random.uniform(0.2, 0.35) + nx * bend * random.uniform(0.7, 1.0),
          y0 + dy * random.uniform(0.2, 0.35) + ny * bend * random.uniform(0.7, 1.0))
    c2 = (x0 + dx * random.uniform(0.65, 0.8) + nx * bend * random.uniform(0.4, 0.8),
          y0 + dy * random.uniform(0.65, 0.8) + ny * bend * random.uniform(0.4, 0.8))

    overshoot = random.uniform(1.5, 4.0)
    jitter_amp = _clamp(distance * 0.0035, 0.4, 1.6)
    phase = random.uniform(0, math.tau)
    step_delay = duration / steps

    for index in range(1, steps + 1):
        progress = index / steps
        eased = progress * progress * (3 - 2 * progress)  # smoothstep：缓入缓出
        x, y = _bezier_point((x0, y0), c1, c2, (x1, y1), eased)
        # 法向微抖：两端收敛、中段最明显，两个不同频率的正弦叠加避免机械周期感
        envelope = math.sin(eased * math.pi)
        wobble = envelope * jitter_amp * (
            math.sin(phase + index * 0.55) * 0.7
            + math.sin(phase * 1.7 + index * 1.9) * 0.3
        )
        x += nx * wobble
        y += ny * wobble
        # 过冲：最后 12% 路程沿移动方向略微越过目标，再回拉到位
        if progress > 0.88:
            over = math.sin((progress - 0.88) / 0.12 * math.pi) * overshoot
            x += ux * over
            y += uy * over
        page.mouse.move(x, y)
        time.sleep(step_delay * random.uniform(0.75, 1.25))

    # 停稳前的 1-2 次亚像素级微调，模拟手停在目标上
    for _ in range(random.randint(1, 2)):
        page.mouse.move(x1 + random.uniform(-1.0, 1.0), y1 + random.uniform(-1.0, 1.0))
        time.sleep(random.uniform(0.015, 0.04))
    page.mouse.move(x1, y1)


def human_like_click(page, locator, timeout: int = 15000) -> None:
    """带拟人指针轨迹的点击。

    Cap 的 behavior scoring 会分析指针如何到达 widget 以及点击节奏，直线、
    匀速、瞬间到位都会推高自动化分数。这里先滚到可见区，从视口内较远的
    位置（必要时先做一个无目的游走）沿弧形轨迹移入，停顿后用带按压时长
    的真实鼠标事件点击。
    """
    global _pointer_pos
    locator.scroll_into_view_if_needed(timeout=timeout)
    page.wait_for_timeout(random.randint(120, 300))

    box = locator.bounding_box()
    if not box:
        # 拿不到尺寸说明元素不可见，退回常规点击让 Playwright 自己处理
        locator.click(timeout=timeout)
        return

    target_x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
    target_y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
    vw, vh = _viewport_size(page)

    if _pointer_pos is None:
        _pointer_pos = (random.uniform(vw * 0.3, vw * 0.7), random.uniform(vh * 0.3, vh * 0.7))
    current = _pointer_pos

    # 离目标太近或大多数时候先做一次随机游走，制造一段自然接近轨迹
    if math.hypot(target_x - current[0], target_y - current[1]) < 180 or random.random() < 0.75:
        waypoint = _pick_far_point(target_x, target_y, vw, vh, 200, 460)
        if waypoint:
            human_mouse_move(page, current, waypoint)
            time.sleep(random.uniform(0.08, 0.28))
            current = waypoint

    human_mouse_move(page, current, (target_x, target_y))
    _pointer_pos = (target_x, target_y)

    # 落点后停顿再按下；按下与抬起之间留真人常见的 55-125ms
    time.sleep(random.uniform(0.08, 0.22))
    page.mouse.down()
    time.sleep(random.uniform(0.055, 0.125))
    page.mouse.up()


def attach_console_logger(page, sink: list) -> None:
    """把浏览器 console 与 pageerror 收集到 sink，供失败时诊断。

    必须在 page.goto 之前调用，否则会丢掉页面加载早期的日志。
    """
    def on_console(msg):
        try:
            sink.append(f"[{msg.type}] {msg.text[:300]}")
        except Exception:
            pass

    def on_error(err):
        sink.append(f"[pageerror] {str(err)[:300]}")

    page.on("console", on_console)
    page.on("pageerror", on_error)


def attach_network_logger(page, sink: list) -> None:
    """记录 4xx/5xx 与失败请求，用于定位接口级拒绝。

    Cap 的 /redeem 被拒时，响应体会给出 blockedBy 等判定细节；这是区分
    「浏览器自检没过」与「服务端判定环境异常」的唯一直接证据，单独抓下来。
    """
    def on_response(resp):
        try:
            if resp.status >= 400:
                line = f"{resp.status} {resp.request.method} {resp.url[:160]}"
                if "cap.rainyun.cn" in resp.url and "/redeem" in resp.url:
                    try:
                        line += f" body={resp.text()[:800]}"
                    except Exception:
                        line += " body=<读取失败>"
                sink.append(line)
        except Exception:
            pass

    def on_failed(req):
        try:
            sink.append(f"FAILED {req.method} {req.url[:160]} {req.failure}")
        except Exception:
            pass

    page.on("response", on_response)
    page.on("requestfailed", on_failed)
