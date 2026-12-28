# -*- coding: utf-8 -*-
"""
new Env('美团签到');
cron: 40 8 * * *

美团 App 每日任务（一天一次）：
  - 币中心：做浏览任务、领明日奖励
  - 笔笔返：自动领取气泡

来源：https://github.com/Wzhuaboy/qinglong（meituan/美团二号.py，原作者 Wzhuaboy）。
本仓库按青龙面板规范适配，只保留实测可用的板块。

环境变量（账号，二选一）：
  MT_ACCOUNTS               多账号，每行一个：备注|token|uid|uuid|代理（后两项可空），填了它单账号变量被忽略
  MT_TOKEN                  单账号 token（美团 App 抓包请求头 token）
  MT_USER_ID                单账号 userid
  MT_UUID                   单账号 csecuuid（设备标识，可空；空则按 uid 稳定派生）
  MT_PROXY                  单账号代理，如 http://172.17.0.1:7890（可空）

环境变量（可选）：
  MT_CHECK / --check        只读自检（兼容原脚本 MT_DRYRUN / MT_DRY_RUN）：只查询，不签到、不领取
  MT_NOTIFY / MT_NOTIFY_ONLY_FAIL   是否推送（默认 true / false，复用青龙 notify.py）
  MT_TIMEOUT                请求超时秒数，默认 20
  MT_LOCATION               笔笔返 nb_location，默认 0_0
  MT_APP_UA / MT_WEB_UA / MT_APP_VERSION / MT_OS_VERSION / MT_PRAGMA_OS / MT_YODA_VERSION
                            设备指纹覆盖（默认沿用原抓包设备，需成套修改）

依赖: requests

退出码：0 至少一个账号成功（含部分失败）/ 1 全部失败或未配置账号

作者: zephyr_xiao（基于 Wzhuaboy 脚本适配）
"""

import json
import os
import random
import sys
import time
import urllib.parse

# 脚本目录加入 sys.path，保证 task meituan_checkin/meituan_daily.py 方式运行时能导入共用模块
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from meituan_common import (  # noqa: E402
    APP_UA,
    APP_VERSION,
    LOCATION,
    OS_VERSION,
    PRAGMA_OS,
    TIMEOUT,
    WEB_UA,
    YODA_VERSION,
    Account,
    install_signal_handlers,
    is_check_mode,
    load_accounts,
    log_error,
    log_info,
    log_ok,
    log_warn,
    mask,
    mask_proxy,
    nonce,
    notify_title,
    reset_stop,
    resolve_proxy,
    send_notify,
    should_send_notify,
    stop_requested,
)


# ============================ 常量 ============================

CHECK_MODE = is_check_mode()  # 只读自检：只查询，不签到、不领取

COINHOME_HOST = "https://game.meituan.com"
COINHOME_ACTIVITY_ID = 10082
COINHOME_GAME_TYPE = 10273
PAYBONUS_HOST = "https://npay.meituan.com/conch/paybonus/"


# ============================ 币中心 ============================


