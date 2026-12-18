# -*- coding: utf-8 -*-
"""vikacg_checkin 单元测试（标准库 unittest，无第三方依赖）

覆盖：凭据解析 / 账号脱敏 / 幂等关键词判定 / JWT exp 解析 /
凭证缓存读写与可用性判定 / 签到结果解析各分支 / 代理三级回退。
真实网络请求不进单测（本地干跑负责）。
"""
import json
import os
import socket
import sys
import time
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import vikacg_checkin as vc  # noqa: E402


class TestParseCredentials(unittest.TestCase):
    def test_single_account(self):
        self.assertEqual(vc.parse_credentials("a@x.com#pw"), [("a@x.com", "pw")])

    def test_multi_by_amp(self):
        self.assertEqual(
            vc.parse_credentials("a@x.com#p1&b@y.com#p2"),
            [("a@x.com", "p1"), ("b@y.com", "p2")])

    def test_multi_by_newline(self):
        self.assertEqual(
            vc.parse_credentials("a@x.com#p1\nb@y.com#p2"),
            [("a@x.com", "p1"), ("b@y.com", "p2")])

    def test_password_contains_hash(self):
        # 密码含 # 按首个 # 切分
        self.assertEqual(
            vc.parse_credentials("a@x.com#p#1"),
            [("a@x.com", "p#1")])

    def test_empty_and_invalid_skipped(self):
        self.assertEqual(vc.parse_credentials("  &nohash\n"), [])
        self.assertEqual(vc.parse_credentials(""), [])


class TestMask(unittest.TestCase):
    def test_email(self):
        self.assertEqual(vc.mask("testuser1234@gmail.com"), "te**********@gmail.com")

    def test_short_head(self):
        self.assertEqual(vc.mask("a@x.com"), "a*@x.com")

    def test_non_email(self):
        self.assertEqual(vc.mask("abcdef"), "ab**ef")
        self.assertEqual(vc.mask("ab"), "a*")

    def test_short_non_email_no_overlap(self):
        # 3~4 字符串头尾切片会重叠（len=4 时保留首尾二等于全裸），应只保留首字符
        self.assertEqual(vc.mask("abc"), "a**")
        self.assertEqual(vc.mask("abcd"), "a***")


class TestAlreadySignedIn(unittest.TestCase):
    def test_already(self):
        self.assertTrue(vc._is_already_signed_in("用户今天已签到"))
        self.assertTrue(vc._is_already_signed_in("You already signed in today"))

    def test_first_success_not_idempotent(self):
        # "签到成功"是首次成功标志，绝不能命中幂等关键词
        self.assertFalse(vc._is_already_signed_in("签到成功"))
        self.assertFalse(vc._is_already_signed_in("钱包任务操作成功"))

    def test_english_success_not_idempotent(self):
        # 裸 "signed in" 已收紧为组合词，英文成功文案不应误判
        self.assertFalse(vc._is_already_signed_in("signed in successfully"))

    def test_empty(self):
        self.assertFalse(vc._is_already_signed_in(""))
        self.assertFalse(vc._is_already_signed_in(None))


class TestJwtExp(unittest.TestCase):
    @staticmethod
    def _make_jwt(payload: dict) -> str:
        import base64
        def b64(obj):
            raw = json.dumps(obj).encode()
            return base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return f"{b64({'alg':'HS256'})}.{b64(payload)}.sig"

    def test_valid_exp(self):
        token = self._make_jwt({"exp": 1793946155})
        self.assertEqual(vc.jwt_exp(token), 1793946155)

    def test_invalid_token_returns_zero(self):
        self.assertEqual(vc.jwt_exp("not-a-jwt"), 0)
        self.assertEqual(vc.jwt_exp(""), 0)
        self.assertEqual(vc.jwt_exp("a.b.c"), 0)


class TestTokenCache(unittest.TestCase):
    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        # 临时缓存文件，避免污染真实缓存
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        if os.path.exists(self._tmp_path):
            os.remove(self._tmp_path)

    def test_roundtrip_and_no_password(self):
        vc.write_token_cache("a@x.com", {"token": "t1", "refreshToken": "r1",
                                         "deviceCode": "d1", "clientCode": "c1"})
        cache = vc.read_token_cache()
        self.assertEqual(cache["a@x.com"]["token"], "t1")
        self.assertIn("update_time", cache["a@x.com"])
        # 缓存文件里绝不出现密码字段
        raw = vc.TOKEN_CACHE_FILE.read_text(encoding="utf-8")
        self.assertNotIn("password", raw.lower())

    def test_update_keeps_other_accounts(self):
        vc.write_token_cache("a@x.com", {"token": "t1", "refreshToken": "r1",
                                         "deviceCode": "d1", "clientCode": "c1"})
        vc.write_token_cache("b@x.com", {"token": "t2", "refreshToken": "r2",
                                         "deviceCode": "d2", "clientCode": "c2"})
        vc.write_token_cache("a@x.com", {"token": "t3", "refreshToken": "r1",
                                         "deviceCode": "d1", "clientCode": "c1"})
        cache = vc.read_token_cache()
        self.assertEqual(cache["a@x.com"]["token"], "t3")
        self.assertEqual(cache["b@x.com"]["token"], "t2")

    def test_usable_by_jwt_exp(self):
        exp = int(time.time()) + 24 * 3600  # 24h 后过期，> 12h 余量
        token = TestJwtExp._make_jwt({"exp": exp})
        self.assertTrue(vc.cached_token_usable(
            {"token": token, "deviceCode": "d", "clientCode": "c"}))

    def test_expired_by_jwt_exp(self):
        exp = int(time.time()) + 1 * 3600  # 1h 后过期，< 12h 余量 → 视为不可用
        token = TestJwtExp._make_jwt({"exp": exp})
        self.assertFalse(vc.cached_token_usable({"token": token}))

    def test_no_token(self):
        self.assertFalse(vc.cached_token_usable({}))

    def test_ttl_fallback_without_jwt_exp(self):
        # token 解不出 exp（非标准 JWT）→ 按 update_time 14 天 TTL 兜底
        from datetime import datetime, timedelta
        fresh = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        stale = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertTrue(vc.cached_token_usable(
            {"token": "plain-token", "update_time": fresh,
             "deviceCode": "d", "clientCode": "c"}))
        self.assertFalse(vc.cached_token_usable(
            {"token": "plain-token", "update_time": stale,
             "deviceCode": "d", "clientCode": "c"}))
        # update_time 缺失/损坏 → 不可用
        self.assertFalse(vc.cached_token_usable(
            {"token": "plain-token", "deviceCode": "d", "clientCode": "c"}))

    def test_jwt_without_exp_falls_back_to_ttl(self):
        from datetime import datetime, timedelta
        fresh = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        token = TestJwtExp._make_jwt({"uid": 1})  # 合法 JWT 但无 exp 字段
        self.assertTrue(vc.cached_token_usable(
            {"token": token, "update_time": fresh,
             "deviceCode": "d", "clientCode": "c"}))


