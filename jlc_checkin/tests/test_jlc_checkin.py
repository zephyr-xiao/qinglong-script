# -*- coding: utf-8 -*-
"""jlc_checkin 单元测试(不发真实请求)。

覆盖:金豆到期信息解析、到期文案推算、单账号流程(含第七天/早退分支)、
到期查询失败容错、汇总报告与推送决策。
"""
import os
import sys
import types
import unittest
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests as _real_requests
except ImportError:
    _real_requests = None

try:
    import jlc_checkin as jc
except SystemExit:
    # 本机无 requests 时脚本会 print 提示并 sys.exit;打桩后重新加载。
    if _real_requests is None:
        stub = types.ModuleType("requests")
        stub.Session = object
        stub.exceptions = types.SimpleNamespace(RequestException=Exception, SSLError=Exception)
        sys.modules["requests"] = stub
        import jlc_checkin as jc
    else:
        raise


class TestParseIntegralInfo(unittest.TestCase):
    def test_ok_without_deadline(self):
        body = {"success": True, "data": {
            "integralVoucher": 324.0, "deadlineExpireNum": 0, "expireTime": "2026-12-31"}}
        info = jc.parse_integral_info(body)
        self.assertTrue(info["ok"])
        self.assertEqual(info["beans"], 324.0)
        self.assertEqual(info["deadline_expire_num"], 0.0)
        self.assertEqual(info["expire_time"], "2026-12-31")

    def test_ok_with_deadline(self):
        body = {"success": True, "data": {
            "integralVoucher": 50, "deadlineExpireNum": 12, "expireTime": "2026-12-31"}}
        info = jc.parse_integral_info(body)
        self.assertTrue(info["ok"])
        self.assertEqual(info["beans"], 50.0)
        self.assertEqual(info["deadline_expire_num"], 12.0)

    def test_string_numbers_and_empty_expire_time(self):
        body = {"success": True, "data": {
            "integralVoucher": "12.5", "deadlineExpireNum": "3", "expireTime": ""}}
        info = jc.parse_integral_info(body)
        self.assertTrue(info["ok"])
        self.assertEqual(info["beans"], 12.5)
        self.assertEqual(info["deadline_expire_num"], 3.0)
        self.assertIsNone(info["expire_time"])

    def test_failed_response(self):
        self.assertFalse(jc.parse_integral_info({"success": False})["ok"])

    def test_missing_beans(self):
        self.assertFalse(jc.parse_integral_info({"success": True, "data": {}})["ok"])

    def test_non_dict_body(self):
        self.assertFalse(jc.parse_integral_info(None)["ok"])
        self.assertFalse(jc.parse_integral_info("bad")["ok"])

    def test_data_not_dict(self):
        self.assertFalse(jc.parse_integral_info({"success": True, "data": "bad"})["ok"])

    def test_negative_deadline_clamped(self):
        body = {"success": True, "data": {"integralVoucher": 10, "deadlineExpireNum": -3}}
        self.assertEqual(jc.parse_integral_info(body)["deadline_expire_num"], 0.0)


class TestFmtNum(unittest.TestCase):
    def test_integer_float(self):
        self.assertEqual(jc._fmt_num(324.0), "324")

    def test_decimal(self):
        self.assertEqual(jc._fmt_num(2.5), "2.5")

    def test_invalid(self):
        self.assertEqual(jc._fmt_num("abc"), "abc")
        self.assertEqual(jc._fmt_num(None), "None")


