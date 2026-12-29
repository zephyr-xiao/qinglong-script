# QQ音乐签到

青龙面板的 QQ 音乐每日签到 + 做任务 + 领奖脚本（纯标准库单文件，零第三方依赖）。

覆盖会员福利站、任务中心、金币中心、乐迷勋章、红包雨、App 任务上报等模块，支持多账号、自动续期、只读体检与青龙通知。

## 青龙任务命令

```text
task qqmusic_checkin/qqmusic_checkin.py
```

定时建议 `5 8 * * *`。红包雨每天 6 个时段（0/8/12/16/20/22 点）各 6 次，想拿全时段可另建定时：

```text
5 0,12,16,20,22 * * * task qqmusic_checkin/qqmusic_checkin.py --only red_packet_rain --no-push
```

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `QQMUSIC_CK` | 是 | - | 账号凭证，多账号换行。每行 `uin#qm_keyst` 或 `备注#uin#qm_keyst`（`qm_keyst` 以 `Q_H_L_` 开头） |
| `QQMUSIC_DATA_DIR` | 否 | `/ql/data/qqmusic` | 续期缓存、日志、凭证文件目录（青龙持久卷） |
| `QQMUSIC_MODULES` | 否 | - | 模块增量开关，如 `-vip_lottery,+coin_lottery_draw` |
| `QQMUSIC_MOD_XXX` | 否 | - | 单模块开关，如 `QQMUSIC_MOD_COIN_LOTTERY_DRAW=1`（优先级最高） |
| `QQMUSIC_NOTIFY` | 否 | `true` | 是否推送（复用青龙 `notify.py`）；旧变量 `QQMUSIC_PUSH=0` 仍兼容 |
| `QQMUSIC_NOTIFY_ONLY_FAIL` | 否 | `false` | `true` 时全部成功不推送 |
| `QQMUSIC_PUSH_ALWAYS` | 否 | `1` | `0` 表示全部无变化时不推送 |
| `QQMUSIC_CHECK` | 否 | `false` | `true` 等价 `--check`（青龙「运行」按钮不转发命令行参数） |
| `QQMUSIC_DEBUG` | 否 | `false` | `true` 等价 `--debug` |
| `QQMUSIC_TIMEOUT` | 否 | `20` | 单次请求超时秒数 |
| `QQMUSIC_PROXY` | 否 | 空 | HTTP/SOCKS 代理；填 `direct`/`none`/`off` 强制直连；未设置时沿用青龙全局 `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY` |
| `QQMUSIC_RAIN_KEY` | 否 | `1joIuy` | 红包雨活动 key（腾讯换活动时覆盖） |
| `QQMUSIC_FAN_BUDGET` | 否 | `300` | 乐迷任务自动上报的时间预算（秒） |
| `QQMUSIC_FAN_ALBUM_ID` | 否 | - | 乐迷专辑收藏的专辑编号，或 `auto` 每次挑一张 |
| `QQMUSIC_API_SIGNED` / `QQMUSIC_API_SIGNED_FALLBACK` / `QQMUSIC_API_MINA` / `QQMUSIC_MINA_APPID` | 否 | 内置 | 接口地址/小程序 appid 覆盖（排障用） |
| `QQMUSIC_COIN_ACT_ID` / `QQMUSIC_COIN_SCENE_ID` / `QQMUSIC_DAILY_TASK_ACT_ID` / `QQMUSIC_LOTTERY_ACT_ID` / `QQMUSIC_COIN_LOTTERY_PLAY_ID` | 否 | 内置 | 活动 ID 覆盖（腾讯换活动时用） |
| `QQMUSIC_MALL_TASK_MODULE_ID` / `QQMUSIC_NEW_USER_TASK_MODULE_ID` / `QQMUSIC_EXCHANGE_PAGE_ID` | 否 | 内置 | 兑好礼（金币商城）任务模块号、新用户专享模块号、兑好礼 Tab PageID（腾讯换活动时覆盖） |
| `QQMUSIC_EXCHANGE_MAX_COST` | 否 | `50` | 金币兑换任务自动兑换时，单件商品的金币上限（超过就跳过，防止误兑贵的） |
| `QQMUSIC_ADB` / `QQMUSIC_SERIAL` / `QQMUSIC_MUMU_DIR` / `QQMUSIC_CK_FILE` | 否 | `adb` / 空 / 空 / `data_dir()/ck.txt` | `device` / `device-daily` 真机自动化子命令用，主签到不需要 |

