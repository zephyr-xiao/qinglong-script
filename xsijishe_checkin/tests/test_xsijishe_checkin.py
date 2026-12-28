# -*- coding: utf-8 -*-
"""xsijishe_checkin 单元测试（标准库 unittest，全部 mock，不发真实请求）

覆盖：账号解析（含 Cookie/@ 歧义回归）/ 邮箱脱敏 / 域名候选与运行时排序学习 /
签到接口三态判定 / 签到统计解析 / 网络错误判定 / Cookie 缓存单账号读写与删除 /
同账号连续登录失败熔断 / Playwright 兜底开关 / curl_cffi 后端与 Cloudflare 挑战页判定。
真实网络请求不进单测（本地干跑负责）。
"""
import io
import os
import sys
import json
import types
import tempfile
import unittest
import contextlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import xsijishe_checkin as msc
except SystemExit:
    # 依赖缺失时打桩后重新加载（青龙外最小环境兜底）。
    # 属性只允许赋到本次新建的 stub 上：sys.modules 里已存在的真实模块
    # （哪怕缺的是另一个依赖）一旦被改属性，会污染同进程后续所有测试模块，
    # 全量跑时其他脚本的 requests.Session() 会拿到 object() 直接崩。
    stubs = {}
    for name in ("requests", "bs4"):
        if name not in sys.modules:
            stubs[name] = types.ModuleType(name)
            sys.modules[name] = stubs[name]
    if "requests" in stubs:
        stubs["requests"].Session = object
    if "bs4" in stubs:
        stubs["bs4"].BeautifulSoup = object
    import xsijishe_checkin as msc

try:
    import requests  # noqa: E402  真实库存在时才跑 SSL 降级用例
    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False

try:
    import curl_cffi  # noqa: F401  仅 curl_cffi 后端相关用例需要
    _HAS_CURL_CFFI = True
except Exception:
    _HAS_CURL_CFFI = False


@contextlib.contextmanager
def quiet():
    """屏蔽被测函数的 print 输出，保持测试输出干净。"""
    with contextlib.redirect_stdout(io.StringIO()):
        yield


# ---------- 实测样本（2026-10-10 真机抓取） ----------
REAL_COOKIE = ("SgL6_2132_saltkey=AbCd1234; SgL6_2132_lastvisit=1759999999; "
               "SgL6_2132_auth=abcdef%09xyz; server_session_5db84476=deadbeef")
SAMPLE_SIGN_PAGE_STATS = ('<input type="hidden" id="lxdays" value="49" />'
                          '<input type="hidden" id="lxlevel" value="6" />'
                          '<input type="hidden" id="lxreward" value="234" />'
                          '<input type="hidden" id="lxtdays" value="91" />')
# 2026-12-22 新版签到页（真实页面片段）
SAMPLE_SIGN_PAGE_NEW = ('<div class="xsj-sign-numbers">'
                        '<b data-sign-lasted>28</b><small>连续签到</small>'
                        '<b data-sign-days>162</b><small>累计签到</small>'
                        '<b data-sign-mdays>21</b><small>本月签到</small>'
                        '</div><span data-sign-level>称号 · 货车司机</span>')
SAMPLE_SIGN_PAGE_NEW_FORM = (
    '<a href="member.php?mod=logging&amp;action=logout&amp;formhash=ab12cd34">退出</a>'
    '<form method="post" action="plugin.php?id=k_misign:sign&amp;operation=qiandao" data-sign-form>'
    '<input type="hidden" name="formhash" value="ab12cd34">'
    '<input type="hidden" name="sign_return" value="1"></form>')
# 2026-12-22 新版签到接口 JSON（字段按 sign-ui.js 校验规则）
SAMPLE_SIGN_JSON_OK = {
    "code": "ok", "message": "签到成功", "signed": True,
    "days": 163, "lasted": 29, "mdays": 22, "rank": 123, "reward": 196,
    "progress": {"label": "称号 · 货车司机", "hint": "", "percent": 86, "max": 100},
    "todayq": 9648, "highestq": 44754, "lastreward": 196,
}
SAMPLE_SIGN_JSON_ALREADY = dict(SAMPLE_SIGN_JSON_OK, code="already", message="今日已签")
SAMPLE_SIGN_JSON_FAIL = dict(SAMPLE_SIGN_JSON_OK, code="error", signed=False, message="操作过于频繁")
# 2026-10-10 真机抓取的登录成功响应片段（站点模板色值为 #2B8BD6，非历史值 #00FFCC）
SAMPLE_LOGIN_WELCOME = ("$('succeedlocation').innerHTML = '欢迎您回来，"
                        '<font color="#2B8BD6">Lv.3新手司机</font> zephyr_xiao，'
                        "现在将转入登录前页面';</script>")


class FakeHTTPError(Exception):
    """模拟 requests.HTTPError：带 response.status_code，供瞬时错误判定使用。"""

    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.response = types.SimpleNamespace(status_code=status_code)


class FakeResponse:
    def __init__(self, text, status_code=200, url=None):
        self.text = text
        self.status_code = status_code
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise FakeHTTPError(self.status_code)


class FakeSession:
    """按顺序返回预置响应；只剩一条时反复返回它。记录请求过的 URL。

    元素可以是文本（默认 200）或 FakeResponse（指定状态码）。
    """

    def __init__(self, *texts):
        self._texts = list(texts)
        self.calls = []

    def _next(self, url):
        self.calls.append(url)
        item = self._texts[0] if len(self._texts) == 1 else self._texts.pop(0)
        return item if isinstance(item, FakeResponse) else FakeResponse(item)

    def get(self, url, **kwargs):
        return self._next(url)

    def post(self, url, **kwargs):
        return self._next(url)


def _ok(host):
    return msc._result(True, "ok", "✅ 签到成功", "账号 1 [Cookie]", host)


def _login_failed(host):
    return msc._result(False, "login_failed", "❌ 登录失败", "账号 1 [x***x@mail.com]", host)


