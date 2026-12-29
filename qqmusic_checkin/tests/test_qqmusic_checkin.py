"""qqmusic_checkin 新增「兑好礼任务 / 金币兑换任务」模块单元测试（全部打桩，不发真实请求）。

运行：python -m unittest discover -s qqmusic_checkin/tests -v
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import qqmusic_checkin as mod


def _module_node(module_id, tasks):
    return {"code": 0, "data": {
        "retCode": 0, "retMsg": "",
        "taskModules": {module_id: {"ID": module_id, "TaskList": tasks}},
    }}


EXCHANGE_FLOORS = [{
    "Fid": 115, "FloorType": 100030, "FloorTitle": "秒杀热兑",
    "ItemList": [{"ResourceConf": '{"ItemList": [{"ResourceConf": "{\\"cost\\": 20, '
                                 '\\"status\\": 1, \\"productID\\": \\"1001\\", '
                                 '\\"skuID\\": \\"2001\\", '
                                 '\\"item\\": {\\"name\\": \\"咖啡杯\\"}}"}, '
                                 '{"ResourceConf": "{\\"cost\\": 80, \\"status\\": 1, '
                                 '\\"productID\\": \\"1002\\", \\"skuID\\": \\"2002\\", '
                                 '\\"item\\": {\\"name\\": \\"贵的\\"}}"}]}'}],
}]


def _task_node(task_id, state, finished=0, max_times=1, progress=0):
    return {"code": 0, "data": {
        "retCode": 0, "retMsg": "",
        "taskInfos": {task_id: {"ID": task_id, "State": state, "Progress": progress,
                                "TaskFinishTime": finished, "TaskMaxTimes": max_times}},
    }}


class FakeClient:
    """按 (module, method) 分发；记录所有调用；按需返回预设回包。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def signed(self, module, method, param=None, req_key="req_0",
               comm_extra=None, cgi_key=""):
        self.calls.append((module, method, dict(param or {}), dict(comm_extra or {})))
        handler = self.routes.get((module, method))
        if handler is None:
            raise AssertionError("未预期的接口调用：{}.{} {}".format(module, method, param))
        return handler(param or {})


class ExchangeCandidatesTest(unittest.TestCase):
    def test_parses_nested_resource_conf_and_filters(self):
        floors = [{
            "Fid": 115, "FloorType": 100030, "FloorTitle": "秒杀热兑",
            "ItemList": [{"ResourceConf": '{"ItemList": [{"ResourceConf": "{\\"cost\\": 20, '
                                         '\\"status\\": 1, \\"productID\\": \\"1001\\", '
                                         '\\"skuID\\": \\"2001\\", '
                                         '\\"item\\": {\\"name\\": \\"咖啡杯\\"}}"}, '
                                         '{"ResourceConf": "{\\"cost\\": 10, \\"status\\": 1, '
                                         '\\"productID\\": \\"1002\\", \\"skuID\\": \\"2002\\", '
                                         '\\"item\\": {\\"name\\": \\"绿钻1天\\"}}"}, '
                                         '{"ResourceConf": "{\\"cost\\": 1, \\"status\\": 3, '
                                         '\\"productID\\": \\"1003\\", \\"skuID\\": \\"2003\\", '
                                         '\\"item\\": {\\"name\\": \\"已抢光\\"}}"}, '
                                         '{"ResourceConf": "{\\"cost\\": 100, \\"status\\": 1, '
                                         '\\"productID\\": \\"0\\", \\"skuID\\": \\"0\\", '
                                         '\\"item\\": {\\"name\\": \\"特殊商品\\"}}"}]}'}],
        }]
        got = mod.AppTasks._exchange_candidates(floors)
        self.assertEqual([c["name"] for c in got], ["绿钻1天", "咖啡杯"])
        self.assertEqual(got[0]["cost"], 10)
        self.assertEqual(got[0]["productID"], "1002")
        self.assertEqual(got[0]["skuID"], "2002")