class TestRunOneTask(unittest.TestCase):
    """签到结果解析各分支（mock 掉 HTTP 层）"""

    def _make_auth(self):
        return {"token": "tok", "refreshToken": "r", "deviceCode": "d",
                "clientCode": "c", "nickname": "tester", "from": "cache"}

    @staticmethod
    def _api_result(code, payload):
        return {"http_code": code, "json": payload}

    def test_sign_success(self):
        auth = self._make_auth()
        resp = self._api_result(200, {"status": "success", "message": "钱包任务操作成功",
                                      "data": {"count": 591, "sign_days": 1,
                                               "sign_count": 191, "sign_time": 1791354177363}})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        self.assertIn("签到成功（tester）", result["message"])
        self.assertIn("连续签到 1 天", result["message"])
        self.assertIn("积分余额 591", result["message"])

    def test_already_signed_409(self):
        auth = self._make_auth()
        resp = self._api_result(409, {"status": "fail", "code": 409,
                                      "message": "用户今天已签到", "data": {}})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        self.assertIn("已签到", result["message"])

    def test_unauthorized_then_relogin_success(self):
        auth = self._make_auth()
        new_auth = dict(auth, token="tok2")
        resp_401 = self._api_result(401, {"status": "fail", "message": "未登录"})
        resp_ok = self._api_result(200, {"status": "success", "data": {"count": 100}})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", side_effect=[resp_401, resp_ok]), \
             mock.patch.object(vc, "do_refresh", return_value=None), \
             mock.patch.object(vc, "do_login", return_value=dict(new_auth, from_="login")) as ml, \
             mock.patch.object(vc, "write_token_cache") as mw:
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        ml.assert_called_once()       # 重登只做一次
        mw.assert_called_once()       # 重登后回写缓存

    def test_unauthorized_refresh_path(self):
        auth = self._make_auth()
        refreshed = dict(auth, token="tok-refreshed")
        resp_401 = self._api_result(401, {"status": "fail", "message": "未登录"})
        resp_ok = self._api_result(200, {"status": "success", "data": {"count": 100}})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", side_effect=[resp_401, resp_ok]), \
             mock.patch.object(vc, "do_refresh", return_value=refreshed) as dr, \
             mock.patch.object(vc, "do_login") as ml, \
             mock.patch.object(vc, "write_token_cache"):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        dr.assert_called_once()
        ml.assert_not_called()        # 续期成功就不该走重登

    def test_other_error(self):
        auth = self._make_auth()
        resp = self._api_result(400, {"status": "fail", "message": "非法的客户端，请下载官方版本"})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("非法的客户端", result["error"])


class TestResolveProxy(unittest.TestCase):
    """代理优先、直连兜底：显式 VIKACG_PROXY > 全局代理变量 > 直连。"""

    def test_explicit_proxy(self):
        with mock.patch.dict(os.environ, {"VIKACG_PROXY": "http://specific:1"}, clear=False):
            self.assertEqual(vc.resolve_proxy(), ("http://specific:1", "VIKACG_PROXY"))

    def test_global_env_used_when_no_explicit(self):
        # 没配 VIKACG_PROXY 时用环境里的全局代理（curl_cffi 下代理路由 100% 通）
        env = {"VIKACG_PROXY": "", "HTTPS_PROXY": "http://global:2",
               "HTTP_PROXY": "", "ALL_PROXY": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_proxy(), ("http://global:2", "HTTPS_PROXY"))

    def test_direct_alias_ignores_global_env(self):
        # 显式 none/direct 表示强制直连，即使有全局代理也不读
        env = {"VIKACG_PROXY": "none", "HTTPS_PROXY": "http://global:2"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_proxy()[0], "")

    def test_direct_aliases(self):
        for value in ("none", "direct", "DIRECT", "off", "0", "false"):
            with mock.patch.dict(os.environ, {"VIKACG_PROXY": value}, clear=False):
                self.assertEqual(vc.resolve_proxy()[0], "", value)

    def test_empty_means_direct_when_no_global(self):
        env = {"VIKACG_PROXY": "  "}
        env.update({k: "" for k in vc.GLOBAL_PROXY_KEYS})
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_proxy(), ("", "直连"))


class TestEnvProxyFallback(unittest.TestCase):
    """全局代理变量读取（主路由与兜底共用同一个读取函数）。"""

    def test_reads_global_env(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://g:2"}, clear=False):
            self.assertEqual(vc.resolve_env_proxy(), ("http://g:2", "HTTPS_PROXY"))

    def test_none_when_unset(self):
        env = {k: "" for k in vc.GLOBAL_PROXY_KEYS}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_env_proxy(), ("", ""))


class TestResolveFallbackProxy(unittest.TestCase):
    """备用路由与主路由互补；显式强制直连时不配兜底（否则会绕过用户意图）。"""

    def test_primary_proxy_falls_back_to_direct(self):
        proxy, desc = vc.resolve_fallback_proxy("http://p:1")
        self.assertEqual(proxy, "")
        self.assertEqual(desc, "直连")

    def test_primary_direct_uses_env_proxy(self):
        with mock.patch.dict(os.environ, {"VIKACG_PROXY": "", "HTTPS_PROXY": "http://g:2"},
                             clear=False):
            proxy, desc = vc.resolve_fallback_proxy("")
        self.assertEqual(proxy, "http://g:2")
        self.assertIn("HTTPS_PROXY", desc)

    def test_forced_direct_has_no_fallback(self):
        # VIKACG_PROXY=none 是明确的「不走代理」，不能偷偷用环境代理兜底
        env = {"VIKACG_PROXY": "none", "HTTPS_PROXY": "http://g:2"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_fallback_proxy(""), ("", ""))

    def test_direct_without_env_proxy_has_no_fallback(self):
        env = {"VIKACG_PROXY": ""}
        env.update({k: "" for k in vc.GLOBAL_PROXY_KEYS})
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(vc.resolve_fallback_proxy(""), ("", ""))


