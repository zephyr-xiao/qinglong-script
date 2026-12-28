# -*- coding: utf-8 -*-
"""meituan_checkin 单元测试（不发真实请求）。

覆盖：账号解析、uuid 稳定派生、设备指纹环境变量覆盖、代理优先级、
通知标题与推送开关、币中心与笔笔返板块分支、配置错误退出码。

运行：
    cd meituan_checkin
    python -m unittest discover -s tests -v
"""

import importlib
import io
import os
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests as _real_requests
except ImportError:
    _real_requests = None

try:
    import meituan_common as common  # noqa: E402
    import meituan_daily as daily  # noqa: E402
except SystemExit:
    # 本机无 requests 时脚本会 print 提示并 sys.exit；打桩后重新加载
    if _real_requests is None:
        stub = types.ModuleType("requests")
        stub.Session = object
        stub.exceptions = types.SimpleNamespace(RequestException=Exception, SSLError=Exception)
        sys.modules["requests"] = stub
        import meituan_common as common  # noqa: E402
        import meituan_daily as daily  # noqa: E402
    else:
        raise


class TestAccountParsing(unittest.TestCase):
    def test_derive_uuid_stable(self):
        first = common.derive_uuid("10086")
        second = common.derive_uuid("10086")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        self.assertEqual(first, first.upper())
        self.assertNotEqual(first, common.derive_uuid("10087"))

    def test_multi_accounts(self):
        env = {"MT_ACCOUNTS": "主号|tok123|10086|UUIDABC|http://p:1\n"
                             "小号|tok456|10087\n"
                             "bad-line\n"
                             "# 注释\n"}
        with mock.patch.dict(os.environ, env, clear=True):
            accounts = common.load_accounts()
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0].name, "主号")
        self.assertEqual(accounts[0].token, "tok123")
        self.assertEqual(accounts[0].uid, "10086")
        self.assertEqual(accounts[0].uuid, "UUIDABC")
        self.assertEqual(accounts[0].proxy, "http://p:1")
        self.assertEqual(accounts[1].name, "小号")
        self.assertEqual(accounts[1].uuid, common.derive_uuid("10087"))
        self.assertEqual(accounts[1].proxy, "")

    def test_single_account(self):
        env = {"MT_TOKEN": "tok", "MT_USER_ID": "10086", "MT_UUID": "U1", "MT_PROXY": "http://p"}
        with mock.patch.dict(os.environ, env, clear=True):
            accounts = common.load_accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].name, "主号")
        self.assertEqual(accounts[0].uuid, "U1")
        self.assertEqual(accounts[0].proxy, "http://p")

    def test_multi_takes_precedence(self):
        env = {"MT_ACCOUNTS": "A|tokA|1", "MT_TOKEN": "tok", "MT_USER_ID": "10086"}
        with mock.patch.dict(os.environ, env, clear=True):
            accounts = common.load_accounts()
        self.assertEqual([a.name for a in accounts], ["A"])

    def test_empty(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(common.load_accounts(), [])


class TestEnvOverrides(unittest.TestCase):
    ENV_NAMES = ("MT_APP_UA", "MT_WEB_UA", "MT_APP_VERSION", "MT_OS_VERSION", "MT_PRAGMA_OS",
                 "MT_YODA_VERSION", "MT_LOCATION", "MT_TIMEOUT")

    def setUp(self):
        self._saved = {name: os.environ.pop(name, None) for name in self.ENV_NAMES}
        importlib.reload(common)

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        importlib.reload(common)

    def test_defaults(self):
        self.assertTrue(common.APP_UA.startswith("AiMeiTuan /OnePlus-15-PGP110"))
        self.assertEqual(common.APP_VERSION, "12.70.402")
        self.assertIn("12.70.402", common.PRAGMA_OS)

    def test_override(self):
        env = {
            "MT_APP_UA": "test-app-ua",
            "MT_WEB_UA": "test-web-ua",
            "MT_APP_VERSION": "9.9.9",
            "MT_OS_VERSION": "14",
            "MT_YODA_VERSION": "7.8.9",
            "MT_LOCATION": "1_2",
            "MT_TIMEOUT": "5",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            importlib.reload(common)
            self.assertEqual(common.APP_UA, "test-app-ua")
            self.assertEqual(common.WEB_UA, "test-web-ua")
            self.assertEqual(common.APP_VERSION, "9.9.9")
            self.assertEqual(common.OS_VERSION, "14")
            self.assertEqual(common.PRAGMA_OS, "MApi 1.1 com.sankuai.meituan 9.9.9 Oppo1 PGP110; Android 14")
            self.assertEqual(common.YODA_VERSION, "7.8.9")
            self.assertEqual(common.LOCATION, "1_2")
            self.assertEqual(common.TIMEOUT, 5)


class TestProxyAndMask(unittest.TestCase):
    def test_resolve_proxy_priority(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://env:1"}, clear=True):
            self.assertEqual(common.resolve_proxy("http://account:2"), "http://account:2")
            self.assertEqual(common.resolve_proxy(""), "http://env:1")
            self.assertEqual(common.resolve_proxy("none"), "")
            self.assertEqual(common.resolve_proxy("direct"), "")
            self.assertEqual(common.resolve_proxy("off"), "")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(common.resolve_proxy(""), "")

    def test_build_session(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            session = common.build_session("http://1.2.3.4:8080")
            self.assertFalse(session.trust_env)
            self.assertEqual(session.proxies.get("http"), "http://1.2.3.4:8080")
            self.assertEqual(session.proxies.get("https"), "http://1.2.3.4:8080")
            plain = common.build_session("")
            self.assertEqual(plain.proxies, {})

    def test_mask(self):
        self.assertEqual(common.mask("12345678"), "12****78")
        self.assertEqual(common.mask("ab"), "a*")
        self.assertEqual(common.mask(""), "****")
        self.assertEqual(common.mask_proxy("http://user:pass@host:8080"), "http://***@host:8080")
        self.assertEqual(common.mask_proxy("http://host:8080"), "http://host:8080")
        self.assertEqual(common.mask_proxy(""), "")


class TestNotify(unittest.TestCase):
    def test_notify_title(self):
        self.assertEqual(common.notify_title("美团签到", 2, 2), "✅ 美团签到 全部成功（2/2）")
        self.assertEqual(common.notify_title("美团签到", 1, 2), "⚠️ 美团签到 部分成功（1/2）")
        self.assertEqual(common.notify_title("美团签到", 0, 2), "❌ 美团签到 全部失败（0/2）")
        self.assertEqual(common.notify_title("美团签到", 0, 0), "⚠️ 美团签到 未执行（0/0）")

    def test_should_send_notify(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(common.should_send_notify(0))
        with mock.patch.dict(os.environ, {"MT_NOTIFY": "false"}, clear=True):
            self.assertFalse(common.should_send_notify(0))
        with mock.patch.dict(os.environ, {"MT_NOTIFY_ONLY_FAIL": "true"}, clear=True):
            self.assertFalse(common.should_send_notify(0))
            self.assertTrue(common.should_send_notify(1))


class FakeCoinHomeClient:
    def __init__(self, account):
        self.account = account
        self.calls = []

    def login(self):
        return True

    def balance(self):
        return 100

    def front_tasks(self):
        return [
            {"taskId": 1, "type": 103, "taskStatus": 1},
            {"taskId": 2, "type": 103, "taskStatus": 3},
            {"taskId": 3, "type": 103, "taskStatus": 4},
            {"taskId": 4, "type": 999, "taskStatus": 1},
        ]

    def do_task(self, task_id):
        self.calls.append(("do", task_id))
        return {"code": 0, "data": {"rewardList": [{"num": 5}]}}

    def claim_task(self, task_id):
        self.calls.append(("claim", task_id))
        return {"code": 0, "data": {"rewardList": [{"num": 3}]}}

    def tomorrow_info(self):
        return {"code": 0, "data": {"tomorrowRewardInfo": {"todayRewards": [1]}}}

    def tomorrow_receive(self):
        self.calls.append(("tomorrow", None))
        return {"code": 0}


class FakePaybonusClient:
    def __init__(self, account):
        self.account = account
        self.collected = []
        self.balance_value = 10

    def balance(self):
        value = self.balance_value
        self.balance_value = 15
        return value

    def overview(self):
        return {"data": {"bonusList": [{"bonusIds": ["a", "b"]}, {"bonusIdStr": "b,c"}]}}

    def collect(self, bonus_ids):
        self.collected = list(bonus_ids)
        return {"status": "success", "data": {"message": "ok"}}


class TestDailySections(unittest.TestCase):
    def setUp(self):
        self._sleep_patch = mock.patch.object(daily.time, "sleep", lambda *_: None)
        self._sleep_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()

    def test_coinhome_section(self):
        account = common.Account("主号", "tok", "10086", "", "")
        with mock.patch.object(daily, "CoinHomeClient", FakeCoinHomeClient), \
                mock.patch.object(daily, "CHECK_MODE", False):
            self.assertTrue(daily.run_coinhome_section(account))
        self.assertEqual(account.summary["币中心(前)"], 100)
        self.assertEqual(account.summary["币中心(后)"], 100)

    def test_coinhome_check_mode_skips_write(self):
        account = common.Account("主号", "tok", "10086", "", "")
        created = []

        def factory(ac):
            client = FakeCoinHomeClient(ac)
            created.append(client)
            return client

        with mock.patch.object(daily, "CoinHomeClient", factory), \
                mock.patch.object(daily, "CHECK_MODE", True):
            self.assertTrue(daily.run_coinhome_section(account))
        self.assertEqual(created[0].calls, [])

    def test_coinhome_balance_failure_is_warning(self):
        class BalanceFailClient(FakeCoinHomeClient):
            def balance(self):
                return None

        account = common.Account("主号", "tok", "10086", "", "")
        with mock.patch.object(daily, "CoinHomeClient", BalanceFailClient), \
                mock.patch.object(daily, "CHECK_MODE", False):
            self.assertTrue(daily.run_coinhome_section(account))

    def test_coinhome_task_error_marks_section_failed(self):
        class TaskFailClient(FakeCoinHomeClient):
            def do_task(self, task_id):
                return {"code": 500, "msg": "fail"}

            def claim_task(self, task_id):
                return {"code": 500, "msg": "fail"}

        account = common.Account("主号", "tok", "10086", "", "")
        with mock.patch.object(daily, "CoinHomeClient", TaskFailClient), \
                mock.patch.object(daily, "CHECK_MODE", False):
            self.assertFalse(daily.run_coinhome_section(account))

    def test_paybonus_section(self):
        account = common.Account("主号", "tok", "10086", "", "")
        created = []
        orig = FakePaybonusClient

        def factory(ac):
            client = orig(ac)
            created.append(client)
            return client

        with mock.patch.object(daily, "PaybonusClient", factory), \
                mock.patch.object(daily, "CHECK_MODE", False):
            self.assertTrue(daily.run_paybonus_section(account))
        self.assertEqual(created[0].collected, ["a", "b", "c"])
        self.assertEqual(account.summary["笔笔返增量"], 5)

    def test_paybonus_check_mode(self):
        account = common.Account("主号", "tok", "10086", "", "")
        created = []
        orig = FakePaybonusClient

        def factory(ac):
            client = orig(ac)
            created.append(client)
            return client

        with mock.patch.object(daily, "PaybonusClient", factory), \
                mock.patch.object(daily, "CHECK_MODE", True):
            self.assertTrue(daily.run_paybonus_section(account))
        self.assertEqual(created[0].collected, [])

    def test_paybonus_collect_failure_marks_section_failed(self):
        class CollectFailClient(FakePaybonusClient):
            def collect(self, bonus_ids):
                self.collected = list(bonus_ids)
                return {"status": "fail"}

        account = common.Account("主号", "tok", "10086", "", "")
        with mock.patch.object(daily, "PaybonusClient", CollectFailClient), \
                mock.patch.object(daily, "CHECK_MODE", False):
            self.assertFalse(daily.run_paybonus_section(account))


class TestCheckModeAndMain(unittest.TestCase):
    def test_check_mode_argv(self):
        with mock.patch.object(sys, "argv", ["meituan_daily.py", "--check"]), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(common.is_check_mode())

    def test_check_mode_env(self):
        with mock.patch.object(sys, "argv", ["meituan_daily.py"]), \
                mock.patch.dict(os.environ, {"MT_CHECK": "true"}, clear=True):
            self.assertTrue(common.is_check_mode())
        with mock.patch.object(sys, "argv", ["meituan_daily.py"]), \
                mock.patch.dict(os.environ, {"MT_DRYRUN": "true"}, clear=True):
            self.assertTrue(common.is_check_mode())
        with mock.patch.object(sys, "argv", ["meituan_daily.py"]), \
                mock.patch.dict(os.environ, {"MT_DRY_RUN": "true"}, clear=True):
            self.assertTrue(common.is_check_mode())
        with mock.patch.object(sys, "argv", ["meituan_daily.py"]), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(common.is_check_mode())

    def test_daily_main_without_accounts(self):
        sent = []
        with mock.patch.object(daily, "load_accounts", lambda: []), \
                mock.patch.object(daily, "send_notify", lambda title, content: sent.append(title)):
            self.assertEqual(daily.main(), 1)
        self.assertTrue(sent and "配置错误" in sent[0])

    def test_daily_main_without_accounts_respects_notify_switches(self):
        # 配置错误属于失败：关掉推送时不发，只在失败才推送时照发
        cases = (({"MT_NOTIFY": "false"}, False), ({"MT_NOTIFY_ONLY_FAIL": "true"}, True))
        for env, expect_push in cases:
            with self.subTest(env=env):
                sent = []
                with mock.patch.object(daily, "load_accounts", lambda: []), \
                        mock.patch.object(daily, "send_notify",
                                          lambda title, content: sent.append(title)), \
                        mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(daily.main(), 1)
                self.assertEqual(bool(sent), expect_push)
                if sent:
                    self.assertIn("配置错误", sent[0])

    def test_daily_main_success_and_failure(self):
        account = common.Account("主号", "tok", "10086", "", "")
        sent = []
        with mock.patch.object(daily, "load_accounts", lambda: [account]), \
                mock.patch.object(daily, "run_account", lambda ac: True), \
                mock.patch.object(daily, "should_send_notify", lambda fail: True), \
                mock.patch.object(daily, "send_notify", lambda t, c: sent.append(t)), \
                mock.patch.object(daily.time, "sleep", lambda *_: None):
            self.assertEqual(daily.main(), 0)
        self.assertIn("全部成功", sent[0])
        sent.clear()
        with mock.patch.object(daily, "load_accounts", lambda: [account]), \
                mock.patch.object(daily, "run_account", lambda ac: False), \
                mock.patch.object(daily, "should_send_notify", lambda fail: True), \
                mock.patch.object(daily, "send_notify", lambda t, c: sent.append(t)), \
                mock.patch.object(daily.time, "sleep", lambda *_: None):
            self.assertEqual(daily.main(), 1)
        self.assertIn("全部失败", sent[0])

    def test_daily_main_partial_failure_exits_zero(self):
        accounts = [common.Account("主号", "tok1", "10086", "", ""),
                    common.Account("小号", "tok2", "10087", "", "")]
        sent = []
        with mock.patch.object(daily, "load_accounts", lambda: accounts), \
                mock.patch.object(daily, "run_account", side_effect=[True, False]), \
                mock.patch.object(daily, "should_send_notify", lambda fail: True), \
                mock.patch.object(daily, "send_notify", lambda t, c: sent.append(t)), \
                mock.patch.object(daily.time, "sleep", lambda *_: None), \
                mock.patch.object(daily.random, "shuffle", lambda *_: None):
            self.assertEqual(daily.main(), 0)
        self.assertIn("部分成功", sent[0])


class TestEdgeCases(unittest.TestCase):

    def test_non_numeric_uid_skipped(self):
        with mock.patch.dict(os.environ, {"MT_ACCOUNTS": "坏号|tok|abc\n好号|tok2|10086"}, clear=True):
            accounts = common.load_accounts()
        self.assertEqual([a.name for a in accounts], ["好号"])
        with mock.patch.dict(os.environ, {"MT_TOKEN": "tok", "MT_USER_ID": "abc"}, clear=True):
            self.assertEqual(common.load_accounts(), [])

    def test_bad_line_log_does_not_leak_token(self):
        output = io.StringIO()
        env = {"MT_ACCOUNTS": "备注|AgGZ_SECRET_TOKEN_PREFIX"}
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(output):
            self.assertEqual(common.load_accounts(), [])
        self.assertNotIn("AgGZ", output.getvalue())
        self.assertIn("第 1 行", output.getvalue())

    def test_stop_helpers(self):
        common.reset_stop()
        self.assertFalse(common.stop_requested())
        common.request_stop()
        self.assertTrue(common.stop_requested())
        common.reset_stop()
        self.assertFalse(common.stop_requested())


if __name__ == "__main__":
    unittest.main()
