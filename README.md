# BeijiaosuoIPO — 北交所打新日历

自动抓取**北京证券交易所（北交所）**最新新股发行数据，提取申购日与上市日，生成标准 `.ics` 日历文件（含申购、上市、缴款/回款提醒）。通过 GitHub Actions 定时运行、GitHub Pages 托管，供 iPhone 日历和 Google 日历订阅，实现打新日程的自动提醒。

## 项目用途

- 📅 自动生成"北交所打新日历"：每只新股包含**申购**、**上市**事件，以及按交易日计算的 **T 日缴款、T+1 日回款预告、T+2 日回款确认**三条定时提醒（北京时间）
- 🔔 申购事件：**8:30-9:00**，前一晚提醒，备注含发行价、市盈率、估算顶格资金、申购时段说明
- 💳 缴款提醒（T 日 **17:00**）：`明天北交所打新-缴款，注意自动划款路径。`
- 💰 回款预告（T+1 日 **8:30**）：`明天北交所打新回款，普通三方交收需要在9点前完成划款。`
- ✅ 回款确认（T+2 日 **8:30**）：`请查询北交所回款，9点前完成普通三方交收，并确认到账。`
- 📈 上市事件：**9:30-10:00**，当天早上提醒，备注含卖出策略提示
- 🤖 GitHub Actions 定时更新，无需本地服务器常开

> **交易日顺延**：T+1、T+2 取交易所交易日历中 T 之后的第 1、2 个交易日，周五或节假日前打新会自动顺延到下一交易日。若 T+1/T+2 不是自然次日，提醒文案里的"明天"会自动替换为"下一交易日（M月D日）"，避免说错日期。
>
> **提醒方式**：三条提醒是独立的定时日历事件，事件开始时通过 `VALARM` 触发手机日历本地通知；也可同时通过钉钉 Webhook 推送到群（见下文“钉钉 Webhook 通知”）。

## 数据源

