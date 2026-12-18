# 百度网盘签到

百度网盘有两套互相独立的签到体系，本脚本都做了：网页端会员成长值签到（含每日答题、成长值页广告任务）和 App 金币任务中心签到（含累计档位奖励），另有 App 任务系统页任务、网页任务中心、积分中心与补签广告。注意「PC 签到」指网页端成长值签到，百度网盘 PC 客户端本身没有签到功能。

App 任务系统页（`/coins/taskcenter/tasklistnsr`）覆盖 70+ 条任务：观看广告、添加小组件、美团/京东等外部任务、AI 体验任务、可重复任务与进度任务。实测所有有金币奖励的任务类型都能直接调 `tasksave` 完成，不需要真机；付费购买（114）与邀请新用户（123）会跳过。

## 青龙任务命令

```text
task baiduwangpan_checkin/baiduwangpan_checkin.py
```

`--probe` / `--check` 为只读自检，不向百度写入数据；青龙「运行」按钮不转发额外参数，要带参数得用「调试」终端，或改用对应环境变量。

## 环境变量

只需 `BAIDU_COOKIE`，其余全部可省略。想让 App 任务系统返回完整任务列表，建议再填 `BAIDU_CUID`。

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `BAIDU_COOKIE` | 是 | 空 | 整条 Cookie，多账号用换行分隔 |
| `BAIDU_CUID` | 否 | 从 cookie 的 `BAIDUCUID` 提取，缺失时按账号生成并写入 `.cuid-*` | 设备标识；App 任务同时作为 `cuid`/`devuid`。填手机 App 的 `devuid`（形如 `XXXX\|YYYY`）才会返回全部 71 条任务，随机设备号只返回 38 条左右 |
| `BAIDU_ENABLE_PC` | 否 | `true` | 网页端会员成长值签到 |
| `BAIDU_ENABLE_QUESTION` | 否 | `true` | 每日答题 |
| `BAIDU_ENABLE_APP` | 否 | `true` | App 金币任务中心签到 |
| `BAIDU_ENABLE_AWARDS` | 否 | `true` | 累计档位奖励领取 |
| `BAIDU_ENABLE_APP_TASKS` | 否 | `true` | App 任务系统页任务（旧变量 `BAIDU_ENABLE_ACT` 仍兼容） |
| `BAIDU_APP_VERSION` | 否 | `13.37.9` | App 客户端版本号，参与 `tasklistnsr` / `tasksave` |
| `BAIDU_APP_CHANNEL` | 否 | `vivo` | App 渠道号，参与 `tasklistnsr` / `tasksave` |
| `BAIDU_ENABLE_ADS` | 否 | `true` | 成长值页任务（广告 70 + 浏览类 13） |
| `BAIDU_ENABLE_TASKCENTER` | 否 | `true` | 任务中心任务 |
| `BAIDU_ENABLE_POINTS` | 否 | `true` | 积分中心任务 |
| `BAIDU_ENABLE_MAKEUP` | 否 | `true` | 补签广告（请求量最大，可单独关） |
| `BAIDU_TIMEOUT` | 否 | `15` | 单请求超时秒，范围 5-120 |
| `BAIDU_TRY_TYPE` | 否 | 空 | 等同 `--try-type`，写操作诊断，用完必须删 |
| `BAIDU_TRY_SOURCE` | 否 | `points` | 等同 `--source`，可选 `points` / `taskcenter` / `app`，配合 `BAIDU_TRY_TYPE` |
| `BAIDU_UA` | 否 | 移动端 Chrome UA | 自定义 UA |
| `PRIVACY_MODE` | 否 | `true` | 通知里用户名打码 |
| `RANDOM_SIGNIN` | 否 | `true` | 启动时随机延迟 |
| `MAX_RANDOM_DELAY` | 否 | `3600` | 随机延迟上限秒 |

关掉某个模块写成字符串 `false`，例如 `BAIDU_ENABLE_MAKEUP=false`。

## 依赖安装

青龙「依赖管理」-「Python」安装 `requests`；缺失时脚本会直接提示并退出。

## 凭证获取

浏览器登录 <https://pan.baidu.com/> → F12 打开 Network → 刷新 → 任一请求的 Request Headers → 复制完整 Cookie，填入 `BAIDU_COOKIE`。

`BAIDU_CUID` 可选：在已登录百度网盘的 Android 手机 App 数据里（`shared_prefs/*.mmkv`）搜 `devuid`，取形如 `XXXX|YYYY` 的值填入，可解锁全部 App 任务。

## 常见问题