class MallTaskTest(unittest.TestCase):
    def _build(self):
        state = {
            "1QVp8a": {"State": 1, "Finish": 0, "Max": 2, "Type": 1005, "Name": "浏览商城", "Value": 50},
            "Z1zRLPc": {"State": 1, "Finish": 0, "Max": 1, "Type": 1006, "Name": "查看商品", "Value": 30},
            "Zh70vq": {"State": 2, "Finish": 0, "Max": 1, "Type": 34, "Name": "兑换商品", "Value": 30},
        }

        def snapshot():
            out = []
            for tid, st in state.items():
                out.append({"ID": tid, "Name": st["Name"], "Type": st["Type"],
                            "State": st["State"], "Progress": 1 if st["State"] == 2 else 0,
                            "TaskFinishTime": st["Finish"], "TaskMaxTimes": st["Max"],
                            "PrizeList": [{"Type": 12, "Value": st["Value"]}]})
            return out

        def task_info(param):
            tid = param["taskIDs"][0]
            st = state[tid]
            return _task_node(tid, st["State"], st["Finish"], st["Max"],
                              progress=1 if st["State"] == 2 else 0)

        def report(param):
            st = state[param["taskID"]]
            if st["State"] != 1:
                raise AssertionError("重复上报：{}".format(param["taskID"]))
            st["State"] = 2
            return {"code": 0, "data": {"retCode": 0, "retMsg": "",
                                        "taskStatusInfo": {"State": 2, "Progress": 1}}}

        def award(param):
            tid = param["TaskID"]
            st = state[tid]
            if st["State"] != 2:
                raise AssertionError("未完成就领奖：{}".format(tid))
            st["Finish"] += 1
            st["State"] = 3 if st["Finish"] >= st["Max"] else 1
            return {"code": 0, "data": {"retCode": 0, "retMsg": "", "awardValue": st["Value"]}}

        routes = {
            (mod.MOD_ACT_TASK, "GetTaskModules"): lambda p: _module_node(mod.MALL_TASK_MODULE_ID, snapshot()),
            (mod.MOD_ACT_TASK, "TaskActDataReport"): report,
            (mod.MOD_ACT_TASK, "AwardTaskPrize"): award,
            (mod.MOD_ACT_TASK, "GetTaskInfos"): task_info,
        }
        return FakeClient(routes), state

    def test_check_only_does_not_write(self):
        client, _ = self._build()
        box = mod.AppTasks(client, mod.Logger())
        res = box.mall_task(check_only=True)
        self.assertTrue(res.ok)
        self.assertTrue(res.skipped)
        self.assertEqual([c[1] for c in client.calls], ["GetTaskModules"])

    def test_full_loop_reports_and_claims(self):
        client, state = self._build()
        box = mod.AppTasks(client, mod.Logger())
        res = box.mall_task(check_only=False)
        self.assertTrue(res.ok, res.detail)
        # 浏览商城 50×2 + 查看商品 30×1 + 兑换商品 30×1
        self.assertEqual(res.coins, 160)
        self.assertEqual(state["1QVp8a"]["Finish"], 2)
        self.assertEqual(state["Z1zRLPc"]["Finish"], 1)
        self.assertEqual(state["Zh70vq"]["State"], 3)
        methods = [c[1] for c in client.calls]
        self.assertEqual(methods.count("TaskActDataReport"), 3)
        self.assertEqual(methods.count("AwardTaskPrize"), 4)
        # 上报走 H5 同款 actData=1
        report_params = [c[2] for c in client.calls if c[1] == "TaskActDataReport"]
        self.assertTrue(all(p.get("actData") == 1 for p in report_params))


class CoinExchangeTaskTest(unittest.TestCase):
    def _routes(self, task_list, state_after=2):
        def module(param):
            return _module_node(mod.NEW_USER_TASK_MODULE_ID, task_list)

        def floors(param):
            return {"code": 0, "data": {"retCode": 0, "RetCode": 0, "Floors": EXCHANGE_FLOORS}}

        def place_order(param):
            place_order.param = param
            return {"code": 0, "data": {"retCode": 0, "retMsg": "", "order": {"id": "test-order"}}}

        def task_info(param):
            return _task_node(param["taskIDs"][0], state_after, 0, 1, progress=1 if state_after == 2 else 0)

        def award(param):
            return {"code": 0, "data": {"retCode": 0, "retMsg": "", "awardValue": 200}}

        return {
            (mod.MOD_ACT_TASK, "GetTaskModules"): module,
            (mod.MOD_FLOOR, "GetFloors"): floors,
            ("ark.tradecgi.TradeCgi", "PlaceOrder"): place_order,
            (mod.MOD_ACT_TASK, "GetTaskInfos"): task_info,
            (mod.MOD_ACT_TASK, "AwardTaskPrize"): award,
        }

    @staticmethod
    def _task(state=1, type_num=30):
        return [{"ID": "fyBpa", "Name": "金币兑换任务", "Type": type_num, "State": state,
                 "TaskFinishTime": 0, "TaskMaxTimes": 1, "PrizeList": [{"Type": 12, "Value": 200}]}]

    def test_no_task_skipped(self):
        routes = {(mod.MOD_ACT_TASK, "GetTaskModules"):
                  lambda p: _module_node(mod.NEW_USER_TASK_MODULE_ID, [])}
        client = FakeClient(routes)
        res = mod.AppTasks(client, mod.Logger()).coin_exchange_task()
        self.assertTrue(res.ok)
        self.assertTrue(res.skipped)

    def test_state1_places_order_and_claims(self):
        routes = self._routes(self._task(state=1))
        client = FakeClient(routes)
        res = mod.AppTasks(client, mod.Logger()).coin_exchange_task()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.coins, 200)
        order_calls = [c for c in client.calls if c[1] == "PlaceOrder"]
        self.assertEqual(len(order_calls), 1)
        module, _method, param, comm = order_calls[0]
        self.assertEqual(module, "ark.tradecgi.TradeCgi")
        self.assertEqual(param["points"], 20)
        self.assertEqual(param["totalAmount"], 0)
        self.assertEqual(param["items"], [{"productID": "1001", "skuID": "2001", "quantity": 1}])
        self.assertEqual(comm.get("ark_business"), "ads_earning")

    def test_cost_over_limit_skipped_without_order(self):
        routes = self._routes(self._task(state=1))
        client = FakeClient(routes)
        with mock.patch.object(mod, "EXCHANGE_MAX_COST", 5):
            res = mod.AppTasks(client, mod.Logger()).coin_exchange_task()
        self.assertTrue(res.ok)
        self.assertTrue(res.skipped)
        self.assertEqual([c[1] for c in client.calls], ["GetTaskModules", "GetFloors"])

    def test_check_only_no_order(self):
        routes = self._routes(self._task(state=1))
        client = FakeClient(routes)
        res = mod.AppTasks(client, mod.Logger()).coin_exchange_task(check_only=True)
        self.assertTrue(res.skipped)
        self.assertNotIn("PlaceOrder", [c[1] for c in client.calls])

    def test_state2_only_claims(self):
        routes = self._routes(self._task(state=2))
        client = FakeClient(routes)
        res = mod.AppTasks(client, mod.Logger()).coin_exchange_task()
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.coins, 200)
        self.assertEqual([c[1] for c in client.calls], ["GetTaskModules", "AwardTaskPrize"])


