# 司机社签到

自动完成司机社（xsijishe.net / sjsdd.com / sjsdd.net / sjs66.net / xsijishe.com 等多镜像）每日签到。支持 Cookie 直填，也支持邮箱密码自动登录并缓存 Cookie；站点域名会不定期更换，脚本内置可用域名列表并在失败时自动切换。需要能访问站点（国内直连常被污染），建议配代理。

## 青龙任务命令

```text
task xsijishe_checkin/xsijishe_checkin.py
```

定时建议 `10 9,20 * * *`（每天 9:00 与 20:00 两次），避免临时故障导致漏签。

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `SIJISHE_ACCOUNTS` | 是 | — | 账号列表，支持 Cookie / 邮箱密码 / 混合多账号（见下） |
| `SIJISHE_HOST` | 否 | 空 | 手动锁定签到域名（优先于内置列表），如 `xsijishe.net`；设置后不做任何自动发现 |
| `SIJISHE_NOTIFY` | 否 | `true` | 是否推送通知 |
| `SIJISHE_NOTIFY_ONLY_FAIL` | 否 | `false` | 仅失败时推送 |
| `SIJISHE_PROXY` | 否 | 空 | 代理地址，如 `http://172.17.0.1:7890`；留空时自动回退青龙全局代理 |
| `SIJISHE_DEBUG` | 否 | `false` | 调试模式，输出接口响应细节 |

代理优先级：`SIJISHE_PROXY` > 青龙全局代理（`HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`，大小写均可）> 直连。`trust_env` 关闭，不受系统代理干扰；启动日志会打印脱敏后的代理与来源。

账号格式（多账号换行分隔，支持混合）：

```text
SIJISHE_ACCOUNTS=你的完整Cookie字符串
SIJISHE_ACCOUNTS=your@email.com&yourpassword
```

判定规则：含 `;` 或 `=` 的整行按 Cookie 解析，否则按「邮箱&密码」解析，因此 Cookie 值里出现 `@` 也不会被误判成凭据账号。

## 依赖安装

青龙「依赖管理」→「Python」安装 `requests`、`beautifulsoup4`、`curl_cffi`（必需）。`curl_cffi` 用于模拟浏览器 TLS 指纹，规避 Cloudflare 挑战页；未安装时回退 `requests`，但容器内标准 requests 的 OpenSSL 指纹可能被 Cloudflare 判定为 bot 并返回 JS 挑战页（403 + `cf-mitigated: challenge`）。curl_cffi 后端下请求头由 `impersonate` 统一生成（与 TLS 指纹一致的 UA / Sec-Ch-Ua），脚本不再用固定 UA 覆盖；`DEFAULT_UA` 只用于 requests 回退路径。`ddddocr` 仅在站点触发登录验证码时需要；`playwright`（另需 chromium）仅在内置域名全部失效、需渲染发布页兜底时需要。

## 凭证获取

浏览器登录站点 → F12 → Application（应用程序）→ Cookies，复制所有 Cookie，形如 `key1=value1; key2=value2; ...`。

## 域名发现与容错

发现优先级：`SIJISHE_HOST` > 内置 5 个可用域名 > Playwright 渲染发布页 `47447.net`（每次运行最多一次）。本次运行中第一个签到成功的域名会提升为后续账号的首选。

站点的 403 是 cookie 门槛而非封禁：首个请求返回 403 并下发 cookie，同一会话再请求即 200。脚本对 403 / 429 / 502~504（含 Cloudflare 520~524）在同一域名内退避重试，最多 3 次，仍失败才切下一个域名。HTTP 500 不在自动重试范围内：站点现在对登录成功响应和登录态页面也会返回 500，重试会把一次成功的登录变成多次重复请求（实测后续请求返回 503 System Error）；Discuz 的 XML CDATA 响应和 System Error 页面同样不重试。

