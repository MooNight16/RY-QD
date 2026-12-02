# 雨云（Rainyun）自动签到

每天自动登录雨云账号，领取「每日签到」奖励（500 积分或抽奖券），并把结果推送到微信 / 邮件 / Bark / 钉钉 / 飞书 / Telegram。

跑在 GitHub Actions 上，**全程 headless，无需服务器、无需打码接口、无需 OCR**。



***

## 为什么需要浏览器

2026 年 11 月起，雨云把原来的腾讯点选验证码换成了 [Cap](https://cap.rainyun.cn)，一次验证由两部分组成：



| 组成                    | 说明                       | 纯 requests 能否完成 |
| --------------------- | ------------------------ | --------------- |
| 4 道 `hashwx` 计算题      | 内存硬 PoW，跑在 WebAssembly 里 | 可以，但没必要         |
| 1 道 `instrumentation` | 浏览器行为采集，签名绑定真实浏览器环境      | **不行**          |

服务端校验通过后返回 `cap_token`，签到接口 `POST /user/reward/tasks` **强制校验**这个凭证（有效会话不带它也返回 `{"code":10004}`）。

所以本项目的做法是：启动一个真实的 Chrome，在页面里点一下验证控件，由浏览器自己算出 `cap_token`，再用页面里的 `fetch` 发请求 —— 等价于真人操作，但由脚本完成。

> 实测结论：headless 模式下必须覆盖 
>
> `User-Agent`
>
> （去掉 
>
> `HeadlessChrome`
>
>  字样）并指定窗口尺寸，否则会被判定为自动化。脚本已内置这些设置。



***

## 目录结构



```
.
├── rainyun.py                       # 主脚本
├── notify.py                        # 推送模块（7 个渠道）
├── requirements.txt
└── .github/workflows/rainyun.yml    # 定时任务
```



***

## 快速开始

### 1. Fork 或新建仓库，把上面 4 个文件放进去

### 2. 配置账号（Settings → Secrets and variables → Actions → New repository secret）

多账号（推荐）：



| Name      | Value                     |
| --------- | ------------------------- |
| `RAINYUN` | `账号1#密码1@账号2#密码2@账号3#密码3` |

单账号（二选一，与上面同时存在时以 `RAINYUN` 优先）：



| Name           | Value |
| -------------- | ----- |
| `RAINYUN_USER` | 账号    |
| `RAINYUN_PASS` | 密码    |

> 密码里如果含 
>
> `#`
>
>  或 
>
> `@`
>
> ，改用 
>
> `账号:密码`
>
>  的写法，脚本两种分隔符都支持。

### 3. 手动跑一次

Actions 页签 → 选择 **Rainyun 自动签到** → **Run workflow**。

看到 `✅ 账号：签到成功（积分），当前积分 xxx` 就表示全链路通了。

之后每天 **北京时间 12:00** 自动执行。



***

## 推送配置（全部可选，不配就不推）



| 渠道          | 需要的 Secrets                                                           |
| ----------- | --------------------------------------------------------------------- |
| PushPlus 微信 | `PUSH_PLUS_TOKEN`（可选 `PUSH_PLUS_USER` 群组编码）                           |
| 邮件 SMTP     | `SMTP_SERVER` `SMTP_SSL` `SMTP_EMAIL` `SMTP_PASSWORD`（可选 `SMTP_NAME`） |
| Bark（iOS）   | `BARK_PUSH`（设备码或完整 URL）                                               |
| 钉钉机器人       | `DD_BOT_TOKEN`（可选 `DD_BOT_SECRET`，配了会自动加签名）                           |
| 飞书机器人       | `FSKEY`（Webhook 密钥）                                                   |
| Telegram    | `TG_BOT_TOKEN` `TG_USER_ID`（多个 chat 用英文逗号分隔）                          |
| Server 酱    | `PUSH_KEY`                                                            |

任何渠道报错都只打日志，不会影响签到本身。

PushPlus 走的是 HTML 卡片模板（渐变头部 + 成功/失败/奖励三格统计 + 分账号明细），手机上不会出现文字挤成一团或错行的问题。其余渠道用纯文本，方便邮件和 TG 阅读。



***

## 可选参数（Settings → Variables）



| 变量               | 默认      | 说明                           |
| ---------------- | ------- | ---------------------------- |
| `CHECKIN_REWARD` | `point` | `point`=500 积分，`ticket`= 抽奖券 |
| `ACCOUNT_DELAY`  | `10`    | 账号之间的间隔秒数（自动加 0\~5 秒随机抖动）    |

脚本还支持这些环境变量（一般不用动）：



| 变量                    | 默认       | 说明                 |
| --------------------- | -------- | ------------------ |
| `HEADLESS`            | `1`      | CI 里必须为 1          |
| `CHROME_PATH`         | 自动查找     | 浏览器路径              |
| `DEBUG`               | `0`      | 设为 1，失败时额外打印页面 URL |
| `BROWSER_DATA_DIR`    | 临时目录     | 浏览器配置目录            |
| `WITHDRAW_ENABLE`     | `0`      | 顺带自动提现（默认关闭）       |
| `WITHDRAW_POINTS`     | `60000`  | 提现积分数              |
| `WITHDRAW_MIN_POINTS` | `60000`  | 余额低于此值不提现          |
| `WITHDRAW_TARGET`     | `alipay` | 提现方式               |



***

## 本地运行



```
pip install DrissionPage requests

# Linux / macOS
export RAINYUN='账号#密码@账号2#密码2'
python rainyun.py

# Windows PowerShell
$env:RAINYUN='账号#密码@账号2#密码2'
python rainyun.py
```

想看到浏览器界面调试：`HEADLESS=0`（Windows / 有桌面的 Linux）。



***

## 定时时间换算

Actions 的 `cron` 一律按 **UTC** 计算，北京时间要减 8 小时：



| 想要的时间（北京时间）       | 应写的 cron       |
| ----------------- | -------------- |
| 08:00             | `0 0 * * *`    |
| 12:00（默认）         | `0 4 * * *`    |
| 21:00             | `0 13 * * *`   |
| 每天两次 8:00 / 20:00 | `0 0,12 * * *` |



***

## 常见问题

`未找到 Chromium/Chrome`

runner 里没装浏览器。workflow 已有自动安装逻辑；本地跑就设 `CHROME_PATH` 指向实际路径。

`签到请求未成功（可能验证未通过）`

验证被拦。脚本会自动重试一次；仍失败就把 `DEBUG` 设为 `1` 重跑，看输出的页面 URL 停在哪一步。headless 过不去时，可改用非 headless + `xvfb-run`。

`登录失败（账号密码错误或触发风控）`

先确认密码本身能登。注意 “1 小时登录 5 个以上账号会触发人机验证” 是常态限制，脚本能自动通过，日志里会看到 `触发人机验证，正在自动通过`，这不是错误。

`今日已签到`

当天已经领过，属于正常结果，不计失败。

**Job 显示红色失败**

只要有任意账号失败，脚本就返回非 0。看日志或下载 `rainyun-log-*` artifact 定位具体账号。

**免费额度**

私有仓库每月 2000 分钟。本任务单次约 1\~5 分钟（视账号数量），一天一次完全够用；公开仓库不限。



***

## 输出示例



```
[雨云] [INFO] 共 2 个账号，签到奖励：积分
[雨云] [INFO] 浏览器模式：headless
[雨云] [INFO] —— [1/2] zzxmoon9 ——
[雨云] [INFO] 触发人机验证，正在自动通过（登录）
[雨云] [INFO] 登录成功（积分 208000）
[雨云] [INFO] 触发人机验证，正在自动通过（签到）
[雨云] [SUCCESS] 签到成功（积分），当前积分 208500
[雨云] [INFO] —— [2/2] demo_account ——
[雨云] [INFO] 登录成功（积分 15200）
[雨云] [SUCCESS] 今日已签到
[雨云] [INFO] 合计：成功 2，失败 0
```

Actions 页面还会生成一张结果表（Job Summary），手机上直接看。



***

## 免责声明

仅供学习与个人账号自动化使用。脚本严格按站点公开的接口和页面流程操作，不绕过任何安全校验；请勿用于批量注册、代签到等违规用途。使用风险自负，并请遵守雨云的服务条款。