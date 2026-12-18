# 维咔 VikACG 签到（vikacg_checkin）

维咔VikACG[V站]（主站 https://www.vikacg.com，首选备胎 https://www.vikacg.work）每日钱包签到领积分，纯 API 免验证码，青龙面板 Python 脚本。站点是 Nuxt 3 SSR 应用，同源 API 为 `<当前站点>/api/vikacg/v1/*`；登录下发 JWT 双 token（有效期 30 天），用 `Authorization: Bearer <token>` 鉴权，签到端点 `userMission` 幂等友好：已签到返回 HTTP 409「用户今天已签到」，按成功处理。脚本默认先访问主站 `.com`，若被 Cloudflare Managed Challenge 拦截会自动回退到备胎 `.work`。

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
| `VIKACG_RANDOM_DELAY` | 否 | 空（随机 2~30 分钟） | 设为 `0` / `off` / `false` / `none` 跳过启动随机延迟，仅用于调试；其他值仍走默认随机区间 |
| `VIKACG_BASE_URL` | 否 | 先试 `https://www.vikacg.com`，失败回退 `https://www.vikacg.work` | 显式指定站点地址（如用备胎域名）；设置后只使用该地址，不再自动回退 |

示例：`VIKACG_ACCOUNTS=user1@example.com#pass1&user2@example.com#pass2`

## 依赖安装

`requests`（青龙一般自带）+ **`curl_cffi`（强烈建议装，已验证版本 `0.16.3`）**。

```bash
pip install curl_cffi==0.16.3
```

请求头对齐与 `None` 删除导航头依赖 curl_cffi 的 impersonate 默认头语义，升级前请先跑单测回归。

站点前置 Cloudflare，判定依据是**客户端 TLS 指纹**：普通 `requests` 的 OpenSSL 指纹会被挑战（403「Just a moment...」），`curl_cffi` 的 Chrome 指纹能直接通过。未装 `curl_cffi` 时脚本会自动回退 `requests`（不报错、可运行），但成功率会明显下降——直连约 50%，走代理则 100% 被挑战。脚本启动日志第二行会打印实际请求栈（`🧩 请求栈: curl_cffi/chrome`）。

## 凭证缓存与续期

登录态缓存在脚本同目录 `vikacg_token.json`（只存 token / refreshToken / 设备指纹，绝不存密码），按账号隔离、原子写入（先落 `.tmp` 再 `os.replace`）、权限收紧 0600（青龙 Linux 下生效）。降级链：缓存 token 有效（JWT exp 剩余 > 12h 且设备指纹完整）→ 直接签到；过期 → 先 `POST /refreshToken` 静默续期；续期失败才重新账密登录并覆盖缓存。签到时遇 401 同样走「续期 → 重登」且只重试一次，防死循环；缓存条目缺设备指纹（手工编辑 / 老版本缓存）视为无效，自动走重登链补齐。重登会复用缓存里已有的 `deviceCode` / `clientCode`，不会换设备指纹。

## 降低风控的请求行为

- **稳定设备指纹**：2026-12-19 前端 bundle 复核确认，站点 `X-Device-Code` 取自 FingerprintJS 的 `visitorId`（32 位十六进制，取不到时回退 UUIDv4），`X-Client-Code` 是持久化的 UUIDv4。脚本按同样格式生成：`deviceCode` 为 32 位十六进制、`clientCode` 为 UUIDv4，首次登录生成后随缓存持久化；token 过期重登、401 重登都复用同一对指纹，避免「同一账号反复换设备」的风控信号。
- **多域名自动回退**：默认先试主站 `www.vikacg.com`；2026-12-19 实测经 NAS 代理访问主站会收到 Cloudflare 挑战（403 + `cf-mitigated: challenge`），脚本会自动改试首选备胎 `www.vikacg.work`（实测直接 200）。显式配置 `VIKACG_BASE_URL` 时只使用指定域名，不自动回退。
- **首页预热 + Cookie**：每次运行先用同一 Session 以文档导航方式 GET 站点首页（`Sec-Fetch-Dest: document` 等），让 Cloudflare/站点 Cookie 正常落入会话，再发起登录/签到接口请求；预热失败只告警，不阻断后续签到。
- **TLS / 请求头一致**：装了 `curl_cffi` 时 UA、`Sec-Ch-Ua*` 由 `impersonate="chrome"` 自动提供，与 TLS 指纹同版本（青龙当前 0.16.3 下为 Chrome 150），不再手写旧版 Chrome 覆盖；XHR 请求会移除 curl_cffi 默认附带的导航专属头（`Sec-Fetch-User`、`Upgrade-Insecure-Requests`、`Cache-Control`），避免接口请求带页面导航特征。
- **拟人节奏**：启动后先随机等待 **2~30 分钟**（`random.randint(120, 1800)`）再发请求，避开每天固定时刻；首页预热与首个接口请求之间再随机停顿 1.5~4 秒，多账号之间仍保留 2 秒间隔。青龙任务自身还有 2~5 分钟 `RandomDelay`，两者叠加后实际启动窗口约 4~35 分钟。
- **封禁识别**：HTTP 403 且响应是站点 JSON 业务响应、文案命中「封禁 / 被封 / 停止为您提供服务 / banned / suspended」时，直接报告账号已被封禁（提示站内申诉），不重试、不续期、不重登；登录/续期接口返回同类封禁也会立即短路。Cloudflare/网关拦截页即使正文含 `banned` 也不会被误判为账号封禁。

