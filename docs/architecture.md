# 架构

第一阶段：安全 agent。每周两次（周三上午、周日晚上）找出 Dependabot 开的安全更新 PR，用 LLM 解释"这个漏洞对我的网站有没有影响"，发到 Telegram；主人点按钮批准后合并，Vercel 自动部署，下一次运行报告部署结果。

决策记录见 `docs/adr/`，需求见 `docs/prd.md`，任务进度见 `docs/plan.md`，评测流程见 `docs/eval.md`。

## 1. 总览

```mermaid
flowchart LR
    owner(["主人<br/>(Telegram)"])

    subgraph GH["GitHub"]
        sites["网站仓库<br/>xploreurself-home / WhatToEat / Exam-Preparation"]
        dependabot["Dependabot<br/>漏洞提醒 + 安全更新 PR"]
        siteci["网站 CI<br/>build（PR 触发）<br/>smoke（预览部署完成后触发）"]
        subgraph AGENTREPO["sre-agent 仓库（公开）"]
            daily["daily 工作流<br/>周三 10:07、周日 20:07 新加坡时间"]
        end
    end

    subgraph VC["Vercel"]
        siteprev["网站预览 / 正式部署"]
        hook["sre-agent webhook<br/>api/telegram.py"]
    end

    claude["Claude Haiku<br/>(Workload Identity Federation，无 API key)"]
    db[("Supabase Postgres<br/>schema sre")]
    tg["Telegram Bot API<br/>@hm_sre_bot"]

    dependabot -- "开 PR" --> sites
    sites -- "PR" --> siteci
    sites -- "PR / 合并" --> siteprev
    siteprev -- "deployment_status" --> siteci

    daily -- "读 PR、提醒、CI、部署记录" --> GH
    daily -- "解释漏洞（只读工具）" --> claude
    daily -- "记录" --> db
    daily -- "发消息" --> tg
    tg -- "消息 + 按钮" --> owner

    owner -- "点 批准 / 拒绝" --> tg
    tg -- "callback（带暗号）" --> hook
    hook -- "核对 PR 和 CI，合并或关闭" --> sites
    hook -- "写审批记录" --> db
    hook -- "回复结果" --> tg
```

两条主线：

- **每周两次（GitHub Actions）**：收集 → 解释 → 发消息 → 报告上次运行以来合并的部署结果。
- **随时（Vercel）**：主人点按钮 → 层层核对 → 合并或关闭 → 回复。

LLM 只负责解释，不能合并任何东西。合并由 webhook 里的确定性代码做，前提是主人点了批准且所有检查通过（ADR 0003）。

## 2. 定时运行（daily.py，周三 10:07、周日 20:07）

```mermaid
sequenceDiagram
    autonumber
    participant A as GitHub Actions<br/>daily.py
    participant S as Supabase<br/>store.py
    participant G as GitHub API<br/>github.py
    participant L as Claude<br/>explainer.py
    participant T as Telegram<br/>telegram.py

    A->>S: 连接（失败 → 发"今天运行失败"）
    loop 每个 allowlist 仓库
        A->>G: collector：Dependabot PR + 未关闭的漏洞提醒，按包名和版本对上
        A->>S: upsert security_prs
        A->>G: ci：build / smoke 结果
        alt CI 还在跑
            A-->>A: 这次跳过，下次再看
        else should_notify（第一次 / 新提交 / CI 状态变了）
            A->>L: 解释：读代码判断是否受影响
            A-->>A: explain_checks：引用的文件、行号、版本必须真实
            A->>T: formatter 排版，CI 全绿且同一提交才带按钮
            A->>S: 发送成功后才记 notifications、llm_runs
        end
    end
    A->>G: deploy_report：120 小时内合并的 PR，查 Production 部署
    A->>T: 合并后的部署情况
    A->>S: 记 deployments（同一结果不重复报）
    opt 周日晚上那次且这次什么都没发
        A->>T: 心跳
    end
```

任何一步出错（数据库、GitHub、Telegram、部署报告、意外异常）都只发一条"今天运行失败"，Actions 日志只写类别和数量，不写私有仓库内容。

## 3. 解释模块（explainer）