class TestBuildExpireSummary(unittest.TestCase):
    TODAY = date(2026, 12, 26)

    def _info(self, beans=324.0, deadline=0.0, expire_time="2026-12-31"):
        return {"ok": True, "beans": beans, "deadline_expire_num": deadline,
                "expire_time": expire_time}

    def test_normal_shows_latest_expiry(self):
        summary = jc.build_expire_summary(self._info(), 324.0, self.TODAY)
        self.assertFalse(summary["is_warn"])
        self.assertEqual(summary["text"], "最晚 2027-12-31 到期")

    def test_cross_year_latest_bound(self):
        # 跨年后余额可能含往年结转金豆,不能断言具体批次,只给最晚到期上界
        summary = jc.build_expire_summary(self._info(), 324.0, date(2027, 1, 1))
        self.assertFalse(summary["is_warn"])
        self.assertEqual(summary["text"], "最晚 2028-12-31 到期")

    def test_zero_balance_no_text(self):
        summary = jc.build_expire_summary(self._info(beans=0.0), 0.0, self.TODAY)
        self.assertFalse(summary["is_warn"])
        self.assertEqual(summary["text"], "")

    def test_zero_balance_with_warn_no_notice(self):
        summary = jc.build_expire_summary(self._info(beans=0.0, deadline=5.0), 0.0, self.TODAY)
        self.assertFalse(summary["is_warn"])
        self.assertEqual(summary["text"], "")

    def test_warn_with_remaining(self):
        summary = jc.build_expire_summary(self._info(deadline=12.0), 324.0, self.TODAY)
        self.assertTrue(summary["is_warn"])
        self.assertEqual(summary["warn_num"], 12.0)
        self.assertEqual(summary["warn_date"], "2026-12-31")
        self.assertEqual(summary["remain_num"], 312.0)
        self.assertEqual(
            summary["text"],
            "12 金豆将于 2026-12-31 过期,其余 312 金豆最晚 2027-12-31 到期",
        )

    def test_warn_all_expiring(self):
        summary = jc.build_expire_summary(self._info(beans=12.0, deadline=12.0), 12.0, self.TODAY)
        self.assertTrue(summary["is_warn"])
        self.assertEqual(summary["remain_num"], 0.0)
        self.assertEqual(summary["text"], "12 金豆将于 2026-12-31 过期")

    def test_warn_exceeds_balance_clamped(self):
        summary = jc.build_expire_summary(self._info(beans=10.0, deadline=12.0), 10.0, self.TODAY)
        self.assertTrue(summary["is_warn"])
        self.assertEqual(summary["warn_num"], 10.0)
        self.assertEqual(summary["remain_num"], 0.0)
        self.assertEqual(summary["text"], "10 金豆将于 2026-12-31 过期")

    def test_missing_expire_time_fallback(self):
        summary = jc.build_expire_summary(
            self._info(beans=5.0, deadline=5.0, expire_time=None), 5.0, self.TODAY)
        self.assertEqual(summary["warn_date"], "2026-12-31")
        self.assertEqual(summary["text"], "5 金豆将于 2026-12-31 过期")

    def test_invalid_info_returns_empty(self):
        summary = jc.build_expire_summary({"ok": False}, 100.0, self.TODAY)
        self.assertFalse(summary["is_warn"])
        self.assertEqual(summary["text"], "")

    def test_fallback_beans_used(self):
        info = {"ok": True, "beans": None, "deadline_expire_num": 0.0, "expire_time": None}
        summary = jc.build_expire_summary(info, 66.0, self.TODAY)
        self.assertEqual(summary["text"], "最晚 2027-12-31 到期")