class TestFailoverSession(unittest.TestCase):
    """直连被掐断时自动切备用代理，且只切一次。"""

    def setUp(self):
        self.primary = mock.MagicMock()
        self.fallback = mock.MagicMock()

    def test_switches_on_connection_error(self):
        self.primary.post.side_effect = requests.exceptions.ConnectionError("reset")
        ok = mock.MagicMock(status_code=200)
        self.fallback.post.return_value = ok
        session = vc.FailoverSession(self.primary, self.fallback, "直连", "代理 http://p:1")
        self.assertIs(session.post("https://example.com/"), ok)
        self.assertTrue(session.switched)

    def test_switches_on_timeout(self):
        self.primary.post.side_effect = requests.exceptions.ReadTimeout("slow")
        ok = mock.MagicMock(status_code=200)
        self.fallback.post.return_value = ok
        session = vc.FailoverSession(self.primary, self.fallback, "直连", "代理")
        self.assertIs(session.post("https://example.com/"), ok)

    def test_no_fallback_reraises(self):
        self.primary.post.side_effect = requests.exceptions.ConnectionError("reset")
        session = vc.FailoverSession(self.primary, None, "直连", "")
        with self.assertRaises(requests.exceptions.ConnectionError):
            session.post("https://example.com/")

    def test_primary_ok_no_switch(self):
        ok = mock.MagicMock(status_code=200)
        self.primary.post.return_value = ok
        session = vc.FailoverSession(self.primary, self.fallback, "直连", "代理")
        self.assertIs(session.post("https://example.com/"), ok)
        self.fallback.post.assert_not_called()
        self.assertFalse(session.switched)

    def test_switch_logged_once(self):
        self.primary.post.side_effect = requests.exceptions.ConnectionError("reset")
        self.fallback.post.return_value = mock.MagicMock(status_code=200)
        session = vc.FailoverSession(self.primary, self.fallback, "直连", "代理 http://p:1")
        with mock.patch("builtins.print") as mp:
            session.post("https://example.com/")
            session.post("https://example.com/")
        self.assertEqual(mp.call_count, 1)


class TestForceIpv4(unittest.TestCase):
    """直连时禁用 IPv6：AAAA 记录在大陆常被 reset。"""

    def test_hook_returns_af_inet(self):
        from urllib3.util import connection
        original = connection.allowed_gai_family
        try:
            vc.force_ipv4()
            self.assertEqual(connection.allowed_gai_family(), socket.AF_INET)
        finally:
            connection.allowed_gai_family = original


class TestEnsureToken(unittest.TestCase):
    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        if os.path.exists(self._tmp_path):
            os.remove(self._tmp_path)

    def test_cache_hit_no_login(self):
        exp = int(time.time()) + 24 * 3600
        token = TestJwtExp._make_jwt({"exp": exp})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        with mock.patch.object(vc, "do_login") as ml:
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertEqual(auth["from"], "cache")
        ml.assert_not_called()

    def test_expired_refresh_then_no_relogin(self):
        token = TestJwtExp._make_jwt({"exp": int(time.time()) + 3600})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        refreshed = {"token": "t2", "refreshToken": "r2", "deviceCode": "d",
                     "clientCode": "c", "nickname": ""}
        with mock.patch.object(vc, "do_refresh", return_value=refreshed) as dr, \
             mock.patch.object(vc, "do_login") as ml, \
             mock.patch.object(vc, "write_token_cache"):
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertEqual(auth["from"], "refresh")
        dr.assert_called_once()
        ml.assert_not_called()

    def test_no_cache_full_login(self):
        with mock.patch.object(vc, "do_login", return_value={
                "token": "t", "refreshToken": "r", "deviceCode": "d",
                "clientCode": "c", "nickname": "n"}) as ml, \
             mock.patch.object(vc, "write_token_cache") as mw:
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertEqual(auth["from"], "login")
        ml.assert_called_once()
        mw.assert_called_once()

    def test_expired_without_refresh_goes_login(self):
        # 缓存过期且无 refreshToken → 跳过续期直接重登
        token = TestJwtExp._make_jwt({"exp": int(time.time()) + 3600})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "",
                                         "deviceCode": "d", "clientCode": "c"})
        with mock.patch.object(vc, "do_refresh") as dr, \
             mock.patch.object(vc, "do_login", return_value={
                 "token": "t2", "refreshToken": "r2", "deviceCode": "d2",
                 "clientCode": "c2", "nickname": ""}) as ml, \
             mock.patch.object(vc, "write_token_cache"):
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertEqual(auth["from"], "login")
        dr.assert_not_called()
        ml.assert_called_once()

    def test_login_error_passthrough(self):
        with mock.patch.object(vc, "do_login", return_value={"error": "登录失败"}), \
             mock.patch.object(vc, "write_token_cache"):
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertIn("error", auth)


class TestCachedTokenUsableExtra(unittest.TestCase):
    """设备指纹完整性：缺任一字段的缓存判无效，走续期/重登链补齐。"""

    def test_missing_device_code(self):
        exp = int(time.time()) + 24 * 3600
        token = TestJwtExp._make_jwt({"exp": exp})
        self.assertFalse(vc.cached_token_usable({"token": token, "clientCode": "c"}))

    def test_missing_client_code(self):
        exp = int(time.time()) + 24 * 3600
        token = TestJwtExp._make_jwt({"exp": exp})
        self.assertFalse(vc.cached_token_usable({"token": token, "deviceCode": "d"}))

    def test_complete_entry_ok(self):
        exp = int(time.time()) + 24 * 3600
        token = TestJwtExp._make_jwt({"exp": exp})
        self.assertTrue(vc.cached_token_usable(
            {"token": token, "deviceCode": "d", "clientCode": "c"}))


