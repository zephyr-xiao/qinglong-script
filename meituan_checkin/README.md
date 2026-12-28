# 美团签到（meituan_checkin）

美团 App 内的金币 / 日常任务脚本。纯 API 请求，只依赖 `requests`，不需要浏览器，一天跑一次，两个板块：

- 币中心：登录领币中心会员卡、做浏览任务并领奖、领取当天可领的明日奖励
- 笔笔返：自动领取气泡

设备指纹默认沿用原作者抓包设备（一加 15 / Android 15 / 美团 App 12.70.402），可整套用环境变量覆盖。

## 青龙任务命令

```text
task meituan_checkin/meituan_daily.py
```

定时默认 `40 8 * * *`（脚本 docstring 已自带，可自行调整，一天跑一次即可）。

退出码：`0` 至少一个账号成功（含部分失败）/ `1` 全部失败或未配置账号。

## 环境变量

### 账号（二选一）

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `MT_ACCOUNTS` | 否 | 空 | 多账号，每行一个 `备注\|token\|uid\|uuid\|代理`（后两项可空），配置后忽略单账号变量 |
| `MT_TOKEN` | 否 | 空 | 单账号 token（美团 App 抓包请求头里的 `token`） |
| `MT_USER_ID` | 否 | 空 | 单账号 userid |
| `MT_UUID` | 否 | 空 | 单账号 csecuuid 设备标识（手机 `.meituan.com` cookie 的 `uuid`，64 位 hex）；不填按 uid 稳定派生（同一账号固定值） |
| `MT_PROXY` | 否 | 空 | 单账号 HTTP 代理，如 `http://172.17.0.1:7890`；填 `none`/`direct`/`off` 强制直连 |

多账号示例：

```text
主号|AgGZxxxxxxxxxxxxxxxx|12345678|64位hex|http://172.17.0.1:7890
小号|AgGZyyyyyyyyyyyyyyyy|87654321||
```

代理优先级：账号专属代理 > 全局 `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY` > 直连（与根 README 一致）。

### 运行开关

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `MT_CHECK` | 否 | `false` | 只读自检：只查询，不签到、不领取（也支持 `--check` 参数，兼容原脚本 `MT_DRYRUN` / `MT_DRY_RUN`） |
| `MT_NOTIFY` | 否 | `true` | 是否推送（复用青龙 `notify.py`） |
| `MT_NOTIFY_ONLY_FAIL` | 否 | `false` | `true` 时全部成功不推送 |
| `MT_TIMEOUT` | 否 | `20` | 请求超时秒数 |
| `MT_LOCATION` | 否 | `0_0` | 笔笔返 `nb_location` |

### 设备指纹覆盖（可选）

默认值来自原作者的抓包设备。美团接口会校验 UA、版本号、`pragma-os` 成套，换设备请整套覆盖，不要只改一项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `MT_APP_UA` | `AiMeiTuan /OnePlus-15-PGP110-...-Oppo1` | 美团 App UA |
| `MT_WEB_UA` | Android WebView UA | 笔笔返用的网页 UA |
| `MT_APP_VERSION` | `12.70.402` | 美团 App 版本号（`version_name` / `nb_appversion`） |
| `MT_OS_VERSION` | `15` | Android 版本（`nb_osversion`） |
| `MT_PRAGMA_OS` | `MApi 1.1 com.sankuai.meituan {APP_VERSION} Oppo1 PGP110; Android {OS_VERSION}` | 币中心 `pragma-os` 头 |
| `MT_YODA_VERSION` | `1.18.0.394` | 币中心 `yodaVersion` |

## 依赖安装

青龙「依赖管理」→「Python」安装 `requests`（青龙环境一般已内置）。

## 凭证获取

### 方法一：抓包

1. 手机装抓包工具（如 HttpCanary / Stream / Charles + 证书），打开美团 App 并登录。
2. 在 App 里随便点开一个页面，抓包任意发往 `meituan.com` 的请求，在请求头里找：
   - `token` → `MT_TOKEN`（`Ag` 开头的长串）
   - `userid` → `MT_USER_ID`
   - `csecuuid` → `MT_UUID`（没抓到可留空，脚本会按 uid 派生固定值）
3. 多账号就每行 `备注|token|uid|uuid|代理` 填进 `MT_ACCOUNTS`。
4. token 会过期（日志提示「登录态失效 / HTTP 401 / 请重新登录」时重新抓包更新即可）。

### 方法二：root 手机直接读美团 App 的 WebView Cookie

美团 App 会把登录态写进自己的 WebView Cookie 库（SQLite），root 后可直接取，不用抓包：

```bash
adb exec-out 'su -c cat /data/data/com.sankuai.meituan/app_webview/Default/Cookies' > Cookies
```

在 `Cookies` 库里查 `host_key='.meituan.com'` 的三行即可：

```sql
SELECT name, value FROM cookies
WHERE host_key='.meituan.com' AND name IN ('token','userId','uuid');
```

- `token` → `MT_TOKEN`
- `userId` → `MT_USER_ID`
- `uuid` → `MT_UUID`（64 位 hex）

取完记得删掉本地 `Cookies` 文件（里面有账号凭据）。

## 常见问题

- **提示「未配置账号」** → 没填 `MT_ACCOUNTS` 也没填 `MT_TOKEN` + `MT_USER_ID`，退出码 1。
- **提示「登录态失效（HTTP 401）/ 请重新登录」** → token 过期，重新抓包更新。
- **想看今天状态但不做操作** → 设 `MT_CHECK=true`（或跑 `python meituan_daily.py --check`），只读模式只查询，不签到、不领取。
- **风控 / 接口变更** → 日志会按 HTTP 状态码和业务 code 给出具体原因；换设备抓包时把指纹环境变量整套改掉。
- **余额查不到但任务正常** → 余额属于观测数据，读失败只记警告，不影响账号成败判定。
- **手动停任务** → 青龙停任务（SIGTERM/SIGINT）时会等当前板块跑完再退出。
- 通知复用青龙 `notify.py`，不用在脚本里单独配推送。

## 已移除的板块

原作者脚本还带「视频中心」（刷视频金币 / 签到 / 宝箱 / 转盘）和「天天领鸡蛋」。2026-12-27 用真实账号实测，这两个板块的接口已被美团加上校验——原作者脚本原样跑同样失败（视频中心登录返回 `code=20` 不符合活动规则，鸡蛋 HTTP 403 被 WAF 拦截），所以本仓库不收录，只保留实测可用的币中心和笔笔返。

这两个接口走美团原生网络栈，不读系统代理，代理式抓包看不到；以后想续做，需要用 mitmproxy 的 WireGuard 模式或 Frida 拿到 App 的真实请求。

## 来源

移植自 [Wzhuaboy/qinglong](https://github.com/Wzhuaboy/qinglong)（`meituan/` 目录，原作者 Wzhuaboy），按本仓库青龙面板规范适配：设备指纹环境变量化、uuid 稳定派生、补汇总通知、重命名与注释整理。