兼容旧变量 `QM_CK`、`QM_KEY` + `QM_UIN`（`QQMUSIC_CK` 未设置时回退读取）。

## 凭证获取

方式一：扫码登录（推荐，自动写回 ck.txt，无需抓包）

```bash
python3 qqmusic_checkin.py login
```

脚本输出二维码保存位置（默认 `<数据目录>/login_qr.png`），用手机 QQ 扫码并在手机上确认，脚本自动换取 `qm_keyst` 并写入 `<数据目录>/ck.txt`。

方式二：手动填写 `QQMUSIC_CK`，格式 `uin#qm_keyst`（或 `备注#uin#qm_keyst`），多账号换行。

`qm_keyst` 有效期约 72 小时，脚本每次运行会自动续期并滚动写入 `<数据目录>/qmkey_<uin>.txt`；长时间不跑导致失效时重新扫码即可。

## 模块说明

默认开启：乐迷每日守护、乐迷任务自动、任务中心签到、福利站签到、星愿礼券、旅程激励、月里程碑、月度好礼、臻享抽奖、金币中心签到、金币抽奖签到、金币红包雨、App任务上报、每日任务领奖、兑好礼任务、App任务领奖。

### 业务码与误报处理

- 福利站签到 / 臻享抽奖属于会员 / 超级会员活动：非会员或不符合资格时服务端返回业务码 `14822158` / `14816513`，脚本按「无资格跳过」（➖）处理，不算失败。
- 每日任务领奖返回 `109999` 表示需要在 QQ 音乐 App 内完成腾讯验证码（安全验证）：脚本提示「需在 App 内完成安全验证后领取」并停止后续领奖，不判为任务失败；在 App 金币中心手动领取一次即可。
- 只有登录失效（`2000` / `1000`）才会提示重新抓取凭证；普通业务码不再显示成「鉴权失败」。

默认关闭（按需开启）：

| 模块 | 说明 | 开启方式 |
|---|---|---|
| `coin_exchange_task` | 金币兑换任务：自动兑换一件最便宜的商品（扣金币）后领 200 金币 | `QQMUSIC_MODULES=+coin_exchange_task` |
| `meal_checkin` | 吃饭打卡领金币（按饭点） | `QQMUSIC_MODULES=+meal_checkin`，单独定时 `10 6,11,17,21 * * *` |
| `sleep_checkin` | 午睡/晚睡打卡（按时段） | `QQMUSIC_MODULES=+sleep_checkin`，单独定时 `5 6,12,14,21 * * *` |
| `coin_lottery_draw` | 抽奖赢金币（消耗金币/抽奖券） | `QQMUSIC_MODULES=+coin_lottery_draw` |
| `app_task_report` | 临时收藏歌曲/歌单/有声书、关注歌手（做完撤销） | `QQMUSIC_MODULES=+app_task_report` |
| `fan_album` | 乐迷专辑收藏（需配 `QQMUSIC_FAN_ALBUM_ID`） | `QQMUSIC_MODULES=+fan_album` |
| `fan_tasks` | 乐迷任务进度查询 | `QQMUSIC_MODULES=+fan_tasks` |

本仓库新增模块：

