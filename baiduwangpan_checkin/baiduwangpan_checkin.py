#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
cron: 0 9 * * *
new Env('百度网盘签到')
"""

import hashlib
import json
import os
import random
import sys
import time
from datetime import datetime
from urllib.parse import urlencode

try:
    import requests
except ImportError:  # 青龙缺依赖时给出可执行的修复提示，而不是抛一堆栈
    print("❌ 缺少 requests 依赖，请在青龙「依赖管理」里安装：pip3 install requests")
    sys.exit(1)

# ---------------- 统一通知模块加载 ----------------
# ---------------- 统一通知模块加载 ----------------
def load_notify():
    """青龙的 notify.py 在 scripts 根目录，脚本在子目录里时不在 sys.path 上。

    所以先试原样导入，失败了再把脚本目录、父目录、青龙默认目录逐个补进
    sys.path 重试——不写死单一路径，本机/容器/自定义目录都能用。
    """
    script_path = os.path.abspath(__file__)
    candidates = [
        os.path.dirname(script_path),
        os.path.dirname(os.path.dirname(script_path)),
        "/ql/data/scripts",
        "/ql/scripts",
    ]
    for path in candidates:
        if not os.path.isdir(path):
            continue
        if path not in sys.path:
            sys.path.insert(0, path)
        try:
            from notify import send as notify_func

            return notify_func
        except Exception:
            continue
    return None


send = load_notify()
hadsend = send is not None
if hadsend:
    print("✅ 已加载notify.py通知模块")
else:
    print("⚠️  未加载通知模块，通知只写日志")


# ============================================================ 常量

BASE = "https://pan.baidu.com"
REFERER = "https://pan.baidu.com/wap/svip/growth/task"

# 成长值接口按移动端走，PC 版 UA 拿不到移动端任务
DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 11; Pixel 5) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/90.0.4430.91 Mobile Safari/537.36"
)

# --- A. 网页端会员成长值体系
API_LOGIN = "/api/loginstatus?app_id=250528&web=5&clienttype=1&channel=chunlei"
API_GROWTH = "/rest/2.0/membership/user?app_id=250528&web=5&method=query"
# 成长值明细（limit 上限实测 50，超过返回 HTTP 400）
API_GROWTH_LIST = "/rest/2.0/membership/level?app_id=250528&web=5&method=list"
API_SIGNIN = "/rest/2.0/membership/level?app_id=250528&web=5&method=signin"
API_QUESTION = "/act/v2/membergrowv2/getdailyquestion?app_id=250528&web=5"
API_ANSWER = (
    "/act/v2/membergrowv2/answerquestion?app_id=250528&web=5"
    "&ask_id={ask_id}&answer={answer}"
)

# --- B. App 端金币任务中心体系
API_APP_SIGNINLIST = "/coins/taskcenter/signinlist"
API_APP_TASKLIST = "/coins/taskcenter/tasklist"
API_APP_SIGNIN = "/coins/taskcenter/signin"
API_APP_AWARD = "/coins/taskcenter/signinaward"

# --- C/D/E. 任务中心与积分中心
API_TASK_LIST = "/api/taskscore/tasklist"
API_TASK_SAVE = "/api/taskscore/tasksave"
API_POINTS_TASK_LIST = "/coins/center/tasklist"
API_POINTS_BALANCE = "/coins/points/balance"

# --- App 任务系统（taskSystem 页）：/coins/taskcenter/tasklistnsr
API_APP_TASKLIST_NSR = "/coins/taskcenter/tasklistnsr"
# 带 badge 分类才与 App 任务系统页一致；7 个分类缺一不可
APP_NSR_TASK_FROM = (
    "task_sys_beginner task_sys_growth task_sys_daily task_sys_space "
    "task_sys_badge task_sys_ai task_sys_function"
)
# App 端 tasksave 校验 clienttype/version/channel/devuid，缺了会报 40002
APP_TASK_CLIENTTYPE = "1"
APP_TASK_VERSION = "13.37.9"
APP_TASK_CHANNEL = "vivo"
# 不自动做：购买会员(114)、邀请新用户(123)；徽章任务(171/172)无金币奖励会自动跳过
APP_TASK_SKIP_TYPES = {114, 123}

# App 任务列表用的分类（沿用 cf-netdisk-signin 实测通过的 6 个）
APP_TASK_FROM = (
    "task_sys_beginner task_sys_daily task_sys_space "
    "task_sys_ai task_sys_function task_sys_growth"
)
# 网页任务中心多一个 badge 分类
TASK_CENTER_FROM = (
    "task_sys_beginner task_sys_daily task_sys_space task_sys_badge "
    "task_sys_ai task_sys_function task_sys_growth"
)
GROWTH_TASK_FROM = "task_sys_task_growth"
MAKEUP_TASK_FROM = "egg_checkin_makeup_task"
# 补签广告的本地硬上限：服务端 count_max 理论上可控，不能让它决定循环次数
MAX_MAKEUP_STEPS = 60

# tasksave 的请求签名盐；百度改算法时本模块会整体失效，不影响签到主流程
TASK_SIGN_SALT = "ae82c240578eb391de93c2f4c3dfc3ba"

TASK_TYPE_DAILY_QUESTION = 169
TASK_TYPE_AD = 70
TASK_TYPE_APP_SIGNIN = 166
TASK_TYPE_PROGRESS = 141

TASK_STATUS_DONE = 1   # 已完成
TASK_STATUS_WAIT = 6   # 待领奖

# 只执行已验证可自动完成的类型，其余（需真实打开 App/付费/群共享）跳过并记录
GROWTH_TASK_TYPES = {13, 70}
TASK_CENTER_TASK_TYPES = {13, 70, 91, 141, 158}
POINTS_TASK_TYPES = {13, 70, 93, 158}

POINTS_BALANCE_PTYPE = 8      # 积分中心余额
TASKCENTER_BALANCE_PTYPE = 10  # 任务中心余额

CODE_OK = 0
CODE_REPEAT_SIGNIN = 421001    # 今日已签到
CODE_INVALID_BDUSS = -6        # cookie 失效
CODE_TASK_LIST_FAIL = 35101    # 任务列表暂时获取失败（偶发/短时风控）
# 任务列表 GET 的 35101 重试间隔：共 3 次尝试，两次重试间隔 30s、60s
TASK_LIST_RETRY_DELAYS = (30, 60)

REPEAT_WORDS = ("repeat", "already", "not allow", "已签", "重复")

LOG_PREFIX = "  "


# ============================================================ 异常

class BaiduError(Exception):
    """业务层失败：响应码不符合预期、字段缺失、状态无法确认。"""

    def __init__(self, message, codes=None):
        super(BaiduError, self).__init__(message)
        # 业务码列表：调用方据此区分可重试的短时失败（如 35101）
        self.codes = list(codes or [])


class BaiduHTTPError(BaiduError):
    """HTTP 层失败：非 200，或重定向被拒绝跟随。"""

    def __init__(self, status, detail=""):
        self.status = status
        text = "百度接口 HTTP %s" % status
        if detail:
            text += "：%s" % detail
        super(BaiduHTTPError, self).__init__(text)


# ============================================================ 配置

def env_bool(name, default=True):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("false", "0", "no", "off")


def env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        print("⚠️  %s=%r 不是整数，改用默认值 %s" % (name, raw, default))
        return default


def load_config():
    """从环境变量读取全部配置；青龙只需配 BAIDU_COOKIE 一项即可跑。"""
    timeout = env_int("BAIDU_TIMEOUT", 15)
    if timeout < 5 or timeout > 120:
        print("⚠️  BAIDU_TIMEOUT 超出 5-120，改用 15")
        timeout = 15
    return {
        "cookie": (os.environ.get("BAIDU_COOKIE") or "").strip(),
        "cuid": (os.environ.get("BAIDU_CUID") or "").strip(),
        "timeout": timeout,
        "ua": (os.environ.get("BAIDU_UA") or "").strip() or DEFAULT_UA,
        "privacy": env_bool("PRIVACY_MODE", True),
        "random_signin": env_bool("RANDOM_SIGNIN", True),
        "max_delay": max(0, env_int("MAX_RANDOM_DELAY", 3600)),
        # 青龙「运行」按钮不转发命令行参数，所以诊断开关也支持环境变量
        "try_type": (os.environ.get("BAIDU_TRY_TYPE") or "").strip(),
        "try_source": (os.environ.get("BAIDU_TRY_SOURCE") or "").strip(),
        "app_version": (os.environ.get("BAIDU_APP_VERSION") or "").strip()
        or APP_TASK_VERSION,
        "app_channel": (os.environ.get("BAIDU_APP_CHANNEL") or "").strip()
        or APP_TASK_CHANNEL,
        "modules": {
            "pc": env_bool("BAIDU_ENABLE_PC", True),
            "question": env_bool("BAIDU_ENABLE_QUESTION", True),
            "app": env_bool("BAIDU_ENABLE_APP", True),
            "awards": env_bool("BAIDU_ENABLE_AWARDS", True),
            "ads": env_bool("BAIDU_ENABLE_ADS", True),
            "taskcenter": env_bool("BAIDU_ENABLE_TASKCENTER", True),
            "points": env_bool("BAIDU_ENABLE_POINTS", True),
            # 兼容旧变量 BAIDU_ENABLE_ACT；新变量未设时默认开启
            "app_tasks": env_bool(
                "BAIDU_ENABLE_APP_TASKS",
                env_bool("BAIDU_ENABLE_ACT", True),
            ),
            "makeup": env_bool("BAIDU_ENABLE_MAKEUP", True),
        },
    }


def cookie_field(cookie, name):
    """从整条 cookie 里取指定字段，取不到返回空串。"""
    for part in (cookie or "").split(";"):
        part = part.strip()
        if part.startswith(name + "="):
            return part[len(name) + 1:]
    return ""


def resolve_cuid(config, cookie):
    """设备号：环境变量 > cookie 的 BAIDUCUID > 按账号持久化的随机值。

    每个账号按 cookie 摘要分文件，避免多账号共用同一个设备号导致任务状态串味。
    """
    if config["cuid"]:
        return config["cuid"]
    from_cookie = cookie_field(cookie, "BAIDUCUID")
    if from_cookie:
        return from_cookie
    digest = hashlib.md5(cookie.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), ".cuid-" + digest
    )
    try:
        with open(path, "r", encoding="utf-8") as handle:
            saved = handle.read().strip()
        if saved:
            return saved
    except OSError:
        pass
    generated = hashlib.md5(os.urandom(16)).hexdigest()
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(generated)
    except OSError as error:
        # 只读目录下每次都会换设备号，至少要让人知道，别默默漂移
        print("⚠️  无法写入设备号缓存 %s（%s），本次使用临时设备号" % (path, error))
    return generated


# ============================================================ 工具

def as_int(value):
    """宽容转 int：None、空串、非法字符串都归 0。"""
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def business_codes(data):
    """取出响应里所有业务码字段。

    百度不同接口分别用 errno / error_code，个别响应会同时给两个且可能冲突，
    两个参考实现的优先级还相反。这里保守处理：返回全部码 + 是否存在非法类型，
    由调用方要求「所有码都必须通过」。

    值为 null 视为「字段不存在」——cf 的 `errno ?? error_code` 也是这个语义，
    只有字符串、布尔这类明确的类型错误才判格式异常。
    """
    codes = []
    invalid = False
    for key in ("errno", "error_code"):
        if key not in data:
            continue
        value = data.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            invalid = True
            continue
        codes.append(value)
    return codes, invalid


def as_dict(value):
    """嵌套字段可能是 list/str/null，统一收敛成 dict，避免 AttributeError 逸出。"""
    return value if isinstance(value, dict) else {}


def error_text(error):
    """异常转一行文本；BaiduError 已经是可读中文，其它补上类型名。"""
    if isinstance(error, BaiduError):
        return str(error)
    return "%s: %s" % (type(error).__name__, error)


def brief_msg(data):
    """从响应里挑一条可读消息，用于报错；绝不回显 cookie。"""
    for key in ("show_msg", "error_msg", "error", "msg"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    return ""


def task_id_of(task):
    return str(task.get("task_id_str") or task.get("task_id") or "")


def task_status(task):
    return as_int(task.get("task_status"))


def device_params(cuid):
    """积分/任务中心接口要求的设备参数。"""
    return {
        "rand": str(random.randint(10 ** 9, 10 ** 10 - 1)),
        "time": str(int(time.time() * 1000)),
        "cuid": cuid,
        "devuid": cuid,
    }


def task_sign_params(task, uk):
    """tasksave 的签名参数，token 与网页端 taskSystem 算法一致。"""
    task_id = task_id_of(task)
    task_from = str(task.get("task_from") or "")
    if not task_id or not task_from or not uk:
        raise BaiduError("任务完成参数不完整（task_id/task_from/uk）")
    rand = str(random.randint(10 ** 9, 10 ** 10 - 1))
    stamp = str(int(time.time() * 1000))
    token = hashlib.md5(
        ("%s_%s_%s_%s_%s" % (task_id, uk, rand, stamp, TASK_SIGN_SALT)).encode("utf-8")
    ).hexdigest()
    return {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
        "uk": uk,
        "task_id": task_id,
        "task_from": task_from,
        "rand": rand,
        "time": stamp,
        "devuid": rand,
        "token": token,
    }


def mask_name(name, enabled):
    if not enabled or not name:
        return name or "未知用户"
    if len(name) > 2:
        return name[0] + "***" + name[-1]
    return "***"


def sleep_between(low, high):
    time.sleep(random.uniform(low, high))


# ============================================================ HTTP 层

def http_json(session, path, params=None, timeout=15, retries=3, referer=None):
    """发 GET 并解析 JSON。

    三处刻意的设计：
    1. allow_redirects=False —— cookie 失效时百度会 302 到登录页，跟过去会拿到
       200 的 HTML，被误当成成功。
    2. 只有网络异常才重试；HTTP 4xx/5xx 直接抛，避免对风控做无意义重试。
    3. 非 200 时尽量把响应体里的业务消息带出来，方便定位是鉴权还是风控。
    """
    url = BASE + path
    if params:
        sep = "&" if "?" in path else "?"
        # urlencode 把空格编成 '+'，与网页端/App 端的实际请求保持一致
        url += sep + urlencode(params)
    last_error = None
    safe_path = path.split("?")[0]
    for attempt in range(retries):
        try:
            response = session.get(
                url, timeout=timeout, allow_redirects=False,
                headers={"Referer": referer} if referer else None,
            )
        except requests.RequestException as error:
            # 只留异常类型和接口路径：requests 的异常原文会带含 uk/token 的完整 URL
            last_error = "%s @ %s" % (type(error).__name__, safe_path)
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1) + random.random())
            continue
        if response.status_code != 200:
            raise BaiduHTTPError(response.status_code, _body_hint(response))
        try:
            data = response.json()
        except ValueError:
            raise BaiduError("百度返回的不是 JSON（可能是登录页或风控页）")
        if not isinstance(data, dict):
            raise BaiduError("百度返回的 JSON 结构异常（不是对象）")
        return data
    raise BaiduError("网络请求失败（%s）" % last_error)


def _body_hint(response):
    """从错误响应体里捞业务消息；捞不到就不带，避免把整页 HTML 塞进日志。"""
    try:
        data = response.json()
    except ValueError:
        return ""
    if isinstance(data, dict):
        return brief_msg(data)
    return ""


class BaiduClient(object):
    def __init__(self, cookie, cuid, timeout=15, ua=None):
        self.cuid = cuid
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": ua or DEFAULT_UA,
            "Cookie": cookie,
            "Referer": REFERER,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "X-Requested-With": "XMLHttpRequest",
            "Connection": "keep-alive",
        })

    def raw(self, path, params=None, referer=None):
        """不做业务码校验，给 --probe 用。"""
        return http_json(self.session, path, params, self.timeout, referer=referer)

    def call(self, path, params=None, allowed=(CODE_OK,), referer=None):
        data = self.raw(path, params, referer=referer)
        codes, invalid = business_codes(data)
        if invalid or not codes:
            raise BaiduError("百度响应缺少业务状态码或格式异常")
        bad = [code for code in codes if code not in allowed]
        if bad:
            if CODE_INVALID_BDUSS in codes:
                raise BaiduError("cookie 已失效（BDUSS 无效），请重新导出")
            hint = brief_msg(data)
            raise BaiduError(
                "百度业务失败（%s）%s" % (bad[0], "：" + hint if hint else ""),
                codes=bad,
            )
        return data


def call_task_list(client, path, params=None, allowed=(CODE_OK,)):
    """任务列表类 GET：遇到 35101 按间隔重试，仍失败则把错误抛给调用方。"""
    for attempt in range(len(TASK_LIST_RETRY_DELAYS) + 1):
        try:
            return client.call(path, params, allowed=allowed)
        except BaiduError as error:
            if CODE_TASK_LIST_FAIL not in getattr(error, "codes", []):
                raise
            if attempt >= len(TASK_LIST_RETRY_DELAYS):
                raise
            time.sleep(TASK_LIST_RETRY_DELAYS[attempt])


# ============================================================ 成长值测量

class GrowthMeter(object):
    """按步测量成长值。

    只用于如实展示：签到本身可能 +0，所以 delta 不能当成功判据。
    缓存上一次的读数，N 个步骤只花 N+1 次请求。
    """

    def __init__(self, client):
        self.client = client
        self._cached = None

    def seed(self, value):
        """复用别处已经查到的成长值，避免同一接口连查两次。"""
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            self._cached = value

    def value(self):
        if self._cached is None:
            self._cached = self._read()
        return self._cached

    def _read(self):
        data = self.client.call(API_GROWTH)
        info = as_dict(data.get("level_info"))
        value = info.get("current_value")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise BaiduError("成长值响应缺少有效数值")
        return value

    def step(self, action):
        """执行 action 并返回 {state, before, after, delta, message, warnings}。

        测量失败绝不能挡住操作，也不参与成败判定：签到本身不依赖成长值读数，
        读不到就只记一条 warning。action 抛错后仍会回读余额——请求可能已经
        到达服务端。
        """
        warnings = []
        message = ""
        before = None
        try:
            before = self.value()
        except Exception as error:
            warnings.append("成长值读取失败：%s" % error_text(error))

        state = None
        try:
            state = action()
        except Exception as error:
            message = error_text(error)

        self._cached = None
        after = None
        try:
            after = self.value()
        except Exception as error:
            warnings.append("成长值回读失败：%s" % error_text(error))
        delta = (after - before) if (after is not None and before is not None) else None
        return {
            "state": state,
            "before": before,
            "after": after,
            "delta": delta,
            "message": message,
            "warnings": warnings,
        }


def daily_growth_entries(client):
    """读最近成长值明细，返回 (当天的每日成长值, 最近一条历史每日成长值)。

    明细按时间倒序；「会员成长体系会员每日成长」每天一条，timestr 固定为当天
    01:00:00。当天记录尚未插入时第一个返回值为 0，调用方按历史值预估。
    """
    data = client.call(API_GROWTH_LIST, {"start": 0, "limit": 50})
    records = data.get("level_list_infos")
    if not isinstance(records, list):
        return 0, 0
    today = datetime.now().strftime("%Y-%m-%d")
    today_value = 0
    previous_value = 0
    for item in records:
        if not isinstance(item, dict):
            continue
        if as_int(item.get("type")) != 1:
            continue
        if "每日成长" not in str(item.get("title") or ""):
            continue
        value = as_int(item.get("value"))
        if value <= 0:
            continue
        if str(item.get("timestr") or "").startswith(today):
            if not today_value:
                today_value = value
        elif not previous_value:
            previous_value = value
    return today_value, previous_value


def settle_growth(client, fallback):
    """用最新 level_info 核对本轮成长值，返回 (成长值, 补计值, 来源)。

    每日成长入账延迟有两种表现：
    1. 当天明细已记账、current_value 还没加上：current_value 低于 history_value，
       按当天明细的每日成长补上差额（来源 ledger）；
    2. 当天明细整条还没插入（更晚才和 current_value 一起入账）：此时
       current_value 与 history_value 保持正常差值，只能看当天有没有每日成长
       记录；缺失且会员仍有效时，按前一日每日成长记录预估今天会入账的值
       （来源 estimate）。
    新读数无效时沿用 fallback。
    """
    data = client.call(API_GROWTH)
    info = as_dict(data.get("level_info"))
    current = info.get("current_value")
    if isinstance(current, bool) or not isinstance(current, int) or current < 0:
        return fallback, 0, ""
    history = info.get("history_value")
    today_value, previous_value = daily_growth_entries(client)
    pending = 0
    source = ""
    if today_value:
        if (isinstance(history, int) and not isinstance(history, bool)
                and current < history):
            pending = today_value
            source = "ledger"
    elif previous_value > 0:
        product = (as_dict(data.get("current_product_v2"))
                   or as_dict(data.get("current_product")))
        if product.get("product_type"):
            pending = previous_value
            source = "estimate"
    return current + pending, pending, source


def growth_pending_note(report):
    """延迟入账补计的说明文案；没有补计时返回空串。"""
    pending = report.get("growth_pending")
    if not pending:
        return ""
    if report.get("growth_pending_source") == "estimate":
        return "含每日成长 +%d 延迟入账，按前一日明细预估补计" % pending
    return "含每日成长 +%d 延迟入账，已按当天明细补计" % pending


# ============================================================ A. 网页端

def get_login_info(client):
    data = client.call(API_LOGIN)
    info = as_dict(data.get("login_info"))
    if not info.get("uk"):
        raise BaiduError("cookie 已失效或未登录，请重新导出 pan.baidu.com 的 cookie")
    return info


def get_level(client):
    data = client.call(API_GROWTH)
    info = as_dict(data.get("level_info"))
    product = as_dict(data.get("current_product_v2"))
    return {
        "level": info.get("current_level"),
        "value": info.get("current_value"),
        "product": product.get("product_type") or "",
    }


def signin_pc(client):
    """网页端会员成长值签到。

    百度可能同时返回 errno=0 与 error_code=421001，所以两个字段都要看；
    421001 必须同时确认消息语义，语义不明宁可报错也不当成已签。
    """
    data = client.call(API_SIGNIN, allowed=(CODE_OK, CODE_REPEAT_SIGNIN))
    if CODE_REPEAT_SIGNIN in (data.get("errno"), data.get("error_code")):
        hint = brief_msg(data).lower()
        if not any(word in hint for word in REPEAT_WORDS):
            raise BaiduError("PC 重复签到状态无法确认：%s" % (hint or "无消息"))
        return "already_signed"
    return "signed"


def answer_question(client):
    """每日一题；答题后任务可能停在 WAIT，需要补一次领奖。"""
    data = client.call(API_QUESTION)
    payload = as_dict(data.get("data"))
    if payload.get("answer_status") == 1:
        return {"state": "already_answered", "score": 0, "question": ""}
    ask_id = payload.get("ask_id")
    answer = payload.get("answer")
    if ask_id is None or answer is None:
        raise BaiduError("没有拿到题目")
    result = client.call(API_ANSWER.format(ask_id=ask_id, answer=answer))
    score = as_int(as_dict(result.get("data")).get("score"))
    return {
        "state": "answered",
        "score": score,
        "question": payload.get("question") or "",
    }


def get_growth_tasks(client):
    """成长值页的每日任务列表（只取 task_sys_task_growth）。"""
    data = call_task_list(client, API_TASK_LIST, {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
        "task_from": GROWTH_TASK_FROM,
    })
    items = as_dict(data.get("result")).get("list") or []
    return [item for item in items if isinstance(item, dict)]


# ============================================================ B. App 端

def app_signin_state(client):
    data = call_task_list(client, API_APP_SIGNINLIST, {"cuid": client.cuid})
    return as_dict(data.get("data"))


def signin_app(client):
    """App 金币任务中心签到：先查状态，签完再复核一次。

    任务列表短时失败（35101）重试后仍不恢复时按接口不可用处理，
    不把偶发服务端问题算成账号异常。
    """
    try:
        return _signin_app(client)
    except BaiduError as error:
        if CODE_TASK_LIST_FAIL in getattr(error, "codes", []):
            return "unavailable"
        raise


def _signin_app(client):
    state = app_signin_state(client)
    signed = state.get("signed_today")
    if signed == 1:
        return "already_signed"
    if signed != 0:
        raise BaiduError("App 签到状态无法确认（signed_today=%r）" % (signed,))

    data = call_task_list(client, API_APP_TASKLIST, {
        "cuid": client.cuid,
        "task_from": APP_TASK_FROM,
    })
    items = as_dict(data.get("result")).get("list") or []
    task = next(
        (item for item in items
         if isinstance(item, dict)
         and as_int(item.get("task_type")) == TASK_TYPE_APP_SIGNIN),
        None,
    )
    if not task:
        raise BaiduError("未找到 App 签到任务（task_type=166）")

    # 任务 ID 两种形态都可能出现，有则都带上；至少要有一个才发请求
    params = {"cuid": client.cuid}
    for key in ("task_id", "task_id_str"):
        value = task.get(key)
        if value is not None and value != "":
            params[key] = value
    task_from = task.get("task_from")
    if task_from is None or task_from == "":
        raise BaiduError("App 签到任务缺少字段 task_from")
    if "task_id" not in params and "task_id_str" not in params:
        raise BaiduError("App 签到任务缺少任务 ID")
    params["task_from"] = task_from
    resp = client.call(
        API_APP_SIGNIN, params, allowed=(CODE_OK, CODE_REPEAT_SIGNIN)
    )

    if app_signin_state(client).get("signed_today") != 1:
        raise BaiduError("App 签到请求成功，但签到状态未确认")
    # 服务端回「已签到」码时按已签处理，避免把重复签到报成异常
    codes, _ = business_codes(resp)
    return "already_signed" if CODE_REPEAT_SIGNIN in codes else "signed"


def award_state(client):
    """累计签到奖励档位；档位全部来自服务端，不写死 7/15/30。"""
    state = app_signin_state(client)
    days = state.get("signin_days")
    rewards = state.get("reward_list")
    if isinstance(days, bool) or not isinstance(days, int):
        raise BaiduError("累计奖励状态缺少 signin_days")
    if not isinstance(rewards, list):
        raise BaiduError("累计奖励状态缺少 reward_list")

    tiers = []
    for item in rewards:
        if not isinstance(item, dict):
            raise BaiduError("累计奖励档位格式错误")
        day = item.get("day")
        received = item.get("received")
        prize = item.get("prize")
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise BaiduError("累计奖励档位 day 格式错误")
        if isinstance(received, bool) or not isinstance(received, int) or received < 0:
            raise BaiduError("累计奖励档位 received 格式错误")
        if not isinstance(prize, list) or not prize:
            raise BaiduError("累计奖励档位 prize 格式错误")
        tiers.append({"day": day, "received": received, "count": len(prize)})
    tiers.sort(key=lambda item: item["day"])

    claimable = [
        tier for tier in tiers
        if days >= tier["day"] and tier["received"] < tier["count"]
    ]
    return {
        "signin_days": days,
        "signed_today": state.get("signed_today"),
        "tiers": tiers,
        "claimable": claimable,
    }


def claim_awards(client, report):
    """逐档领取累计奖励。

    真实响应里每档 prize 是一个数组（实测 2 项），received 上限等于数组长度，
    说明服务端可能一次只发一个奖品。所以按「received 在推进就继续领」循环：
    领一次不动就立刻停手报错，既不会漏领，也不会重复领同一份。
    单档失败不影响后续档位。
    """
    state = award_state(client)
    report["signin_days"] = state["signin_days"]
    if not state["claimable"]:
        return "no_award_due"

    claimed = []
    for tier in state["claimable"]:
        day = tier["day"]
        progress = None
        issued = 0
        try:
            # 上限 = 奖品数 + 2，防止服务端计数异常导致无限领取
            for _ in range(tier["count"] + 2):
                latest = award_state(client)
                matched = next(
                    (t for t in latest["tiers"] if t["day"] == day), None
                )
                if not matched:
                    raise BaiduError("累计 %s 天档位消失" % day)
                if matched["received"] >= matched["count"]:
                    break
                if progress is not None and matched["received"] <= progress:
                    raise BaiduError(
                        "累计 %s 天奖励领取后未推进（%s/%s）"
                        % (day, matched["received"], matched["count"])
                    )
                progress = matched["received"]
                client.call(API_APP_AWARD, {"cuid": client.cuid, "day": day})
                issued += 1
                sleep_between(0.4, 0.9)
            after = award_state(client)
            matched = next(
                (t for t in after["tiers"] if t["day"] == day), None
            )
            if not matched or matched["received"] < matched["count"]:
                raise BaiduError("累计 %s 天奖励未确认全部领取" % day)
            if issued:
                claimed.append(day)
        except BaiduError as error:
            report["errors"].append("累计 %s 天奖励：%s" % (day, error))

    report["signin_days"] = award_state(client)["signin_days"]
    if claimed:
        return "claimed:" + ",".join(str(day) for day in claimed)
    # 全部档位在复核时已被领完（并发或上一轮已领）不算失败
    return "award_failed" if report["errors"] else "no_award_due"


# ============================================================ 任务完成

def complete_task(client, uk, task, action=""):
    params = task_sign_params(task, uk)
    if action:
        params["action"] = action
    return client.call(API_TASK_SAVE, params)


def finish_task(client, uk, task):
    """把单个任务推进到 DONE，必要时补领奖。

    状态机：非 WAIT 先调完成，变成 WAIT 再调领奖；已经是 WAIT 就直接领。
    """
    result = {
        "task_id": task_id_of(task),
        "task_type": as_int(task.get("task_type")),
        "task_name": str(task.get("task_name") or ""),
        "status_before": task_status(task),
        "status_after": task_status(task),
        "ok": False,
        "claimed": False,
        "grow_score": 0,
        "score": 0,
        "error": "",
    }
    if not result["task_id"]:
        result["error"] = "任务参数不完整"
        return result
    if result["status_before"] == TASK_STATUS_DONE:
        result["ok"] = True
        return result

    status = result["status_before"]
    finish_resp = None
    claim_resp = None
    try:
        if status != TASK_STATUS_WAIT:
            finish_resp = complete_task(client, uk, task)
            status = as_int(as_dict(finish_resp.get("result")).get("taskStatus"))
            result["status_after"] = status
        if status == TASK_STATUS_WAIT:
            claim_resp = complete_task(client, uk, task, action="receive_award")
            status = as_int(as_dict(claim_resp.get("result")).get("taskStatus"))
            result["status_after"] = status
            result["claimed"] = status == TASK_STATUS_DONE
        result["status_after"] = status
        if status == TASK_STATUS_DONE:
            result["ok"] = True
        else:
            result["error"] = "任务状态=%s，未完成" % status
        # 完成响应和领奖响应都会回传奖励，取较大值避免重复相加
        for resp in (finish_resp, claim_resp):
            if not resp:
                continue
            payload = as_dict(resp.get("result"))
            result["grow_score"] = max(
                result["grow_score"], as_int(payload.get("addGrowScore"))
            )
            result["score"] = max(result["score"], as_int(payload.get("addScore")))
    except BaiduError as error:
        result["error"] = str(error)
    return result


def finish_progress_task(client, uk, task, refresh, max_steps=20):
    """处理 task_need_num 型进度任务（例如砍树 3 次），逐步推进后领奖。"""
    result = {
        "task_id": task_id_of(task),
        "task_type": as_int(task.get("task_type")),
        "task_name": str(task.get("task_name") or ""),
        "status_before": task_status(task),
        "status_after": task_status(task),
        "ok": False,
        "claimed": False,
        "grow_score": 0,
        "score": 0,
        "error": "",
    }
    if not result["task_id"]:
        result["error"] = "任务参数不完整"
        return result

    extra = task.get("task_extra")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    need = as_int(as_dict(extra).get("task_need_num"))
    if need <= 0:
        return finish_task(client, uk, task)

    try:
        for _ in range(max_steps):
            fresh = next(
                (item for item in refresh()
                 if task_id_of(item) == result["task_id"]),
                None,
            )
            if not fresh:
                result["error"] = "刷新后找不到任务"
                break
            status = task_status(fresh)
            current = as_int(fresh.get("task_has_finish_num"))
            result["status_after"] = status
            if status == TASK_STATUS_DONE:
                result["ok"] = True
                break
            if status == TASK_STATUS_WAIT or current >= need:
                merged = finish_task(client, uk, fresh)
                result.update({
                    "ok": merged["ok"],
                    "claimed": merged["claimed"],
                    "status_after": merged["status_after"],
                    "grow_score": merged["grow_score"],
                    "score": merged["score"],
                    "error": merged["error"],
                })
                break
            resp = complete_task(client, uk, fresh)
            payload = as_dict(resp.get("result"))
            result["score"] = max(result["score"], as_int(payload.get("addScore")))
            sleep_between(0.25, 0.45)
        else:
            result["error"] = "任务进度超过最大尝试次数"
    except BaiduError as error:
        result["error"] = str(error)
    return result


# ============================================================ C. 任务中心

def get_taskcenter_tasks(client):
    params = {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
        "task_from": TASK_CENTER_FROM,
    }
    params.update(device_params(client.cuid))
    data = call_task_list(client, API_TASK_LIST, params)
    items = as_dict(data.get("result")).get("list") or []
    return [item for item in items if isinstance(item, dict)]


def points_balance(client, ptype):
    data = client.call(API_POINTS_BALANCE, {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
        "ptype": str(ptype),
    })
    return as_int(data.get("balance"))


def run_task_batch(client, uk, tasks, allowed_types, refresh=None, report=None):
    """按白名单批量做任务，返回统计；不在白名单的类型跳过并计数。"""
    stats = {"found": len(tasks), "done": 0, "completed": 0, "skipped": 0,
             "failed": 0, "score": 0, "details": []}
    for task in tasks:
        status = task_status(task)
        score = as_int(task.get("task_score"))
        reward = as_int(task.get("task_reward_num"))
        if status == TASK_STATUS_DONE:
            stats["done"] += 1
            continue
        if score <= 0 and reward <= 0:
            continue
        task_type = as_int(task.get("task_type"))
        if task_type not in allowed_types:
            stats["skipped"] += 1
            continue
        if task_type == TASK_TYPE_PROGRESS and refresh is not None:
            result = finish_progress_task(client, uk, task, refresh)
        else:
            result = finish_task(client, uk, task)
        if result["ok"]:
            stats["completed"] += 1
            stats["score"] += result["score"]
        else:
            stats["failed"] += 1
            if report is not None and result["error"]:
                report["errors"].append(
                    "%s：%s" % (result["task_name"] or task_type, result["error"])
                )
        stats["details"].append(result)
        sleep_between(1.0, 2.5)
    return stats


def run_taskcenter(client, uk, report):
    tasks = get_taskcenter_tasks(client)
    return run_task_batch(
        client, uk, tasks, TASK_CENTER_TASK_TYPES,
        refresh=lambda: get_taskcenter_tasks(client), report=report,
    )


def get_points_tasks(client):
    params = {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
    }
    params.update(device_params(client.cuid))
    data = call_task_list(client, API_POINTS_TASK_LIST, params)
    items = as_dict(data.get("result")).get("list") or []
    return [item for item in items if isinstance(item, dict)]


def run_points(client, uk, report):
    tasks = get_points_tasks(client)
    return run_task_batch(client, uk, tasks, POINTS_TASK_TYPES, report=report)


# ============================================================ App 任务系统（taskSystem）

def task_extra_of(task):
    """task_extra 可能是 JSON 字符串，统一转成 dict。"""
    extra = task.get("task_extra")
    if isinstance(extra, dict):
        return extra
    if isinstance(extra, str):
        try:
            return as_dict(json.loads(extra))
        except ValueError:
            return {}
    return {}


def app_task_list_params(client, config):
    """App 任务列表参数：设备号、客户端版本、渠道缺一不可。

    少了 version/channel/clienttype 只会返回一部分任务（实测 16/41 条），
    devuid 换成真实设备号才会带出 type=84 的外部任务（71 条）。
    """
    return {
        "cuid": client.cuid,
        "devuid": client.cuid,
        "task_from": APP_NSR_TASK_FROM,
        "version": config["app_version"],
        "clienttype": APP_TASK_CLIENTTYPE,
        "channel": config["app_channel"],
        "app": "android",
        "ver": config["app_version"],
        "time": str(int(time.time() * 1000)),
        "rand": str(random.randint(10 ** 9, 10 ** 10 - 1)),
    }


def get_app_tasks(client, config):
    """App 任务系统页的完整任务列表。"""
    data = call_task_list(
        client, API_APP_TASKLIST_NSR, app_task_list_params(client, config)
    )
    items = as_dict(data.get("result")).get("list") or []
    return [item for item in items if isinstance(item, dict)]


def app_task_params(client, uk, task, config, action=""):
    """App 任务 tasksave 的完整参数。

    签名与网页端一致（md5(task_id_uk_rand_time_盐)），但必须带 App 客户端信息：
    devuid 用稳定设备号、clienttype=1，否则服务端返回 40002 user task does not exist。
    """
    task_id = task_id_of(task)
    task_from = str(task.get("task_from") or "")
    if not task_id or not task_from or not uk:
        raise BaiduError("App 任务参数不完整（task_id/task_from/uk）")
    rand = str(random.randint(10 ** 9, 10 ** 10 - 1))
    stamp = str(int(time.time() * 1000))
    token = hashlib.md5(
        ("%s_%s_%s_%s_%s" % (task_id, uk, rand, stamp, TASK_SIGN_SALT)).encode("utf-8")
    ).hexdigest()
    params = {
        "uk": uk,
        "task_id": task_id,
        "task_from": task_from,
        "rand": rand,
        "time": stamp,
        "token": token,
        "cuid": client.cuid,
        "devuid": client.cuid,
        "version": config["app_version"],
        "channel": config["app_channel"],
        "app": "android",
        "clienttype": APP_TASK_CLIENTTYPE,
        "ver": config["app_version"],
        "ua": config["ua"],
        "hjs": "1",
    }
    if action:
        params["action"] = action
    return params


def app_task_save(client, uk, task, config, action=""):
    """发一次 tasksave，返回 result 字典。"""
    data = client.call(
        API_TASK_SAVE, app_task_params(client, uk, task, config, action)
    )
    return as_dict(data.get("result"))


def finish_app_task(client, uk, task, config):
    """完成一个 App 任务，支持待领奖、进度任务和可重复任务。

    状态机：0 待完成 → 6 待领奖 → 1 已完成；
    可重复任务（task_count_max>1）领奖后回到 0，finishCount 递增，需要再做；
    进度任务（task_need_num>1）每上报一次进度 +1，达到次数才进入待领奖。
    """
    result = {
        "task_id": task_id_of(task),
        "task_type": as_int(task.get("task_type")),
        "task_name": str(task.get("task_name") or ""),
        "status_before": task_status(task),
        "status_after": task_status(task),
        "ok": False,
        "claimed": 0,
        "score": 0,
        "error": "",
    }
    if not result["task_id"]:
        result["error"] = "任务参数不完整"
        return result
    status = result["status_before"]
    if status == TASK_STATUS_DONE:
        result["ok"] = True
        return result

    extra = task_extra_of(task)
    need = as_int(extra.get("task_need_num"))
    limit = count_max(task)
    if limit < 1:
        limit = 1
    # 每轮可重复任务需要「上报 + 领奖」两次循环；按上限截断，防止服务端异常时死循环
    safety = min(limit, 30) * 2 + 4
    finish_count = as_int(task.get("task_finish_count"))

    try:
        for _ in range(safety):
            if status == TASK_STATUS_DONE:
                result["ok"] = True
                break
            if status == TASK_STATUS_WAIT:
                payload = app_task_save(client, uk, task, config, "receive_award")
                sleep_between(0.5, 1.0)
                result["claimed"] += 1
                result["score"] += as_int(payload.get("addScore"))
                status = as_int(payload.get("taskStatus"))
                finish_count = as_int(payload.get("finishCount")) or finish_count
                limit = as_int(payload.get("limitCount")) or limit
                if status == TASK_STATUS_DONE:
                    result["ok"] = True
                    break
                if status == 0:
                    # 可重复任务领奖后回到待完成；次数用尽才算完成
                    if finish_count >= limit:
                        result["ok"] = True
                        break
                    if limit > 1:
                        continue
                    result["error"] = "领奖后任务状态=0"
                    break
                if status == TASK_STATUS_WAIT:
                    # 服务端仍停在待领奖（少见），再循环一次继续领
                    continue
                result["error"] = "领奖后任务状态=%s" % status
                break
            if status == 0:
                # 进度任务按剩余次数上报；达到 need 时服务端会返回 WAIT
                if need > 1:
                    done_num = as_int(task.get("task_has_finish_num"))
                    rounds = max(1, need - done_num)
                else:
                    rounds = 1
                payload = {}
                for _round in range(rounds):
                    payload = app_task_save(client, uk, task, config)
                    sleep_between(0.5, 1.0)
                    status = as_int(payload.get("taskStatus"))
                    if status in (TASK_STATUS_WAIT, TASK_STATUS_DONE):
                        break
                if status == TASK_STATUS_DONE:
                    result["score"] += as_int(payload.get("addScore"))
                    result["ok"] = True
                    break
                if status != TASK_STATUS_WAIT:
                    result["error"] = "任务上报后状态=%s，未完成" % status
                    break
                continue
            result["error"] = "未知任务状态=%s" % status
            break
        else:
            result["error"] = "任务循环超过上限"
    except BaiduError as error:
        result["error"] = str(error)

    result["status_after"] = status
    if result["ok"]:
        result["error"] = ""
    return result


def run_app_tasks(client, uk, report, config):
    """App 任务系统页：完成所有有金币奖励的任务。

    已验证 type 84（美团/京东等外部任务）直接调 tasksave 就能完成，无需真机；
    付费购买(114)、邀请新用户(123) 跳过；0 奖励的徽章任务自动跳过。
    """
    stats = {"found": 0, "done": 0, "completed": 0, "skipped": 0,
             "failed": 0, "score": 0}
    tasks = get_app_tasks(client, config)
    stats["found"] = len(tasks)
    for task in tasks:
        task_type = as_int(task.get("task_type"))
        if task_status(task) == TASK_STATUS_DONE:
            stats["done"] += 1
            continue
        if task_type in APP_TASK_SKIP_TYPES:
            stats["skipped"] += 1
            continue
        if as_int(task.get("task_score")) <= 0 and as_int(task.get("task_reward_num")) <= 0:
            stats["skipped"] += 1
            continue
        result = finish_app_task(client, uk, task, config)
        if result["ok"]:
            stats["completed"] += 1
            stats["score"] += result["score"]
        else:
            stats["failed"] += 1
            if result["error"]:
                report["errors"].append(
                    "%s：%s" % (result["task_name"] or task_type, result["error"])
                )
        sleep_between(1.0, 2.5)
    return stats


def fetch_task_list(client, source, config):
    """按来源拉任务列表，供 --try-type 使用。"""
    if source == "points":
        return get_points_tasks(client)
    if source == "taskcenter":
        return get_taskcenter_tasks(client)
    if source in ("app", "app_tasks", "act"):
        return get_app_tasks(client, config)
    raise BaiduError(
        "未知来源 %s（可选 points / taskcenter / app）" % source
    )


def try_task_type(cookie, index, config, task_type, source):
    """--try-type：对指定类型的单个任务真发一次 tasksave，看服务端认不认。

    用来验证某个 task_type 能否自动完成。只打一个任务、不重试，返回 WAIT
    时才补一次领奖。注意这是写操作，会消耗掉这个任务。
    """
    client = BaiduClient(
        cookie, resolve_cuid(config, cookie), config["timeout"], config["ua"]
    )
    info = get_login_info(client)
    uk = str(info.get("uk") or "")
    print("👤 账号%d：%s  uk=%s" % (
        index,
        mask_name(str(info.get("username") or ""), config["privacy"]),
        mask_name(uk, True),
    ))

    balance_before = None
    if source == "points":
        balance_before = points_balance(client, POINTS_BALANCE_PTYPE)
        print("💰 积分余额（操作前）：%s" % balance_before)

    tasks = fetch_task_list(client, source, config)
    is_app_source = source in ("app", "app_tasks", "act")

    def type_of(item):
        # App 任务列表的 task_type 在顶层，兜底再读 task_extra
        return as_int(item.get("task_type")) or as_int(
            task_extra_of(item).get("task_type")
        )

    def sign(target):
        if is_app_source:
            return app_task_params(client, uk, target, config)
        return task_sign_params(target, uk)

    same_type = [item for item in tasks if type_of(item) == task_type]
    candidates = [
        item for item in same_type
        if task_status(item) != TASK_STATUS_DONE
    ]
    print("📋 %s 共 %d 条任务，task_type=%s 有 %d 条，其中未完成 %d 条" % (
        source, len(tasks), task_type, len(same_type), len(candidates),
    ))
    if not candidates:
        print("（没有可试探的该类型任务）")
        return 0

    target = candidates[0]
    task_id = task_id_of(target)
    print("🎯 目标任务：%s（id=%s status=%s score=%s）" % (
        target.get("task_name"), task_id, task_status(target),
        target.get("task_score"),
    ))

    print("⏳ 发送 tasksave（单次，不重试；来源=%s）..." % source)
    raw = client.raw(API_TASK_SAVE, sign(target))
    print("📨 原始响应：%s" % json.dumps(raw, ensure_ascii=False)[:600])
    reported = as_int(as_dict(raw.get("result")).get("taskStatus"))
    print("📊 响应自报 taskStatus=%s（1=已完成 6=待领奖）" % reported)

    if reported == TASK_STATUS_WAIT:
        # 返回待领奖时补一次 receive_award（--try-type 只试一个任务）
        print("🎁 返回待领奖，补一次 receive_award ...")
        claim = client.raw(API_TASK_SAVE, dict(sign(target), action="receive_award"))
        print("📨 领奖响应：%s" % json.dumps(claim, ensure_ascii=False)[:600])

    # 以重新拉取的列表为准，不信响应自报
    matched = next(
        (item for item in fetch_task_list(client, source, config)
         if task_id_of(item) == task_id),
        None,
    )
    if matched is None:
        print("⚠️  重新拉列表后找不到该任务")
    else:
        print("📊 复核：status %s → %s，finish=%s" % (
            task_status(target), task_status(matched),
            matched.get("task_finish_count"),
        ))
    if source == "points" and balance_before is not None:
        balance_after = points_balance(client, POINTS_BALANCE_PTYPE)
        print("💰 积分余额（操作后）：%s（变化 %+d）" % (
            balance_after, balance_after - balance_before,
        ))
    return 0


# ============================================================ E. 补签广告

def get_makeup_tasks(client):
    params = {
        "app_id": "250528",
        "web": "1",
        "clienttype": "0",
        "channel": "chunlei",
        "task_from": MAKEUP_TASK_FROM,
    }
    params.update(device_params(client.cuid))
    data = call_task_list(client, API_TASK_LIST, params)
    items = as_dict(data.get("result")).get("list") or []
    return [item for item in items if isinstance(item, dict)]


def count_max(task):
    """任务上限次数，藏在 task_mhz（JSON 字符串或对象）里。"""
    mhz = task.get("task_mhz")
    if isinstance(mhz, str):
        try:
            mhz = json.loads(mhz)
        except ValueError:
            mhz = {}
    value = mhz.get("count_max") if isinstance(mhz, dict) else None
    return as_int(value) or as_int(task.get("task_count_max")) or 1


def run_makeup(client, uk):
    """补签广告：把 task_finish_count 推到 count_max。"""
    tasks = get_makeup_tasks(client)
    targets = []
    for task in tasks:
        if as_int(task.get("task_type")) != TASK_TYPE_AD:
            continue
        required = count_max(task)
        done = as_int(task.get("task_finish_count"))
        if done < required and task_status(task) != TASK_STATUS_DONE:
            targets.append((task, required, done))
    if not targets:
        return {"found": len(tasks), "completed": 0, "state": "nothing_to_do"}

    completed = 0
    errors = []
    for task, required, start in targets:
        task_id = task_id_of(task)
        # 本地硬上限只约束「一轮最多打多少请求」，不能把没做完当成功
        limit = min(required, MAX_MAKEUP_STEPS)
        last_seen = None
        stalled = 0
        try:
            for _ in range(limit * 2 + 4):
                fresh = next(
                    (item for item in get_makeup_tasks(client)
                     if task_id_of(item) == task_id),
                    None,
                )
                if not fresh:
                    raise BaiduError("刷新后找不到补签广告任务")
                done = as_int(fresh.get("task_finish_count"))
                if done >= required or task_status(fresh) == TASK_STATUS_DONE:
                    break
                if done >= limit:
                    raise BaiduError(
                        "服务端要求 %s 次，超过本地上限 %s 次" % (required, limit)
                    )
                if last_seen is not None and done <= last_seen:
                    # 计数连续不推进说明接口没生效，继续刷只是白打请求
                    stalled += 1
                    if stalled >= 3:
                        raise BaiduError("补签广告计数连续 3 次未推进")
                else:
                    stalled = 0
                last_seen = done
                complete_task(client, uk, fresh)
                sleep_between(0.25, 0.5)
            final = next(
                (item for item in get_makeup_tasks(client)
                 if task_id_of(item) == task_id),
                None,
            )
            if not final:
                raise BaiduError("补签广告任务消失")
            final_done = as_int(final.get("task_finish_count"))
            if final_done < required and task_status(final) != TASK_STATUS_DONE:
                raise BaiduError("补签广告只到 %s/%s" % (final_done, required))
            completed += max(0, final_done - start)
        except BaiduError as error:
            # 单个任务失败不影响其它补签任务
            errors.append(str(error))
    if errors:
        return {"found": len(tasks), "completed": completed,
                "state": "failed", "message": "；".join(errors)}
    return {"found": len(tasks), "completed": completed, "state": "done"}


# ============================================================ 单账号执行

STEP_LABELS = {
    "pc": "网页签到",
    "question": "每日答题",
    "app": "App签到",
    "awards": "累计奖励",
    "ads": "成长值任务",
    "taskcenter": "任务中心",
    "points": "积分中心",
    "app_tasks": "App任务",
    "makeup": "补签广告",
}

STATE_TEXT = {
    "signed": "已完成",
    "already_signed": "今日已签到",
    "answered": "已答对",
    "already_answered": "今日已答过",
    "claimed": "已领取",
    "no_award_due": "无达标档位",
    "award_failed": "领取失败",
    "nothing_to_do": "今日已完成",
    "no_task": "页面未提供",
    "unavailable": "接口不可用",
    "done": "已完成",
    "failed": "失败",
}


def run_account(cookie, index, config):
    """跑一个账号的全部模块；单模块失败不影响其它模块。"""
    client = BaiduClient(
        cookie, resolve_cuid(config, cookie), config["timeout"], config["ua"]
    )
    report = {"index": index, "steps": [], "errors": [], "warnings": [], "ok": True}

    info = get_login_info(client)
    report["uk"] = str(info.get("uk") or "")
    report["username"] = mask_name(
        str(info.get("username") or ""), config["privacy"]
    )
    report["vip_level"] = info.get("vip_level")
    report["cuid"] = client.cuid

    meter = GrowthMeter(client)
    report["level"] = None
    report["product"] = ""
    try:
        level = get_level(client)
        report["level"] = level.get("level")
        report["product"] = level.get("product")
        meter.seed(level.get("value"))
    except Exception as error:
        report["warnings"].append("等级查询失败：%s" % error_text(error))
    try:
        report["growth_before"] = meter.value()
    except Exception as error:
        report["growth_before"] = None
        report["warnings"].append("成长值读取失败：%s" % error_text(error))

    modules = config["modules"]

    def record(key, outcome):
        # 测量类问题单独收进 warnings，不参与成败判定
        warnings = outcome.pop("warnings", [])
        step = {"key": key, "label": STEP_LABELS[key]}
        step.update(outcome)
        report["steps"].append(step)
        report["warnings"].extend(
            "%s：%s" % (step["label"], item) for item in warnings
        )
        return step

    # --- 网页签到
    if modules["pc"]:
        record("pc", meter.step(lambda: signin_pc(client)))

    # --- 每日答题（任务停在 WAIT 时补一次领奖，无论本轮是否新答题）
    if modules["question"]:
        def do_question():
            result = answer_question(client)
            try:
                tasks = get_growth_tasks(client)
            except BaiduError:
                return result["state"]  # 读不到任务列表不影响答题本身
            daily = next(
                (t for t in tasks
                 if as_int(t.get("task_type")) == TASK_TYPE_DAILY_QUESTION),
                None,
            )
            # 上一轮答题成功但领奖失败/延迟时，任务会一直停在 WAIT
            if daily and task_status(daily) == TASK_STATUS_WAIT:
                claim = finish_task(client, report["uk"], daily)
                if not claim["ok"]:
                    report["errors"].append(
                        "答题领奖：%s" % (claim["error"] or "未确认")
                    )
            return result["state"]

        record("question", meter.step(do_question))

    # --- App 签到
    if modules["app"]:
        record("app", meter.step(lambda: signin_app(client)))

    # --- 累计奖励
    if modules["awards"]:
        step = record("awards", meter.step(lambda: claim_awards(client, report)))
        step["signin_days"] = report.get("signin_days")

    # --- App 任务系统（taskSystem 页）：放在任务中心前，先完成/领取
    if modules["app_tasks"]:
        holder = {"stats": None, "error": ""}

        def do_app_tasks():
            try:
                holder["stats"] = run_app_tasks(
                    client, report["uk"], report, config
                )
            except BaiduError as error:
                holder["error"] = str(error)
                report["warnings"].append("App任务列表读取失败：%s" % error)
                return "unavailable"
            return "done" if holder["stats"]["failed"] == 0 else "failed"

        step = record("app_tasks", meter.step(do_app_tasks))
        step["stats"] = holder["stats"]
        if holder["error"]:
            step["message"] = holder["error"]

    # --- 成长值页任务（广告 + 已可自动完成的浏览类）
    if modules["ads"]:
        holder = {"stats": None}

        def do_ads():
            tasks = get_growth_tasks(client)
            holder["stats"] = run_task_batch(
                client, report["uk"], tasks, GROWTH_TASK_TYPES, report=report
            )
            return "done" if holder["stats"]["failed"] == 0 else "failed"

        step = record("ads", meter.step(do_ads))
        step["stats"] = holder["stats"]

    # --- 任务中心
    if modules["taskcenter"]:
        holder = {"stats": None}

        def do_taskcenter():
            holder["stats"] = run_taskcenter(client, report["uk"], report)
            return "done" if holder["stats"]["failed"] == 0 else "failed"

        step = record("taskcenter", meter.step(do_taskcenter))
        if holder["stats"]:
            step["stats"] = holder["stats"]

    # --- 积分中心
    if modules["points"]:
        holder = {"stats": None, "before": None, "after": None}

        def do_points():
            try:
                holder["before"] = points_balance(client, POINTS_BALANCE_PTYPE)
            except BaiduError:
                holder["before"] = None
            holder["stats"] = run_points(client, report["uk"], report)
            try:
                holder["after"] = points_balance(client, POINTS_BALANCE_PTYPE)
            except BaiduError:
                holder["after"] = None
            return "done" if holder["stats"]["failed"] == 0 else "failed"

        step = record("points", meter.step(do_points))
        step["stats"] = holder["stats"]
        step["points_before"] = holder["before"]
        step["points_after"] = holder["after"]

    # --- 补签广告
    if modules["makeup"]:
        holder = {"result": None}

        def do_makeup():
            holder["result"] = run_makeup(client, report["uk"])
            if holder["result"]["state"] == "failed":
                raise BaiduError(holder["result"].get("message") or "补签广告未完成")
            return holder["result"]["state"]

        step = record("makeup", meter.step(do_makeup))
        step["makeup"] = holder["result"]

    try:
        report["growth_after"] = meter.value()
    except Exception as error:
        report["growth_after"] = None
        report["warnings"].append("成长值回读失败：%s" % error_text(error))
    if report["growth_after"] is not None:
        try:
            report["growth_after"], pending, pending_source = settle_growth(
                client, report["growth_after"]
            )
        except Exception as error:
            report["warnings"].append("成长值入账核对失败：%s" % error_text(error))
        else:
            if pending:
                report["growth_pending"] = pending
                report["growth_pending_source"] = pending_source
    if report["growth_after"] is not None and report["growth_before"] is not None:
        report["growth_delta"] = report["growth_after"] - report["growth_before"]
    else:
        report["growth_delta"] = None
    report["ok"] = not report["errors"] and all(
        step["state"] not in (None, "failed", "award_failed") for step in report["steps"]
    )
    return report


# ============================================================ 报告

def step_line(step):
    state = step["state"] or ""
    if state.startswith("claimed:"):
        text = "已领取（%s 天档）" % state.split(":", 1)[1]
    else:
        text = STATE_TEXT.get(state, state or "未确认")
    if step.get("delta") is not None:
        text += "（成长值 %+d）" % step["delta"]
    stats = step.get("stats")
    if stats:
        text += "，完成 %d/跳过 %d/失败 %d" % (
            stats["completed"], stats["skipped"], stats["failed"]
        )
    if step.get("points_before") is not None and step.get("points_after") is not None:
        text += "，积分 %d→%d" % (step["points_before"], step["points_after"])
    if step.get("signin_days") is not None:
        text += "，累计签到 %d 天" % step["signin_days"]
    if step.get("makeup"):
        text += "，完成 %d 次" % step["makeup"]["completed"]
    return ("✅ " if step["state"] not in (None, "failed", "award_failed") else "❌ ") \
        + step["label"] + "：" + text


def build_message(report):
    before = report.get("growth_before")
    after = report.get("growth_after")
    delta = report.get("growth_delta")
    lines = [
        "👤 账号%d：%s" % (report["index"], report["username"]),
        "🏆 等级 Lv%s（%s），成长值 %s" % (
            report.get("level"), report.get("product") or "普通用户",
            "?" if before is None else before,
        ),
    ]
    for step in report["steps"]:
        lines.append(step_line(step))
        if step["message"]:
            lines.append("   原因：%s" % step["message"])
    if before is None or after is None:
        lines.append("📈 本轮成长值：%s → %s（未完整测量）" % (
            "?" if before is None else before,
            "?" if after is None else after,
        ))
    else:
        lines.append("📈 本轮成长值 %s → %s（%+d）" % (before, after, delta or 0))
    if report.get("growth_pending"):
        lines.append("   （%s）" % growth_pending_note(report))
    for error in report["errors"]:
        lines.append("❌ %s" % error)
    for warning in report.get("warnings") or []:
        lines.append("⚠️ %s" % warning)
    lines.append("⏰ %s" % datetime.now().strftime("%m-%d %H:%M"))
    return ("百度网盘账号%d签到%s" % (
        report["index"], "成功" if report["ok"] else "异常"
    ), "\n".join(lines))


def notify_user(title, content):
    if hadsend:
        try:
            send(title, content)
            print("✅ 通知发送完成: %s" % title)
        except Exception as error:  # 通知失败不能影响主流程
            print("❌ 通知发送失败: %s" % error)
    else:
        print("📢 %s\n📄 %s" % (title, content))


# ============================================================ 探测模式

def summarize_task_list(items):
    if not items:
        return ["（空）"]
    lines = []
    for item in items:
        lines.append(
            "  task_type=%s task_status=%s name=%s from=%s score=%s reward=%s "
            "id=%s mhz=%s finish=%s" % (
                item.get("task_type"), item.get("task_status"),
                item.get("task_name"), item.get("task_from"),
                item.get("task_score"), item.get("task_reward_num"),
                task_id_of(item), item.get("task_mhz"),
                item.get("task_finish_count"),
            )
        )
    return lines


def probe_account(cookie, index, config):
    """只读探测：不签到、不领奖、不做任务，只把接口真实结构打出来。"""
    client = BaiduClient(
        cookie, resolve_cuid(config, cookie), config["timeout"], config["ua"]
    )
    out = ["", "=" * 62, "账号%d 只读探测" % index, "=" * 62]
    uk = ""
    failures = 0

    def section(title, func):
        nonlocal failures
        out.append("")
        out.append("=== %s ===" % title)
        try:
            func()
        except Exception as error:  # 探测模式要把任何异常都变成一行输出，不能中断
            failures += 1
            out.append("  [失败] %s: %s" % (type(error).__name__, error))

    def do_login():
        nonlocal uk
        data = client.raw(API_LOGIN)
        info = as_dict(data.get("login_info"))
        uk = str(info.get("uk") or "")
        out.append("  errno=%s uk=%s username=%s vip_level=%s" % (
            data.get("errno"),
            mask_name(uk, True),
            mask_name(str(info.get("username") or ""), True),
            info.get("vip_level"),
        ))

    def do_growth():
        data = client.raw(API_GROWTH)
        info = as_dict(data.get("level_info"))
        product = as_dict(data.get("current_product_v2"))
        out.append("  errno=%s error_code=%s level=%s value=%s product=%s" % (
            data.get("errno"), data.get("error_code"),
            info.get("current_level"), info.get("current_value"),
            product.get("product_type"),
        ))

    def do_question():
        data = client.raw(API_QUESTION)
        payload = as_dict(data.get("data"))
        out.append("  errno=%s answer_status=%s ask_id=%s answer=%s question=%s" % (
            data.get("errno"), payload.get("answer_status"),
            payload.get("ask_id"), payload.get("answer"),
            str(payload.get("question") or "")[:40],
        ))

    def do_app_state():
        data = client.raw(API_APP_SIGNINLIST, {"cuid": client.cuid})
        payload = as_dict(data.get("data"))
        out.append("  errno=%s signed_today=%s signin_days=%s" % (
            data.get("errno"), payload.get("signed_today"),
            payload.get("signin_days"),
        ))
        rewards = payload.get("reward_list") or []
        out.append("  reward_list(%d):" % len(rewards))
        for item in rewards:
            prize = item.get("prize") or []
            out.append("    day=%s received=%s prize=%d 项" % (
                item.get("day"), item.get("received"), len(prize),
            ))

    def do_app_tasks():
        data = client.raw(API_APP_TASKLIST_NSR, app_task_list_params(client, config))
        items = as_dict(data.get("result")).get("list") or []
        out.append("  errno=%s result.list(%d)" % (data.get("errno"), len(items)))
        out.extend(summarize_task_list(items))

    def do_growth_tasks():
        data = client.raw(API_TASK_LIST, {
            "app_id": "250528", "web": "1", "clienttype": "0",
            "channel": "chunlei", "task_from": GROWTH_TASK_FROM,
        })
        items = as_dict(data.get("result")).get("list") or []
        out.append("  errno=%s result.list(%d)" % (data.get("errno"), len(items)))
        out.extend(summarize_task_list(items))

    def do_center_tasks():
        params = {
            "app_id": "250528", "web": "1", "clienttype": "0",
            "channel": "chunlei", "task_from": TASK_CENTER_FROM,
        }
        params.update(device_params(client.cuid))
        data = client.raw(API_TASK_LIST, params)
        items = as_dict(data.get("result")).get("list") or []
        out.append("  errno=%s result.list(%d)" % (data.get("errno"), len(items)))
        out.extend(summarize_task_list(items))

    def do_makeup_tasks():
        params = {
            "app_id": "250528", "web": "1", "clienttype": "0",
            "channel": "chunlei", "task_from": MAKEUP_TASK_FROM,
        }
        params.update(device_params(client.cuid))
        data = client.raw(API_TASK_LIST, params)
        items = as_dict(data.get("result")).get("list") or []
        out.append("  errno=%s result.list(%d)" % (data.get("errno"), len(items)))
        out.extend(summarize_task_list(items))

    def do_points_tasks():
        params = {
            "app_id": "250528", "web": "1", "clienttype": "0",
            "channel": "chunlei",
        }
        params.update(device_params(client.cuid))
        data = client.raw(API_POINTS_TASK_LIST, params)
        items = as_dict(data.get("result")).get("list") or []
        out.append("  errno=%s result.list(%d)" % (data.get("errno"), len(items)))
        out.extend(summarize_task_list(items))

    def do_balance():
        for ptype in (POINTS_BALANCE_PTYPE, TASKCENTER_BALANCE_PTYPE):
            data = client.raw(API_POINTS_BALANCE, {
                "app_id": "250528", "web": "1", "clienttype": "0",
                "channel": "chunlei", "ptype": str(ptype),
            })
            out.append("  ptype=%s errno=%s balance=%s" % (
                ptype, data.get("errno"), data.get("balance"),
            ))

    section("1. 登录态 " + API_LOGIN.split("?")[0], do_login)
    section("2. 成长值 " + API_GROWTH.split("?")[0], do_growth)
    section("3. 每日答题 " + API_QUESTION.split("?")[0], do_question)
    section("4. App签到状态 " + API_APP_SIGNINLIST, do_app_state)
    section("5. App任务列表 " + API_APP_TASKLIST_NSR, do_app_tasks)
    section("6. 成长值页任务 " + API_TASK_LIST + "?task_from=" + GROWTH_TASK_FROM,
            do_growth_tasks)
    section("7. 任务中心 " + API_TASK_LIST + "?task_from=<7 分类>", do_center_tasks)
    section("8. 补签广告 " + API_TASK_LIST + "?task_from=" + MAKEUP_TASK_FROM,
            do_makeup_tasks)
    section("9. 积分中心任务 " + API_POINTS_TASK_LIST, do_points_tasks)
    section("10. 积分余额 " + API_POINTS_BALANCE, do_balance)

    out.append("")
    out.append("cuid=%s（来自%s）" % (
        mask_name(client.cuid, True),
        "BAIDU_CUID" if config["cuid"] else "cookie/env 派生",
    ))
    # -6 = invalid bduss：HTTP 层成功但业务失败，也必须算进自检结果
    invalid_cookie = sum(1 for line in out if "errno=-6" in line)
    if invalid_cookie:
        out.append("")
        out.append("提示：errno=-6 表示 cookie 无效或已过期，请重新导出")
    return "\n".join(out), failures + invalid_cookie


# ============================================================ 入口

def check_account(cookie, index, config):
    """--check：只查状态，不签到、不领奖、不做任务。"""
    client = BaiduClient(
        cookie, resolve_cuid(config, cookie), config["timeout"], config["ua"]
    )
    info = get_login_info(client)
    username = mask_name(str(info.get("username") or ""), config["privacy"])
    level = get_level(client)
    print("👤 账号%d：%s  uk=%s" % (
        index, username, mask_name(str(info.get("uk") or ""), True),
    ))
    print("🏆 Lv%s 成长值 %s %s" % (
        level.get("level"), level.get("value"),
        level.get("product") or "普通用户",
    ))
    ok = True
    try:
        state = award_state(client)
        print("📅 App签到：signed_today=%s，累计 %s 天" % (
            state["signed_today"], state["signin_days"],
        ))
        tiers = "、".join(
            "%s天(%s/%s)" % (tier["day"], tier["received"], tier["count"])
            for tier in state["tiers"]
        )
        print("🎁 累计档位：%s" % (tiers or "无"))
    except BaiduError as error:
        ok = False
        print("⚠️  App签到/累计奖励状态读取失败：%s" % error)
    for ptype, label in ((POINTS_BALANCE_PTYPE, "积分中心"),
                         (TASKCENTER_BALANCE_PTYPE, "任务中心")):
        try:
            print("💰 %s余额：%s" % (label, points_balance(client, ptype)))
        except BaiduError as error:
            ok = False
            print("⚠️  %s余额读取失败：%s" % (label, error))
    return ok


def split_cookies(raw):
    return [line.strip() for line in (raw or "").splitlines() if line.strip()]


def format_remaining(seconds):
    if seconds <= 0:
        return "立即执行"
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%d小时%d分%d秒" % (hours, minutes, secs)
    if minutes:
        return "%d分%d秒" % (minutes, secs)
    return "%d秒" % secs


def wait_with_countdown(seconds):
    if seconds <= 0:
        return
    print("🎲 随机延迟 %s" % format_remaining(seconds))
    remaining = seconds
    while remaining > 0:
        chunk = 1 if remaining <= 10 else min(10, remaining)
        time.sleep(chunk)
        remaining -= chunk
        if remaining and (remaining <= 10 or remaining % 60 == 0):
            print("   倒计时 %s" % format_remaining(remaining))


def parse_args(argv):
    """手写参数解析：只认几个开关，避免 argparse 在青龙日志里多出噪音。"""
    args = argv[1:]
    probe = "--probe" in args
    check = "--check" in args
    try_type = None
    source = None
    for position, arg in enumerate(args):
        if arg == "--try-type" and position + 1 < len(args):
            try_type = args[position + 1]
        elif arg.startswith("--try-type="):
            try_type = arg.split("=", 1)[1]
        elif arg == "--source" and position + 1 < len(args):
            source = args[position + 1]
        elif arg.startswith("--source="):
            source = arg.split("=", 1)[1]
    return probe, check, try_type, source


def main():
    probe, check_only, try_type, source = parse_args(sys.argv)

    print("==== 百度网盘签到开始 - %s ====" %
          datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    config = load_config()
    # 青龙「运行」按钮不会转发命令行参数，所以环境变量也能开启诊断模式
    try_type_from_env = False
    if try_type is None and config["try_type"]:
        try_type = config["try_type"]
        try_type_from_env = True
    if source is None:
        source = config["try_source"] or "points"
    if not config["cookie"]:
        message = """❌ 未找到 BAIDU_COOKIE 环境变量