class TestRunOneAccount(unittest.TestCase):
    TODAY = date(2026, 12, 26)

    def _assets(self, beans=102):
        return {"ok": True, "data": {"success": True, "data": {
            "customerCode": "TESTC001", "integralVoucher": beans}}}

    def _integral(self, beans=102, deadline=0, expire_time="2026-12-31"):
        return {"ok": True, "data": {"success": True, "data": {
            "integralVoucher": beans, "deadlineExpireNum": deadline, "expireTime": expire_time}}}

    def _run(self, integral_resp=None, sign_resp=None, assets_resp=None,
             seventh_resp=None, expire_warn=True):
        calls = []
        responses = {
            jc.ASSETS_URL: assets_resp if assets_resp is not None else self._assets(),
            jc.SIGN_URL: sign_resp if sign_resp is not None else {
                "ok": True, "data": {"success": True, "data": {"gainNum": 2}}},
        }
        if integral_resp is not None:
            responses[jc.INTEGRAL_URL] = integral_resp
        if seventh_resp is not None:
            responses[jc.SEVENTH_DAY_URL] = seventh_resp

        def fake_http_get(session, url):
            calls.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected url: {url}")
            return responses[url]

        with mock.patch.object(jc, "build_session", return_value=object()), \
                mock.patch.object(jc, "http_get", side_effect=fake_http_get), \
                mock.patch.object(jc, "EXPIRE_WARN", expire_warn):
            result = jc.run_one_account("test-token", 0, today=self.TODAY)
        return result, calls

    def test_normal_display(self):
        result, calls = self._run(integral_resp=self._integral())
        self.assertTrue(result["success"])
        self.assertEqual(result["beans"], 102.0)
        self.assertEqual(result["expire_text"], "最晚 2027-12-31 到期")
        self.assertEqual(result["expire_warn_num"], 0.0)
        self.assertIn("（最晚 2027-12-31 到期）", result["message"])
        self.assertIn(jc.INTEGRAL_URL, calls)

    def test_expire_warn_detected(self):
        result, _ = self._run(integral_resp=self._integral(deadline=12))
        self.assertTrue(result["success"])
        self.assertEqual(result["expire_warn_num"], 12.0)
        self.assertEqual(result["expire_warn_date"], "2026-12-31")
        self.assertEqual(result["expire_remain_num"], 90.0)
        self.assertIn("12 金豆将于 2026-12-31 过期", result["message"])

    def test_integral_request_failure_keeps_sign_success(self):
        result, _ = self._run(integral_resp={"ok": False, "error": "网络异常: Timeout"})
        self.assertTrue(result["success"])
        self.assertEqual(result["expire_text"], "")
        self.assertEqual(result["message"], "签到成功,余额 102 金豆")

    def test_integral_bad_body_keeps_sign_success(self):
        result, _ = self._run(integral_resp={"ok": True, "data": {"success": False}})
        self.assertTrue(result["success"])
        self.assertEqual(result["expire_text"], "")

    def test_disabled_skips_integral_request(self):
        result, calls = self._run(integral_resp=self._integral(), expire_warn=False)
        self.assertTrue(result["success"])
        self.assertNotIn(jc.INTEGRAL_URL, calls)
        self.assertEqual(result["expire_text"], "")
        self.assertEqual(result["expire_warn_num"], 0.0)

    def test_seventh_day_claims_voucher_then_checks_expire(self):
        sign_resp = {"ok": True, "data": {"success": True, "data": {"status": 7}}}
        seventh_resp = {"ok": True, "data": {"success": True, "data": 8}}
        result, calls = self._run(sign_resp=sign_resp, seventh_resp=seventh_resp,
                                  integral_resp=self._integral())
        self.assertTrue(result["success"])
        self.assertIn("第七天签到成功,领取 8 金豆券", result["message"])
        self.assertIn(jc.SEVENTH_DAY_URL, calls)
        self.assertIn(jc.INTEGRAL_URL, calls)
        self.assertEqual(result["expire_text"], "最晚 2027-12-31 到期")

    def test_seventh_day_voucher_failure_still_checks_expire(self):
        sign_resp = {"ok": True, "data": {"success": True, "data": {"status": 7}}}
        seventh_resp = {"ok": True, "data": {"success": False}}
        result, calls = self._run(sign_resp=sign_resp, seventh_resp=seventh_resp,
                                  integral_resp=self._integral())
        self.assertTrue(result["success"])
        self.assertIn("第七天签到,领券接口无收益", result["message"])
        self.assertIn(jc.INTEGRAL_URL, calls)

    def test_token_invalid_skips_integral(self):
        assets_resp = {"ok": True, "data": {"success": False, "message": "token expired"}}
        result, calls = self._run(assets_resp=assets_resp, integral_resp=self._integral())
        self.assertFalse(result["success"])
        self.assertTrue(result["token_invalid"])
        self.assertEqual(calls, [jc.ASSETS_URL])

    def test_sign_failed_skips_integral(self):
        sign_resp = {"ok": True, "data": {"success": False, "message": "系统繁忙"}}
        result, calls = self._run(sign_resp=sign_resp, integral_resp=self._integral())
        self.assertFalse(result["success"])
        self.assertEqual(calls, [jc.ASSETS_URL, jc.SIGN_URL])

    def test_integral_beans_backfills_balance(self):
        # 余额刷新接口失败时,用到期接口返回的余额回填,避免两处余额不一致
        assets_resp = self._assets()
        result, _ = self._run(assets_resp=assets_resp,
                              integral_resp=self._integral(beans=150))
        self.assertEqual(result["beans"], 150.0)
        self.assertIn("余额 150.0 金豆", result["message"])


