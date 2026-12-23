# ruff: noqa: RUF001  (expected texts are Chinese; full-width punctuation is intended)
import json
import os
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest

from sre_agent.actions import Outcome
from sre_agent.callback import decode_callback
from sre_agent.explainer import ExplainResult
from sre_agent.formatter import (
    DeployItem,
    TelegramMessage,
    format_daily_failed,
    format_denied,
    format_deploy_report,
    format_heartbeat,
    format_outcome,
    format_security_pr,
)
from sre_agent.guard import Denied
from sre_agent.models import Advisory, CiStatus, Evidence, Explanation, LLMRun, SecurityPR

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"
SNAPSHOTS = Path(__file__).parent / "snapshots" / "telegram"
ALLOWED_TAGS = {"b", "i", "code", "pre", "a"}
BAD_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|#x27);)")


def _advisory(**kw: object) -> Advisory:
    base: dict[str, object] = {
        "ghsa_id": "GHSA-f82v-jwr5-mffw",
        "cve_ids": ("CVE-2025-29927",),
        "severity": "critical",
        "summary": "Authorization bypass in Next.js middleware",
        "vulnerable_range": ">= 15.0.0, < 15.2.3",
        "patched_version": "15.2.3",
        "scope": "runtime",
        "relationship": "direct",
    }
    return Advisory.model_validate(base | kw)


def _pr(**kw: object) -> SecurityPR:
    base: dict[str, object] = {
        "repo": "zhm/whattoeat",
        "pr_number": 42,
        "head_sha": SHA,
        "package": "next",
        "ecosystem": "npm",
        "from_version": "15.2.1",
        "to_version": "15.2.3",
        "pr_opened_at": datetime(2026, 12, 18, tzinfo=UTC),
        "advisories": (_advisory(),),
    }
    return SecurityPR.model_validate(base | kw)


def _ci(**kw: object) -> CiStatus:
    base: dict[str, object] = {
        "head_sha": SHA,
        "state": "green",
        "build": "success",
        "smoke": "success",
        "preview_url": "https://whattoeat-git-dependabot-next.vercel.app",
    }
    return CiStatus.model_validate(base | kw)


def _run() -> LLMRun:
    return LLMRun(purpose="explain", security_pr_id=1, provider="p", model="m", complete=True)


def _result(**kw: object) -> ExplainResult:
    explanation = Explanation(
        summary="这个仓库的 proxy.ts 用 middleware 做登录校验，正好是漏洞影响的功能。",
        verdict="exposed",
        evidence=(
            Evidence(path="src/proxy.ts", line=12, note="用 middleware 拦截未登录请求"),
            Evidence(path="src/middleware/auth.ts", line=30),
        ),
        upgrade_risk="low",
        complete=True,
    )
    base: dict[str, object] = {
        "explanation": explanation,
        "fallback": False,
        "fallback_reason": None,
        "run": _run(),
    }
    return ExplainResult.model_validate(base | kw)


def _fallback(reason: str | None = "tool_limit exceeded after 8 calls") -> ExplainResult:
    return ExplainResult(explanation=None, fallback=True, fallback_reason=reason, run=_run())


def _render(msg: TelegramMessage) -> str:
    markup = (
        json.dumps(msg.reply_markup, ensure_ascii=False, indent=2) if msg.reply_markup else "无按钮"
    )
    return f"{msg.text}\n-----\n{markup}\n"


def assert_snapshot(name: str, msg: TelegramMessage) -> None:
    path = SNAPSHOTS / f"{name}.txt"
    actual = _render(msg)
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == actual


class _Checker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        assert tag in ALLOWED_TAGS, f"tag {tag} not allowed"
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.stack and self.stack.pop() == tag, f"unbalanced </{tag}>"


def assert_valid(msg: TelegramMessage) -> None:
    text = msg.text
    assert len(text) <= 4096
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert not BAD_AMP.search(text)
    checker = _Checker()
    checker.feed(text)
    checker.close()
    assert checker.stack == []
    assert "!" not in text and "！" not in text