```mermaid
flowchart TB
    facts["结构化事实<br/>包名、版本、GHSA/CVE、受影响范围、依赖类型"]
    prompt["SYSTEM_PROMPT（固定，可缓存）<br/>+ &lt;facts&gt;...&lt;/facts&gt;"]
    loop{"LLM 循环<br/>最多 12 次工具调用<br/>输入最多 60000 tokens"}
    tools["RepoTools（只读，固定在 PR 的提交上）<br/>search_code：去掉跨仓库限定词，只留本仓库的结果，最多 20 条<br/>read_file：先统一路径写法，拒绝 .env、*.pem、*.key、*secret* 等，拒绝符号链接"]
    out["Explanation<br/>结论：受影响 / 不受影响 / 不确定<br/>依据：文件:行号<br/>升级风险"]
    checks["explain_checks<br/>编号只能来自事实<br/>引用的文件必须读过、行号在范围内<br/>没查过代码不能说不受影响"]
    fallback["兜底消息<br/>只列事实，不给结论"]

    facts --> prompt --> loop
    loop -- "调用工具" --> tools -- "结果" --> loop
    loop -- "回答" --> out --> checks
    checks -- "通过" --> ok["发出解释"]
    checks -- "不通过 / 超限 / 出错" --> fallback

    subgraph LLMS["llm.py：可替换的模型（ADR 0007）"]
        anth["llm_anthropic.py<br/>Claude Haiku（默认）"]
        oai["llm_openai.py<br/>gpt-6-luna（只用于评测对比）"]
    end
    loop -.-> LLMS
```

## 4. 按钮审批（webhook）

```mermaid
sequenceDiagram
    autonumber
    participant O as 主人
    participant T as Telegram
    participant W as Vercel<br/>webhook.py
    participant G as GitHub API
    participant S as Supabase

    O->>T: 点"批准合并"
    T->>W: POST，请求头带暗号 X-Telegram-Bot-Api-Secret-Token
    W-->>W: 1. 暗号不对 → 403，到此为止
    W-->>W: 2. guard.check_update：是主人的私聊、主人本人点的、按钮数据合法、仓库在 allowlist
    W->>G: 3. 读 PR 和 CI
    W-->>W: 4. guard.check_pr：PR 开着、作者是 Dependabot、提交没变、没有冲突、CI 全绿（后两条只对批准）
    alt 任何一关没过
        W->>T: 弹出原因，什么都没改
    else 全部通过
        W->>S: 5. 先写 approvals（同一 PR + 提交只能审批一次）
        alt 批准
            W->>G: squash 合并，带上提交 SHA
        else 拒绝
            W->>G: 留评论，关闭 PR
        end
        W->>T: 去掉原消息按钮，回复结果
    end
    W-->>T: 暗号对了之后一律回 200，避免 Telegram 重发
```

## 5. 数据（Supabase，schema `sre`）

```mermaid
erDiagram
    security_prs ||--o{ notifications : "发过的消息"
    security_prs ||--o{ llm_runs : "每次解释"
    security_prs ||--o{ approvals : "主人的决定"
    security_prs ||--o{ deployments : "合并后的部署"

    security_prs {
        text repo
        int pr_number
        text head_sha
        text package
        text from_version
        text to_version
    }
    notifications {
        text head_sha
        text ci_state
        text reason
    }
    llm_runs {
        text model
        int tool_calls
        numeric cost_usd
        bool fallback
    }
    approvals {
        text head_sha
        text action
        text merge_result
    }
    deployments {
        text merge_sha
        text state
    }
```

这里只列主要字段，完整定义在 `migrations/0001_init.sql`。数据库账号 `sre_agent` 只有 SELECT / INSERT / UPDATE，不能删除、不能建表。管理员迁移由主人在本机跑 `scripts/setup_database.py`，GitHub 里不存管理员凭证。

## 6. 代码模块