## 运维建议（降低封禁风险）

- **代理出口**：尽量给 `www.vikacg.com` / `www.vikacg.work` 固定一个干净出口节点，避免多人共用的机场 IP 或每次切换出口；浏览器访问站点与脚本尽量走同一出口。
- **调度时间**：避免每天固定凌晨整点触发；建议改到白天并保留青龙的随机延迟（具体定时在青龙面板调整，脚本不内置长延迟）。
- **账号**：不要多设备/多人共用同一账号，密码不要与其他站点复用。
- 站点「系统智能风控」判定是账号级的永久封禁，脚本无法解除，只能走站内申诉；以上优化只能降低后续被命中的概率，不能保证 100% 不封。

## 常见问题

- **报 `HTTP 403: 账户已被封禁，无法进行编辑操作`** → 账号级永久封禁（站点页面通常显示「封禁原因：系统智能风控」），不是脚本、网络或 Cloudflare 问题。脚本会明确提示封禁并停止，不会重试/续期/重登；只能走站内申诉。常见触发因素见上方「运维建议」。
- **报「非法的客户端，请下载官方版本」** → 站点校验浏览器特征头（`Sec-Fetch-*`、`Sec-Ch-Ua*`、`X-Client-Name`、`Architecture`、`X-Device-Code`、`X-Client-Code` 等），脚本已内置完整头模拟，勿删改 `BASE_HEADERS` / `WARMUP_HEADERS`；站点改版需重新抓包对照。
- **报「Cloudflare 人机校验拦截」** → 分两种：① 启动日志里主站 `.com` 预热被挑战后自动切到 `.work` 是正常回退，无需处理；② 如果两个域名都报挑战，才是 TLS 指纹/代理问题——2026-11-29 实测同一出口 IP 下 `requests` 20/20 全 403、`curl_cffi` 45/45 全 200，处理顺序：确认青龙里装了 `curl_cffi`（启动日志 `🧩 请求栈` 显示 `requests` 就是没装）；确认代理路由可用（`VIKACG_PROXY` 或环境 `HTTPS_PROXY`）；换节点通常无效，别先怀疑 mihomo。
- **站点域名怎么选** → 站点是多域名架构：主站 `www.vikacg.com`、首选备胎 `www.vikacg.work`。脚本默认先试 `.com`，遇 CF 挑战自动回退 `.work`；`VIKACG_BASE_URL` 可强制指定单个域名。
- **报「401 需要认证令牌」** → 多域名之间（如 `.work` ↔ `.com`、旧 `.cc`）会跨域 308 跳转，而 curl/requests 跨域重定向时会剥离 `Authorization` 头；表现为「登录成功、签到却 401」。不要用会跳转的旧域名，保持脚本自动选择当前域名或显式指定 `VIKACG_BASE_URL`。
- **全部请求超时 / 连接失败** → 直连与代理都不可达。查日志首行路由信息：只有直连就配 `VIKACG_PROXY` 或 `HTTPS_PROXY`；出现 `🔀 ... 不可用，本次运行改用 ...` 说明主路由当时不通、已切备用。
- **直连时偶发 SSLError** → 大陆到 Cloudflare 的 reset 是成片出现的，脚本自动重试 2 次自愈；想彻底稳定就配代理。
- **提示密码错误** → 检查 `VIKACG_ACCOUNTS` 的 `#` 分隔是否正确；密码本身含 `#` 时按首个 `#` 切分。
- **换密码后失效** → 删掉 `vikacg_token.json` 中该账号条目（或整个文件），下次运行自动重登。
- **重试范围** → 连接类异常（连接 / 响应超时、连接失败、代理失败、TLS 失败）重试 2 次（间隔 3s、6s），业务响应（4xx/5xx）不重试；Cloudflare 挑战页（403 + `Cf-Mitigated: challenge`）同样重试 2 次。非 JSON 响应会去 HTML 标签后截断进日志，不会把 HTML 原文带进推送。

## 来源

原创脚本，原 README 未给出上游仓库链接。