- **Cookie 失效** → 业务码 `errno=-6`。脚本不认 HTTP 200，只认白名单业务码；响应同时带 `errno` 与 `error_code` 时两个都必须通过，任一冲突即判失败。
- **Cookie 过期被 302 到登录页** → 脚本设置 `allow_redirects=False`，避免把登录页 HTML 误判成签到成功。
- **成长值接口返回 `errno: null` + `error_code: 0`** → 实测如此，`null` 按「字段不存在」处理，不判格式异常。
- **签到成功但成长值没涨** → 成长值只用于如实展示，不作成功判据（签到本身可能 +0）；测量失败只记 warning，不参与账号成败。
- **成长值少算 30（每日成长延迟入账）** → 当天「会员成长体系会员每日成长」+30 的入账有延迟，实测两种表现：① 明细 01:00:00 已记账，但 `current_value` 晚些（几分钟到几小时）才加上，此时 `current_value` 低于 `history_value`（明细累计值），脚本按当天明细补差额；② 明细整条还没插入（更晚才和 `current_value` 一起记账），此时 `current_value` 与 `history_value` 保持同步差值，脚本发现当天没有每日成长记录、且会员仍有效时，按前一日每日成长记录预估今天会入账的值补计。报告里注明「含每日成长 +30 延迟入账，已按当天明细补计」或「按前一日明细预估补计」；明细核对失败只记 warning，不影响账号成败。
- **App 任务 `tasksave` 返回 `40002 user task does not exist`** → 缺 App 客户端参数。必须带 `cuid`/`devuid`、`clienttype=1`、`version`、`channel`、`app=android`；脚本的 App 任务模块已带全。旧版把 `devuid` 写成随机数也会触发这个错误。
- **任务列表返回 `35101 获取任务列表失败`** → 百度服务端短时失败或短时风控。任务列表类接口遇到 35101 会间隔 30s、60s 自动重试（共 3 次）；仍失败时 App签到 记为「接口不可用」、App任务 记警告并跳过，不把账号判成异常。
- **任务列表只返回 16/38 条** → 参数不全或设备号不是真实 `devuid`。`task_from` 要含 `task_sys_badge` 等 7 个分类，且 `cuid`/`devuid` 用手机 App 的稳定设备号；填 `BAIDU_CUID` 后可返回 71 条（含美团/京东等外部任务）。
- **外部任务（美团/京东等 type 84）需要真机吗** → 不需要。实测直接调 `tasksave` 就能进入待领奖状态，再 `receive_award` 领金币；脚本已自动处理。
- **可重复任务只做一次** → 脚本按 `task_count_max` 循环上报 + 领奖（例如观看广告视频 15 次），按响应里的 `finishCount`/`limitCount` 判断是否继续。
- **进度任务（如「去玩游戏合成3次」）** → 按 `task_need_num` 与当前 `task_has_finish_num` 计算剩余次数，逐次上报到待领奖再领取。
- **付费购买(114) / 邀请新用户(123)** → 不自动做，直接跳过；0 奖励的徽章任务也会跳过。
- **累计奖励只领到部分档位** → 脚本按 `received` 是否推进循环领取，某次领取后计数不动立即停手报错，既不漏领也不重复领；每档 `prize` 是数组（实测 2 项）。
- **任务签名失效** → 任务完成需 MD5 签名（`md5(task_id_uk_rand_time_ae82c240578eb391de93c2f4c3dfc3ba)`）；站点若改盐，`tasksave` 返回业务错误，脚本明确报错并跳过该模块，不影响签到主流程。
- **广告 / 补签不是真播放** → 脚本直接调 `tasksave` 标记完成，不需要真机或播放器。
- **请求量与自检** → 全模块约 50-120 个请求（App 任务含可重复任务时更多）；首次先跑 `--probe`、`--check`（任一账号失败、接口报错或出现 `errno=-6` 时退出码为 1，可直接当部署自检）。
- **想验证某类任务能否自动完成** → 用 `BAIDU_TRY_TYPE=84`（等同 `--try-type`，只打一个任务、不重试，会消耗掉该任务）；用完必须删，否则每天只做这次试探、不执行签到。`BAIDU_TRY_SOURCE=app` 走 App 任务列表。

## 来源

改编自 [awakaze/cf-netdisk-signin](https://github.com/awakaze/cf-netdisk-signin)（App 金币任务中心签到与累计奖励、严格业务码判定）和 [jujiunofly/baidu-signin](https://github.com/jujiunofly/baidu-signin)（登录态预检、PC 端任务签名盐、广告/任务中心/积分/补签接口）。App 任务系统接口与参数来自手机端 `taskSystem` 离线 H5 包分析。