```mermaid
flowchart TB
    subgraph ENTRY["入口"]
        dailypy["daily.py<br/>定时运行"]
        apipy["api/telegram.py<br/>Vercel 函数"]
        webhookpy["webhook.py<br/>webhook 核心"]
    end
    subgraph DOMAIN["业务"]
        collector["collector.py<br/>PR ↔ 漏洞提醒"]
        ci["ci.py<br/>build / smoke 结果"]
        notify["notify.py<br/>要不要发"]
        explainer["explainer.py"]
        checks["explain_checks.py"]
        formatter["formatter.py<br/>Telegram 排版"]
        deploy["deploy_report.py"]
        guard["guard.py<br/>按钮的所有检查"]
        actions["actions.py<br/>合并 / 关闭 / 回复"]
        callback["callback.py<br/>按钮数据编码"]
    end
    subgraph INFRA["对外接口"]
        github["github.py"]
        telegram["telegram.py"]
        store["store.py"]
        llm["llm.py + 两个适配器"]
        tools["tools.py<br/>只读代码工具"]
        retry["retry.py"]
    end
    base["config.py（config.yaml）· models.py"]

    apipy --> webhookpy --> guard & actions
    dailypy --> collector & ci & notify & explainer & formatter & deploy
    explainer --> llm & tools & checks
    formatter --> callback
    guard --> callback
    collector & ci & deploy & actions & tools --> github
    dailypy & actions --> store
    dailypy & webhookpy & deploy --> telegram
    dailypy --> retry
```

## 7. Telegram 里的几种 ID（为什么 TELEGRAM_CHAT_ID 要填你自己的账号 ID）

Telegram 里每个账号都有一个数字 ID，人和 bot 都有。

```mermaid
flowchart LR
    you["你<br/>账号 ID = 5518…（举例）"]
    bot["SRE Agent bot（@hm_sre_bot）<br/>账号 ID = 9177…<br/>就是 bot token 冒号前那串"]
    chat["你和 bot 的私聊<br/>chat id = 5518…<br/>（私聊的 chat id 就是对方的账号 ID）"]
    group["某个群<br/>chat id = -100…（负数，群自己的编号）"]

    you --- chat --- bot
    bot -. "如果被拉进群" .- group
```

**chat id 是从 bot 这一边看的。** 程序以 bot 的身份发消息、收点击。对 bot 来说：

| bot 在跟谁说话 | chat id 是什么 |
|---|---|
| 你（私聊） | 你的账号 ID |
| 别人（私聊） | 那个人的账号 ID |
| 一个群 | 群的编号，负数 |

你同时和很多 bot 私聊，每个 bot 看到的 chat id 都是同一个数，也就是你的账号 ID。真正会不一样的只有群。bot 自己的账号 ID（9177…）不会是任何一个对话的 chat id，因为 bot 不能和自己聊天。

**你点按钮时，Telegram 送来的数据里有两个数，webhook 都要和 `TELEGRAM_CHAT_ID` 对上：**

```mermaid
flowchart TB
    tap["你点了按钮<br/>Telegram 送来 callback_query"]
    a["message.chat.id<br/>按钮所在的聊天 = 5518…"]
    b["from.id<br/>点按钮的人 = 5518…"]
    env["Vercel 环境变量<br/>TELEGRAM_CHAT_ID"]
    ok["两个都相等 → 是主人在自己的私聊里点的 → 继续检查 PR"]
    deny["任何一个不等 → wrong_chat<br/>当成陌生人，不回复，什么都不做"]

    tap --> a & b
    a & b --> cmp{"都等于<br/>TELEGRAM_CHAT_ID？"}
    env --> cmp
    cmp -- "是" --> ok
    cmp -- "否" --> deny
```

**2026-12-20 实际遇到的情况：**

```mermaid
flowchart LR
    s1["把 SRE Agent 的名片<br/>转发给 IDbot"] --> s2["IDbot 回的是<br/>bot 的账号 ID 9177…"]
    s2 --> s3["填进 Vercel<br/>TELEGRAM_CHAT_ID = 9177…"]
    s3 --> s4["点按钮：5518… ≠ 9177…<br/>wrong_chat，没有任何反应"]
    s4 --> s5["在 IDbot 发 /start 或点 User<br/>拿到自己的 5518…，改正、重新部署"]
    s5 --> s6["按钮正常工作"]
```

GitHub secret 里的 `TELEGRAM_CHAT_ID` 一直是对的。定时运行的消息能发进你的私聊，就说明它是你的账号 ID。出错的只有 Vercel 那份。排查时看 Vercel 日志里的 `webhook: denied wrong_chat`。
