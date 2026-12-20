# 西南大学自动打卡（稳定版）

面向 **GitHub Actions 无人值守** 的西南大学办事大厅自动打卡程序。
纯 HTTP 打卡（不依赖浏览器），登录用「真实浏览器 + requests 混合」的方式自动完成，
一次运行通常 **5~15 秒**（首次登录会多花几秒启动 Chromium）。

> 本项目只用于个人学习与自动化练习。请遵守学校相关规定，打卡结果以学校系统为准。

---

## 1. 为什么这样设计

原方案（DrissionPage + Chrome 模拟登录）在 GitHub Actions 上不稳，根因不在代码，而在登录链路。2026-12 实测结论：

| 实测 | 结论 |
|------|------|
| 统一认证入口已 302 到 `uaaap.swu.edu.cn` | 旧代码里 `idm.swu.edu.cn` 的选择器失效 |
| 登录页有**瑞数动态防护**（`$_ts`） | 带 `--enable-automation` 的浏览器会被直接 **HTTP 400**；去掉后页面能正常打开 |
| 浏览器里提交 `/am/UI/Login` 表单 | 被瑞数拦截，返回 **400 空页** |
| 用浏览器拿到的 Cookie + 当次 DES 密钥 `#random`，改用 `requests` 提交同一份表单 | ✅ **302 登录成功**，能一路拿到门户 token |
| 打卡 API | 只需要请求头 `fighter-auth-token`，与登录完全解耦 |
| 门户另有纯 HTTP 登录：`POST /fighter-middle/api/login`（RSA + 图形码） | 可用但要求"平台本地密码"，不是人人有 |

于是登录做成**混合模式**：浏览器只负责打开登录页、取 `#random`/验证码/Cookie，真正的登录 POST 和 CAS 回调链交给 `requests`。打卡永远走纯 HTTP。

```
   ┌─ token 优先级 ─────────────────────────────┐
   │ 1 SWU_TOKEN（Secret，最快）                 │
   │ 2 .swu_token（本地缓存）                    │
   │ 3 统一认证自动登录（学号+密码，浏览器混合）   │
   │ 4 平台本地密码登录（可选，纯 HTTP）          │
   └───────────────┬────────────────────────────┘
                   │ HEAD fighter-auth-token
        ┌──────────▼───────────┐
        │ 查任务→幂等→提交→回查 │
        └──────────┬───────────┘
                   │
    退出码 / Step Summary / 自动回写 Secret
```

---

## 2. 文件说明

| 文件 | 作用 |
|------|------|
| `main.py` | 入口：配置、签到窗口、日志、退出码、Actions Summary |
| `swu_api.py` | 核心客户端：重试、时区、幂等打卡、提交后回查 |
| `swu_login.py` | token 获取：校验、统一认证自动登录、平台密码登录、Secret 回写 |
| `swu_des.py` | 登录页 `strEnc` 的 DES 实现（加密学号/密码） |
| `tools/local_login.py` | 本地拿 token（自动或人工），可顺手写回 Secret |
| `tests/` | 50 个离线单测（API / 登录 / DES / 入口），不联网 |
| `requirements.txt` | 运行依赖（requests + tzdata） |
| `requirements-login.txt` | 自动登录依赖（playwright / ddddocr / pycryptodome） |
| `requirements-tools.txt` | 本地工具依赖（playwright / PyNaCl） |
| `.github/workflows/checkin.yml` | 定时 + 手动触发 |

> `legacy/` 是历史尝试（浏览器登录、备用方案），仅作参考，**不参与运行**。

---

## 3. 快速开始

### 3.1 准备仓库

把本目录推到自己的 GitHub 仓库（Public 即可，Actions 免费）。

### 3.2 配置 Secrets

`Settings → Secrets and variables → Actions → New repository secret`：

