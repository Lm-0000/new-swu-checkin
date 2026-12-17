# 西南大学自动打卡（稳定版）

一个面向 **GitHub Actions 无人值守** 的西南大学办事大厅自动打卡程序。
纯 HTTP 实现（不启动浏览器、不需要图形界面），在 CI 里跑一次通常 **3~10 秒**。

> 本仓库只用于个人学习与自动化练习。请遵守学校相关规定，打卡结果以学校系统为准。

---

## 1. 为什么重写

原方案（DrissionPage + Chrome + ddddocr 模拟登录）在 GitHub Actions 上不稳，根因不在代码，而在登录链路本身。2026-12 实测结论：

| 事实 | 影响 |
|------|------|
| 统一认证入口 `of.swu.edu.cn/cas/oauth/...` 已 302 到 `uaaap.swu.edu.cn` | 旧代码里 `idm.swu.edu.cn` 的表单选择器全部失效 |
| uaaap 登录页带**瑞数动态防护**（`$_ts`），未通过 JS 校验直接返回 **HTTP 400** | 无头浏览器在 CI 里连登录页都拿不到，实测 headless Chromium 打开即 400 |
| 验证码从图形码变成**滑块**（`captchaType=SLIDER2`，走 `verCode`/`check` 的行为验证 SDK） | 光靠 OCR 已经过不去，需要模拟拖拽轨迹 |
| 门户自身保留了纯 HTTP 登录接口：`POST /gateway/fighter-middle/api/login`（RSA 加密密码 + 图形码） | ✅ 无瑞数、无滑块，可全自动；但要求「平台本地账号」设置过密码，不是人人可用 |
| 门户 API 只需要请求头 `fighter-auth-token` | ✅ 只要有 token，打卡逻辑完全与登录解耦 |

**结论：把"登录"和"打卡"解耦。** 打卡永远走纯 HTTP + token；token 平时放在 Secret 里，
快过期时用本地工具花半分钟刷新（或配平台密码让 CI 自己换）。

```
                 ┌──────────────────────────────┐
                 │  token 来源（三选一，按优先级） │
                 │  1 SWU_TOKEN Secret          │
                 │  2 本地缓存 .swu_token        │
                 │  3 平台账号密码自动登录(可选)  │
                 └──────────────┬───────────────┘
                                │ HEAD fighter-auth-token
                    ┌───────────▼────────────┐
                    │  打卡 API（纯 HTTP）    │
                    │  查任务→幂等判断→提交→回查│
                    └───────────┬────────────┘
                                │
              ┌─────────────────▼──────────────────┐
              │ 退出码 / Step Summary / 自动换 token │
              └────────────────────────────────────┘
```

---

## 2. 文件说明

| 文件 | 作用 |
|------|------|
| `main.py` | 程序入口：解析配置、签到窗口判断、日志、退出码、Actions Summary |
| `swu_api.py` | 核心客户端：重试、时区、幂等打卡、提交后回查 |
| `swu_login.py` | token 获取：校验、平台账号自动登录（RSA+验证码）、回写 Secret |
| `tools/local_login.py` | 本地半自动拿 token（真人过一次验证码），可顺手写回 Secret |
| `tests/` | 30 个离线单测（API / 登录 / 入口三层），不联网、不需要 token |
| `requirements.txt` | 运行依赖（只有 requests + tzdata） |
| `requirements-login.txt` | 可选：平台账号自动登录依赖（ddddocr / pycryptodome） |
| `requirements-tools.txt` | 可选：本地工具依赖（playwright / PyNaCl） |
| `.github/workflows/checkin.yml` | 定时 + 手动触发的工作流 |

> 目录里的 `legacy/` 是历史尝试（浏览器登录、多个备用方案），仅作参考，**不参与运行**。

---

## 3. 快速开始

### 3.1 准备仓库

把本目录（含 `.github/`、`main.py`、`swu_*.py`、`requirements*.txt`、`tests/`）推到你自己的 GitHub 仓库。
仓库可以是 Public（推荐，Actions 免费额度不受限）。

### 3.2 配置 Secrets

`Settings → Secrets and variables → Actions → New repository secret`：

| Name | 必填 | 说明 |
|------|------|------|
| `SWU_TOKEN` | 是 | 门户 `localStorage.access_token`，16 位左右。获取方法见第 4 节 |
| `SWU_PLATFORM_PASSWORD` | 否 | 平台本地密码。配了它，且账号确实设置了本地密码时，token 失效可自动换新 |
| `SWU_USERNAME` | 否 | 学号。配平台密码时必填 |
| `GH_PAT` | 否 | 用于自动把新 token 写回 `SWU_TOKEN` Secret（`repo` 权限即可），见 4.3 |

可选 Repository variables（`Settings → Secrets and variables → Actions → Variables`）：

| Name | 默认 | 说明 |
|------|------|------|
| `SWU_CHECKIN_WINDOW` | `21:00-23:30` | 服务端要求的签到时间段，`开始-结束` |
| `SWU_STRICT_WINDOW` | `0` | `1` 时窗口外直接跳过；默认只告警仍提交（防止定时延迟导致漏打） |

### 3.3 先手动跑一次

`Actions → SWU 自动打卡 → Run workflow`，看日志出现：

```
✅ [success] 打卡成功（已回查确认：已签到）
```

看到 `[already] 今日已签到` 也算成功（任务幂等）。

---

## 4. 获取 / 刷新 token

### 4.1 推荐：本地工具（半自动，30 秒）

```bash
pip install -r requirements-tools.txt
python -m playwright install chromium

python tools/local_login.py
```

会弹出一个**真实浏览器**，你在里面点「统一认证登录」、输账号密码、拖一下滑块；
脚本检测到 `access_token` 后自动关闭浏览器，把 token 存到本地 `.swu_token` 并打印出来，
复制到 GitHub Secret `SWU_TOKEN` 即可。

