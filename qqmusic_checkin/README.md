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
| `QQMUSIC_PUSH` | 否 | `1` | `0` 关闭推送（只打日志） |
| `QQMUSIC_PUSH_ALWAYS` | 否 | `1` | `0` 表示全部无变化时不推送 |
| `QQMUSIC_RAIN_KEY` | 否 | `1joIuy` | 红包雨活动 key（腾讯换活动时覆盖） |
| `QQMUSIC_FAN_BUDGET` | 否 | `300` | 乐迷任务自动上报的时间预算（秒） |
| `QQMUSIC_FAN_ALBUM_ID` | 否 | - | 乐迷专辑收藏的专辑编号，或 `auto` 每次挑一张 |
| `QQMUSIC_API_SIGNED` / `QQMUSIC_API_SIGNED_FALLBACK` / `QQMUSIC_API_MINA` / `QQMUSIC_MINA_APPID` | 否 | 内置 | 接口地址/小程序 appid 覆盖（排障用） |
| `QQMUSIC_COIN_ACT_ID` / `QQMUSIC_COIN_SCENE_ID` / `QQMUSIC_DAILY_TASK_ACT_ID` / `QQMUSIC_LOTTERY_ACT_ID` / `QQMUSIC_COIN_LOTTERY_PLAY_ID` | 否 | 内置 | 活动 ID 覆盖（腾讯换活动时用） |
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

默认开启：乐迷每日守护、乐迷任务自动、任务中心签到、福利站签到、星愿礼券、旅程激励、月里程碑、月度好礼、臻享抽奖、金币中心签到、金币抽奖签到、金币红包雨、App任务上报、每日任务领奖、App任务领奖。

默认关闭（按需开启）：

| 模块 | 说明 | 开启方式 |
|---|---|---|
| `meal_checkin` | 吃饭打卡领金币（按饭点） | `QQMUSIC_MODULES=+meal_checkin`，单独定时 `10 6,11,17,21 * * *` |
| `sleep_checkin` | 午睡/晚睡打卡（按时段） | `QQMUSIC_MODULES=+sleep_checkin`，单独定时 `5 6,12,14,21 * * *` |
| `coin_lottery_draw` | 抽奖赢金币（消耗金币/抽奖券） | `QQMUSIC_MODULES=+coin_lottery_draw` |
| `app_task_report` | 临时收藏歌曲/歌单/有声书、关注歌手（做完撤销） | `QQMUSIC_MODULES=+app_task_report` |
| `fan_album` | 乐迷专辑收藏（需配 `QQMUSIC_FAN_ALBUM_ID`） | `QQMUSIC_MODULES=+fan_album` |
| `fan_tasks` | 乐迷任务进度查询 | `QQMUSIC_MODULES=+fan_tasks` |

本仓库新增模块：

- `red_packet_rain`（默认开）：金币红包雨，`RedPacketRainSvr` 的 `Raining → IncrChance → DrawPrizes`，每天 6 个时段各 6 次，按接口返回的时段/剩余次数自动判断。
- `app_task_act_report`（默认开）：用 App 同款 `TaskActDataReport` 接口完成可上报任务（通知权限、摇钱树、金币小组件、小程序听歌 5 分钟、听歌/听书领金币-视频广告等）；不支持上报的任务（听歌/听书时长、分享、集卡、下载等）静默跳过。

## 常用命令

```bash
python3 qqmusic_checkin.py --check              # 只读体检，不签到不领取不推送
python3 qqmusic_checkin.py --check --no-push    # 同上，且不推送
python3 qqmusic_checkin.py --only vip_sign,coin_sign   # 只跑指定模块
python3 qqmusic_checkin.py --debug              # 打印脱敏后的接口回包
python3 qqmusic_checkin.py --fresh              # 忽略本地缓存 key
python3 qqmusic_checkin.py --quiet              # 只输出汇总
```

通知复用青龙自带 `notify.py`（未配置时只写日志）。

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

本仓库改动：新增金币红包雨与 App 任务上报模块；`device` / `device-daily` 子命令的 MuMu 硬编码路径改为环境变量；按本仓库目录与文档规范整理。