# ---- snapshots -----------------------------------------------------------------


def test_green_with_buttons() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result())
    assert_snapshot("green", msg)
    assert_valid(msg)


def test_red_with_error_lines() -> None:
    ci = _ci(
        state="red",
        smoke="failure",
        failing_step="Run smoke tests",
        error_lines=("Error: expected 200, got 500", "at GET /api/login (smoke.mjs:14)"),
    )
    msg = format_security_pr(_pr(), 1, ci, _result())
    assert_snapshot("red", msg)
    assert msg.reply_markup is None
    assert_valid(msg)


def test_incomplete_explanation() -> None:
    explanation = Explanation(
        summary="只看了一部分文件，没有发现使用这个功能的代码。",
        verdict="unknown",
        upgrade_risk="unknown",
        complete=False,
    )
    msg = format_security_pr(_pr(), 1, _ci(), _result(explanation=explanation))
    assert_snapshot("incomplete", msg)
    assert "检查没做完（达到调用上限），结论仅供参考" in msg.text
    assert_valid(msg)


def test_fallback() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _fallback())
    assert_snapshot("fallback", msg)
    assert "没有自动解释（tool_limit），以上是原始信息" in msg.text
    assert_valid(msg)


def test_no_result_is_fallback() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), None)
    assert "没有自动解释" in msg.text
    assert_valid(msg)


def test_conflict_has_no_buttons_and_a_plain_line() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result(), mergeable=False)
    assert_snapshot("conflict", msg)
    assert msg.reply_markup is None
    assert "合并：有冲突，等 Dependabot 自动更新后会收到新通知" in msg.text
    assert_valid(msg)


@pytest.mark.parametrize("mergeable", [True, None])
def test_mergeable_or_unknown_is_unchanged(mergeable: bool | None) -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result(), mergeable=mergeable)
    assert msg == format_security_pr(_pr(), 1, _ci(), _result())
    assert msg.reply_markup is not None and "冲突" not in msg.text


def test_pending_has_no_buttons() -> None:
    ci = _ci(state="pending", smoke=None, preview_url=None)
    msg = format_security_pr(_pr(), 1, ci, _result())
    assert_snapshot("pending", msg)
    assert msg.reply_markup is None
    assert "进行中" in msg.text
    assert_valid(msg)


def test_missing_smoke_has_no_buttons() -> None:
    msg = format_security_pr(_pr(), 1, _ci(state="missing_smoke", smoke=None), _result())
    assert msg.reply_markup is None
    assert "缺失" in msg.text
    assert_valid(msg)


def test_ci_for_other_sha_has_no_buttons() -> None:
    msg = format_security_pr(_pr(), 1, _ci(head_sha=OTHER_SHA), _result())
    assert msg.reply_markup is None
    assert_valid(msg)


# ---- buttons -------------------------------------------------------------------


def test_buttons_use_callback_format() -> None:
    msg = format_security_pr(_pr(), 3, _ci(), _result())
    assert msg.reply_markup is not None
    (row,) = msg.reply_markup["inline_keyboard"]
    assert [b["text"] for b in row] == ["批准合并", "拒绝"]
    approve = decode_callback(row[0]["callback_data"])
    reject = decode_callback(row[1]["callback_data"])
    assert approve is not None and approve.action == "a"
    assert reject is not None and reject.action == "r"
    for cb in (approve, reject):
        assert (cb.repo_index, cb.pr_number, cb.sha) == (3, 42, SHA)


def test_callback_data_under_64_bytes_for_largest_values() -> None:
    pr = _pr(pr_number=9_999_999)
    msg = format_security_pr(pr, 99, _ci(), _result())
    assert msg.reply_markup is not None
    for button in msg.reply_markup["inline_keyboard"][0]:
        assert len(button["callback_data"].encode()) < 64


def test_payload() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result())
    payload = msg.payload()
    assert payload["text"] == msg.text
    assert payload["parse_mode"] == "HTML"
    assert payload["disable_web_page_preview"] is True
    assert payload["reply_markup"] == msg.reply_markup
    no_buttons = format_security_pr(_pr(), 1, _ci(state="pending"), None).payload()
    assert "reply_markup" not in no_buttons


