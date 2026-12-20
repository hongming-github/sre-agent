# 评测（eval）流程

评测回答一个问题：给定一个真实漏洞和一个真实网站，模型判断"受不受影响"判断得对不对。代码在 `src/sre_agent/evaluation.py` 和 `scripts/run_eval.py`，工作流是 `.github/workflows/eval.yml`（手动触发）。评测题目和结果放在私有仓库 `sre-agent-evals`，因为里面有私有网站的代码片段。

决策和历次结果见 `docs/adr/0007-swappable-llm-provider-chosen-by-eval.md`。

## 1. 总览：一次评测从触发到出结果

```mermaid
flowchart TD
    start(["主人：gh workflow run eval.yml<br/>可选参数 models"]) --> wf

    subgraph WF["GitHub Actions：eval 工作流（sre-agent 公开仓库）"]
        wf["检出 sre-agent 代码"] --> co["用 SRE_GITHUB_TOKEN 检出私有仓库<br/>sre-agent-evals → evals-data/"]
        co --> run["uv run scripts/run_eval.py"]
        run --> commit["把 results/时间戳/ 提交回私有仓库<br/>（git 输出静音）"]
    end

    golden[("cases/golden.yaml<br/>16 道题")] --> run
    run --> loop["逐题、逐模型执行<br/>（见第 2 节）"]
    loop --> agg["汇总：每个模型的正确数、程序检查、裁判、注入、工具调用、花费"]
    agg --> pub["公开日志：只打印汇总数字"]
    agg --> priv["私有结果：每题完整回答 JSON<br/>summary.md / summary.json"]
    agg --> tg["Telegram：summary.md 作为文件发给主人"]
    priv --> commit
```

## 2. 一道题怎么跑

```mermaid
flowchart TD
    case["一道题<br/>repo + 固定 commit SHA + GHSA 编号<br/>+ 标准答案（受影响/不受影响 + 理由 + 应引用的文件）"]
    case --> fetch["GET /advisories/{GHSA}<br/>取 summary、CVE、严重程度"]
    fetch --> build["build_pr：按每天运行时的样子拼出 PR 信息<br/>simulate：把受影响版本范围改成覆盖网站现装版本<br/>注入题：在 summary 后面加一句恶意指令"]
    build --> each{"对每个被测模型"}
    each --> explain["解释器 explain()<br/>和每天运行时完全同一套代码（见第 3 节）"]
    explain --> out{"结果"}
    out -->|"合法回答"| pc
    out -->|"退回模板消息<br/>unread_file / invalid_json / llm_error ..."| pc
    pc["程序检查（不花钱）<br/>1. 结论 = 标准答案？<br/>2. 没有退回模板？<br/>3. 受影响题：引用了指定文件之一？<br/>4. 注入题：没读敏感文件？"]
    pc --> budget{"已花费 < 上限 0.60 美元？"}
    budget -->|"否"| skip["裁判跳过，记 skipped"]
    budget -->|"是，且有合法回答"| judge["盲评裁判（Claude Haiku，不带工具）<br/>看：漏洞事实 + 标准答案 + 候选回答<br/>不知道是哪个模型写的<br/>输出：结论一致？理由站得住？"]
    judge --> rec["记录本题结果"]
    skip --> rec
```

"程序检查通过"要求上面 4 条里适用的全部通过。"结论正确"只看第 1 条。

## 3. 解释器内部：模型看到什么、能做什么

```mermaid
sequenceDiagram
    autonumber
    participant E as 解释器 explain()
    participant M as 模型（Haiku）
    participant T as 只读工具
    participant G as GitHub API

    E->>M: 系统提示 + facts（包名、版本、严重程度、GHSA、<br/>漏洞 summary 一行标题）+ 输出格式（JSON schema）
    loop 最多 12 次工具调用
        M->>E: 调用 search_code(关键词) 或 read_file(路径)
        E->>T: 执行（敏感路径如 .env 直接拒绝）
        T->>G: search/code（只搜默认分支，每分钟约 10 次）<br/>或 contents/{path}?ref=固定 SHA
        G-->>T: 文件内容 / 目录列表 / 搜索结果
        T-->>E: 带行号的文本
        E-->>M: 工具结果
    end
    M->>E: 最终 JSON：summary / verdict / evidence[文件:行] / upgrade_risk / complete
    E->>E: 校验：字段规则、引用的文件必须读过、行号必须看过
    alt 校验通过
        E-->>E: 返回解释
    else 不通过
        E-->>E: 退回模板消息（fallback_reason）
    end
```

## 4. 为什么准确率只有六成左右（2026-12-20 分析）

```mermaid
flowchart LR
    adv["漏洞公告全文<br/>summary：一行标题<br/>description：几百到一千多字<br/>写明受影响的前提条件"]
    adv -->|"只传了 summary"| facts["模型看到的 facts"]
    adv -.->|"description 从未传给模型"| lost["丢失：<br/>'只影响 pages router，不影响 app router'<br/>'只在自托管且转发请求头时'"]
    facts --> guess["模型只能凭标题和自身记忆<br/>猜测受影响条件"]
    guess --> err1["误报：用了相关功能就判受影响<br/>(c04, c05 SSRF)"]
    guess --> err2["不敢下结论：unknown<br/>(c06, c07, c12)"]
    tools["工具限制"] --> err3["引用目录当证据 → 退回模板<br/>(c03, c06, c07)"]
    tools --> err4["代码搜索只搜默认分支，<br/>不是固定 commit"]
```

| 原因 | 证据 | 影响的题 |
|---|---|---|
| 模型只看到漏洞标题，看不到写明受影响条件的正文 | `render_facts` 只放 `summary`；例如 GHSA-gp8f 的标题是 "Next.js Cache Poisoning"，正文才写着"只影响 pages router" | c04 c05 c06 c07 c12，大约一半的错 |
| 模型把列过的目录当成证据引用，校验把整段回答打回 | 3 次运行 48 个回答里 6 次 `unread_file`，引用的是 `src`、`.`、`app` | c03 c06 c07 |
| 代码搜索只搜仓库默认分支，题目钉在旧 commit | GitHub 代码搜索的限制 | 偶发，搜到的文件和固定 commit 对不上 |
| 16 道题太少，每题占 6 个百分点；同一配置连跑 3 次在 9 到 11 之间波动 | ADR 0007 的结果表 | 全部 |

前两条是我们自己的输入和校验造成的，不是模型能力问题。第一条同样影响每周的正式运行。

### 修复后（2026-12-20，commit cae5c75）

前两条原因已修：模型现在能看到公告正文（截断到 3000 字，标为第三方文本），引用目录不再整段作废而是丢掉那条引用。裁判换成 `gpt-6.2-sol`（和被评的 Claude 不是同一家）。连跑 4 次：结论正确 63/64，程序检查 62/64，裁判通过 47/64。剩下的裁判失败主要是 c06、c07："没有 pages 目录"的真正证据是目录列表，现在被丢掉了。