| Name | 必填 | 说明 |
|------|------|------|
| `SWU_USERNAME` | 推荐 | 学号 |
| `SWU_PASSWORD` | 推荐 | **统一认证（CAS）密码**，用于自动登录换 token |
| `SWU_TOKEN` | 可选 | 已有的 `access_token`，配了就优先用，省掉登录 |
| `GH_PAT` | 可选 | 自动把新 token 写回 `SWU_TOKEN`，需要 `repo` 权限 |
| `SWU_PLATFORM_PASSWORD` | 可选 | 门户本地密码（不是 CAS 密码），仅作备用登录 |

> 最少只需 `SWU_USERNAME` + `SWU_PASSWORD` 就能全自动跑；
> 加 `GH_PAT` 后第一次登录拿到的 token 会写回 Secret，后续运行更快也更稳。

可选 variables（`Settings → Secrets and variables → Actions → Variables`）：

| Name | 默认 | 说明 |
|------|------|------|
| `SWU_CHECKIN_WINDOW` | `21:00-23:30` | 服务端要求的签到时间段 `开始-结束` |
| `SWU_STRICT_WINDOW` | `0` | `1` 时窗口外直接跳过；默认只告警仍提交（防定时延迟漏打） |

### 3.3 先手动跑一次

`Actions → SWU 自动打卡 → Run workflow`，日志应出现：

```
统一认证自动登录成功
token 来源：统一认证自动登录，值：xxxx...xxxx
当前用户：2024xxxx
✅ [success] 打卡成功（已回查确认：已签到）
```

看到 `[already] 今日已签到` 同样算成功（流程幂等）。

---

## 4. token 与登录

### 4.1 全自动（推荐）

配好 `SWU_USERNAME` + `SWU_PASSWORD` 即可，程序每次先试 token，失效就自动走下面这条策略链（**前面的失败才降级到后面**）：

1. **真实 Chrome（DrissionPage）直开 idm 登录页**（默认首选）：用系统里的
   google-chrome 打开 `https://idm.swu.edu.cn/am/UI/Login?goto=...`，
   在页面里填表、由页面自己的 JS 提交登录，成功后读前端写入的
   `access_token`。这样既跳过了"点统一认证触发 uaaap 重载"这一步
   （现在常被瑞数拦成 400），也不会像 Playwright 自带 Chromium 那样
   因 UA/版本指纹不一致被识别成自动化。
2. **Playwright 同路径**：找不到 Chrome 或第 1 步失败时，用 Playwright
   打开同一个 idm 登录页，同样在浏览器内提交；UA 由引擎真实版本推导
   （`HeadlessChrome` → `Chrome`），并让 JS 与请求头保持一致。
3. **点「统一认证登录」**：原路径，等瑞数脚本就绪后点击；
4. **直连 idm 授权地址 + requests 提交**：最后的兜底（历史方案）。

前两步都是"浏览器内提交"，每次重试都会重新生成一次 uaaap 会话
（登录跳转地址是一次性的，复用同一 URL 会被判异常返回空白页）。
验证码识别错只换验证码重试，服务端明确提示密码错误则立即停止，
避免累计错误次数。
浏览器侧会用系统解析到的 IP 固定 `--host-resolver-rules`，规避 Runner 上
Chromium 偶发的 `ERR_NAME_NOT_RESOLVED`。

### 4.2 用已有 token（最省资源）

浏览器 F12 → Console：

```js
localStorage.getItem("access_token")
```

填进 Secret `SWU_TOKEN`。之后每次运行只发 3 个 HTTP 请求。

> ⚠️ 这个 token **只有几小时寿命**，跨天基本一定失效。
> 因此程序每次运行都会先校验，失效就自动重新登录；`SWU_TOKEN` 只是"手头刚好有新鲜 token"时的加速项，
> 不配也能全自动跑。

### 4.2.1 同一晚多次触发如何少登录

工作流会用 `actions/cache` 缓存 `.swu_token`：