# ---- links ---------------------------------------------------------------------


def test_evidence_links_use_head_sha() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result())
    links = re.findall(r'href="(https://github\.com/zhm/whattoeat/blob/[^"]+)"', msg.text)
    assert links == [
        f"https://github.com/zhm/whattoeat/blob/{SHA}/src/proxy.ts#L12",
        f"https://github.com/zhm/whattoeat/blob/{SHA}/src/middleware/auth.ts#L30",
    ]


def test_pr_and_advisory_links() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result())
    assert 'href="https://github.com/zhm/whattoeat/pull/42"' in msg.text
    assert 'href="https://github.com/advisories/GHSA-f82v-jwr5-mffw"' in msg.text
    assert 'href="https://whattoeat-git-dependabot-next.vercel.app"' in msg.text


# ---- escaping ------------------------------------------------------------------


def test_html_injection_is_escaped() -> None:
    evil = "<script>alert(1)</script> & </pre><b>"
    pr = _pr(
        package="pkg<x>",
        advisories=(
            _advisory(
                summary=evil,
                vulnerable_range="< 1 & > 2",
                patched_version="</code>",
                cve_ids=("<i>",),
            ),
        ),
    )
    ci = _ci(state="red", failing_step=evil, error_lines=(evil, "a</pre>b"))
    explanation = Explanation(
        summary=evil,
        verdict="exposed",
        evidence=(Evidence(path='a"<b>&.ts', line=3, note=evil),),
        upgrade_risk="low",
        complete=True,
    )
    msg = format_security_pr(pr, 1, ci, _result(explanation=explanation))
    assert "<script>" not in msg.text
    assert "&lt;script&gt;" in msg.text
    assert_valid(msg)


# ---- length --------------------------------------------------------------------


def test_very_long_inputs_stay_within_limit() -> None:
    long = "长&<" * 3000
    pr = _pr(
        advisories=tuple(
            _advisory(ghsa_id=f"GHSA-aaaa-bbbb-{i:04d}", summary=long, vulnerable_range=long)
            for i in range(30)
        ),
    )
    ci = _ci(
        state="red",
        failing_step=long,
        error_lines=tuple(long for _ in range(50)),
    )
    explanation = Explanation(
        summary=long,
        verdict="exposed",
        evidence=tuple(Evidence(path=f"{long}/{i}.ts", line=i + 1, note=long) for i in range(40)),
        upgrade_risk="high",
        complete=False,
    )
    msg = format_security_pr(pr, 1, ci, _result(explanation=explanation))
    assert_valid(msg)
    assert "…" in msg.text


def test_long_error_lines_shrink_before_explanation() -> None:
    ci = _ci(state="red", failing_step="build", error_lines=tuple("x" * 400 for _ in range(30)))
    msg = format_security_pr(_pr(), 1, ci, _result())
    assert_valid(msg)
    assert "proxy.ts" in msg.text
    assert "这个仓库的 proxy.ts 用 middleware 做登录校验" in msg.text


def test_advisory_summary_is_not_shown() -> None:
    msg = format_security_pr(_pr(), 1, _ci(), _result())
    assert "Authorization bypass in Next.js middleware" not in msg.text


# ---- other helpers -------------------------------------------------------------


def test_format_outcome_keeps_original_and_adds_line() -> None:
    original = format_security_pr(_pr(), 1, _ci(), _result()).text
    text = format_outcome(original, Outcome(kind="merged", message="已合并 ✅ abc1234"))
    assert text.startswith(original)
    assert text.endswith("已合并 ✅ abc1234")
    assert len(text) <= 4096


def test_format_outcome_escapes_message() -> None:
    text = format_outcome("原文", Outcome(kind="failed", message="a<b>&c"))
    assert text.endswith("a&lt;b&gt;&amp;c")


def test_format_outcome_too_long_keeps_only_outcome() -> None:
    text = format_outcome("x" * 4090, Outcome(kind="rejected", message="已拒绝并关闭"))
    assert text == "结果：已拒绝并关闭"