class TestWriteTokenCacheAtomic(unittest.TestCase):
    """原子写：落盘后无 .tmp 残留；写坏旧缓存也能自愈重建。"""

    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        for p in (self._tmp_path, self._tmp_path + ".tmp"):
            if os.path.exists(p):
                os.remove(p)

    def test_no_tmp_leftover(self):
        vc.write_token_cache("a@x.com", {"token": "t", "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        self.assertFalse(os.path.exists(self._tmp_path + ".tmp"))
        self.assertTrue(os.path.exists(self._tmp_path))

    def test_corrupted_old_cache_rebuilt(self):
        with open(self._tmp_path, "w", encoding="utf-8") as f:
            f.write("{corrupted json!!")
        vc.write_token_cache("a@x.com", {"token": "t", "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        cache = vc.read_token_cache()
        self.assertEqual(cache["a@x.com"]["token"], "t")


class TestNetworkErrorHelpers(unittest.TestCase):
    """网络异常分类与重试耗尽异常。"""

    def test_describe_hierarchy_order(self):
        # ConnectTimeout/ProxyError/SSLError 都是 ConnectionError 子类，必须先特判
        self.assertEqual(vc.describe_network_error(
            requests.exceptions.ConnectTimeout("x")), "连接超时")
        self.assertEqual(vc.describe_network_error(
            requests.exceptions.ReadTimeout("x")), "响应超时")
        self.assertIn("代理", vc.describe_network_error(
            requests.exceptions.ProxyError("x")))
        self.assertIn("TLS", vc.describe_network_error(
            requests.exceptions.SSLError("x")))
        self.assertIn("VIKACG_PROXY", vc.describe_network_error(
            requests.exceptions.ConnectionError("x")))

    def test_describe_fallback(self):
        self.assertEqual(vc.describe_network_error(ValueError("boom")), "boom")
        self.assertEqual(vc.describe_network_error(ValueError()), "ValueError")

    def test_is_runtime_error(self):
        self.assertTrue(issubclass(vc.NetworkError, RuntimeError))


def _html_resp(status=403,
               body="<html><head><title>Just a moment...</title></head></html>",
               headers=None):
    """构造 CF 挑战页 / 网关错误页这类非 JSON 响应。"""
    resp = mock.MagicMock()
    resp.status_code = status
    resp.headers = ({"Content-Type": "text/html; charset=UTF-8",
                     "Cf-Mitigated": "challenge"} if headers is None else headers)
    resp.text = body
    resp.json.side_effect = ValueError("not json")
    return resp


def _json_resp(status, payload):
    """构造业务 JSON 响应。"""
    resp = mock.MagicMock()
    resp.status_code = status
    resp.headers = {"Content-Type": "application/json"}
    resp.text = json.dumps(payload, ensure_ascii=False)
    resp.json.return_value = payload
    return resp


class TestApiPostRetry(unittest.TestCase):
    """api_post 网络重试：连接类异常重试 2 次，业务响应不重试。"""

    def setUp(self):
        self.session = mock.MagicMock()

    def test_retry_then_success(self):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"status": "success"}
        self.session.post.side_effect = [
            requests.exceptions.ConnectionError("reset"),
            requests.exceptions.Timeout("t"), resp]
        with mock.patch.object(vc.time, "sleep") as ms:
            r = vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertEqual(r["http_code"], 200)
        self.assertEqual(self.session.post.call_count, 3)
        self.assertEqual(ms.call_count, 2)  # 两次失败各 sleep 一次（3s、6s）

    def test_exhausted_raises_network_error(self):
        self.session.post.side_effect = requests.exceptions.ConnectionError("reset")
        with mock.patch.object(vc.time, "sleep"):
            with self.assertRaises(vc.NetworkError) as cm:
                vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertIn("VIKACG_PROXY", str(cm.exception))
        self.assertEqual(self.session.post.call_count, 3)  # 首次 + 2 次重试

    def test_business_response_not_retried(self):
        resp = mock.MagicMock()
        resp.status_code = 500
        resp.json.return_value = {"status": "fail", "message": "server error"}
        self.session.post.return_value = resp
        r = vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertEqual(r["http_code"], 500)
        self.assertEqual(self.session.post.call_count, 1)


class TestTransientIntercept(unittest.TestCase):
    """CF 人机校验页识别：专属响应头最准，JSON 业务响应一律排除，正文特征兜底。"""

    def test_header_challenge(self):
        self.assertTrue(vc.is_transient_intercept(_html_resp()))

    def test_json_business_response_excluded(self):
        # 站点自己的 400/403 JSON（如「非法的客户端」）不是拦截页，不能重试
        self.assertFalse(vc.is_transient_intercept(
            _json_resp(400, {"status": "fail", "message": "非法的客户端"})))

    def test_html_body_without_header(self):
        # 部分前置网关不带 Cf-Mitigated 头，用正文特征兜底
        self.assertTrue(vc.is_transient_intercept(
            _html_resp(403, headers={"Content-Type": "text/html"})))

    def test_gateway_page_detected(self):
        self.assertTrue(vc.is_transient_intercept(
            _html_resp(502, body="<html><body>Bad Gateway</body></html>",
                       headers={"Content-Type": "text/html"})))

    def test_normal_html_not_intercept(self):
        self.assertFalse(vc.is_transient_intercept(
            _html_resp(200, body="<html><body>hello</body></html>",
                       headers={"Content-Type": "text/html"})))


class TestApiPostChallengeRetry(unittest.TestCase):
    """api_post 对 CF 挑战页也重试：换一条 TCP 连接可能落到没被风控的出口。"""

    def setUp(self):
        self.session = mock.MagicMock()

    def test_challenge_then_success(self):
        self.session.post.side_effect = [
            _html_resp(), _json_resp(401, {"status": "fail", "message": "未登录"})]
        with mock.patch.object(vc.time, "sleep") as ms:
            r = vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertEqual(r["http_code"], 401)
        self.assertEqual(self.session.post.call_count, 2)
        self.assertEqual(ms.call_count, 1)

    def test_challenge_exhausted_reports_actionable_hint(self):
        self.session.post.return_value = _html_resp()
        with mock.patch.object(vc.time, "sleep") as ms:
            r = vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertEqual(r["http_code"], 403)
        self.assertIn("Cloudflare 人机校验", r["json"]["message"])
        self.assertIn("VIKACG_PROXY", r["json"]["message"])
        self.assertEqual(self.session.post.call_count, 3)  # 首次 + 2 次重试
        self.assertEqual(ms.call_count, 2)

    def test_business_json_403_not_retried(self):
        self.session.post.return_value = _json_resp(
            403, {"status": "fail", "message": "非法的客户端，请下载官方版本"})
        r = vc.api_post(self.session, "/userMission", {}, "d", "c", token="t")
        self.assertEqual(r["http_code"], 403)
        self.assertEqual(self.session.post.call_count, 1)


class TestErrorTextCleaning(unittest.TestCase):
    """非 JSON 响应清洗与拦截页检测。"""

    def test_clean_strips_tags_and_whitespace(self):
        raw = "<html>  <body>   Access\n denied\t </body></html>"
        self.assertEqual(vc.clean_error_text(raw), "Access denied")

    def test_clean_truncates(self):
        self.assertEqual(len(vc.clean_error_text("a" * 500)), 201)  # 200 + 省略号
        self.assertTrue(vc.clean_error_text("a" * 500).endswith("…"))

    def test_clean_empty(self):
        self.assertEqual(vc.clean_error_text(""), "")
        self.assertEqual(vc.clean_error_text(None), "")

    def test_intercept_page_detected(self):
        self.assertTrue(vc.looks_like_intercept_page(
            "<html><title>Just a moment...</title></html>"))
        self.assertTrue(vc.looks_like_intercept_page("502 Bad Gateway"))
        self.assertTrue(vc.looks_like_intercept_page(
            "Attention Required! | Cloudflare"))

    def test_normal_payload_not_flagged(self):
        self.assertFalse(vc.looks_like_intercept_page('{"status":"success"}'))
        self.assertFalse(vc.looks_like_intercept_page("user today signed"))
        self.assertFalse(vc.looks_like_intercept_page(""))

    def test_api_post_non_json_cleaned(self):
        """非 JSON 响应进 message 前必须清洗，不能把 HTML 原文带进推送。"""
        session = mock.MagicMock()
        resp = mock.MagicMock()
        resp.status_code = 403
        resp.headers = {"Content-Type": "text/html; charset=UTF-8"}
        resp.text = "<html><title>Just a moment...</title>\n  <p>checking</p></html>"
        resp.json.side_effect = ValueError("no json")
        session.post.return_value = resp
        with mock.patch.object(vc.time, "sleep"):
            r = vc.api_post(session, "/userMission", {}, "d", "c", token="t")
        msg = r["json"]["message"]
        self.assertNotIn("<", msg)
        self.assertIn("疑似 CF/网关拦截页", msg)
        self.assertIn("checking", msg)


class TestRunOneTaskHardened(unittest.TestCase):
    """加固后的判定分支：幂等双门槛 + 网络异常收口。"""

    def _make_auth(self):
        return {"token": "tok", "refreshToken": "r", "deviceCode": "d",
                "clientCode": "c", "nickname": "tester", "from": "cache"}

    @staticmethod
    def _api_result(code, payload):
        return {"http_code": code, "json": payload}

    def test_success_message_with_signed_keyword(self):
        # 200+success 且文案含「已签」→ 按成功解析并如实输出「今日已签到」，不丢余额
        auth = self._make_auth()
        resp = self._api_result(200, {"status": "success",
                                      "message": "今日已签到，明天再来",
                                      "data": {"count": 591, "sign_days": 3}})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        self.assertIn("今日已签到", result["message"])
        self.assertIn("积分余额 591", result["message"])

    def test_fail_with_signed_keyword_is_not_idempotent(self):
        # 非 409 的失败响应即使文案含「已签」也不冒领已签（双门槛）
        auth = self._make_auth()
        resp = self._api_result(400, {"status": "fail", "message": "您已签到过活动"})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])

    def test_409_without_keyword_not_idempotent(self):
        # 409 但文案不含已签关键词 → 不算已签，按失败报原文
        auth = self._make_auth()
        resp = self._api_result(409, {"status": "fail", "message": "冲突"})
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("409", result["error"])

    def test_network_error_returns_classified_failure(self):
        auth = self._make_auth()
        err = vc.NetworkError("网络请求失败：连接失败（请配置 VIKACG_PROXY）")
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", side_effect=err):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("VIKACG_PROXY", result["error"])

    def test_401_refresh_network_error_stops(self):
        # 401 后续期遇网络耗尽 → 直接失败收口，不再重登白跑
        auth = self._make_auth()
        resp_401 = self._api_result(401, {"status": "fail", "message": "未登录"})
        err = vc.NetworkError("网络请求失败：连接超时")
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp_401), \
             mock.patch.object(vc, "do_refresh", side_effect=err), \
             mock.patch.object(vc, "do_login") as ml:
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("连接超时", result["error"])
        ml.assert_not_called()