- `red_packet_rain`（默认开）：金币红包雨，`RedPacketRainSvr` 的 `Raining → IncrChance → DrawPrizes`，每天 6 个时段各 6 次，按接口返回的时段/剩余次数自动判断。
- `app_task_act_report`（默认开）：用 App 同款 `TaskActDataReport` 接口完成可上报任务（通知权限、摇钱树、金币小组件、小程序听歌 5 分钟、听歌/听书领金币-视频广告等）；不支持上报的任务（听歌/听书时长、分享、集卡、下载等）静默跳过。
- `mall_task`（默认开）：金币中心「兑好礼」Tab 的商城任务（`GetTaskModules` 模块 `Z1igNGg`）——「浏览商城」「查看商品」用 H5 同款 `TaskActDataReport(actData=1)` 直接上报完成并领奖（实测每天各 3 次：50×3 + 30×3 金币）；「兑换商品」在真实兑换后变为可领，顺带领奖（+30 金币）。
- `coin_exchange_task`（默认关）：金币兑换任务（新用户专享模块 `Z1aOF3U` 的 Type 30 任务，完成任意商品兑换后领 200 金币）。会从兑好礼 Tab（PageID `Zicb9v`）挑一件最便宜的 `status=1` 商品（默认上限 `QQMUSIC_EXCHANGE_MAX_COST=50` 金币），走 `ark.tradecgi.TradeCgi/PlaceOrder` 真实下单（扣金币），随后刷新任务状态并领奖。「兑换商品」任务（Type 34）同时达成，由 `mall_task` 顺手领掉。因为会花金币，默认关闭。

## 常用命令

```bash
python3 qqmusic_checkin.py --check              # 只读体检，不签到不领取不推送
python3 qqmusic_checkin.py --check --no-push    # 同上，且不推送
python3 qqmusic_checkin.py --only vip_sign,coin_sign   # 只跑指定模块
python3 qqmusic_checkin.py --debug              # 打印脱敏后的接口回包
python3 qqmusic_checkin.py --fresh              # 忽略本地缓存 key
python3 qqmusic_checkin.py --quiet              # 只输出汇总
```

通知复用青龙自带 `notify.py`（失败重试 3 次，未配置时只写日志），标题按成败分三档（✅ 全部成功 / ⚠️ 部分成功 / ❌ 全部失败）。

退出码：`0` 至少一个账号成功（含部分失败）/ `1` 全部失败或未配置 `QQMUSIC_CK`。凭证失效账号会在日志与推送里单独提醒。

## 本地调试

```bash
export QQMUSIC_CK="123456#Q_H_L_xxxxxxxx"
export QQMUSIC_DATA_DIR="./data"
export QQMUSIC_PUSH=0
python qqmusic_checkin.py --check --no-push
```

## 来源与致谢