class TestParseAccounts(unittest.TestCase):
    def test_real_cookie_string(self):
        accs = msc.parse_accounts(REAL_COOKIE)
        self.assertEqual(len(accs), 1)
        self.assertEqual(accs[0]["type"], "cookie")
        self.assertEqual(accs[0]["cookie"], REAL_COOKIE)

    def test_email_password(self):
        accs = msc.parse_accounts("user@mail.com&mypassword")
        self.assertEqual(accs[0]["type"], "credential")
        self.assertEqual(accs[0]["email"], "user@mail.com")
        self.assertEqual(accs[0]["password"], "mypassword")

    def test_cookie_with_at_and_amp_is_cookie(self):
        """回归：含 @ 的 Cookie 值不能被误判成邮箱密码账号。"""
        raw = "sid=abc@def; auth=xyz&123; lastvisit=1"
        accs = msc.parse_accounts(raw)
        self.assertEqual(accs[0]["type"], "cookie")
        self.assertEqual(accs[0]["cookie"], raw)

    def test_single_cookie_pair_still_cookie(self):
        self.assertEqual(msc.parse_accounts("onlykey=onlyvalue")[0]["type"], "cookie")

    def test_password_containing_ampersand(self):
        accs = msc.parse_accounts("a@b.com&p&ss")
        self.assertEqual(accs[0]["type"], "credential")
        self.assertEqual(accs[0]["password"], "p&ss")

    def test_multi_line_with_blank_lines(self):
        raw = "user1@mail.com&pw1\n\n  \ncookie_a=1; cookie_b=2\n"
        accs = msc.parse_accounts(raw)
        self.assertEqual([a["type"] for a in accs], ["credential", "cookie"])
        self.assertEqual(accs[0]["label"], "账号 1 [u***1@mail.com]")

    def test_empty(self):
        self.assertEqual(msc.parse_accounts(""), [])
        self.assertEqual(msc.parse_accounts("   \n  "), [])


class TestMaskEmail(unittest.TestCase):
    def test_long_local_part(self):
        self.assertEqual(msc.mask_email("abcdef@gmail.com"), "a***f@gmail.com")

    def test_short_local_part(self):
        self.assertEqual(msc.mask_email("ab@gmail.com"), "a*@gmail.com")

    def test_not_email(self):
        self.assertEqual(msc.mask_email("not-an-email"), "not-an-email")
        self.assertEqual(msc.mask_email(""), "未知")