- 新股接口：`https://www.bse.cn/newShareController/infoResult.do`（JSONP；北交所官网[公开发行日历](https://www.bse.cn/issue/issue_calendar.html)页面调用的同一接口）
- 交易日历：深交所官网[交易日历](https://www.szse.cn/aboutus/calendar/)的月度接口 `https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month=YYYY-MM`（`jybz=1` 为交易日）。每次运行抓取打新日所在月及后续两个月；接口缺数据时脚本报错退出，不按自然日猜测顺延结果。
- 抓取范围：最新 **10** 只新股（数据按时间升序排列，最新数据在最后一页）
- 字段说明：申购日 `purchaseDate`、上市日 `enterPremiumDate`（北交所对上市日的命名）、发行价 `issuePrice`、市盈率 `peRatio`、初始发行量 `initialIssueAmount`

> 日期字段是北京时间 0 点的毫秒时间戳，脚本按 `Asia/Shanghai` 解析——若按运行机器的本地时区（GitHub Actions 为 UTC）解析，会整体偏成前一天。

> **代码显示**：优先使用 `fxCode`（北交所上市后 `920` 开头的**交易代码**，即实际下单用的代码，如百迈科 `920268`）；仅当 `fxCode` 缺失时才回退到 `stockCode`（新三板原始代码，如 `874640`）。

## 本地运行

```bash
pip install requests icalendar
python bse_ipo_calendar.py
```

运行后会在仓库根目录生成 `bse_ipo_calendar.ics`，并在控制台打印抓到的 10 只新股清单（名称、代码、申购日、上市日）供核对。

## 部署到 GitHub

1. 创建远程仓库并推送：

   ```bash
   git init
   git add .
   git commit -m "init: 北交所打新日历"
   git branch -M main
   git remote add origin https://github.com/IamNewHands/BeijiaosuoIPO.git
   git push -u origin main
   ```

2. GitHub Actions 会按计划自动运行：
   - 定时：由 Cloudflare Worker 的 `cron: '2 0,2,4,6,8,10,12,14 * * *'`（UTC，对应北京时间交易日 08:02-22:02 每 2 小时一次）调用 `workflow_dispatch` 触发；非交易日不触发
   - 手动：在仓库 **Actions → 更新北交所打新日历 → Run workflow** 手动触发
   - 仅当 `bse_ipo_calendar.ics` 有变化时才 commit & push，避免空提交

## 开启 GitHub Pages

1. 进入仓库 **Settings → Pages**
2. **Source** 选择 **Deploy from a branch**
3. **Branch** 选择 `main`，目录选择 `/ (root)`，点击 **Save**
4. 稍等片刻，订阅地址即可访问：

   ```
   https://iamnewhands.github.io/BeijiaosuoIPO/bse_ipo_calendar.ics
   ```

## 订阅日历

### iPhone

**设置 → 日历 → 账户 → 添加账户 → 其他 → 添加已订阅的日历**，粘贴订阅地址：

```
https://iamnewhands.github.io/BeijiaosuoIPO/bse_ipo_calendar.ics
```

> 提醒依赖 iPhone 日历的本地通知：请到 **设置 → 日历 → 账户 → 已订阅的日历** 确认没有开启"移除提醒"，并允许"日历"发送通知。

### Google 日历

**其他日历 → 从网址（From URL）→** 粘贴上述地址。

> ⚠️ Google 日历对订阅链接的刷新较慢（可能数小时到一天），iPhone 日历刷新更及时、体验更好。

## 钉钉 Webhook 通知（可选）

除了手机日历本地提醒，还可以在同样三个时点把提醒推送到**一个或多个**钉钉群自定义机器人。钉钉通知与日历提醒共用同一份交易日排期和文案；每个启用的机器人都能收到完整提醒。

### 1. 在钉钉群添加自定义机器人

对每个要接收提醒的群重复操作：群设置 → 机器人 → 添加机器人 → **自定义（Webhook）**，安全设置建议用**加签**或**自定义关键词**：

- **加签**：复制 `SEC...` 开头的密钥，填到对应机器人的 `secret`。
- **自定义关键词**：例如设为 `打新提醒`，把同一个词填到对应机器人的 `keyword`，脚本会自动把关键词加在发给它的消息开头。
- 不要选 **IP 地址（段）白名单**：GitHub Actions runner 的出口 IP 不固定。

复制每个机器人的 Webhook 地址（含 `access_token`），只填入 GitHub Secrets，不要写进代码、README、提交记录或聊天。

### 2. 在 GitHub 仓库配置多个机器人

进入仓库 **Settings → Secrets and variables → Actions**，在 **Secrets** 新建 `DINGTALK_ROBOTS`，值为 JSON 数组，每个数组元素是一个机器人：

```json
[
  {
    "name": "运营群",
    "webhook": "https://oapi.dingtalk.com/robot/send?access_token=替换为群A机器人的access_token",
    "secret": "SEC替换为群A机器人的加签密钥",
    "keyword": "打新提醒",
    "atMobiles": ["13800000000"],
    "atAll": false
  },
  {
    "name": "备份群",
    "webhook": "https://oapi.dingtalk.com/robot/send?access_token=替换为群B机器人的access_token",
    "secret": "SEC替换为群B机器人的加签密钥",
    "keyword": "打新提醒"
  }
]
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 否 | 日志里的机器人名称，便于区分；不会发送到消息里 |
| `webhook` | 是 | 该机器人的完整 Webhook 地址（含 `access_token`） |
| `secret` | 开启加签时必填 | 该机器人的加签密钥 `SEC...` |
| `keyword` | 否 | 该机器人的自定义关键词；设置后自动作为发给它的消息前缀 |
| `atMobiles` | 否 | 该机器人要 @ 的手机号，字符串数组，例如 `["13800000000"]` |
| `atAll` | 否 | 是否 @所有人，布尔值，默认 `false` |
| `enabled` | 否 | 布尔值，默认 `true`；设为 `false` 可单独停用该机器人 |

- 每个机器人可使用不同的 Webhook、加签密钥、关键词和 @ 设置。
- 设置了 `DINGTALK_ROBOTS` 时，只使用这份多机器人配置，忽略旧的单机器人变量（`DINGTALK_WEBHOOK`、`DINGTALK_SECRET`、`DINGTALK_AT_MOBILES`、`DINGTALK_KEYWORD`、`DINGTALK_AT_ALL`），避免同一机器人重复收到消息。
- 未设置 `DINGTALK_ROBOTS` 时，仍兼容原来的单机器人配置。
- 多机器人 JSON 含 Webhook 和密钥，**必须放 Secrets**。工作流兼容从同名 Variables 回退读取，但 Variables 是明文配置，不会自动脱敏，不建议这样放。脚本在正常日志、报错和 dry-run 中都不会输出任何机器人的 Webhook、签名、密钥或完整手机号。

**单机器人兼容配置（仅未设置 `DINGTALK_ROBOTS` 时生效）**

| 类型 | Name | 必填 | 说明 |
| --- | --- | --- | --- |
| Secret | `DINGTALK_WEBHOOK` | 是 | 单个机器人的 Webhook 完整地址（含 `access_token`） |
| Secret | `DINGTALK_SECRET` | 开启加签时必填 | 单个机器人的加签密钥 `SEC...` |
| Secret | `DINGTALK_AT_MOBILES` | 否 | 要 @ 的手机号，逗号分隔；也建议放 Secret |
| Variable | `DINGTALK_KEYWORD` | 否 | 单个机器人的自定义关键词；设置后自动作为消息前缀 |
| Variable | `DINGTALK_AT_ALL` | 否 | 设为 `true` 时 @所有人，默认 `false` |

**通用开关（Variables）**

| Name | 默认 | 说明 |
| --- | --- | --- |
| `DINGTALK_ENABLED` | 开启 | 设为 `false` / `0` / `off` 可临时关闭全部钉钉通知，多机器人配置也受此开关控制 |

### 3. 发送时点与延迟保护

`notify.yml` 每个交易日按北京时间触发两次；定时由 Cloudflare Worker 的 cron 调用 `workflow_dispatch`（GitHub 自带 `schedule` 已移除，见下一节）。触发时间比提醒时点晚 2 分钟以避开整点高峰，脚本仍按原提醒时点匹配：

| cron（UTC） | 触发时间（北京时间） | 提醒时点 | 发送内容 |
| --- | --- | --- | --- |
| `2 9 * * *` | 17:02 | 17:00 | T 日缴款提醒 |
| `32 0 * * *` | 08:32 | 08:30 | T+1 日回款预告 + T+2 日回款确认（当天到期的都会发） |

- 每次到点提醒会并发发送给所有启用的机器人（最多 8 个并发）。每个机器人用自己的配置生成消息；某个机器人超时、配置无效或被钉钉拒绝时，其他机器人仍会继续收到提醒，工作流最终标记失败。
- 非交易日（周末、法定节假日）Worker 查询深交所交易日历后直接跳过，不触发 Action；手动触发时非交易日也没有到期提醒，不会发送。
- 延迟保护：定时触发晚于计划时点 4 小时内仍按原时点发送，超过 4 小时跳过，避免发出过期提醒。
- 定时任务晚点或漏跑时，可在 Actions → **钉钉打新提醒** → Run workflow 手动选择 `due` 补发当前最近时点的提醒，或用下文的 Cloudflare Worker 手动触发。

### 4. 准点触发（Cloudflare Worker，推荐）

GitHub Actions 的 `schedule` 在整点属于高峰，常被延迟几十分钟，负载高时任务会被直接丢弃：2026-12-29 当天 `notify.yml` 两次定时全部丢失，`update.yml` 的 8 次只剩 1 次。`workflow_dispatch` 不经过调度队列、不会被丢，因此改由 Cloudflare Worker 的 Cron 准点调用 GitHub API 触发。

| 文件 | 说明 |
| --- | --- |
| `worker.js` | Worker 主体：三个 cron 分别触发 `update.yml` 与 `notify.yml`；触发前查询深交所交易日历，非交易日直接跳过；429/5xx 自动重试 3 次；提供 `POST` 手动补发接口（手动触发不受交易日限制） |
| `wrangler.toml` | Cron 与 `GITHUB_REPO` / `GITHUB_REF` 变量 |

| cron（UTC） | 北京时间 | 触发 |
| --- | --- | --- |
| `2 0,2,4,6,8,10,12,14 * * *` | 08:02–22:02 每 2 小时 | `update.yml`（仅交易日） |
| `32 0 * * *` | 08:32 | `notify.yml`（mode=due，仅交易日） |
| `2 9 * * *` | 17:02 | `notify.yml`（mode=due，仅交易日） |

所有触发时间比原计划晚 2 分钟，避开整点/半点调度高峰；交易日历查询失败时按“可能是交易日”处理，照常触发以免漏提醒。

**部署步骤**

1. 创建 GitHub fine-grained PAT（Settings → Developer settings → Personal access tokens → Fine-grained tokens）：只授权 `IamNewHands/BeijiaosuoIPO`，Repository permissions 里把 `Actions` 设为 **Read and write**。
2. 本地安装并登录 Wrangler：

   ```bash
   npm install -g wrangler
   wrangler login
   ```

3. 在仓库根目录写入两个 Secret（值不要写进文件、不要提交）：

   ```bash
   wrangler secret put GITHUB_TOKEN    # 粘贴第 1 步的 PAT
   wrangler secret put MANUAL_TOKEN    # 自己生成一段随机串，用于手动补发
   ```

4. 部署：

   ```bash
   wrangler deploy
   ```

`wrangler.toml` 里的 `GITHUB_REPO`、`GITHUB_REF` 已填好 `IamNewHands/BeijiaosuoIPO` 和 `main`。

**验证**

```bash
# 健康检查：不触发任何工作流，也不返回任何密钥
curl https://beijiaosuo-ipo-cron.<你的子域>.workers.dev/

# 手动补发一条测试消息
curl -X POST https://beijiaosuo-ipo-cron.<你的子域>.workers.dev/ \
  -H "x-manual-token: <MANUAL_TOKEN>" \
  -H "content-type: application/json" \
  -d '{"workflow":"notify.yml","mode":"test"}'
```

返回 `202` 且 `ok: true` 表示 GitHub 已接受触发；随后在 Actions 里能看到一条 `workflow_dispatch` 运行记录。

**`notify.yml` 与 `update.yml` 里的 GitHub `schedule` 已移除**（只保留 `workflow_dispatch`），否则同一时点会被 Worker 和 GitHub 各触发一次，群里收到重复提醒。

**安全**：`GITHUB_TOKEN` 只授权单仓库的 Actions 写权限，泄露后吊销即可；`MANUAL_TOKEN` 未配置时所有 `POST` 一律 `401`；Worker 日志只输出 workflow 名、尝试次数和 HTTP 状态，不输出 token。

### 5. 手动测试

Actions → **钉钉打新提醒** → **Run workflow**，选择模式：

- `test`：向每个启用的机器人各发一条测试消息，验证各自的 Webhook、加签和关键词配置。
- `dry-run`：只抓取数据并在日志打印应发提醒；按各机器人的关键词/@配置预览（相同内容合并显示，手机号打码），不调用 Webhook，不需要配置密钥。
- `due`：按当前北京时间最近时点（08:30 或 17:00）发送正式提醒到所有启用的机器人。

消息示例（设置了关键词 `打新提醒` 时）：

```
【打新提醒】
北交所打新提醒（2026-12-29 17:00）

九目化学(920313)
明天北交所打新-缴款，注意自动划款路径。
```

## 可调参数

脚本顶部 `bse_ipo_calendar.py` 中可调整：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `LATEST_COUNT` | `10` | 抓取最新新股数量 |
| `PAGE_SIZE` | `20` | 接口每页条数 |
| `TIMEOUT` | `15` | 网络请求超时（秒） |
| `OUTPUT_FILE` | `bse_ipo_calendar.ics` | 输出文件名 |
| `CALENDAR_NAME` | `北交所打新日历` | 日历显示名称 |
| `TIMEZONE` | `Asia/Shanghai` | 日历时区 |
| `PURCHASE_START` / `PURCHASE_END` | `8:30` / `9:00` | 申购事件显示时段 |
| `LISTING_START` / `LISTING_END` | `9:30` / `10:00` | 上市事件显示时段 |
| `PAYMENT_REMINDER_TIME` / `REFUND_EVE_REMINDER_TIME` / `REFUND_DAY_REMINDER_TIME` | `17:00` / `8:30` / `8:30` | T 日缴款、T+1 日回款预告、T+2 日回款确认的提醒时间 |
| `CAP_RATIO` | `0.05` | 顶格资金估算系数（初始发行量的 5%） |

## 交付物

| 文件 | 说明 |
| --- | --- |
| `bse_ipo_calendar.py` | 主脚本：抓取新股与交易日历，生成 ICS |
| `dingtalk_notify.py` | 钉钉 Webhook 通知脚本（多机器人并发广播、加签、关键词、@、脱敏日志） |
| `.github/workflows/update.yml` | 日历定时更新任务 |
| `.github/workflows/notify.yml` | 钉钉提醒任务（由 Worker 触发，也可手动） |
| `worker.js` | Cloudflare Worker：准点调用 GitHub workflow_dispatch |
| `wrangler.toml` | Worker 的 cron 与变量配置 |
| `README.md` | 部署与订阅说明 |
| `doc/requirement.md` | 需求文档 |
| `.gitignore` | 忽略 `__pycache__` 等 |