class TestBuildReport(unittest.TestCase):
    NOW = datetime(2026, 12, 26, 13, 15, 0)

    def test_all_success_without_warn(self):
        results = [{
            "label": "账号1", "success": True, "token_invalid": False,
            "message": "签到成功,余额 324.0 金豆（最晚 2027-12-31 到期）",
            "expire_warn_num": 0.0,
        }]
        title, report = jc.build_report(results, now=self.NOW)
        self.assertEqual(title, "✅ 嘉立创全部成功(1/1)")
        self.assertIn("最晚 2027-12-31 到期", report)
        self.assertNotIn("金豆到期提醒", report)

    def test_warn_section_in_report(self):
        results = [{
            "label": "账号1", "success": True, "token_invalid": False,
            "message": "签到成功,余额 324.0 金豆（12 金豆将于 2026-12-31 过期,其余 312 金豆最晚 2027-12-31 到期）",
            "beans": 324.0, "expire_warn_num": 12.0, "expire_warn_date": "2026-12-31",
        }]
        _, report = jc.build_report(results, now=self.NOW)
        self.assertIn("## ⏳ 金豆到期提醒", report)
        self.assertIn("12 金豆将于 2026-12-31 过期", report)
        self.assertIn("当前余额 324 金豆", report)
        self.assertIn("https://activity.jlc.com", report)

    def test_warn_section_only_lists_warn_accounts(self):
        results = [
            {"label": "账号1", "success": True, "token_invalid": False,
             "message": "签到成功,余额 324.0 金豆（12 金豆将于 2026-12-31 过期,其余 312 金豆最晚 2027-12-31 到期）",
             "beans": 324.0, "expire_warn_num": 12.0, "expire_warn_date": "2026-12-31"},
            {"label": "账号2", "success": True, "token_invalid": False,
             "message": "签到成功,余额 50.0 金豆（最晚 2027-12-31 到期）",
             "beans": 50.0, "expire_warn_num": 0.0},
            {"label": "账号3", "success": False, "token_invalid": False,
             "message": "签到失败", "expire_warn_num": 0.0},
        ]
        title, report = jc.build_report(results, now=self.NOW)
        self.assertEqual(title, "⚠️ 嘉立创部分成功(2/3)")
        warn_section = report.split("## ⏳ 金豆到期提醒")[1].split("## 成功")[0]
        self.assertIn("账号1", warn_section)
        self.assertNotIn("账号2", warn_section)
        self.assertNotIn("账号3", warn_section)

    def test_title_partial_failed(self):
        results = [
            {"label": "账号1", "success": True, "token_invalid": False,
             "message": "签到成功,余额 10.0 金豆", "expire_warn_num": 0.0},
            {"label": "账号2", "success": False, "token_invalid": False,
             "message": "签到失败", "expire_warn_num": 0.0},
        ]
        title, report = jc.build_report(results, now=self.NOW)
        self.assertEqual(title, "⚠️ 嘉立创部分成功(1/2)")
        self.assertIn("## 成功", report)
        self.assertIn("## 失败", report)

    def test_title_all_token_invalid(self):
        results = [
            {"label": "账号1", "success": False, "token_invalid": True,
             "message": "AccessToken 已失效", "expire_warn_num": 0.0},
            {"label": "账号2", "success": False, "token_invalid": True,
             "message": "AccessToken 已失效", "expire_warn_num": 0.0},
        ]
        title, _ = jc.build_report(results, now=self.NOW)
        self.assertEqual(title, "❌ 嘉立创 Token 全部失效(2/2)")


class TestShouldSendNotify(unittest.TestCase):
    def test_disabled(self):
        self.assertFalse(jc.should_send_notify(False, False, 0, True))

    def test_only_fail_silent_without_warn(self):
        self.assertFalse(jc.should_send_notify(True, True, 0, False))

    def test_only_fail_forced_when_expire_warn(self):
        self.assertTrue(jc.should_send_notify(True, True, 0, True))

    def test_only_fail_sends_when_failure(self):
        self.assertTrue(jc.should_send_notify(True, True, 1, False))

    def test_default_sends_always(self):
        self.assertTrue(jc.should_send_notify(True, False, 0, False))


if __name__ == "__main__":
    unittest.main()