- 21:08 第一次触发：登录一次，token 写进 `.swu_token` 并随缓存保存；
- 22:10 / 22:40 再触发：从缓存恢复同一个 token 直接复用（几小时内仍有效），**不再开浏览器**；
- 跨天缓存里的 token 已过期 → 校验失败 → 自动重新登录，无感。

### 4.3 本地工具

```bash
pip install -r requirements-tools.txt
python -m playwright install chromium

# 自动登录（读环境变量 SWU_USERNAME / SWU_PASSWORD）
python tools/local_login.py --auto

# 人工登录（弹真实浏览器，自己过验证码），并写回 Secret
python tools/local_login.py --update-secret --repo 用户名/仓库名 --pat ghp_xxx

# 只测当前缓存 token 是否有效
python tools/local_login.py --check
```

---

## 5. 定时策略（很重要）

GitHub 自带的 `schedule` 有两个坑：**按 UTC 计算**、**高峰期延迟 10~40 分钟**，
仓库 60 天无提交还会被暂停。所以本项目**以 cron-job.org 外部触发为主**，
仓库里只留一个兜底 schedule：

| 触发源 | 时间（北京） | 作用 |
|--------|--------------|------|
| cron-job.org 任务 1 | 21:08 | 主触发 |
| cron-job.org 任务 2 | 22:10 | 备份触发（脚本幂等，已签到会直接返回） |
| GitHub `schedule` | 22:40（UTC 14:40） | 兜底，防外部触发偶发失效 |

cron-job.org 上的任务配置（`console.cron-job.org/jobs → CREATE CRONJOB`）：

```
URL:      https://api.github.com/repos/<用户名>/<仓库>/actions/workflows/checkin.yml/dispatches
Method:   POST
Headers:  Authorization: token <GH_PAT>
          Accept: application/vnd.github+json
          Content-Type: application/json
Body:     {"ref":"main"}
Schedule: 8 21 * * *    # 任务1：每天 21:08（时区选 Asia/Shanghai）
          10 22 * * *   # 任务2：每天 22:10
```

返回 **204** 即触发成功（cron-job.org 的 "Successful" 只代表触发成功；
实际打卡结果要看 Actions 运行记录里的 `RESULT=` 或 Step Summary）。

> 注意：PAT 需要 `repo` 权限（fine-grained 则给目标仓库的 `Actions: Read and write`）。
> 不要把 PAT 写进仓库，只放在 cron-job.org 的 Headers 里。

工作流本身也做了适配：`schedule` 只剩一个兜底时间；Step Summary 会记录
本次是 `workflow_dispatch` 还是 `schedule` 触发，便于排查。

---

## 6. 配置项

| 参数 | 说明 |
|------|------|
| `--token` | 直接指定 token |
| `--check-only` | 只校验 token + 查今日任务，不提交 |
| `--dry-run` | 走完整流程但不提交 |
| `--no-verify` | 提交后不回查状态 |
| `--no-browser-login` | 禁用统一认证自动登录 |
| `--no-platform-login` | 禁用平台密码登录 |
| `--strict-window` | 窗口外跳过 |
| `--json` | 机器可读输出 |
| `-v` | 调试日志 |

环境变量：`SWU_TOKEN` / `SWU_USERNAME` / `SWU_PASSWORD` / `SWU_PLATFORM_PASSWORD` /
`SWU_CHECKIN_WINDOW` / `SWU_STRICT_WINDOW` / `SWU_AUTO_LOGIN=0` /
`SWU_TZ` / `SWU_TOKEN_FILE` / `GH_PAT` / `GH_REPO` / `SWU_SYNC_SECRET=0`。

---

## 6.1 运行结果（7 类）

程序结束时会打印三行机器可读结果，方便 QQ/邮件等外部通知解析：

```
RESULT=打卡成功
RESULT_KEY=checkin_success
EXIT_CODE=0
```

