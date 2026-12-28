# 小黑盒签到

青龙面板的小黑盒（Heybox）每日签到 + 3 个分享任务（单文件版）。

移植自 [Cansiny0320/heybox-daily](https://github.com/Cansiny0320/heybox-daily)（MIT）的 TypeScript 版 `runDaily`：每日签到 + 分享任意帖子 / 分享游戏详情 / 分享游戏评价，已完成的自动跳过。签到前后各读一次任务列表，用经验 / H 币余额核对奖励是否真的到账——被风控时「签到成功」但奖励一分不加，脚本会返回码 2 并提示疑似风控，不重复提交。

## 青龙任务命令

```text
task heybox_checkin/heybox_checkin.py
```

定时建议 `15 9 * * *`。

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `HEYBOX_CONFIG` | 二选一 | - | 整份配置 JSON 字符串，或该 JSON 文件的路径 |
| `HEYBOX_CONFIG_FILE` | 二选一 | `<脚本目录>/data/heybox_config.json` | `HEYBOX_CONFIG` 为空时读取的配置文件路径 |
| `HEYBOX_REWARD_WAIT` | 否 | `30` | 签到后等待奖励入账的秒数 |
| `HEYBOX_TIMEOUT` | 否 | `20` | 单次请求超时秒数 |
| `HEYBOX_PROXY` | 否 | 空 | HTTP/SOCKS 代理；填 `direct`/`none`/`off` 强制直连；未设置时沿用青龙全局 `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY` |
| `HEYBOX_NOTIFY` | 否 | `true` | 是否推送（复用青龙 `notify.py`） |
| `HEYBOX_NOTIFY_ONLY_FAIL` | 否 | `false` | `true` 时全部成功不推送 |
| `HEYBOX_CHECK` | 否 | `false` | `true` 等价 `--check`（青龙「运行」按钮不转发命令行参数） |
| `HEYBOX_DIAGNOSE` | 否 | `false` | `true` 等价 `--diagnose` |

## 配置格式

配置文件是一份 JSON（含登录态，**权限设 600，严禁提交**；`.gitignore` 已忽略 `heybox_checkin/data/`）：

```json
{
  "session": {
    "heybox_id": "<盒友 ID>",
    "pkey": "<Android APP 的 pkey>",
    "device_id": "<Android APP 的 device_id>",
    "x_xhh_tokenid": "<数美设备令牌，B 开头 88 位>"
  },
  "device": { "model": "<手机型号>", "osVersion": "<Android 版本>" },
  "app": { "version": "1.3.398", "build": "1142", "shaderVersion": "14" },
  "profile": { "heybox_id": "<盒友 ID>", "nickname": "<昵称>" }
}
```

说明：

- `app` 三个字段必须是 `1.3.398` / `1142` / `14`（原生签名算法绑定的版本；手机装的小黑盒版本不影响，脚本模拟该版本客户端）。
- 手机已 root 时可直接从 App 数据读取（只读）：`shared_prefs/user.xml` 里的 `pkey` 与 `userid`、`shared_prefs/config.xml` 里的 `device_id`、`shared_prefs/enterflag.xml` 的 `sm_device_id`（即 `x_xhh_tokenid`）、`FlutterSharedPreferences.xml` 的 `heyboxId`。
- 登录过期后按同样方式重新读取，或走原版短信验证码登录（`Cansiny0320/heybox-daily` 的 login）。
- 多账号：配置文件内容写成 JSON 数组即可。

## 常用命令

```bash
python3 heybox_checkin.py                # 正常签到（已签到则只读，不重复提交）
python3 heybox_checkin.py --check        # 只读查看签到状态 / 经验 / H 币
python3 heybox_checkin.py --diagnose     # 只读诊断：签到状态、奖励字段、H 币流水
python3 heybox_checkin.py --self-test    # 离线回归测试（不联网）
python3 heybox_checkin.py --status-json  # 只读输出 CK 状态 JSON（状态页用）
```

退出码：`0` 至少一个账号成功（含部分失败）/ `1` 全部失败（含签到成功但奖励未到账，疑似风控）。失败详情看日志与推送。

通知标题按成败分三档（✅ 全部成功 / ⚠️ 部分成功 / ❌ 全部失败），推送带 3 次重试。

## 依赖安装

`requests` 青龙自带；分享上报加密需要 `cryptography`：

```bash
docker exec -it qinglong pip install cryptography
```

## 本地调试

```bash
export HEYBOX_CONFIG_FILE="./data/heybox_config.json"
export HEYBOX_REWARD_WAIT=30
python heybox_checkin.py --check
```

## 来源与致谢

- 原仓库：[ShuiLiZe/QingLong](https://github.com/ShuiLiZe/QingLong)（`小黑盒签到.py`）
- 上游：[Cansiny0320/heybox-daily](https://github.com/Cansiny0320/heybox-daily)（MIT，TypeScript 版 `runDaily` 与签名算法移植）

本仓库改动：适配本仓库目录与文档规范，注明原仓库/上游来源；功能未改。