if __name__ == "__main__":
    unittest.main()


class NotifyAndProxyHelpersTest(unittest.TestCase):
    def test_notify_title_tiers(self):
        self.assertEqual(mod.notify_title("QQ音乐签到", 2, 2), "✅ QQ音乐签到 全部成功（2/2）")
        self.assertEqual(mod.notify_title("QQ音乐签到", 1, 2), "⚠️ QQ音乐签到 部分成功（1/2）")
        self.assertEqual(mod.notify_title("QQ音乐签到", 0, 2), "❌ QQ音乐签到 全部失败（0/2）")

    def test_resolve_proxy_priority(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(mod.resolve_proxy(), ("", "直连"))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://p:1"}, clear=True):
            self.assertEqual(mod.resolve_proxy(), ("http://p:1", "HTTPS_PROXY"))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://p:1", "QQMUSIC_PROXY": "direct"}, clear=True):
            self.assertEqual(mod.resolve_proxy(), ("", "QQMUSIC_PROXY=直连"))
        with mock.patch.dict(os.environ, {"QQMUSIC_PROXY": "http://s:2"}, clear=True):
            self.assertEqual(mod.resolve_proxy(), ("http://s:2", "QQMUSIC_PROXY"))

    def test_notify_enabled(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(mod.notify_enabled())
        with mock.patch.dict(os.environ, {"QQMUSIC_NOTIFY": "false"}, clear=True):
            self.assertFalse(mod.notify_enabled())
        with mock.patch.dict(os.environ, {"QQMUSIC_PUSH": "0"}, clear=True):
            self.assertFalse(mod.notify_enabled())


class BusinessCodeToleranceTest(unittest.TestCase):
    """业务码/安全验证码不应被误报为登录失效或任务失败。"""

    def test_check_error_message_not_auth_failed(self):
        with self.assertRaises(mod.QMError) as ctx:
            mod.QMClient._check(None, {"code": 0}, {"code": 14822158}, "RenewalPlaySignIn")
        self.assertEqual(ctx.exception.code, mod.CODE_VIP_SIGN_INELIGIBLE)
        self.assertIn("业务码", str(ctx.exception))
        self.assertNotIn("鉴权失败", str(ctx.exception))

    def test_login_expired_still_raises(self):
        with self.assertRaises(mod.LoginExpired):
            mod.QMClient._check(None, {"code": 0}, {"code": 2000}, "Test")
        with self.assertRaises(mod.LoginExpired):
            mod.QMClient._check(None, {"code": 1000}, {"code": 0}, "Test")

    def _month_data(self, param):
        return {"code": 0, "data": {"days": [{"day": 1, "signInStatus": 1}],
                                    "signInDays": 0}}

    def test_vip_sign_ineligible_is_skipped(self):
        def sign_in(param):
            raise mod.QMError("RenewalPlaySignIn 返回业务码（outer=0 inner=14822158）",
                              mod.CODE_VIP_SIGN_INELIGIBLE)

        routes = {
            (mod.MOD_SIGN, "GetMonthSignInData"): self._month_data,
            (mod.MOD_SIGN, "RenewalPlaySignIn"): sign_in,
        }
        res = mod.Tasks(FakeClient(routes), mod.Logger()).vip_sign()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("14822158", res.detail)
        self.assertNotIn("失败", res.detail)

    def test_vip_sign_already_signed_code_is_skipped(self):
        def sign_in(param):
            raise mod.QMError("RenewalPlaySignIn 返回业务码（outer=0 inner=14822150）",
                              mod.CODE_ALREADY_SIGNED)

        routes = {
            (mod.MOD_SIGN, "GetMonthSignInData"): self._month_data,
            (mod.MOD_SIGN, "RenewalPlaySignIn"): sign_in,
        }
        res = mod.Tasks(FakeClient(routes), mod.Logger()).vip_sign()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("今日已签", res.detail)

    def test_vip_lottery_ineligible_is_skipped(self):
        def draw(param):
            raise mod.QMError("DrawVipRenewActivity 返回业务码（outer=0 inner=14816513）",
                              mod.CODE_VIP_LOTTERY_INELIGIBLE)

        routes = {
            (mod.MOD_RENEW_LOTTERY, "QueryVipRenewDrawInfo"):
                lambda p: {"code": 0, "data": {"lotteryCount": 1}},
            (mod.MOD_RENEW_LOTTERY, "DrawVipRenewActivity"): draw,
        }
        res = mod.Tasks(FakeClient(routes), mod.Logger()).vip_lottery()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("14816513", res.detail)
        self.assertNotIn("失败", res.detail)

    def test_daily_task_claim_verify_required_is_skipped(self):
        tasks = [
            {"ID": "Z1DhoMK", "Type": 8000, "Name": "去小程序听歌5分钟", "State": 2,
             "PrizeList": [{"Type": 12, "Value": 30}]},
            {"ID": "2aFHxa", "Type": 1001, "Name": "通知权限开启领金币", "State": 2,
             "PrizeList": [{"Type": 12, "Value": 20}]},
        ]
        floors = {"code": 0, "data": {"Floors": [{"Fid": 193, "ItemList": [
            {"ResourceConf": {"ActID": "Z1NRf2o",
                              "ActTaskModule": {"TaskList": tasks}}}]}]}}

        class Client(FakeClient):
            def app(self, module, method, param=None, **kwargs):
                self.calls.append((module, method, dict(param or {}), {}))
                if method == "GetFloors":
                    return floors
                if method == "AwardTaskPrize":
                    raise mod.QMError("AwardTaskPrize 返回业务码（outer=0 inner=109999）",
                                      mod.CODE_NEED_VERIFY)
                raise AssertionError("未预期调用：{}".format(method))

        client = Client({})
        res = mod.Tasks(client, mod.Logger()).daily_task_claim()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("安全验证", res.detail)
        self.assertIn("109999", res.detail)
        self.assertNotIn("领取失败", res.detail)
        # 命中 109999 后停止后续领奖请求
        self.assertEqual([c[1] for c in client.calls].count("AwardTaskPrize"), 1)

    def test_app_task_claim_verify_required_is_skipped(self):
        def award(param):
            raise mod.QMError("AwardTaskPrize 返回业务码（outer=0 inner=109999）",
                              mod.CODE_NEED_VERIFY)

        client = FakeClient({(mod.MOD_ACT_TASK, "AwardTaskPrize"): award})
        tasks = [{"ID": "26EIHk", "_actID": "Z1NRf2o", "State": 2, "Name": "定时领金币",
                  "PrizeList": [{"Type": 12, "Value": 24}]}]
        res = mod.AppTasks(client, mod.Logger())._claim_ready(tasks, "App任务领奖", False)
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("安全验证", res.detail)
        self.assertNotIn("失败", res.detail)

    def test_mall_task_verify_required_is_not_failure(self):
        tasks = [{"ID": "1QVp8a", "Name": "浏览商城", "Type": 1005, "State": 2,
                  "TaskFinishTime": 0, "TaskMaxTimes": 3,
                  "PrizeList": [{"Type": 12, "Value": 50}]}]
        routes = {
            (mod.MOD_ACT_TASK, "GetTaskModules"):
                lambda p: _module_node(mod.MALL_TASK_MODULE_ID, tasks),
            (mod.MOD_ACT_TASK, "AwardTaskPrize"):
                lambda p: (_ for _ in ()).throw(mod.QMError(
                    "AwardTaskPrize 返回业务码（outer=0 inner=109999）", mod.CODE_NEED_VERIFY)),
        }
        client = FakeClient(routes)
        res = mod.AppTasks(client, mod.Logger()).mall_task()
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.skipped)
        self.assertIn("安全验证", res.detail)
        self.assertNotIn("失败", res.detail)