顺手写回 Secret（免去复制粘贴）：

```bash
python tools/local_login.py --update-secret --repo 你的用户名/仓库名 --pat ghp_xxx
```

### 4.2 手动：浏览器 F12

登录 [办事大厅](https://of.swu.edu.cn) 后，F12 → Console：

```js
localStorage.getItem("access_token")
```

复制返回值（不带引号）填进 `SWU_TOKEN`。

### 4.3 自动换 token（可选，一劳永逸）

1. GitHub → `Settings → Developer settings → Personal access tokens` 生成 classic token，
   勾选 `repo`（或 fine-grained 只给目标仓库 `Secrets: Read and write`）；
2. 加到 Secrets：`GH_PAT`，`SWU_USERNAME` + `SWU_PLATFORM_PASSWORD` 也配好；
3. 之后只要平台本地账号能登录，工作流会在 token 失效时自动登录、把新 token 写回
   `SWU_TOKEN`，下次运行又回到纯 token 快路径。

> 平台本地密码不是 CAS 密码。有些同学从未设置过（门户账号由 SSO 自动创建），
> 这种情况下自动登录会返回「账号或密码错误」，请改用 4.1 的方式刷新 token。

### 4.4 token 大概多久过期？

服务端会话，没有公开时长。程序每次运行前都会校验；失效时日志明确写
`token 来源` 与 `登录信息已失效`，不会静默失败。建议每周花半分钟跑一次 4.1。

---

## 5. 定时策略（很重要）

GitHub 的 `schedule` 有两个坑：**按 UTC 计算**、**高峰期延迟 10~40 分钟**，
且仓库 60 天无提交会被暂停。本仓库的对策：

- 工作流排了 `13:10 / 13:40 / 14:10 UTC`（北京 21:10 / 21:40 / 22:10）三次，
  脚本幂等，先成功的两次之后都是 `already`；
- 想要准点，用外部定时器调 `workflow_dispatch`（同时解决 60 天暂停问题）：

```
URL:      https://api.github.com/repos/<用户名>/<仓库>/actions/workflows/checkin.yml/dispatches
Method:   POST
Headers:  Authorization: token <GH_PAT>
          Accept: application/vnd.github+json
          Content-Type: application/json
Body:     {"ref":"main"}
Schedule: 30 13 * * *   # UTC 13:30 = 北京 21:30
```

返回 **204** 即触发成功。也可以用 [cron-job.org](https://cron-job.org) 免费版。

---

## 6. 配置项

命令行（`python main.py --help`）：

| 参数 | 说明 |
|------|------|
| `--token` | 直接指定 token（优先于环境变量） |
| `--check-only` | 只校验 token + 查今日任务状态，不提交 |
| `--dry-run` | 走完整流程但不真正提交 |
| `--no-verify` | 提交后不回查任务状态 |
| `--no-platform-login` | 禁用平台账号自动登录 |
| `--strict-window` | 窗口外直接跳过 |
| `--json` | 机器可读输出 |
| `-v` | 调试日志 |

环境变量：`SWU_TOKEN` / `SWU_USERNAME` / `SWU_PLATFORM_PASSWORD` /
`SWU_CHECKIN_WINDOW` / `SWU_STRICT_WINDOW` / `SWU_TZ` / `SWU_TOKEN_FILE` /
`GH_PAT` / `GH_REPO` / `SWU_SYNC_SECRET=0`（关闭回写）。

退出码：`0` 成功/已签到/无任务/演练/跳过，`1` 打卡失败，`2` 配置或 token 问题。

---

## 7. 排障

| 现象 | 原因 / 处理 |
|------|------------|
| `token 已失效` + 退出码 2 | 本地跑 `tools/local_login.py --update-secret` 刷新 |
| `平台账号登录失败：账号或密码错误` | 该账号没有平台本地密码，改用 4.1；**不要反复重试**，会累计错误次数 |
| `接口返回了非 JSON 内容` | 网关返回了 HTML（通常是 WAF/维护页），看日志里的片段 |
| `HTTP 500` 重试 3 次后失败 | 学校服务端抖动，等下一次定时或手动重跑 |
| `提交成功，但回查仍显示未签到` | 服务端异步落库或状态字段变更；到门户确认一次 |
| 定时没跑 | schedule 会被暂停/延迟，按第 5 节配外部定时器 |
| 想本地调试 | `python main.py --check-only -v` |

---

## 8. 测试

```bash
python -m unittest discover -s tests -v
```

覆盖：签到窗口解析、时区日期、幂等短路、请求体形状（含 `isSubmitProcess=false` 小写）、
401 失效、5xx 重试、非 JSON 响应、回查逻辑等。

---

## 9. 安全

- 仓库里不写任何 token / 密码，全部走 Secrets；
- 日志只打印 `mask_token()` 后的值（`abcd...wxyz`）；
- 本地缓存 `.swu_token`、浏览器 profile 均已加入 `.gitignore`；
- 如果曾经把 token 写进过代码，请到门户重新登录使其失效。

## 10. 已知限制

1. **CAS 登录无法在 CI 自动完成**：瑞数 + 滑块验证码，无头浏览器被 400 拒绝。
   这是学校侧的防护，不做绕过；需要自动化时用平台纯 HTTP 登录接口（4.3）。
2. 平台纯 HTTP 登录要求「平台本地密码」，不是所有人都有。
3. 打卡时间段 `qdsj` 沿用服务端约定 `21:00-23:30`，如学校调整请改 `SWU_CHECKIN_WINDOW`。
4. 本程序只覆盖「每日签到」这一种表单；表单字段若大改，需要同步更新 `swu_api._submit`。