def test_format_denied() -> None:
    assert format_denied(Denied(reason="sha_mismatch", detail="<x>")) == (
        "PR 在消息发出后有了新提交，请等新的通知再操作，什么都没改。"
    )


def test_daily_failed_and_heartbeat() -> None:
    assert "collect" in format_daily_failed("collect")
    assert "&lt;" in format_daily_failed("<b>")
    assert "3" in format_heartbeat(3)
    assert "\n" not in format_heartbeat(0)
    assert "!" not in format_heartbeat(0) + format_daily_failed("x")


def test_daily_failed_names_each_repo_with_status_and_hint() -> None:
    text = format_daily_failed("github", [("o/site-a", 404), ("o/<b>", 0)], 2)
    lines = text.split("\n")
    assert lines[1] == "- o/site-a：HTTP 404，PAT 看不到这个仓库，检查 Repository access"
    assert lines[2] == "- o/&lt;b&gt;：没有响应，网络超时或连接失败"
    assert lines[3] == "其他 2 个仓库已检查完。"


@pytest.mark.parametrize(
    ("status", "hint"),
    [(401, "失效或过期"), (403, "权限不够或被限流"), (429, "限流"), (503, "GitHub 服务器出错")],
)
def test_daily_failed_hint_by_status(status: int, hint: str) -> None:
    text = format_daily_failed("github", [("o/a", status)], 0)
    assert f"HTTP {status}" in text and hint in text
    assert "其他" not in text


def test_daily_failed_unknown_status_has_no_hint() -> None:
    assert "- o/a：HTTP 418\n" in format_daily_failed("github", [("o/a", 418)], 1)


@pytest.mark.parametrize("severity", ["low", "medium", "high", "critical"])
def test_severity_marker_in_title_line(severity: str) -> None:
    pr = _pr(advisories=(_advisory(severity=severity),))
    first = format_security_pr(pr, 1, _ci(), None).text.splitlines()[0]
    assert "next" in first and "15.2.1 → 15.2.3" in first


# ---- deploy report ---------------------------------------------------------------


def _deploys() -> list[DeployItem]:
    return [
        DeployItem(
            repo="hongming-github/WhatToEat",
            pr_number=7,
            package="next",
            to_version="16.5.2",
            state="success",
            url="https://whattoeat.vercel.app",
        ),
        DeployItem(
            repo="hongming-github/xploreurself-home",
            pr_number=3,
            package="@next/env",
            to_version=None,
            state="failed",
            url="https://vercel.com/o/p/dep_1?a=1&b=2",
        ),
        DeployItem(
            repo="hongming-github/Exam-Preparation",
            pr_number=9,
            package="postcss",
            to_version="8.5.10",
            state="building",
            url=None,
        ),
    ]


def test_deploy_report_snapshot() -> None:
    assert_snapshot("deploy", TelegramMessage(text=format_deploy_report(_deploys())))


def test_deploy_report_is_valid_and_escaped() -> None:
    items = [
        DeployItem(
            repo="o/r<b>",
            pr_number=1,
            package="<script>&",
            to_version='1.0"',
            state="success",
            url='https://x.test/?a=1&b="2"',
        ),
        DeployItem(
            repo="o/r",
            pr_number=2,
            package="p",
            to_version="1",
            state="success",
            url="javascript:alert(1)",
        ),
    ]
    text = format_deploy_report(items)
    assert_valid(TelegramMessage(text=text))
    assert "<script>" not in text
    assert "javascript:" not in text
    assert "&amp;" in text


def test_deploy_report_caps_long_lists_under_limit() -> None:
    items = [
        DeployItem(
            repo="hongming-github/" + "r" * 80,
            pr_number=i + 1,
            package="p" * 100,
            to_version="1.2.3",
            state="building",
            url="https://x.test/" + "a" * 200,
        )
        for i in range(100)
    ]
    text = format_deploy_report(items)
    assert_valid(TelegramMessage(text=text))
    assert "另有" in text
