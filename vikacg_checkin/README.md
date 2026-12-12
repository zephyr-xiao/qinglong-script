# 维咔 VikACG 签到（vikacg_checkin）

维咔VikACG[V站]（https://www.vikacg.work）每日钱包签到领积分，纯 API 免验证码，青龙面板 Python 脚本。站点是 Nuxt 3 SSR 应用，同源 API 为 `https://www.vikacg.work/api/vikacg/v1/*`；登录下发 JWT 双 token（有效期 30 天），用 `Authorization: Bearer <token>` 鉴权，签到端点 `userMission` 幂等友好：已签到返回 HTTP 409「用户今天已签到」，按成功处理。

## 青龙任务命令

```text
task vikacg_checkin/vikacg_checkin.py
```

定时建议 `23 8 * * *`（与脚本头 cron 一致即可）。

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `VIKACG_ACCOUNTS` | 是 | — | 账号：`邮箱#密码`，多账号用 `&` 或换行分隔 |
| `VIKACG_PROXY` | 否 | 空（用环境代理） | 代理，如 `http://172.17.0.1:7890`。**代理优先**：不填则用环境里的 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`，都没有才直连；填 `none` / `direct` 表示强制直连且不配兜底代理。代理路由在 curl_cffi 下实测 100% 通，直连约 50%（成片 SSLError，靠重试自愈）。SOCKS 代理需另装 `pip install "curl_cffi[socks]"` |
| `VIKACG_INSECURE` | 否 | `false` | 跳过 TLS 证书校验（仅自签代理等特殊场景），默认严格校验 |
| `VIKACG_NOTIFY` | 否 | `true` | 是否通过 `notify.py` 推送 |
| `VIKACG_NOTIFY_ONLY_FAIL` | 否 | `false` | 仅失败时推送（全成功静默） |
| `VIKACG_TIMEOUT` | 否 | `30` | HTTP 超时秒数 |
| `VIKACG_DEBUG` | 否 | `false` | 输出 token 来源等调试细节 |
| `VIKACG_BASE_URL` | 否 | `https://www.vikacg.work` | 站点地址（用备用域名时改） |

示例：`VIKACG_ACCOUNTS=user1@example.com#pass1&user2@example.com#pass2`

## 依赖安装

`requests`（青龙一般自带）+ **`curl_cffi`（强烈建议装）**。

```bash
pip install curl_cffi
```

站点前置 Cloudflare，判定依据是**客户端 TLS 指纹**：普通 `requests` 的 OpenSSL 指纹会被挑战（403「Just a moment...」），`curl_cffi` 的 Chrome 指纹能直接通过。未装 `curl_cffi` 时脚本会自动回退 `requests`（不报错、可运行），但成功率会明显下降——直连约 50%，走代理则 100% 被挑战。脚本启动日志第二行会打印实际请求栈（`🧩 请求栈: curl_cffi/chrome`）。

## 凭证缓存与续期

登录态缓存在脚本同目录 `vikacg_token.json`（只存 token / refreshToken / 设备指纹，绝不存密码），按账号隔离、原子写入（先落 `.tmp` 再 `os.replace`）、权限收紧 0600（青龙 Linux 下生效）。降级链：缓存 token 有效（JWT exp 剩余 > 12h 且设备指纹完整）→ 直接签到；过期 → 先 `POST /refreshToken` 静默续期；续期失败才重新账密登录并覆盖缓存。签到时遇 401 同样走「续期 → 重登」且只重试一次，防死循环；缓存条目缺设备指纹（手工编辑 / 老版本缓存）视为无效，自动走重登链补齐。

## 常见问题

- **报「非法的客户端，请下载官方版本」** → 站点校验浏览器特征头（`Sec-Fetch-*`、`Sec-Ch-Ua*`、`X-Client-Name`、`Architecture`、`X-Device-Code`、`X-Client-Code` 等），脚本已内置完整头模拟，勿删改 `BASE_HEADERS`；站点改版需重新抓包对照。
- **报「Cloudflare 人机校验拦截」** → **TLS 指纹被识别**，不是出口 IP 问题。2026-11-29 实测：同一代理出口 IP 下 `requests` 20/20 全 403、`curl_cffi` 45/45 全 200。处理顺序：① 确认青龙里装了 `curl_cffi`（启动日志 `🧩 请求栈` 显示 `requests` 就是没装）；② 确认代理路由可用（`VIKACG_PROXY` 或环境 `HTTPS_PROXY`）；③ 换节点**通常无效**，别先怀疑 mihomo。
- **全部请求超时 / 连接失败** → 直连与代理都不可达。查日志首行路由信息：只有直连就配 `VIKACG_PROXY` 或 `HTTPS_PROXY`；出现 `🔀 ... 不可用，本次运行改用 ...` 说明主路由当时不通、已切备用。
- **直连时偶发 SSLError** → 大陆到 Cloudflare 的 reset 是成片出现的，脚本自动重试 2 次自愈；想彻底稳定就配代理。
- **提示密码错误** → 检查 `VIKACG_ACCOUNTS` 的 `#` 分隔是否正确；密码本身含 `#` 时按首个 `#` 切分。
- **换密码后失效** → 删掉 `vikacg_token.json` 中该账号条目（或整个文件），下次运行自动重登。
- **报「401 需要认证令牌」** → 站点已迁移主域名：`www.vikacg.cc` 会 308 跳转到 `www.vikacg.work`，而 curl/requests 跨域重定向时会剥离 `Authorization` 头。表现为「登录成功（登录不需要鉴权头）、签到却 401」。保持 `VIKACG_BASE_URL` 为默认的 `https://www.vikacg.work`，或用环境变量显式指定当前主域名。
- **重试范围** → 连接类异常（连接 / 响应超时、连接失败、代理失败、TLS 失败）重试 2 次（间隔 3s、6s），业务响应（4xx/5xx）不重试；Cloudflare 挑战页（403 + `Cf-Mitigated: challenge`）同样重试 2 次。非 JSON 响应会去 HTML 标签后截断进日志，不会把 HTML 原文带进推送。

## 来源

原创脚本，原 README 未给出上游仓库链接。