class TestEnsureTokenNetworkFastFail(unittest.TestCase):
    """续期遇网络耗尽 → 快速失败，不再走重登白跑一轮重试。"""

    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        if os.path.exists(self._tmp_path):
            os.remove(self._tmp_path)

    def test_refresh_network_error_skips_relogin(self):
        token = TestJwtExp._make_jwt({"exp": int(time.time()) + 3600})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        with mock.patch.object(vc, "do_refresh",
                               side_effect=vc.NetworkError("网络请求失败：连接超时")), \
             mock.patch.object(vc, "do_login") as ml:
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertIn("error", auth)
        self.assertIn("连接超时", auth["error"])
        ml.assert_not_called()


class TestRequestStack(unittest.TestCase):
    """请求栈：装了 curl_cffi 必须用 Chrome 指纹，否则会被 CF 挑战（实测 100% 403）。"""

    def test_prefers_curl_cffi_when_available(self):
        fake_module = mock.MagicMock()
        fake_session = fake_module.Session.return_value
        with mock.patch.object(vc, "cffi_requests", fake_module), \
             mock.patch.object(vc, "HTTP_IMPERSONATE", "chrome"):
            session = vc.make_session("http://p:1")
        self.assertIs(session, fake_session)
        kwargs = fake_module.Session.call_args.kwargs
        self.assertEqual(kwargs["impersonate"], "chrome")
        self.assertEqual(kwargs["proxies"], {"http": "http://p:1", "https": "http://p:1"})
        self.assertFalse(kwargs["trust_env"])

    def test_direct_uses_ipresolve_ipv4(self):
        # 直连时必须强制 IPv4：AAAA 记录在大陆常被 reset，且 curl_options 对 curl_cffi 才有效
        fake_module = mock.MagicMock()
        with mock.patch.object(vc, "cffi_requests", fake_module), \
             mock.patch.object(vc, "HTTP_IMPERSONATE", "chrome"):
            vc.make_session("")
        kwargs = fake_module.Session.call_args.kwargs
        self.assertIn("curl_options", kwargs)
        from curl_cffi.const import CurlOpt
        self.assertEqual(kwargs["curl_options"], {CurlOpt.IPRESOLVE: 1})
        self.assertNotIn("proxies", kwargs)

    def test_falls_back_to_requests(self):
        with mock.patch.object(vc, "cffi_requests", None), \
             mock.patch.dict(os.environ, {"VIKACG_INSECURE": ""}, clear=False):
            session = vc.make_session("")
        self.assertIsInstance(session, vc.requests.Session)
        self.assertFalse(session.trust_env)

    def test_network_errors_cover_both_stacks(self):
        # 两套库异常互不继承，漏掉 curl_cffi 的异常会让重试失效、直接崩栈
        self.assertIn(vc.requests.RequestException, vc.NETWORK_ERRORS)
        if vc.cffi_requests is not None:
            self.assertIn(vc.cffi_requests.errors.RequestsError, vc.NETWORK_ERRORS)

    def test_stack_label(self):
        with mock.patch.object(vc, "cffi_requests", None):
            self.assertIn("requests", vc.request_stack_label())
        with mock.patch.object(vc, "cffi_requests", mock.MagicMock()), \
             mock.patch.object(vc, "HTTP_IMPERSONATE", "chrome"):
            self.assertEqual(vc.request_stack_label(), "curl_cffi/chrome")