class CoinHomeClient:
    """美团币中心（game.meituan.com/coin-home）：登录换 acToken，再做任务领币。"""

    def __init__(self, account: Account):
        self.account = account
        self.session = account.session()
        self.ac_token = ""

    def _headers(self):
        return {
            "User-Agent": APP_UA,
            "userid": self.account.uid,
            "csecuuid": self.account.uuid,
            "token": self.account.token,
            "yodaReady": "native",
            "yodaVersion": YODA_VERSION,
            "pragma-os": PRAGMA_OS,
            "csecuserid": self.account.uid,
            "Content-Type": "application/json",
        }

    def _url(self, path: str) -> str:
        query = urllib.parse.urlencode({
            "cn_pt": "RN",
            "uuid": self.account.uuid,
            "token": self.account.token,
            "userid": self.account.uid,
            "p_appid": "10",
            "version_name": APP_VERSION,
        })
        return COINHOME_HOST + "/coin-home/" + path + "?" + query

    def post(self, path: str, body: dict):
        response = self.session.post(
            self._url(path), headers=self._headers(),
            data=json.dumps(body, separators=(",", ":")).encode(), timeout=TIMEOUT,
        )
        try:
            return response.json()
        except ValueError:
            return {"code": -1, "msg": "non-json http=%s" % response.status_code}

    def login(self) -> bool:
        result = self.post("login/loginMgc", {
            "gameType": COINHOME_GAME_TYPE,
            "activityId": COINHOME_ACTIVITY_ID,
            "mtDeviceId": self.account.uuid,
            "innerSource": "-999",
            "mtUserId": int(self.account.uid),
            "nonceStr": nonce(),
            "mtToken": self.account.token,
        })
        access_token = result.get("accessToken")
        if access_token:
            self.ac_token = access_token
            return True
        return False

    def msg(self, path: str, data=None):
        body = {
            "activityId": COINHOME_ACTIVITY_ID,
            "clientType": 4,
            "ci": 20,
            "gameVersion": 91,
            "versionName": "rush",
            "innerSource": "-999",
            "acToken": self.ac_token,
            "data": data or {},
        }
        return self.post("msg/" + path, body)

    def balance(self):
        result = self.msg("mtb/info")
        return ((result.get("data") or {}).get("mtbNum")) if result.get("code") == 0 else None

    def front_tasks(self):
        result = self.msg("task/front_config", {"scenes": [3]})
        if result.get("code") != 0:
            return []
        return ((result.get("data") or {}).get("taskFrontConfigList")) or []

    def do_task(self, task_id):
        return self.msg("task/complete_and_reward", {"taskId": task_id})

    def claim_task(self, task_id):
        return self.msg("task/reward", {"taskId": task_id})

    def tomorrow_info(self):
        return self.msg("tomorrow_reward/info")

    def tomorrow_receive(self):
        return self.msg("tomorrow_reward/receive")


def run_coinhome_section(account: Account) -> bool:
    log_info("—— 币中心 ——")
    client = CoinHomeClient(account)
    section_ok = True
    if not client.login():
        log_warn("loginMgc 未返回 acToken（账号可能已在登录态），继续尝试")
    balance_before = client.balance()
    if balance_before is None:
        # 余额属于观测数据：读失败只记警告，不参与成败判定（铁律 #17）
        log_warn("  币中心登录或余额查询失败（观测数据，不影响本次判定）")
    else:
        account.summary["币中心(前)"] = balance_before

    tasks = client.front_tasks()
    done_count, gained = 0, 0
    for task in tasks:
        task_id = task.get("taskId")
        if not task_id:
            continue
        if task.get("type") != 103:
            continue
        status = task.get("taskStatus")
        if status == 4:
            continue
        if CHECK_MODE:
            log_info("  [只读] 任务 %s 可执行" % task_id)
            continue
        result = client.claim_task(task_id) if status == 3 else client.do_task(task_id)
        code = result.get("code")
        if code == 0:
            rewards = ((result.get("data") or {}).get("rewardList")) or []
            num = sum(int(r.get("num", 0)) for r in rewards if isinstance(r, dict)) or 0
            gained += num
            done_count += 1
            log_ok("  任务 %s 完成 +%d 币" % (task_id, num))
        elif code == 3024:
            log_info("  任务 %s 今日已达上限" % task_id)
        else:
            log_warn("  任务 %s 返回 code=%s %s" % (task_id, code, str(result.get("msg"))[:40]))
            section_ok = False
        time.sleep(random.uniform(1.0, 2.0))

    try:
        info = client.tomorrow_info()
        data = info.get("data") or {}
        rewards = (((data.get("tomorrowRewardInfo") or {}).get("todayRewards"))) or []
        if rewards and info.get("code") == 0 and not CHECK_MODE:
            result = client.tomorrow_receive()
            if result.get("code") == 0:
                log_ok("  明日奖励已领取")
        elif rewards:
            log_info("  [只读] 有明日奖励可领")
    except Exception as e:
        log_warn("  明日奖励查询失败：%s" % e)

    balance_after = client.balance()
    if balance_after is not None:
        account.summary["币中心(后)"] = balance_after
        if balance_before is not None:
            log_info("  币中心余额 %s → %s（本轮 %+d）"
                     % (balance_before, balance_after, balance_after - balance_before))
    if done_count == 0 and gained == 0 and not CHECK_MODE:
        log_info("  无可做的浏览任务（可能今日已做满）")
    return section_ok