class TestResolveProxy(unittest.TestCase):
    """代理优先级：脚本专属变量 > 青龙全局代理 > 直连。"""

    def _resolve(self, env, *keys):
        with mock.patch.dict(os.environ, env, clear=True):
            return msc.resolve_proxy(*keys)

    def test_specific_wins_over_global(self):
        proxy, source = self._resolve(
            {"SIJISHE_PROXY": "http://specific:1", "HTTPS_PROXY": "http://global:2"},
            "SIJISHE_PROXY")
        self.assertEqual((proxy, source), ("http://specific:1", "SIJISHE_PROXY"))

    def test_global_used_when_specific_empty(self):
        proxy, source = self._resolve({"HTTPS_PROXY": "http://global:2"}, "SIJISHE_PROXY")
        self.assertEqual((proxy, source), ("http://global:2", "HTTPS_PROXY"))

    def test_lowercase_global_key(self):
        proxy, source = self._resolve({"http_proxy": "http://global:3"}, "SIJISHE_PROXY")
        self.assertEqual(proxy, "http://global:3")
        # Windows 的 os.environ 大小写不敏感，命中的变量名可能是任一写法
        self.assertIn(source, ("HTTP_PROXY", "http_proxy"))

    def test_none_configured(self):
        self.assertEqual(self._resolve({}, "SIJISHE_PROXY"), ("", ""))

    def test_mask_proxy_hides_credentials(self):
        self.assertEqual(msc.mask_proxy("http://user:pass@host:7890"), "http://***@host:7890")
        self.assertEqual(msc.mask_proxy("http://127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(msc.mask_proxy(""), "")


class TestHostCandidates(unittest.TestCase):
    def test_known_hosts_excludes_dead_domains(self):
        # 退役域名（301 到发布页 / TLS 握手失败）不能留在候选里，否则白耗一轮请求
        for dead in ("xsijishe.ink", "sjslt.cc", "sjs47.com",
                     "sjs96.com", "sjs66.com", "dlsjs.com", "dlsjs.net"):
            self.assertNotIn(dead, msc.KNOWN_HOSTS)
            self.assertIn(dead, msc.DEAD_HOSTS)
        for alive in ("xsijishe.net", "sjsdd.com", "sjsdd.net", "sjs66.net", "xsijishe.com"):
            self.assertIn(alive, msc.KNOWN_HOSTS)

    def test_get_hosts_manual_override(self):
        with mock.patch.dict(os.environ, {"SIJISHE_HOST": "dlsjs.net"}), quiet():
            hosts, source = msc.get_hosts(False)
        self.assertEqual(hosts, ["dlsjs.net"])
        self.assertIn("手动", source)

    def test_get_hosts_falls_back_to_builtin(self):
        with mock.patch.dict(os.environ, {"SIJISHE_HOST": ""}), quiet():
            hosts, source = msc.get_hosts(False)
        self.assertEqual(hosts, list(msc.KNOWN_HOSTS))
        self.assertIn("内置", source)


class TestOrderHosts(unittest.TestCase):
    def test_preferred_moved_to_front(self):
        self.assertEqual(msc._order_hosts(["a.com", "b.com", "c.com"], "c.com"),
                         ["c.com", "a.com", "b.com"])

    def test_preferred_not_in_list_prepended(self):
        """放行 Cookie 签发自新镜像域名时也要排到最前，不能静默丢弃。"""
        self.assertEqual(msc._order_hosts(["a.com", "b.com"], "z.com"),
                         ["z.com", "a.com", "b.com"])

    def test_no_preferred(self):
        self.assertEqual(msc._order_hosts(["a.com"], None), ["a.com"])


class TestResultHelper(unittest.TestCase):
    def test_shape(self):
        r = msc._result(True, "ok", "msg", "label", "host.com")
        self.assertEqual(r, {"success": True, "reason": "ok", "message": "msg",
                             "label": "label", "host": "host.com"})


class TestParseLoginWelcome(unittest.TestCase):
    def test_real_sample(self):
        """回归：站点字体色值已改，不能再写死 #00FFCC，且昵称不能带 HTML 标签。"""
        self.assertEqual(msc.parse_login_welcome(SAMPLE_LOGIN_WELCOME),
                         "等级: Lv.3新手司机，昵称: zephyr_xiao")

    def test_without_nickname(self):
        inner = '欢迎您回来，<font color="#123456">Lv.1新手上路</font>，现在将转入'
        self.assertEqual(msc.parse_login_welcome(inner), "等级: Lv.1新手上路")

    def test_fallback_strips_tags(self):
        inner = "欢迎您回来，<b>someone</b>，现在将转入登录前页面"
        self.assertEqual(msc.parse_login_welcome(inner), "someone")

    def test_no_welcome_text(self):
        self.assertEqual(msc.parse_login_welcome("登录失败，请重试"), "")


class TestFetchLoginParams(unittest.TestCase):
    LOGIN_PAGE = ('<input type="hidden" name="formhash" value="ab12cd34" />'
                  '<div id="main_messaqge_abcde"></div>')

    def test_extracts_params(self):
        session = FakeSession(self.LOGIN_PAGE)
        with quiet():
            formhash, seccodehash, loginhash = msc.fetch_login_params("dlsjs.net", session, False)
        self.assertEqual(formhash, "ab12cd34")
        self.assertIsNone(seccodehash)
        self.assertEqual(loginhash, "abcde")

    def test_http_403_raises_login_param_error(self):
        """403 是 cookie 门槛：必须抛 LoginParamError 交给上层换域名重试，
        不能返回 (None, None, None) 再拿 loginhash=None 去发登录请求。"""
        session = FakeSession(FakeResponse("<html>403</html>", 403))
        with quiet(), self.assertRaises(msc.LoginParamError):
            msc.fetch_login_params("dlsjs.net", session, False)

    def test_missing_hash_raises_login_param_error(self):
        session = FakeSession("<html>导航页，没有登录表单</html>")
        with quiet(), self.assertRaises(msc.LoginParamError):
            msc.fetch_login_params("sjs96.com", session, False)


class TestDoLogin(unittest.TestCase):
    def test_welcome_means_success(self):
        session = FakeSession(f"<root><![CDATA[{SAMPLE_LOGIN_WELCOME}]]></root>")
        with quiet():
            ok = msc.do_login("dlsjs.net", "a@b.com", "pw", "ab12cd34", "abcde", session)
        self.assertTrue(ok)

    def test_http_500_with_welcome_is_success(self):
        """2026-12-22 实测：站点登录成功也返回 HTTP 500，必须按 CDATA 内容判成功。"""
        session = FakeSession(FakeResponse(
            f"<root><![CDATA[{SAMPLE_LOGIN_WELCOME}]]></root>", 500))
        with quiet():
            ok = msc.do_login("xsijishe.net", "a@b.com", "pw", "ab12cd34", "abcde", session)
        self.assertTrue(ok)

    def test_cdata_without_welcome_is_real_failure(self):
        session = FakeSession("<root><![CDATA[登录失败，密码错误]]></root>")
        with quiet():
            ok = msc.do_login("dlsjs.net", "a@b.com", "pw", "ab12cd34", "abcde", session)
        self.assertFalse(ok)

    def test_http_500_login_failed_is_business_failure(self):
        session = FakeSession(FakeResponse(
            "<root><![CDATA[登录失败，您还可以尝试 9 次]]></root>", 500))
        with quiet():
            ok = msc.do_login("xsijishe.net", "a@b.com", "pw", "ab12cd34", "abcde", session)
        self.assertFalse(ok)

    def test_locked_raises_login_locked(self):
        """密码错误次数过多 → 立即抛 LoginLockedError，不再换域名撞锁。"""
        session = FakeSession(FakeResponse(
            "<root><![CDATA[密码错误次数过多，请 15 分钟后重新登录]]></root>", 500))
        with quiet(), self.assertRaises(msc.LoginLockedError):
            msc.do_login("xsijishe.net", "a@b.com", "pw", "ab12cd34", "abcde", session)

    def test_non_cdata_page_is_host_level(self):
        """站点 System Error / CF 挑战页不是凭据错误，必须抛 LoginParamError（不计熔断）。"""
        session = FakeSession("<!DOCTYPE html><title>dlsjs.net - System Error</title>")
        with quiet(), self.assertRaises(msc.LoginParamError):
            msc.do_login("dlsjs.net", "a@b.com", "pw", "ab12cd34", "abcde", session)

    def test_http_520_is_host_level(self):
        session = FakeSession(FakeResponse("<html>520</html>", 520))
        with quiet(), self.assertRaises(FakeHTTPError):
            msc.do_login("dlsjs.net", "a@b.com", "pw", "ab12cd34", "abcde", session)

    def test_redirect_to_other_host_raises_login_param_error(self):
        session = FakeSession(FakeResponse(
            "<html>发布页</html>", 200, url="https://47447.net/"))
        with quiet(), self.assertRaises(msc.LoginParamError):
            msc.do_login("dlsjs.net", "a@b.com", "pw", "ab12cd34", "abcde", session)


class TestCheckCookieValid(unittest.TestCase):
    LOGGED_IN_HTML = ('<html><a href="member.php?mod=logging&amp;action=logout&amp;formhash=ab12cd34">'
                      '退出</a></html>')

    def test_logged_in(self):
        session = FakeSession(self.LOGGED_IN_HTML)
        with quiet():
            self.assertTrue(msc.check_cookie_valid("xsijishe.net", session))

    def test_logged_in_http_500_still_valid(self):
        """2026-12-22 实测：登录态页面返回 HTTP 500，但内容含退出链接即有效。"""
        session = FakeSession(FakeResponse(self.LOGGED_IN_HTML, 500))
        with quiet():
            self.assertTrue(msc.check_cookie_valid("xsijishe.net", session))

    def test_need_login(self):
        session = FakeSession("<html>请先登录</html>")
        with quiet():
            self.assertFalse(msc.check_cookie_valid("xsijishe.net", session))

    def test_guest_page_marker(self):
        session = FakeSession("<html><div>游客您好</div></html>")
        with quiet():
            self.assertFalse(msc.check_cookie_valid("xsijishe.net", session))

    def test_redirect_to_release_page_raises_host_level(self):
        session = FakeSession(FakeResponse(
            "<html>发布页</html>", 200, url="https://47447.net/"))
        with quiet(), self.assertRaises(msc.HostLevelError):
            msc.check_cookie_valid("dlsjs.net", session)

    def test_transient_http_error_raises(self):
        """403/520 不能被当成「Cookie 失效」，否则会误删仍然有效的缓存。"""
        session = FakeSession(FakeResponse("<html>520</html>", 520))
        with quiet(), self.assertRaises(FakeHTTPError):
            msc.check_cookie_valid("dlsjs.net", session)


class TestFetchSignHash(unittest.TestCase):
    def test_new_sign_form_extracts_formhash_even_http_500(self):
        session = FakeSession(FakeResponse(SAMPLE_SIGN_PAGE_NEW_FORM, 500))
        with quiet():
            sign_hash = msc.fetch_sign_hash("xsijishe.net", session, False)
        self.assertEqual(sign_hash, "ab12cd34")

    def test_already_signed_falls_back_to_generic_formhash(self):
        """已签到页面没有表单，回退到搜索栏/退出链接里的会话 formhash。"""
        html = ('<a href="member.php?mod=logging&amp;action=logout&amp;formhash=ab12cd34">退出</a>'
                '<a href="search.php?formhash=ab12cd34">搜索</a>')
        session = FakeSession(FakeResponse(html, 500))
        with quiet():
            sign_hash = msc.fetch_sign_hash("xsijishe.net", session, False)
        self.assertEqual(sign_hash, "ab12cd34")

    def test_guest_page_returns_none(self):
        session = FakeSession("<html><div>游客您好</div></html>")
        with quiet():
            self.assertIsNone(msc.fetch_sign_hash("xsijishe.net", session, False))

    def test_redirect_raises_host_level(self):
        session = FakeSession(FakeResponse(
            "<html>发布页</html>", 200, url="https://47447.net/"))
        with quiet(), self.assertRaises(msc.HostLevelError):
            msc.fetch_sign_hash("dlsjs.net", session, False)

    def test_missing_hash_with_503_raises_http_error(self):
        session = FakeSession(FakeResponse(
            "<title>xsijishe.net - System Error</title>", 503))
        with quiet(), self.assertRaises(FakeHTTPError):
            msc.fetch_sign_hash("xsijishe.net", session, False)

    def test_missing_hash_with_200_raises_login_param_error(self):
        html = '<a href="member.php?mod=logging&amp;action=logout">退出</a>'
        session = FakeSession(html)
        with quiet(), self.assertRaises(msc.LoginParamError):
            msc.fetch_sign_hash("xsijishe.net", session, False)


class TestIsNetworkError(unittest.TestCase):
    def test_ssl_and_connection(self):
        self.assertTrue(msc._is_network_error(Exception("SSLError: bad handshake")))
        self.assertTrue(msc._is_network_error(Exception("Connection reset by peer")))
        self.assertTrue(msc._is_network_error(Exception("HTTPSConnectionPool timeout")))

    def test_curl_cffi_error_messages(self):
        """curl_cffi（BoringSSL/curl）的异常文本也属网络错误，换域名可能恢复。"""
        self.assertTrue(msc._is_network_error(Exception(
            "Failed to perform, curl: (35) BoringSSL SSL_connect: Connection closed "
            "abruptly (SSL_ERROR_SYSCALL; error queue empty)")))
        self.assertTrue(msc._is_network_error(Exception(
            "Failed to perform, curl: (6) Could not resolve host: example.com")))
        self.assertTrue(msc._is_network_error(Exception(
            "Failed to perform, curl: (7) Failed to connect to example.com port 443")))

    def test_business_error(self):
        self.assertFalse(msc._is_network_error(Exception("登录失败")))
        self.assertFalse(msc._is_network_error(Exception("HTTP 404")))


class TestIsCfChallenge(unittest.TestCase):
    """Cloudflare Managed Challenge 与 403 cookie 门槛的区分。"""

    def test_challenge_header(self):
        resp = types.SimpleNamespace(headers={"cf-mitigated": "challenge"})
        self.assertTrue(msc._is_cf_challenge(resp))

    def test_cookie_gate_403_not_challenge(self):
        resp = types.SimpleNamespace(headers={"server": "cloudflare"})
        self.assertFalse(msc._is_cf_challenge(resp))

    def test_response_without_headers(self):
        self.assertFalse(msc._is_cf_challenge(types.SimpleNamespace()))


class TestBuildHeaders(unittest.TestCase):
    """curl_cffi 路径默认不覆盖 UA（保持 TLS/UA/CH 一致），有 CF 放行 UA 时优先用它。"""

    def test_curl_cffi_mode_omits_user_agent(self):
        with mock.patch.object(msc, "curl_requests", object()):
            headers = msc._build_headers(None, {"Referer": "https://example.com/"})
        self.assertNotIn("User-Agent", headers)
        self.assertEqual(headers["Referer"], "https://example.com/")

    def test_requests_fallback_adds_user_agent(self):
        with mock.patch.object(msc, "curl_requests", None):
            headers = msc._build_headers()
        self.assertEqual(headers["User-Agent"], msc.DEFAULT_UA)

    def test_extra_headers_preserved(self):
        with mock.patch.object(msc, "curl_requests", None):
            headers = msc._build_headers(None, {"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(headers["User-Agent"], msc.DEFAULT_UA)
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")

    def test_cf_clearance_user_agent_overrides_backend_default(self):
        """携带 cf_clearance 时必须发送签发时的浏览器 UA（与 Cookie 绑定）。"""
        session = types.SimpleNamespace(cf_user_agent="Mozilla/5.0 Chrome/159.0.0.0")
        with mock.patch.object(msc, "curl_requests", object()):
            headers = msc._build_headers(session)
        self.assertEqual(headers["User-Agent"], "Mozilla/5.0 Chrome/159.0.0.0")

    def test_cf_clearance_ua_syncs_client_hints(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
        session = types.SimpleNamespace(cf_user_agent=ua)
        with mock.patch.object(msc, "curl_requests", object()):
            headers = msc._build_headers(session)
        self.assertIn("Chromium\";v=\"159\"", headers["sec-ch-ua"])
        self.assertIn("Google Chrome\";v=\"159\"", headers["sec-ch-ua"])
        self.assertEqual(headers["sec-ch-ua-platform"], "\"Windows\"")
        self.assertEqual(headers["sec-ch-ua-mobile"], "?0")

    def test_cf_clearance_edge_ua_client_hints(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0")
        hints = msc._cf_client_hints(ua)
        self.assertIn("Microsoft Edge\";v=\"143\"", hints["sec-ch-ua"])
        self.assertEqual(hints["sec-ch-ua-platform"], "\"Windows\"")

    def test_cf_clearance_ua_overrides_requests_fallback_default(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
        session = types.SimpleNamespace(cf_user_agent=ua)
        with mock.patch.object(msc, "curl_requests", None):
            headers = msc._build_headers(session)
        self.assertEqual(headers["User-Agent"], ua)
        self.assertNotEqual(headers["User-Agent"], msc.DEFAULT_UA)


class TestCfClearanceCache(unittest.TestCase):
    """Cloudflare 放行 Cookie（cf_clearance + UA）缓存读取与注入。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sjs_cf_")
        self.cf_file = Path(self.tmpdir) / "xsijishe_cf_cookie.json"
        self._patch = mock.patch.object(msc, "CF_CLEARANCE_FILE", self.cf_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def _write(self, data):
        self.cf_file.write_text(json.dumps(data), encoding="utf-8")

    def test_missing_file_returns_empty(self):
        self.assertEqual(msc.read_cf_clearance(), {})

    def test_valid_file_returns_fields(self):
        self._write({"cf_clearance": "abc", "user_agent": "UA/1",
                     "host": "sjsdd.com", "update_time": "2026-12-29 02:00:00"})
        cf = msc.read_cf_clearance()
        self.assertEqual(cf["cf_clearance"], "abc")
        self.assertEqual(cf["user_agent"], "UA/1")
        self.assertEqual(cf["host"], "sjsdd.com")
        self.assertEqual(cf["update_time"], "2026-12-29 02:00:00")

    def test_missing_required_fields_ignored(self):
        self._write({"cf_clearance": "abc"})
        with quiet():
            self.assertEqual(msc.read_cf_clearance(), {})
        self._write({"user_agent": "UA/1"})
        with quiet():
            self.assertEqual(msc.read_cf_clearance(), {})

    def test_invalid_json_ignored(self):
        self.cf_file.write_text("{not json", encoding="utf-8")
        with quiet():
            self.assertEqual(msc.read_cf_clearance(), {})

    def test_non_dict_json_ignored(self):
        self._write(["not", "a", "dict"])
        with quiet():
            self.assertEqual(msc.read_cf_clearance(), {})

    def test_missing_optional_fields_default_empty(self):
        self._write({"cf_clearance": "abc", "user_agent": "UA/1"})
        cf = msc.read_cf_clearance()
        self.assertEqual(cf["host"], "")
        self.assertEqual(cf["update_time"], "")

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_new_session_injects_cf_cookie_and_ua(self):
        cf = {"cf_clearance": "abc", "user_agent": "UA/1"}
        s = msc._new_session("", cf)
        self.assertEqual(s.cookies.get("cf_clearance"), "abc")
        self.assertEqual(s.cf_user_agent, "UA/1")

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_new_session_without_cf_has_empty_ua(self):
        s = msc._new_session("")
        self.assertEqual(s.cf_user_agent, "")
        self.assertIsNone(s.cookies.get("cf_clearance"))

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_new_session_ua_only_without_cookie_ignored(self):
        """只给 user_agent 没给 cf_clearance 时不应覆盖 UA。"""
        s = msc._new_session("", {"user_agent": "UA/ONLY"})
        self.assertEqual(s.cf_user_agent, "")
        self.assertIsNone(s.cookies.get("cf_clearance"))

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_cached_cookie_does_not_override_cf_clearance(self):
        """旧账号 Cookie 缓存里的 cf_clearance 不能覆盖放行 Cookie 文件的新值。"""
        s = msc._new_session("", {"cf_clearance": "new", "user_agent": "UA/1"})
        msc.apply_cookies(s, "cf_clearance=old; SgL6_2132_auth=abc")
        self.assertEqual(s.cookies.get("cf_clearance"), "new")
        cached = msc.get_session_cookies_str(s)
        self.assertIn("SgL6_2132_auth=abc", cached)
        self.assertNotIn("cf_clearance", cached)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_cf_cookies_filtered_from_cache_string(self):
        s = msc._new_session("", {"cf_clearance": "new", "user_agent": "UA/1"})
        s.cookies.set("cf_chl_rc_ni", "1")
        s.cookies.set("__cf_bm", "x")
        s.cookies.set("server_session_x", "ok")
        cached = msc.get_session_cookies_str(s)
        self.assertNotIn("cf_clearance", cached)
        self.assertNotIn("cf_chl_rc_ni", cached)
        self.assertNotIn("__cf_bm", cached)
        self.assertIn("server_session_x=ok", cached)


class TestTransientHttpError(unittest.TestCase):
    """403 是 cookie 门槛、5xx 是边缘抖动，都属可重试的主机级故障。"""

    def test_transient_statuses(self):
        for code in (403, 429, 500, 502, 503, 504, 520, 522, 524):
            self.assertTrue(msc._is_transient_http_error(FakeHTTPError(code)), code)

    def test_permanent_statuses(self):
        for code in (200, 301, 404, 410):
            self.assertFalse(msc._is_transient_http_error(FakeHTTPError(code)), code)

    def test_error_without_response(self):
        self.assertFalse(msc._is_transient_http_error(Exception("boom")))

    def test_host_level_combines_both(self):
        self.assertTrue(msc._is_host_level_error(FakeHTTPError(520)))
        self.assertTrue(msc._is_host_level_error(Exception("SSLError: EOF")))
        self.assertFalse(msc._is_host_level_error(FakeHTTPError(404)))
        self.assertFalse(msc._is_host_level_error(Exception("密码错误")))


class TestDoSignin(unittest.TestCase):
    def _json(self, data, status=200):
        return FakeResponse(json.dumps(data, ensure_ascii=False), status)

    def test_success_json(self):
        session = FakeSession(self._json(SAMPLE_SIGN_JSON_OK))
        with quiet():
            result = msc.do_signin("xsijishe.net", "ab12cd34", session, False)
        self.assertEqual(result["status"], "success")
        self.assertIn("签到成功", result["message"])
        self.assertIn("连续 29 天", result["message"])
        self.assertIn("累计 163 天", result["message"])
        self.assertIn("operation=qiandao", session.calls[-1])

    def test_already_json(self):
        session = FakeSession(self._json(SAMPLE_SIGN_JSON_ALREADY))
        with quiet():
            result = msc.do_signin("xsijishe.net", "ab12cd34", session, False)
        self.assertEqual(result["status"], "already")
        self.assertIn("今日已签", result["message"])
        self.assertIn("连续 29 天", result["message"])

    def test_fail_json(self):
        session = FakeSession(self._json(SAMPLE_SIGN_JSON_FAIL))
        with quiet():
            result = msc.do_signin("xsijishe.net", "ab12cd34", session, False)
        self.assertEqual(result["status"], "fail")
        self.assertIn("操作过于频繁", result["message"])

    def test_http_500_json_still_parsed(self):
        session = FakeSession(self._json(SAMPLE_SIGN_JSON_OK, 500))
        with quiet():
            result = msc.do_signin("xsijishe.net", "ab12cd34", session, False)
        self.assertEqual(result["status"], "success")

    def test_login_form_is_not_logged_in(self):
        html = '<div class="nex_denglu_box">用户登录<form id="loginform_x"></form></div>'
        session = FakeSession(html)
        with quiet():
            result = msc.do_signin("xsijishe.net", "ab12cd34", session, False)
        self.assertEqual(result["status"], "not_logged_in")

    def test_system_error_503_raises(self):
        session = FakeSession(FakeResponse(
            "<title>xsijishe.net - System Error</title>", 503))
        with quiet(), self.assertRaises(FakeHTTPError):
            msc.do_signin("xsijishe.net", "ab12cd34", session, False)

    def test_http_403_raises_instead_of_fail(self):
        """签到接口的 403/5xx 属主机级故障，上抛换域名，不记为签到失败。"""
        session = FakeSession(FakeResponse("<html>403</html>", 403))
        with quiet(), self.assertRaises(FakeHTTPError):
            msc.do_signin("dlsjs.net", "deadbeef", session, False)


class TestFetchSignStats(unittest.TestCase):
    def test_parse_new_page_sample(self):
        session = FakeSession(FakeResponse(SAMPLE_SIGN_PAGE_NEW, 500))
        with quiet():
            stats = msc.fetch_sign_stats("xsijishe.net", session, False)
        self.assertEqual(stats, "连续 28 天  │  称号 · 货车司机  │  累计 162 天  │  本月 21 天")

    def test_parse_old_sample_fallback(self):
        session = FakeSession(SAMPLE_SIGN_PAGE_STATS)
        with quiet():
            stats = msc.fetch_sign_stats("sjs96.com", session, False)
        self.assertEqual(stats, "连续 49 天  │  Lv.6  │  积分 234  │  累计 91 天")

    def test_missing_fields_returns_empty(self):
        session = FakeSession("<html>没有统计字段</html>")
        with quiet():
            self.assertEqual(msc.fetch_sign_stats("sjs96.com", session, False), "")


class TestRunOneAccount(unittest.TestCase):
    def setUp(self):
        self.account = {"type": "cookie", "cookie": REAL_COOKIE,
                        "label": "账号 1 [Cookie]"}

    def _run(self, hosts, side_effect, run_state=None, fallback=None):
        with mock.patch.object(msc, "_try_signin_with_host", side_effect=side_effect), \
                mock.patch.object(msc, "_fetch_hosts_via_playwright", return_value=fallback or []), \
                quiet():
            return msc.run_one_account(self.account, hosts, {}, False, "", run_state)

    def test_learns_working_host(self):
        state = {}
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            # 域名不可达时真实契约是返回 None（_try_signin_with_host 的约定）
            return _ok(host) if host == "b.com" else None

        result = self._run(["a.com", "b.com", "c.com"], fake, state)
        self.assertTrue(result["success"])
        self.assertEqual(result["host"], "b.com")
        self.assertEqual(state["preferred_host"], "b.com")
        self.assertEqual(calls, ["a.com", "b.com"])

    def test_preferred_host_tried_first(self):
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return _ok(host)

        state = {"preferred_host": "c.com", "playwright_tried": False, "allow_fallback": False}
        result = self._run(["a.com", "b.com", "c.com"], fake, state)
        self.assertTrue(result["success"])
        self.assertEqual(calls, ["c.com"])

    def test_login_failure_circuit_breaker(self):
        """同一账号连续 2 次登录失败即中止，不再遍历第三个域名。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return _login_failed(host)

        state = {"allow_fallback": False}
        result = self._run(["a.com", "b.com", "c.com"], fake, state)
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "login_aborted")
        self.assertEqual(len(calls), msc.MAX_LOGIN_FAILURES)
        self.assertEqual(len(calls), 2)

    def test_business_failure_stops_immediately(self):
        """Cookie 失效属业务失败，换域名无意义，只试一个域名。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return msc._result(False, "cookie_invalid", "❌ Cookie 已失效", "label", host)

        result = self._run(["a.com", "b.com"], fake, {"allow_fallback": False})
        self.assertEqual(result["reason"], "cookie_invalid")
        self.assertEqual(calls, ["a.com"])

    def test_playwright_fallback_used_when_all_hosts_fail(self):
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return _ok(host) if host == "new.com" else None

        state = {"allow_fallback": True}
        result = self._run(["a.com"], fake, state, fallback=["new.com"])
        self.assertTrue(result["success"])
        self.assertEqual(result["host"], "new.com")
        self.assertEqual(calls, ["a.com", "new.com"])
        self.assertTrue(state["playwright_tried"])

    def test_playwright_fallback_skipped_when_disabled(self):
        """手动锁定 SIJISHE_HOST 时不应触发 Playwright 兜底。"""
        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            return None

        with mock.patch.object(msc, "_fetch_hosts_via_playwright") as pw:
            state = {"allow_fallback": False}
            with mock.patch.object(msc, "_try_signin_with_host", side_effect=fake), quiet():
                result = msc.run_one_account(self.account, ["a.com"], {}, False, "", state)
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "host_unreachable")
        pw.assert_not_called()

    def test_all_hosts_failed_result(self):
        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            return None

        result = self._run(["a.com"], fake, {"allow_fallback": False})
        self.assertEqual(result["reason"], "host_unreachable")

    def test_host_level_failures_do_not_trip_breaker(self):
        """主机级故障（403/520/TLS）只换域名，不能累加登录失败熔断。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return None

        result = self._run(["a.com", "b.com", "c.com", "d.com"], fake,
                           {"allow_fallback": False})
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], "host_unreachable")
        self.assertEqual(calls, ["a.com", "b.com", "c.com", "d.com"])

    def test_breaker_only_counts_real_login_failures(self):
        """两次主机级故障 + 两次真实登录失败 → 只在第 2 次真实失败时熔断。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            if host in ("a.com", "b.com"):
                return None
            return _login_failed(host)

        result = self._run(["a.com", "b.com", "c.com", "d.com"], fake,
                           {"allow_fallback": False})
        self.assertEqual(result["reason"], "login_aborted")
        self.assertEqual(calls, ["a.com", "b.com", "c.com", "d.com"])

    def test_login_locked_stops_immediately(self):
        """密码错误次数过多时立即中止，不再切域名继续撞锁。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return msc._result(False, "login_locked", "❌ 密码错误次数过多", "label", host)

        result = self._run(["a.com", "b.com", "c.com"], fake, {"allow_fallback": False})
        self.assertEqual(result["reason"], "login_locked")
        self.assertEqual(calls, ["a.com"])

    def test_cf_challenge_tries_all_hosts_then_reports(self):
        """CF 挑战页下换域名无效但会试完所有镜像，最后报明确的 cf_challenge 原因。"""
        calls = []

        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            calls.append(host)
            return msc._result(False, "cf_challenge", f"⚠️ [{host}] 人机验证拦截", "label", host)

        with mock.patch.object(msc, "_try_signin_with_host", side_effect=fake), \
                mock.patch.object(msc, "_fetch_hosts_via_playwright") as pw, quiet():
            result = msc.run_one_account(self.account, ["a.com", "b.com"], {}, False, "",
                                         {"allow_fallback": True})
        self.assertEqual(result["reason"], "cf_challenge")
        self.assertIn("人机验证", result["message"])
        self.assertEqual(calls, ["a.com", "b.com"])
        pw.assert_not_called()  # 已确认被 CF 拦截，不再用 Playwright 找新域名

    def test_cf_challenge_survives_mixed_unreachable(self):
        """CF 拦截与网络异常混合时，最终仍保留 cf_challenge 原因并跳过兜底。"""
        def fake(account, host, cache, debug, proxy, cf_clearance=None):
            if host == "a.com":
                return msc._result(False, "cf_challenge", "⚠️ [a.com] 人机验证拦截", "label", host)
            return None

        with mock.patch.object(msc, "_try_signin_with_host", side_effect=fake), \
                mock.patch.object(msc, "_fetch_hosts_via_playwright") as pw, quiet():
            result = msc.run_one_account(self.account, ["a.com", "b.com"], {}, False, "",
                                         {"allow_fallback": True})
        self.assertEqual(result["reason"], "cf_challenge")
        self.assertIn("a.com", result["message"])
        pw.assert_not_called()


class TestTrySigninWithHost(unittest.TestCase):
    """_try_signin_with_host 遇 CF 挑战时的分支行为（全部 mock）。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sjs_test_")
        self.cache_file = Path(self.tmpdir) / "xsijishe_cookie.json"
        self._patch = mock.patch.object(msc, "COOKIE_FILE", self.cache_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def _cred_account(self):
        return {"type": "credential", "email": "a@mail.com", "password": "pw",
                "label": "账号 1 [a***l@mail.com]"}

    @staticmethod
    def _fake_session(cf_challenged=True):
        session = types.SimpleNamespace(cf_challenged=cf_challenged)
        session.cookies = types.SimpleNamespace(set=lambda *a, **k: None)
        return session

    def test_cached_cookie_hits_cf_challenge_keeps_cache(self):
        with quiet():
            msc.write_cookie_cache("a@mail.com", "sid=1")
        cache = msc.read_cookie_cache()
        session = self._fake_session(True)
        with mock.patch.object(msc, "_new_session", return_value=session), \
                mock.patch.object(msc, "check_cookie_valid",
                                  side_effect=FakeHTTPError(403)), \
                mock.patch.object(msc, "login_with_retry") as login, \
                quiet():
            result = msc._try_signin_with_host(self._cred_account(), "a.com", cache, False, "")
        self.assertEqual(result["reason"], "cf_challenge")
        login.assert_not_called()
        self.assertIn("a@mail.com", cache)
        self.assertIn("a@mail.com", msc.read_cookie_cache())

    def test_cookie_mode_hits_cf_challenge(self):
        account = {"type": "cookie", "cookie": REAL_COOKIE, "label": "账号 1 [Cookie]"}
        session = self._fake_session(True)
        with mock.patch.object(msc, "_new_session", return_value=session), \
                mock.patch.object(msc, "check_cookie_valid",
                                  side_effect=FakeHTTPError(403)), \
                quiet():
            result = msc._try_signin_with_host(account, "a.com", {}, False, "")
        self.assertEqual(result["reason"], "cf_challenge")

    def test_login_param_error_with_challenge_returns_cf_challenge(self):
        session = self._fake_session(True)
        with mock.patch.object(msc, "_new_session", return_value=session), \
                mock.patch.object(msc, "login_with_retry",
                                  side_effect=msc.LoginParamError("获取登录参数失败: HTTP Error 403")), \
                quiet():
            result = msc._try_signin_with_host(self._cred_account(), "a.com", {}, False, "")
        self.assertEqual(result["reason"], "cf_challenge")

    def test_login_false_with_challenge_returns_cf_challenge(self):
        """验证码链路等路径返回登录失败时，若已命中挑战页应报 cf_challenge 而非 login_failed。"""
        session = self._fake_session(True)
        with mock.patch.object(msc, "_new_session", return_value=session), \
                mock.patch.object(msc, "login_with_retry", return_value=False), \
                quiet():
            result = msc._try_signin_with_host(self._cred_account(), "a.com", {}, False, "")
        self.assertEqual(result["reason"], "cf_challenge")

    def test_non_challenge_host_error_returns_none(self):
        account = {"type": "cookie", "cookie": REAL_COOKIE, "label": "账号 1 [Cookie]"}
        session = self._fake_session(False)
        with mock.patch.object(msc, "_new_session", return_value=session), \
                mock.patch.object(msc, "check_cookie_valid",
                                  side_effect=FakeHTTPError(403)), \
                quiet():
            self.assertIsNone(msc._try_signin_with_host(account, "a.com", {}, False, ""))

    def test_cf_clearance_passed_to_session(self):
        account = {"type": "cookie", "cookie": REAL_COOKIE, "label": "账号 1 [Cookie]"}
        session = self._fake_session(False)
        cf = {"cf_clearance": "abc", "user_agent": "UA/1"}
        with mock.patch.object(msc, "_new_session", return_value=session) as new_s, \
                mock.patch.object(msc, "check_cookie_valid",
                                  side_effect=FakeHTTPError(403)), \
                quiet():
            msc._try_signin_with_host(account, "a.com", {}, False, "", cf)
        new_s.assert_called_once_with("", cf)


class TestCookieCache(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sjs_test_")
        self.cache_file = Path(self.tmpdir) / "xsijishe_cookie.json"
        self._patch = mock.patch.object(msc, "COOKIE_FILE", self.cache_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_write_and_read_roundtrip(self):
        with quiet():
            msc.write_cookie_cache("a@mail.com", "sid=1")
            msc.write_cookie_cache("b@mail.com", "sid=2")
        cache = msc.read_cookie_cache()
        self.assertEqual(set(cache.keys()), {"a@mail.com", "b@mail.com"})
        self.assertEqual(cache["a@mail.com"]["cookies"], "sid=1")
        data = json.loads(self.cache_file.read_text(encoding="utf-8"))
        self.assertEqual(data["site"], "司机社")
        self.assertIn("update_time", data)

    def test_remove_single_account_keeps_others(self):
        with quiet():
            msc.write_cookie_cache("a@mail.com", "sid=1")
            msc.write_cookie_cache("b@mail.com", "sid=2")
            msc.remove_cached_cookie("a@mail.com")
        cache = msc.read_cookie_cache()
        self.assertEqual(set(cache.keys()), {"b@mail.com"})

    def test_remove_unknown_account_is_noop(self):
        with quiet():
            msc.write_cookie_cache("a@mail.com", "sid=1")
            msc.remove_cached_cookie("zzz@mail.com")
        self.assertEqual(set(msc.read_cookie_cache().keys()), {"a@mail.com"})

    def test_remove_when_no_cache_file(self):
        with quiet():
            msc.remove_cached_cookie("a@mail.com")  # 不应抛异常
        self.assertFalse(self.cache_file.exists())

    def test_read_missing_file_returns_empty(self):
        self.assertEqual(msc.read_cookie_cache(), {})


class TestNewSession(unittest.TestCase):
    """会话构建：curl_cffi 指纹后端 + trust_env 关闭 + TLS 默认校验 + 瞬时故障重试。"""

    def test_defaults(self):
        s = msc._new_session("")
        self.assertFalse(s.trust_env)
        self.assertTrue(s.verify)
        self.assertFalse(s.cf_challenged)
        self.assertEqual(s.cf_user_agent, "")

    def test_proxy_applied(self):
        s = msc._new_session("http://127.0.0.1:7890")
        self.assertEqual(s.proxies["https"], "http://127.0.0.1:7890")

    def test_backend_selection(self):
        """curl_cffi 可用时用 Chrome 指纹会话，缺失时回退 requests。"""
        if _HAS_CURL_CFFI:
            self.assertEqual(msc.HTTP_BACKEND, "curl_cffi")
            s = msc._new_session("")
            self.assertEqual(type(s).__module__, "curl_cffi.requests.session")
        else:
            self.assertEqual(msc.HTTP_BACKEND, "requests")
            if _HAS_REQUESTS:
                s = msc._new_session("")
                self.assertEqual(type(s).__module__, "requests.sessions")

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_ssl_error_downgrades_once_and_retries(self):
        fake_resp = mock.MagicMock(status_code=200)
        ssl_err = msc._SSL_ERROR_CLS("handshake failed")
        with mock.patch.object(msc._SESSION_CLS, "request",
                               side_effect=[ssl_err, fake_resp]) as m:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, fake_resp)
        self.assertFalse(s.verify)
        self.assertEqual(m.call_count, 2)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_persistent_ssl_error_still_raises(self):
        ssl_err = msc._SSL_ERROR_CLS("handshake failed")
        with mock.patch.object(msc._SESSION_CLS, "request", side_effect=ssl_err):
            s = msc._new_session("")
            with self.assertRaises(msc._SSL_ERROR_CLS):
                s.get("https://example.com/")
        self.assertFalse(s.verify)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_403_retried_then_success(self):
        """站点首请求 403 + Set-Cookie，同会话第二次即 200（2026-11-06 实测）。"""
        r403 = mock.MagicMock(status_code=403, headers={})
        r200 = mock.MagicMock(status_code=200)
        with mock.patch.object(msc._SESSION_CLS, "request",
                               side_effect=[r403, r200]) as m, \
                mock.patch.object(msc.time, "sleep"):
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r200)
        self.assertEqual(m.call_count, 2)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_cf_challenge_not_retried(self):
        """403 + cf-mitigated: challenge 是 JS 挑战页，重试无意义，只请求一次。"""
        r_challenge = mock.MagicMock(status_code=403,
                                     headers={"cf-mitigated": "challenge"})
        with mock.patch.object(msc._SESSION_CLS, "request",
                               return_value=r_challenge) as m, \
                mock.patch.object(msc.time, "sleep") as sleep:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r_challenge)
        self.assertEqual(m.call_count, 1)
        self.assertTrue(s.cf_challenged)
        sleep.assert_not_called()

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_normal_response_does_not_mark_cf_challenged(self):
        r200 = mock.MagicMock(status_code=200, headers={})
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r200):
            s = msc._new_session("")
            s.get("https://example.com/")
        self.assertFalse(s.cf_challenged)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_cf_challenge_detected_on_final_attempt(self):
        """前两次是普通可重试响应、最后一次才挑战页时也要识别并打标。"""
        r403 = mock.MagicMock(status_code=403, headers={})
        r502 = mock.MagicMock(status_code=502, headers={})
        r_challenge = mock.MagicMock(status_code=403,
                                     headers={"cf-mitigated": "challenge"})
        with mock.patch.object(msc._SESSION_CLS, "request",
                               side_effect=[r403, r502, r_challenge]) as m, \
                mock.patch.object(msc.time, "sleep"):
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r_challenge)
        self.assertEqual(m.call_count, msc.MAX_TRANSIENT_RETRY)
        self.assertTrue(s.cf_challenged)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_cf_challenge_detected_outside_retry_statuses(self):
        """挑战页状态码不在重试集合内（如 525）也要识别并打标。"""
        r_challenge = mock.MagicMock(status_code=525,
                                     headers={"cf-mitigated": "challenge"})
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r_challenge) as m:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r_challenge)
        self.assertEqual(m.call_count, 1)
        self.assertTrue(s.cf_challenged)

    def test_host_level_result_reports_cf_challenge_only_when_marked(self):
        sess = types.SimpleNamespace(cf_challenged=True)
        res = msc._host_level_result(sess, "账号 1 [Cookie]", "a.com")
        self.assertEqual(res["reason"], "cf_challenge")
        self.assertIn("人机验证", res["message"])
        self.assertIsNone(msc._host_level_result(
            types.SimpleNamespace(cf_challenged=False), "label", "a.com"))
        self.assertIsNone(msc._host_level_result(types.SimpleNamespace(), "label", "a.com"))

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_transient_status_retry_exhausted(self):
        """持续 520 时按上限重试，最后把响应交回上层（由 raise_for_status 处理）。"""
        r520 = mock.MagicMock(status_code=520, headers={})
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r520) as m, \
                mock.patch.object(msc.time, "sleep"):
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r520)
        self.assertEqual(m.call_count, msc.MAX_TRANSIENT_RETRY)

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_http_500_not_retried(self):
        """站点登录成功/登录态页面也返回 500，会话层不能重试 500。"""
        r500 = mock.MagicMock(status_code=500, headers={})
        r500.text = "<html>正常页面</html>"
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r500) as m, \
                mock.patch.object(msc.time, "sleep") as sleep:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r500)
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_discuz_xml_503_not_retried(self):
        """Discuz XML 业务响应（text/xml CDATA）不重试。"""
        r503 = mock.MagicMock(status_code=503,
                              headers={"content-type": "text/xml; charset=utf-8"})
        r503.text = '<root><![CDATA[欢迎您回来]]></root>'
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r503) as m, \
                mock.patch.object(msc.time, "sleep") as sleep:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r503)
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    @unittest.skipUnless(_HAS_REQUESTS or _HAS_CURL_CFFI, "需要真实 HTTP 库")
    def test_discuz_system_error_503_not_retried(self):
        """Discuz System Error 页面（本站 HTTP 503）重试无意义，不重试。"""
        r503 = mock.MagicMock(status_code=503, headers={})
        r503.text = "<title>example.com - System Error</title>"
        with mock.patch.object(msc._SESSION_CLS, "request", return_value=r503) as m, \
                mock.patch.object(msc.time, "sleep") as sleep:
            s = msc._new_session("")
            resp = s.get("https://example.com/")
        self.assertIs(resp, r503)
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()


class TestSessionCookiesStr(unittest.TestCase):
    """Cookie 字符串提取对 requests 与 curl_cffi 两种 session 都要兼容。"""

    @unittest.skipUnless(_HAS_REQUESTS, "需要真实 requests 库")
    def test_requests_session_cookies(self):
        s = requests.Session()
        s.cookies.set("SgL6_2132_saltkey", "AbCd1234")
        s.cookies.set("server_session_5db84476", "deadbeef")
        cookie_str = msc.get_session_cookies_str(s)
        self.assertIn("SgL6_2132_saltkey=AbCd1234", cookie_str)
        self.assertIn("server_session_5db84476=deadbeef", cookie_str)

    @unittest.skipUnless(_HAS_CURL_CFFI, "需要 curl_cffi 库")
    def test_curl_cffi_session_cookies(self):
        """curl_cffi 的 Cookies 直接迭代产出字符串，必须走 items() 取键值。"""
        from curl_cffi import requests as curl_requests
        s = curl_requests.Session()
        s.cookies.set("SgL6_2132_saltkey", "AbCd1234")
        s.cookies.set("server_session_5db84476", "deadbeef")
        cookie_str = msc.get_session_cookies_str(s)
        self.assertIn("SgL6_2132_saltkey=AbCd1234", cookie_str)
        self.assertIn("server_session_5db84476=deadbeef", cookie_str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