class TestDescribeCurlCffiErrors(unittest.TestCase):
    """curl_cffi 的异常也要能正确分类（与 requests 互不继承）。

    注意具体异常类在 cffi_requests.exceptions 下，errors 只有 4 个基类。
    """

    @classmethod
    def setUpClass(cls):
        if vc.cffi_requests is None:
            raise unittest.SkipTest("未安装 curl_cffi")
        cls.ex = vc.cffi_requests.exceptions

    def test_ssl_error_not_swallowed(self):
        # SSLError 继承 ConnectionError，必须先特判成 TLS 而非笼统的连接失败
        msg = vc.describe_network_error(self.ex.SSLError("x"))
        self.assertIn("TLS", msg)

    def test_timeout(self):
        self.assertEqual(vc.describe_network_error(self.ex.Timeout("x")), "响应超时")

    def test_connect_timeout(self):
        self.assertEqual(vc.describe_network_error(self.ex.ConnectTimeout("x")), "连接超时")

    def test_proxy_error(self):
        self.assertIn("代理", vc.describe_network_error(self.ex.ProxyError("x")))

    def test_connection_error(self):
        msg = vc.describe_network_error(self.ex.ConnectionError("x"))
        self.assertIn("连接失败", msg)
        self.assertIn("VIKACG_PROXY", msg)


class TestDeviceIdentityReuse(unittest.TestCase):
    """设备指纹复用：重登不换设备，只有缓存里没有指纹时才生成新的一对。"""

    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        if os.path.exists(self._tmp_path):
            os.remove(self._tmp_path)

    def test_ensure_token_relogin_reuses_cached_identity(self):
        token = TestJwtExp._make_jwt({"exp": int(time.time()) + 3600})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "",
                                         "deviceCode": "dev-old", "clientCode": "cli-old"})
        with mock.patch.object(vc, "do_login", return_value={
                "token": "t2", "refreshToken": "r2", "deviceCode": "dev-old",
                "clientCode": "cli-old", "nickname": ""}) as ml, \
             mock.patch.object(vc, "write_token_cache"):
            vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        ml.assert_called_once_with(
            mock.ANY, "a@x.com", "pw", 30,
            device_code="dev-old", client_code="cli-old")

    def test_401_relogin_reuses_current_identity(self):
        auth = {"token": "tok", "refreshToken": "r", "deviceCode": "dev-1",
                "clientCode": "cli-1", "nickname": "", "from": "cache"}
        resp_401 = {"http_code": 401, "json": {"status": "fail", "message": "未登录"}}
        resp_ok = {"http_code": 200,
                   "json": {"status": "success", "data": {"count": 100}}}
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", side_effect=[resp_401, resp_ok]), \
             mock.patch.object(vc, "do_refresh", return_value=None), \
             mock.patch.object(vc, "do_login", return_value=dict(auth, token="tok2")) as ml, \
             mock.patch.object(vc, "write_token_cache"):
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertTrue(result["success"])
        ml.assert_called_once_with(
            mock.ANY, "a@x.com", "pw", 30,
            device_code="dev-1", client_code="cli-1")

    def test_do_login_reuses_provided_identity(self):
        resp = {"http_code": 200, "json": {
            "status": "success",
            "data": {"token": "t", "refreshToken": "r", "user": {"name": "n"}}}}
        with mock.patch.object(vc, "api_post", return_value=resp) as mp, \
             mock.patch.object(vc, "new_device_identity") as mi:
            entry = vc.do_login(mock.MagicMock(), "a@x.com", "pw", 30,
                                device_code="dev-1", client_code="cli-1")
        mi.assert_not_called()
        self.assertEqual(entry["deviceCode"], "dev-1")
        self.assertEqual(entry["clientCode"], "cli-1")
        self.assertEqual(mp.call_args.args[3], "dev-1")
        self.assertEqual(mp.call_args.args[4], "cli-1")

    def test_do_login_generates_when_missing(self):
        resp = {"http_code": 200, "json": {
            "status": "success",
            "data": {"token": "t", "refreshToken": "r", "user": {"name": "n"}}}}
        with mock.patch.object(vc, "api_post", return_value=resp), \
             mock.patch.object(vc, "new_device_identity",
                               return_value=("new-d", "new-c")) as mi:
            entry = vc.do_login(mock.MagicMock(), "a@x.com", "pw", 30)
        mi.assert_called_once()
        self.assertEqual(entry["deviceCode"], "new-d")
        self.assertEqual(entry["clientCode"], "new-c")


class TestWarmupSession(unittest.TestCase):
    """首页预热：文档导航 GET、失败不抛错、不阻断签到。"""

    @staticmethod
    def _resp(status=200, body="<html>ok</html>", headers=None):
        resp = mock.MagicMock()
        resp.status_code = status
        resp.headers = headers or {"Content-Type": "text/html"}
        resp.text = body
        return resp

    def test_get_homepage_with_document_headers(self):
        session = mock.MagicMock()
        session.get.return_value = self._resp()
        with mock.patch("builtins.print"):
            ok = vc.warmup_session(session, 30)
        self.assertTrue(ok)
        args, kwargs = session.get.call_args
        self.assertEqual(args[0], vc.BASE_URL + "/")
        self.assertEqual(kwargs["timeout"], 30)
        headers = kwargs["headers"]
        self.assertEqual(headers["Sec-Fetch-Dest"], "document")
        self.assertEqual(headers["Sec-Fetch-Mode"], "navigate")
        self.assertEqual(headers["Sec-Fetch-Site"], "none")
        self.assertEqual(headers["Sec-Fetch-User"], "?1")
        self.assertEqual(headers["Upgrade-Insecure-Requests"], "1")
        self.assertNotIn("Origin", headers)
        self.assertNotIn("Referer", headers)

    def test_network_error_does_not_raise(self):
        session = mock.MagicMock()
        session.get.side_effect = requests.exceptions.ConnectionError("reset")
        with mock.patch("builtins.print"):
            self.assertFalse(vc.warmup_session(session, 30))

    def test_http_error_does_not_raise(self):
        session = mock.MagicMock()
        session.get.return_value = self._resp(status=503, body="Bad Gateway")
        with mock.patch("builtins.print"):
            self.assertFalse(vc.warmup_session(session, 30))

    def test_cf_challenge_reported_but_not_fatal(self):
        session = mock.MagicMock()
        session.get.return_value = _html_resp()
        with mock.patch("builtins.print") as mp:
            self.assertFalse(vc.warmup_session(session, 30))
        self.assertIn("Cloudflare", mp.call_args.args[0])

    def test_unexpected_exception_does_not_raise(self):
        session = mock.MagicMock()
        session.get.side_effect = ValueError("boom")
        with mock.patch("builtins.print"):
            self.assertFalse(vc.warmup_session(session, 30))