| 分类 | RESULT_KEY | 退出码 | 说明 |
|------|------------|--------|------|
| ✅ 打卡成功 | `checkin_success` | 0 | 提交成功（并回查确认已签到） |
| ✅ 今日已签到 | `already_checked` | 0 | 幂等短路，未重复提交 |
| ℹ️ 无打卡任务 | `no_task` | 0 | 今天没有下发任务 |
| ❌ 登录失败 | `login_failed` | 20 | 统一认证登录被拒（密码错/验证码多次失败） |
| ❌ token获取失败 | `token_fetch_failed` | 21 | 缺 token 且无法自动登录（缺配置/依赖/网络） |
| ❌ token无效 | `token_invalid` | 22 | token 过期或被踢下线 |
| ❌ 打卡失败 | `checkin_failed` | 30 | 提交接口报错、回查不符或接口异常 |

只有 4 个失败类会返回非 0 退出码，所以 Actions 不会因为"今天已签到/无任务"而报红。
另有 3 个辅助状态（`dry_run` 演练、`skipped` 窗口外跳过、`checked_only` 状态检查），
仅在使用 `--dry-run` / `--strict-window` / `--check-only` 时出现，退出码均为 0。

`--json` 输出中也包含同样的 `result` / `result_key` / `exit_code` 字段。

---

## 7. 排障

| 现象 | 原因 / 处理 |
|------|------------|
| `统一认证自动登录失败：验证码…` | OCR 没识别对，程序会自动换图重试；可调大重试或直接配 `SWU_TOKEN` |
| `统一认证登录失败：密码错误` | `SWU_PASSWORD` 不对；**不要反复重试**，以免账号锁定 |
| `打开登录页失败 / 400` | 浏览器参数被改；确认使用 `swu_login.BROWSER_ARGS`（含 `--disable-blink-features=AutomationControlled`） |
| 连续多次 `登录接口返回 HTTP 400` | 瑞数对**短时间高频登录**会限流（本机调试常见）；等 10 分钟以上，或改用 `SWU_TOKEN`。CI 每次是新 IP，一般不受影响 |
| `token 已失效` + 退出码 2 | 本地跑 `tools/local_login.py --auto` 刷新，或检查 Secrets |
| `接口返回了非 JSON 内容` | 网关返回 HTML（WAF/维护页），看日志片段 |
| `HTTP 500` 重试后失败 | 学校服务端抖动，等下次定时或手动重跑 |
| `提交成功，但回查仍显示未签到` | 服务端异步落库；到门户确认一次 |
| 定时没跑 | schedule 会被暂停/延迟，按第 5 节配外部定时器 |

---

## 8. 测试

```bash
python -m unittest discover -s tests -v
```

覆盖：签到窗口解析、时区、幂等短路、请求体形状（`isSubmitProcess=false` 小写）、
401 失效、5xx 重试、非 JSON 响应、回查逻辑、DES 向量、CAS 票据解析、token 解析优先级。

---

## 9. 安全

- 仓库里不写任何 token / 密码，全部走 Secrets；
- 日志只打印 `mask_token()` 后的值；
- 本地缓存 `.swu_token`、浏览器 profile 已加入 `.gitignore`；
- **`tests/test_no_secrets.py` 会扫描全仓库**，命中"15 位数字（学号）/ 硬编码密码 / 硬编码 token /
  硬编码 Authorization"就直接让测试失败（合成测试数据须以 `fake-` 开头）；
- 若曾把 token 写进代码，请重新登录使其失效。

## 10. 已知限制

1. 自动登录依赖学校登录页结构（`#random` / `#kaptchaImage` / `goto`）与瑞数策略；
   页面大改时需要同步更新 `swu_login._open_login_page`。有 `SWU_TOKEN` 时完全不受影响。
2. 验证码靠 OCR，理论上会有识别失败；程序会重试，配合 `GH_PAT` 回写 token 后就不再频繁登录。
3. `qdsj` 沿用服务端约定 `21:00-23:30`，学校调整请改 `SWU_CHECKIN_WINDOW`。
4. 本程序只覆盖「每日签到」这一种表单；表单字段大改需同步 `swu_api._submit`。