# ============================ 笔笔返 ============================


class PaybonusClient:
    """美团「笔笔返」：查可领气泡并批量领取。"""

    def __init__(self, account: Account):
        self.account = account
        self.session = account.session()

    def _headers(self):
        referer = ("https://npay.meituan.com/fup/cashback/index.html?"
                   "from=fup_app-fup-meituanbiqiandao_694967&f=android&token=%s&userid=%s"
                   % (self.account.token, self.account.uid))
        return {
            "User-Agent": WEB_UA,
            "Content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "*/*",
            "Origin": "https://npay.meituan.com",
            "X-Requested-With": "com.sankuai.meituan",
            "Referer": referer,
        }

    def _form(self, extra=None):
        form = {
            "nb_app": "group",
            "nb_appversion": APP_VERSION,
            "nb_channel": "common",
            "nb_ci": "20",
            "nb_deviceid": self.account.uuid,
            "nb_osversion": OS_VERSION,
            "nb_platform": "android",
            "nb_uuid": self.account.uuid,
            "nb_version": "1.0.0",
            "nb_location": LOCATION,
            "userId": self.account.uid,
        }
        form.update(extra or {})
        return form

    def post(self, endpoint: str, extra=None):
        response = self.session.post(
            PAYBONUS_HOST + endpoint, headers=self._headers(),
            data=self._form(extra), timeout=TIMEOUT,
        )
        try:
            return response.json()
        except ValueError:
            return {"status": "fail", "http": response.status_code}

    def balance(self):
        result = self.post("balance")
        try:
            return int((result.get("data") or {}).get("bonusBalance") or 0)
        except (TypeError, ValueError):
            return -1

    def overview(self):
        return self.post("overviewV5")

    def collect(self, bonus_ids):
        return self.post("batchCollect", {
            "bonusIds": ",".join(bonus_ids), "taskIds": "", "needRisk": "true"})


def run_paybonus_section(account: Account) -> bool:
    log_info("—— 笔笔返 ——")
    client = PaybonusClient(account)
    before = client.balance()
    if before >= 0:
        log_info("  领前余额 %s" % before)
    try:
        overview = client.overview()
    except Exception as e:
        log_error("  overviewV5 失败：%s" % e)
        return False
    bonus_ids, seen = [], set()
    for item in (((overview.get("data") or {}).get("bonusList")) or []):
        if not isinstance(item, dict):
            continue
        value = item.get("bonusIds") or item.get("bonusIdStr")
        if isinstance(value, list):
            seq = [str(x) for x in value if x]
        elif isinstance(value, str) and value:
            seq = [x for x in value.split(",") if x]
        else:
            seq = []
        for bonus_id in seq:
            if bonus_id not in seen:
                seen.add(bonus_id)
                bonus_ids.append(bonus_id)
    if not bonus_ids:
        log_info("  没有可领气泡")
        return True
    log_info("  发现 %d 个待领气泡" % len(bonus_ids))
    if CHECK_MODE:
        log_info("  [只读] 跳过领取")
        return True
    result = client.collect(bonus_ids)
    data = result.get("data") or {}
    section_ok = True
    if result.get("status") == "success":
        log_ok("  领取结果：%s" % (data.get("message") or "已提交"))
    else:
        log_warn("  领取返回异常：%s" % str(result)[:80])
        section_ok = False
    time.sleep(1)
    after = client.balance()
    if before >= 0 and after >= 0:
        account.summary["笔笔返增量"] = after - before
        log_info("  余额 %s → %s（%+d）" % (before, after, after - before))
    return section_ok


# ============================ 主流程 ============================


def run_account(account: Account) -> bool:
    """跑完一个账号的各个板块；任一板块抛异常或返回失败即记该账号失败。"""
    log_info("=" * 46)
    log_info("账号：%s（uid %s）%s"
             % (account.name, mask(account.uid), "[只读模式]" if CHECK_MODE else ""))
    all_ok = True
    for section_name, section_func in (
        ("币中心", run_coinhome_section),
        ("笔笔返", run_paybonus_section),
    ):
        if stop_requested():
            log_warn("收到停止信号，跳过剩余板块")
            break
        try:
            if not section_func(account):
                all_ok = False
        except Exception as e:
            all_ok = False
            log_error("%s板块异常：%s" % (section_name, str(e)[:120]))
        time.sleep(random.uniform(1.5, 3.0))
    if account.summary:
        log_info("汇总：" + " / ".join("%s=%s" % (k, v) for k, v in account.summary.items()))
    return all_ok


def main() -> int:
    reset_stop()
    log_info("=" * 46)
    log_info("🚀 美团签到 开始执行 %s%s"
             % (time.strftime("%Y-%m-%d %H:%M:%S"), "（只读模式）" if CHECK_MODE else ""))
    log_info("=" * 46)
    accounts = load_accounts()
    if not accounts:
        message = ("未配置账号。请设置 MT_TOKEN/MT_USER_ID/MT_UUID "
                   "或 MT_ACCOUNTS（多行 备注|token|uid|uuid|代理）")
        log_error(message)
        # 配置错误按「失败」走推送开关，和汇总通知保持一致：关掉推送时不发，只在失败才推送时照发
        if should_send_notify(1):
            send_notify("❌ 美团签到 配置错误", message)
        return 1
    random.shuffle(accounts)
    results = []
    for index, account in enumerate(accounts):
        if stop_requested():
            log_warn("收到停止信号，停止后续账号")
            break
        if not account.token or not account.uid:
            log_warn("账号 %s 缺 token/uid，跳过" % account.name)
            results.append({"name": account.name, "ok": False, "summary": {}})
            continue
        proxy = resolve_proxy(account.proxy)
        if proxy:
            log_info("🌐 账号 %s 使用代理: %s" % (account.name, mask_proxy(proxy)))
        else:
            log_info("🌐 账号 %s 网络: 直连（未配置代理）" % account.name)
        ok_flag = run_account(account)
        results.append({"name": account.name, "ok": ok_flag, "summary": dict(account.summary)})
        if index < len(accounts) - 1 and not stop_requested():
            time.sleep(random.uniform(3.0, 5.0))
    success_count = sum(1 for item in results if item["ok"])
    fail_count = len(results) - success_count
    lines = ["# 美团签到 - 执行报告",
             "⏰ 执行时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
             "📊 总计 %d 个账号，✅ 成功 %d，❌ 失败 %d"
             % (len(results), success_count, fail_count)]
    for item in results:
        status = "✅ 正常" if item["ok"] else "❌ 异常"
        detail = " / ".join("%s=%s" % (k, v) for k, v in item["summary"].items()) or "无数据"
        lines.append("- **[%s]** %s：%s" % (item["name"], status, detail))
    report = "\n".join(lines)
    print("\n" + report + "\n")
    log_info("==== 完成 - 成功 %d/%d ====" % (success_count, len(results)))
    if should_send_notify(fail_count):
        send_notify(notify_title("美团签到", success_count, len(results)), report)
    # 退出码策略：全失败 exit(1)，部分失败/全成功 exit(0)（与仓库其他脚本一致）
    return 0 if success_count > 0 else 1


if __name__ == "__main__":
    install_signal_handlers()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log_warn("手动中断")
        sys.exit(130)