class TestFailoverSessionGet(unittest.TestCase):
    """预热用的 get() 也要走主备路由切换。"""

    def test_get_switches_on_connection_error(self):
        primary, fallback = mock.MagicMock(), mock.MagicMock()
        primary.get.side_effect = requests.exceptions.ConnectionError("reset")
        ok = mock.MagicMock(status_code=200)
        fallback.get.return_value = ok
        session = vc.FailoverSession(primary, fallback, "代理", "直连")
        self.assertIs(session.get("https://example.com/"), ok)
        self.assertTrue(session.switched)

    def test_get_no_fallback_reraises(self):
        primary = mock.MagicMock()
        primary.get.side_effect = requests.exceptions.ConnectionError("reset")
        session = vc.FailoverSession(primary, None, "直连", "")
        with self.assertRaises(requests.exceptions.ConnectionError):
            session.get("https://example.com/")

    def test_after_switch_uses_fallback_directly(self):
        primary, fallback = mock.MagicMock(), mock.MagicMock()
        primary.post.side_effect = requests.exceptions.ConnectionError("reset")
        fallback.post.return_value = mock.MagicMock(status_code=200)
        session = vc.FailoverSession(primary, fallback, "代理", "直连")
        session.post("https://example.com/")
        session.post("https://example.com/")
        self.assertEqual(primary.post.call_count, 1)
        self.assertEqual(fallback.post.call_count, 2)


class TestHeaderAlignment(unittest.TestCase):
    """请求头与 TLS 指纹对齐：curl_cffi 路径不写死旧 UA，XHR 不带导航专属头。"""

    def test_cffi_path_does_not_override_ua_or_client_hints(self):
        fake_module = mock.MagicMock()
        fake_session = fake_module.Session.return_value
        with mock.patch.object(vc, "cffi_requests", fake_module), \
             mock.patch.object(vc, "HTTP_IMPERSONATE", "chrome"):
            session = vc.make_session("http://p:1")
        self.assertIs(session, fake_session)
        fake_session.headers.update.assert_not_called()

    def test_requests_fallback_sets_static_browser_headers(self):
        with mock.patch.object(vc, "cffi_requests", None), \
             mock.patch.dict(os.environ, {"VIKACG_INSECURE": ""}, clear=False):
            session = vc.make_session("")
        self.assertEqual(session.headers["User-Agent"], vc.USER_AGENT)
        self.assertIn("Sec-Ch-Ua", session.headers)
        major = vc.USER_AGENT.split("Chrome/")[1].split(".")[0]
        self.assertIn(f'v="{major}"', session.headers["Sec-Ch-Ua"])

    def test_build_headers_cffi_removes_navigation_only_headers(self):
        with mock.patch.object(vc, "cffi_requests", mock.MagicMock()):
            headers = vc.build_headers("d", "c", token="t")
        for name in ("Sec-Fetch-User", "Upgrade-Insecure-Requests", "Cache-Control"):
            self.assertIn(name, headers)
            self.assertIsNone(headers[name])
        self.assertNotIn("User-Agent", headers)
        self.assertNotIn("Sec-Ch-Ua", headers)
        self.assertEqual(headers["Sec-Fetch-Dest"], "empty")
        self.assertEqual(headers["Authorization"], "Bearer t")

    def test_build_headers_requests_fallback_has_no_none_values(self):
        with mock.patch.object(vc, "cffi_requests", None):
            headers = vc.build_headers("d", "c")
        self.assertTrue(all(value is not None for value in headers.values()))
        self.assertNotIn("User-Agent", headers)  # 静态头挂在 session 上


class TestPauseBetweenWarmupAndApi(unittest.TestCase):
    def test_uses_random_delay_range(self):
        with mock.patch.object(vc.random, "uniform", return_value=2.5) as mu, \
             mock.patch.object(vc.time, "sleep") as ms:
            vc.pause_between_warmup_and_api()
        mu.assert_called_once_with(*vc.WARMUP_TO_API_DELAY)
        ms.assert_called_once_with(2.5)