🔧 获取方法：
1. 浏览器打开 https://pan.baidu.com/ 并登录
2. F12 → Network → 刷新页面
3. 找到任意请求的 Request Headers，复制完整 Cookie
4. 青龙面板 → 环境变量 → 新增 BAIDU_COOKIE
"""
        print(message)
        notify_user("百度网盘签到失败", message)
        return 2

    cookies = split_cookies(config["cookie"])
    print("📝 共发现 %d 个账号" % len(cookies))
    if not probe and not check_only and try_type is None:
        enabled = [name for name, on in config["modules"].items() if on]
        if not enabled:
            message = "❌ 所有模块都已关闭，请检查 BAIDU_ENABLE_* 环境变量"
            print(message)
            notify_user("百度网盘签到未执行", message)
            return 2
        print("🔧 已启用模块：%s" % "、".join(STEP_LABELS[name] for name in enabled))
        if config["random_signin"] and config["max_delay"] > 0:
            wait_with_countdown(random.randint(0, config["max_delay"]))

    if probe:
        failures = 0
        for index, cookie in enumerate(cookies):
            try:
                text, count = probe_account(cookie, index + 1, config)
                print(text)
                failures += count
            except Exception as error:
                failures += 1
                print("账号%d 探测异常：%s" % (index + 1, error))
        if failures:
            print("\n⚠️  共 %d 个接口/账号探测失败，见上方 [失败] 行" % failures)
        print("\n（--probe 只读，未向百度写入任何数据）")
        return 1 if failures else 0

    if check_only:
        failures = 0
        for index, cookie in enumerate(cookies):
            try:
                if not check_account(cookie, index + 1, config):
                    failures += 1
            except Exception as error:
                failures += 1
                print("❌ 账号%d 查询失败：%s" % (index + 1, error))
        print("\n（--check 只读，未向百度写入任何数据）")
        return 1 if failures else 0

    if try_type is not None:
        print("\n⚠️  --try-type 是写操作：只对 1 个任务发 1 次请求，会消耗该任务")
        failures = 0
        for index, cookie in enumerate(cookies):
            try:
                try_task_type(cookie, index + 1, config, as_int(try_type), source)
            except Exception as error:
                failures += 1
                print("❌ 账号%d 试探失败：%s" % (index + 1, error_text(error)))
        if try_type_from_env:
            print("\n⚠️  诊断模式来自环境变量，请立刻到青龙删除 "
                  "BAIDU_TRY_TYPE / BAIDU_TRY_SOURCE，否则每天只会做这次试探、不签到")
        return 1 if failures else 0

    reports = []
    aborted = []
    for index, cookie in enumerate(cookies):
        if index > 0:
            sleep_between(10, 20)
        print("\n==== 账号%d 开始 ====" % (index + 1))
        try:
            report = run_account(cookie, index + 1, config)
        except Exception as error:
            aborted.append(index + 1)
            print("❌ 账号%d 中止：%s" % (index + 1, error))
            notify_user(
                "百度网盘账号%d签到失败" % (index + 1), error_text(error)
            )
            continue
        reports.append(report)

        for step in report["steps"]:
            print(LOG_PREFIX + step_line(step))
            if step["message"]:
                print(LOG_PREFIX + "  原因：%s" % step["message"])
        print(LOG_PREFIX + "成长值 %s → %s" % (
            "?" if report["growth_before"] is None else report["growth_before"],
            "?" if report["growth_after"] is None else report["growth_after"],
        ))
        if report.get("growth_pending"):
            print(LOG_PREFIX + "  （%s）" % growth_pending_note(report))
        for warning in report.get("warnings") or []:
            print(LOG_PREFIX + "⚠️ %s" % warning)

        title, content = build_message(report)
        notify_user(title, content)

    total = len(cookies)
    success = sum(1 for item in reports if item["ok"])
    failed_count = total - success

    if total > 1:
        lines = [
            "📊 百度网盘签到汇总",
            "📈 总计 %d 个账号" % total,
            "✅ 成功 %d，❌ 异常 %d" % (success, failed_count),
        ]
        for item in reports:
            lines.append("%s 账号%d %s" % (
                "✅" if item["ok"] else "❌", item["index"], item["username"],
            ))
        for number in aborted:
            lines.append("❌ 账号%d 执行中止" % number)
        notify_user("百度网盘签到汇总", "\n".join(lines))

    print("\n==== 完成 - 成功 %d/%d ====" % (success, total))
    return 0 if failed_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