Cloudflare 的 403 要分三种：cookie 门槛（下发 cookie，同 session 再请求即 200，可重试恢复）、Managed Challenge（响应头 `cf-mitigated: challenge`，约 5.7KB 的 "Just a moment..." JS 挑战页，需浏览器执行 JS，重试无效）与全站人机验证（Turnstile 交互式「请验证您是真人」复选框，需真实浏览器点击且验证通过才发 `cf_clearance`）。标准 `requests`（OpenSSL 3.0 指纹）容易触发后两者，`curl_cffi` 模拟 Chrome 指纹通常可退化为 cookie 门槛；但站点提高安全级别时（2026-12-27 起实测）所有 TLS 指纹、多个海外数据中心出口都会直接收到挑战页，此时换指纹、换域名都无效。脚本遇到 challenge 不再空转重试，直接换域名并提示；所有镜像都被挑战时最终报告为 `cf_challenge`（「站点 Cloudflare 人机验证拦截」），需更换 `SIJISHE_PROXY` 出口（如住宅/国内 IP）或等站点放宽后再跑，脚本会在 CF 放宽后自动恢复。

登录态按页面内容判定，不依赖 HTTP 状态码：访客页含「请先登录 / 游客您好 / 登陆账号」判为未登录；已登录页面需包含退出链接 `action=logout`。失效域名跨主机重定向（如 `dlsjs.net` 301 到发布页）按主机级故障处理，不会误删仍有效的 Cookie 缓存。

失败判定分两类：主机级故障（TLS EOF、连接失败、403/429/5xx、跨主机跳转、登录响应不是 Discuz 应答）换域名重试，不累加登录失败、不删 Cookie 缓存；真实登录失败（拿到 Discuz CDATA 应答但没有「欢迎您回来」）计入熔断，同一账号连续 2 次即中止，避免把账号推进验证码流程。Discuz 返回「密码错误次数过多」时立即中止并提示等待 15 分钟，不再遍历备用域名（同一出口 IP 的失败次数是共享的，继续重试只会撞锁）。

签到接口：站点 2026-12-22 起换用新版签到插件，签到页 `/k_misign-sign.html` 的 `<form data-sign-form>` 提交到 `plugin.php?id=k_misign:sign&operation=qiandao`（POST，请求体 `formhash=<hash>`），返回 JSON（`code`/`message`/`signed`/`lasted`/`days`/`mdays`/`rank`/`reward` 等）。旧的 GET `k_misign-sign.html?operation=qiandao&...&ajaxtarget=midaben_sign` 已失效，请求会返回登录框或 System Error。

已失效域名不要加回候选：`sjs96.com` / `sjs66.com`（301 跳发布页）、`dlsjs.com`（TLS 握手 EOF）、`dlsjs.net`（2026-12-22 实测 301 跳发布页 47447.net）、`xsijishe.ink` / `sjslt.cc`（JS 跳转页）、`sjs47.com`（DNS 与 TLS 均失败）。

## 常见问题

- **容器内 TLS EOF 或莫名 403** → 多为容器 DNS 被污染，确认 `SIJISHE_PROXY` 或青龙全局代理可用。
- **全域名 403 且日志提示 Cloudflare 挑战页** → 先确认已安装 `curl_cffi`、代理可用；若报告原因是 `cf_challenge`（「站点 Cloudflare 人机验证拦截」），说明当前出口 IP 被站点 CF 拦截（数据中心 IP 常见），换指纹/换域名都无效，需要把 `SIJISHE_PROXY`（或全局代理）换成未被拦的出口（如住宅或国内 IP）或稍后重试。
- **签到成功文案对不上** → 新版签到接口返回 JSON（`code=ok/already`、`signed=true`）；脚本会在日志里完整打印接口原文，以原文对照解析规则。
- **日志里全是 HTTP 500 / 503** → 站点对登录成功响应和登录态页面也返回 500，脚本已按内容优先解析；若持续 503 且响应是 System Error 页面，多半是表单参数失效或站点临时故障，脚本会切换域名或重试。
- **Cookie 缓存安全** → `xsijishe_cookie.json` 为明文，已写入时收紧到 0600（非 POSIX 环境跳过），仓库根 `.gitignore` 的 `*_cookie.json` 兜底，勿提交。
- 通知复用青龙 `notify.py`，不用在脚本里单独配推送。

## 来源

原创脚本，原 README 未给出上游仓库链接。