class TestBannedMessage(unittest.TestCase):
    """403 封禁文案识别：账号级封禁不续期、不重登、不重试。"""

    def test_detect_keywords(self):
        self.assertTrue(vc._is_banned_message("账户已被封禁，无法进行编辑操作"))
        self.assertTrue(vc._is_banned_message("Account banned"))
        self.assertFalse(vc._is_banned_message("非法的客户端，请下载官方版本"))
        self.assertFalse(vc._is_banned_message(""))

    def test_run_one_task_403_banned_stops(self):
        auth = {"token": "tok", "refreshToken": "r", "deviceCode": "d",
                "clientCode": "c", "nickname": "", "from": "cache"}
        resp = {"http_code": 403, "json": {
            "status": "fail", "message": "账户已被封禁，无法进行编辑操作"}}
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc, "api_post", return_value=resp), \
             mock.patch.object(vc, "do_refresh") as dr, \
             mock.patch.object(vc, "do_login") as ml:
            result = vc.run_one_task(mock.MagicMock(), "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("封禁", result["error"])
        self.assertIn("申诉", result["error"])
        dr.assert_not_called()
        ml.assert_not_called()

    def test_cf_intercept_with_banned_word_not_account_ban(self):
        # Cloudflare 的 IP 封禁页可能含 banned，但不是站点账号封禁，不能误判
        auth = {"token": "tok", "refreshToken": "r", "deviceCode": "d",
                "clientCode": "c", "nickname": "", "from": "cache"}
        session = mock.MagicMock()
        session.post.return_value = _html_resp(
            403, body="<html>Error 1006: Your IP has been banned by Cloudflare</html>")
        with mock.patch.object(vc, "ensure_token", return_value=auth), \
             mock.patch.object(vc.time, "sleep"):
            result = vc.run_one_task(session, "a@x.com", "pw", 30, False)
        self.assertFalse(result["success"])
        self.assertIn("Cloudflare", result["error"])
        self.assertNotIn("账号已被封禁", result["error"])


class TestBannedAccountPaths(unittest.TestCase):
    """登录/续期路径的 403 封禁也要短路，不再继续发登录请求。"""

    def setUp(self):
        self._orig_file = vc.TOKEN_CACHE_FILE
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._tmp_path = path
        vc.TOKEN_CACHE_FILE = vc.Path(path)

    def tearDown(self):
        vc.TOKEN_CACHE_FILE = self._orig_file
        if os.path.exists(self._tmp_path):
            os.remove(self._tmp_path)

    @staticmethod
    def _banned_resp():
        return {"http_code": 403, "is_json": True,
                "json": {"status": "fail",
                         "message": "账户已被封禁，无法进行编辑操作"}}

    def test_login_403_banned_returns_hint(self):
        with mock.patch.object(vc, "api_post", return_value=self._banned_resp()):
            result = vc.do_login(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertIn("封禁", result["error"])
        self.assertIn("申诉", result["error"])

    def test_refresh_403_banned_raises(self):
        entry = {"refreshToken": "r", "deviceCode": "d", "clientCode": "c"}
        with mock.patch.object(vc, "api_post", return_value=self._banned_resp()):
            with self.assertRaises(vc.BannedAccountError) as cm:
                vc.do_refresh(mock.MagicMock(), entry, 30)
        self.assertIn("封禁", str(cm.exception))

    def test_ensure_token_refresh_banned_skips_login(self):
        token = TestJwtExp._make_jwt({"exp": int(time.time()) + 3600})
        vc.write_token_cache("a@x.com", {"token": token, "refreshToken": "r",
                                         "deviceCode": "d", "clientCode": "c"})
        with mock.patch.object(vc, "do_refresh",
                               side_effect=vc.BannedAccountError("账号已被封禁 (HTTP 403)")), \
             mock.patch.object(vc, "do_login") as ml:
            auth = vc.ensure_token(mock.MagicMock(), "a@x.com", "pw", 30)
        self.assertIn("封禁", auth["error"])
        ml.assert_not_called()

    def test_do_login_regenerates_when_only_one_code_present(self):
        resp = {"http_code": 200, "json": {
            "status": "success",
            "data": {"token": "t", "refreshToken": "r", "user": {"name": "n"}}}}
        with mock.patch.object(vc, "api_post", return_value=resp), \
             mock.patch.object(vc, "new_device_identity",
                               return_value=("new-d", "new-c")) as mi:
            entry = vc.do_login(mock.MagicMock(), "a@x.com", "pw", 30,
                                device_code="old-d", client_code="")
        mi.assert_called_once()
        self.assertEqual(entry["deviceCode"], "new-d")
        self.assertEqual(entry["clientCode"], "new-c")


class TestDomainSelection(unittest.TestCase):
    """主站 .com 优先，遇 CF 挑战/预热失败自动切首选备胎 .work；显式配置不回退。"""

    def setUp(self):
        self._orig_base = vc.BASE_URL
        self._orig_api = vc.API_BASE

    def tearDown(self):
        vc.BASE_URL = self._orig_base
        vc.API_BASE = self._orig_api

    def test_default_constants(self):
        self.assertEqual(vc.PRIMARY_BASE_URL, "https://www.vikacg.com")
        self.assertEqual(vc.BACKUP_BASE_URL, "https://www.vikacg.work")
        self.assertEqual(vc.BASE_URL_CANDIDATES,
                         ("https://www.vikacg.com", "https://www.vikacg.work"))

    def test_set_base_url_updates_api_and_referer(self):
        vc.set_base_url("https://www.vikacg.com")
        self.assertEqual(vc.API_BASE, "https://www.vikacg.com/api/vikacg/v1")
        with mock.patch.object(vc, "cffi_requests", None):
            headers = vc.build_headers("d", "c")
        self.assertEqual(headers["Referer"], "https://www.vikacg.com/")
        self.assertEqual(headers["Origin"], "https://www.vikacg.com")

    def test_falls_back_to_backup_when_primary_fails(self):
        seen = []

        def fake_warmup(session, timeout):
            seen.append(vc.BASE_URL)
            return len(seen) == 2  # 主站失败、备胎成功

        with mock.patch.object(vc, "warmup_session", side_effect=fake_warmup):
            vc.choose_base_url(mock.MagicMock(), 30)
        self.assertEqual(seen, [vc.PRIMARY_BASE_URL, vc.BACKUP_BASE_URL])
        self.assertEqual(vc.BASE_URL, vc.BACKUP_BASE_URL)
        self.assertEqual(vc.API_BASE, vc.BACKUP_BASE_URL + "/api/vikacg/v1")

    def test_primary_success_keeps_com(self):
        with mock.patch.object(vc, "warmup_session", return_value=True) as mw:
            vc.choose_base_url(mock.MagicMock(), 30)
        self.assertEqual(vc.BASE_URL, vc.PRIMARY_BASE_URL)
        mw.assert_called_once()

    def test_explicit_url_no_fallback(self):
        with mock.patch.object(vc, "warmup_session", return_value=False) as mw:
            vc.choose_base_url(mock.MagicMock(), 30, "https://example.com")
        self.assertEqual(vc.BASE_URL, "https://example.com")
        self.assertEqual(vc.API_BASE, "https://example.com/api/vikacg/v1")
        mw.assert_called_once()


class TestDeviceIdentityFormat(unittest.TestCase):
    def test_device_code_hex_and_client_code_uuid(self):
        device_code, client_code = vc.new_device_identity()
        self.assertRegex(device_code, r"^[0-9a-f]{32}$")
        self.assertRegex(
            client_code,
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


class TestStartupDelay(unittest.TestCase):
    """启动随机延迟：默认 2~30 分钟，可通过 VIKACG_RANDOM_DELAY 关闭。"""

    def test_default_range_and_sleep(self):
        with mock.patch.dict(os.environ, {"VIKACG_RANDOM_DELAY": ""}, clear=False), \
             mock.patch.object(vc.random, "randint", return_value=734) as mr, \
             mock.patch.object(vc.time, "sleep") as ms, \
             mock.patch("builtins.print"):
            delay = vc.random_startup_delay()
        self.assertEqual(delay, 734)
        mr.assert_called_once_with(*vc.STARTUP_DELAY_RANGE)
        self.assertEqual(vc.STARTUP_DELAY_RANGE, (120, 1800))
        ms.assert_called_once_with(734)

    def test_disable_values_skip_sleep(self):
        for value in ("0", "off", "false", "none", "OFF"):
            with mock.patch.dict(os.environ, {"VIKACG_RANDOM_DELAY": value}, clear=False), \
                 mock.patch.object(vc.time, "sleep") as ms, \
                 mock.patch("builtins.print"):
                delay = vc.random_startup_delay()
            self.assertEqual(delay, 0, value)
            ms.assert_not_called()

    def test_invalid_value_uses_default_range(self):
        with mock.patch.dict(os.environ, {"VIKACG_RANDOM_DELAY": "abc"}, clear=False), \
             mock.patch.object(vc.random, "randint", return_value=120) as mr, \
             mock.patch.object(vc.time, "sleep") as ms, \
             mock.patch("builtins.print"):
            delay = vc.random_startup_delay()
        self.assertEqual(delay, 120)
        mr.assert_called_once_with(120, 1800)
        ms.assert_called_once_with(120)


if __name__ == "__main__":
    unittest.main()