- 原仓库：[ShuiLiZe/QingLong](https://github.com/ShuiLiZe/QingLong)（`QQ音乐签到.py`）
- 上游协议/思路：
  - [cbywyz/ha-qqmusic-checkin](https://github.com/cbywyz/ha-qqmusic-checkin)（会员福利站签到）
  - [MaYIHEI/paperclip](https://github.com/MaYIHEI/paperclip)（`qqmusic.js`，App 任务链路与红包雨接口）
  - [ZenmoFeiShi/Qx](https://github.com/ZenmoFeiShi/Qx)（`qqmusic.js`，金币任务接口参考）

本仓库改动：新增金币红包雨、App 任务上报、兑好礼任务与金币兑换任务模块；`device` / `device-daily` 子命令的 MuMu 硬编码路径改为环境变量；按本仓库目录与文档规范整理。

## 未覆盖的任务（抓包 + 真机实测结论，留档待后续）

以下任务在 2026-12-27 用 root 手机 + mitmproxy 抓包 + 金币中心 H5 源码（`y.qq.com/n3/coin_center/pages/client_v1/` 全量 chunk）逐项确认过，目前**没有**做成脚本模块：

- **分享一首歌曲**（Type 7，50 金币）：H5 点击只打开电台页，完成靠 App 原生分享回调上报（`TaskActDataReport` 对 Type 7 回 100018）。真机实测：**微信好友分享 → 微信显示「已发送」→ 点「返回QQ音乐」后任务变 DONE**（QQ 好友分享到「我的电脑」没计入）。纯 HTTP 无上报入口。
- **听歌 / 听书时长任务**（Type 1 / 5，30 秒 ~ 60 分钟）：服务端按真实播放累计 `Progress`（秒）。实测真机播放约 2 分钟 + 切歌后 `Progress=139`、30 秒档变 DONE（听歌满 5 分钟同理）。纯 HTTP 需伪造播放上报（类似 `imusic_tj` 的 `cmd=2000049` 播放模板，风控高），未做。
- **看视频得高额金币**（Type 1003，`K4qAp`）、**积分中心看惊喜广告**（`Z1RhIKT`，Ecpm）、**新用户看视频 600 金币**（`2rzTUn`）、**免费领礼物**（MultiAds，`HV0Fe`）：H5 统一走 TMEAd 激励视频广告 SDK，看完广告拿到 `token` 后调 `TaskActDataReport` 带 `actDataExt: {AdToken}` / `{EcpmToken, RewardGold}`；没有 token 回 100023「token 参数缺失」。纯 HTTP 无法伪造广告 token。
- **集卡赢金币**（Type 20，`Z2mlHwo`）：集卡是独立的 H5（`y.qq.com/n3/client/pages/fav_card/`，`music.musicbz.*` 接口）。HTTP 可调 `music.musicbz.BZCardAssetSvr/DrawSkin {drawType:6, themeId:""}` 做每日免费抽卡（实测抽到「金牛座 SR」），但每日任务「集卡赢金币」State 不变——完成条件尚未找到（fav_card 页面与 ActTaskNewSvr 无调用关系）。
- **邀请 3 位好友**（Type 502，`IsLVP`，300 金币）：HTTP 可调 `ActTaskNewSvr/DoShare {actID, taskID}` 拿到 `shareCode`；但再用自己 shareCode 调 `DoReply` 回 100011「不能给自己助力哟~」。需 3 个真实好友/小号打开分享链接。
- **唱一首爱豆的歌**（`wxI44`，200 金币）：Type 8001，H5 只打开酷狗 K歌 scheme（`qmkege://kege.com?...&userToken=..._Z1NRf2o_wxI44`），完成靠酷狗侧回传。
- **下载未音并免费AI作歌**（`Z24HsYy`，1500 金币）：Type 8001，打开未音 App scheme（`vemus://...` 带 ticket），需在未音里真实作歌回传。
- **开启播放页领金币提醒**（`Z20UUmW`，100 金币，Type 1004 SONG_FLOAT）：需 App 设置页操作/系统悬浮窗权限，未找到纯 HTTP 入口。
- **吃饭 / 睡觉打卡、抽奖赢金币**：原脚本已有模块（`meal_checkin` / `sleep_checkin` / `coin_lottery_draw`，默认关），只读体检正常，按需开启。

相关事实（留档）：

- 「登录环境异常，请多试几次」是 QQ 音乐自己的资源文案；实际是 QQ 授权要连点两步确认（同意 → 确认），不是 root/代理/模块被检测，无需用 HMA 等隐藏模块。
- 金币中心主页面 key `hDpPn`；赚金币 Tab PageID `18NtBy`（每日任务楼层 193、新用户专享楼层 101）；兑好礼 Tab PageID `Zicb9v`（限时秒杀楼层 115、金币兑换楼层 69、浮条资源位 190）。
- H5 接口全部是 `u6.y.qq.com/cgi-bin/musics.fcg` 的签名 JSON 请求（脚本 `signed()`/`app()` 通道可直调），部分接口需带 `ct/cv/mesh_devops`（如 `ct=11, cv=20090008, mesh_devops=DevopsCoinCenter3`）或 `ark_business=ads_earning`（PlaceOrder）。
- 金币兑换下单请求：`ark.tradecgi.TradeCgi/PlaceOrder`，`param={items:[{productID, skuID, quantity:1}], totalAmount:0, points:<金币数>}`，comm 带 `ark_business=ads_earning`、`ct=11, cv=20090008, mesh_devops=DevopsBase`。
