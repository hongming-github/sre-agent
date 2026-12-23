# ruff: noqa: RUF001  (owner-facing text is Chinese; full-width punctuation is intended)
"""Telegram messages (Chinese, parse_mode HTML) for the daily run and the callback.

HTML rather than MarkdownV2: only `& < >` need escaping, and every dynamic value
goes through `_esc` (text) or `_attr` (href). Only <b>, <i>, <code>, <pre>, <a>
are used.

Length: Telegram rejects text over 4096 characters (counted in UTF-16 code units
after entity parsing). The message is rendered at decreasing detail levels until
both `len(text)` and the UTF-16 length of the *escaped* HTML fit, which is
stricter than Telegram's count. Values are cut before escaping, so a tag or an
entity is never split. Order of loss: advisory summaries are never shown; then
error lines shrink; then the explanation summary, evidence notes and evidence
count. Each cut gets an "…".
"""

import html
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict

from sre_agent.actions import Outcome, deny_reply
from sre_agent.callback import encode_callback
from sre_agent.explainer import ExplainResult
from sre_agent.guard import Denied
from sre_agent.models import CiStatus, DeploymentState, Explanation, JobConclusion, SecurityPR

_LIMIT = 4096
_MAX_LINKED_PATH = 150

_SEVERITY = {
    "critical": ("🔴", "严重"),
    "high": ("🟠", "高危"),
    "medium": ("🟡", "中危"),
    "low": ("🔵", "低危"),
}
_SCOPE = {"runtime": "运行时", "development": "开发依赖"}
_RELATIONSHIP = {"direct": "直接依赖", "transitive": "间接依赖"}
_VERDICT = {"exposed": "受影响", "not_exposed": "不受影响", "unknown": "不确定"}
_RISK = {"low": "低", "medium": "中", "high": "高", "unknown": "不确定"}


class TelegramMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    reply_markup: dict[str, Any] | None = None

    def payload(self) -> dict[str, Any]:
        """sendMessage body without chat_id."""
        body: dict[str, Any] = {
            "text": self.text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if self.reply_markup is not None:
            body["reply_markup"] = self.reply_markup
        return body


@dataclass(frozen=True)
class _Detail:
    error_lines: int
    error_chars: int
    summary: int
    note: int
    evidence: int
    advisories: int


# Error lines shrink first, then the explanation.
_LEVELS = (
    _Detail(10, 500, 800, 200, 10, 5),
    _Detail(5, 200, 800, 200, 10, 5),
    _Detail(2, 80, 800, 200, 10, 5),
    _Detail(2, 80, 400, 100, 5, 5),
    _Detail(1, 60, 150, 0, 3, 3),
    _Detail(1, 40, 60, 0, 1, 1),
)


def _esc(value: str) -> str:
    return html.escape(value, quote=False)


def _attr(value: str) -> str:
    return html.escape(value, quote=True)


def _cut(value: str, limit: int) -> str:
    """Cut the raw value (before escaping) and mark the cut."""
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: max(limit - 1, 0)] + "…"


def _link(url: str, label: str) -> str:
    return f'<a href="{_attr(url)}">{_esc(label)}</a>'


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _fits(text: str) -> bool:
    return len(text) <= _LIMIT and _utf16_len(text) <= _LIMIT


def format_security_pr(
    pr: SecurityPR,
    repo_index: int,
    ci: CiStatus,
    result: ExplainResult | None,
    mergeable: bool | None = None,
) -> TelegramMessage:
    """`mergeable` is GitHub's value: False (conflicts) removes the buttons; None = unknown."""
    conflict = mergeable is False
    text = ""
    for detail in _LEVELS:
        text = _render(pr, ci, result, detail, conflict)
        if _fits(text):
            break
    buttons = None if conflict else _buttons(pr, repo_index, ci)
    return TelegramMessage(text=text, reply_markup=buttons)


def _buttons(pr: SecurityPR, repo_index: int, ci: CiStatus) -> dict[str, Any] | None:
    if ci.state != "green" or ci.head_sha != pr.head_sha:
        return None
    return {
        "inline_keyboard": [
            [
                {
                    "text": "批准合并",
                    "callback_data": encode_callback("a", repo_index, pr.pr_number, pr.head_sha),
                },
                {
                    "text": "拒绝",
                    "callback_data": encode_callback("r", repo_index, pr.pr_number, pr.head_sha),
                },
            ]
        ]
    }


def _render(
    pr: SecurityPR, ci: CiStatus, result: ExplainResult | None, d: _Detail, conflict: bool
) -> str:
    checks = _checks(ci)
    if conflict:
        checks += "\n合并：有冲突，等 Dependabot 自动更新后会收到新通知"
    blocks = [_title(pr), _facts(pr, d), checks]
    explanation = result.explanation if result and not result.fallback else None
    if explanation is not None:
        blocks.append(_explanation(pr, explanation, d))
    else:
        reason = (result.fallback_reason if result else None) or "未知"
        category = _cut(reason.split(" ", 1)[0], 40)
        blocks.append(f"没有自动解释（{_esc(category)}），以上是原始信息")
    if ci.state == "red":
        blocks.append(_red(ci, d))
    elif ci.state in ("pending", "missing_smoke"):
        why = "还在进行中" if ci.state == "pending" else "缺少冒烟测试结果"
        blocks.append(f"检查没有全部完成（{why}），暂时没有批准按钮")
    elif ci.head_sha != pr.head_sha:
        blocks.append("检查结果对应的提交和 PR 当前提交不一致，暂时没有批准按钮")
    return "\n\n".join(blocks)


def _title(pr: SecurityPR) -> str:
    marker, label = _SEVERITY[pr.severity]
    package = _esc(_cut(pr.package, 100))
    old = _esc(_cut(pr.from_version or "未知", 40))
    new = _esc(_cut(pr.to_version or "未知", 40))
    repo = _cut(pr.repo, 100)
    url = f"https://github.com/{quote(pr.repo, safe='/')}/pull/{pr.pr_number}"
    return (
        f"{marker} <b>{label}</b> {package} {old} → {new}\n"
        f"{_esc(repo)} · {_link(url, f'PR #{pr.pr_number}')}"
    )


def _facts(pr: SecurityPR, d: _Detail) -> str:
    ghsa = "、".join(
        _link(f"https://github.com/advisories/{quote(i, safe='')}", _cut(i, 40))
        for i in pr.ghsa_ids[:10]
    )
    lines = [f"漏洞：{ghsa}"]
    if pr.cve_ids:
        lines.append("CVE：" + "、".join(_esc(_cut(c, 40)) for c in pr.cve_ids[:10]))
    scope = _SCOPE.get(pr.scope or "", "未知")
    relationship = _RELATIONSHIP.get(pr.relationship or "", "未知")
    lines.append(f"范围：{scope}，{relationship}")
    for adv in pr.advisories[: d.advisories]:
        patched = _cut(adv.patched_version or "暂无", 40)
        lines.append(
            f"{_esc(_cut(adv.ghsa_id, 40))}：受影响版本 <code>{_esc(_cut(adv.vulnerable_range, 80))}</code>，"
            f"修复版本 <code>{_esc(patched)}</code>"
        )
    if len(pr.advisories) > d.advisories:
        lines.append(f"…另有 {len(pr.advisories) - d.advisories} 条公告")
    return "\n".join(lines)


def _job(name: str, conclusion: JobConclusion | None, ci: CiStatus) -> str:
    if conclusion == "success":
        mark = "✅"
    elif conclusion is None:
        mark = "进行中" if ci.state == "pending" else "缺失"
    else:
        mark = "❌"
    return f"{name} {mark}"


def _checks(ci: CiStatus) -> str:
    line = f"检查：{_job('构建', ci.build, ci)}，{_job('冒烟测试', ci.smoke, ci)}"
    if ci.preview_url and ci.preview_url.startswith(("https://", "http://")):
        line += f"\n预览：{_link(ci.preview_url, '打开')}"
    return line


def _explanation(pr: SecurityPR, e: Explanation, d: _Detail) -> str:
    lines = [_esc(_cut(e.summary, d.summary)), f"结论：<b>{_VERDICT[e.verdict]}</b>"]
    if e.evidence:
        lines.append("依据：")
        base = f"https://github.com/{quote(pr.repo, safe='/')}/blob/{quote(pr.head_sha, safe='')}"
        for ev in e.evidence[: d.evidence]:
            label = f"{_cut(ev.path, 100)}:{ev.line}"
            if len(ev.path) <= _MAX_LINKED_PATH:
                line = f"· {_link(f'{base}/{quote(ev.path, safe="/")}#L{ev.line}', label)}"
            else:  # a cut path would link to the wrong file, so show it without a link
                line = f"· {_esc(label)}"
            if ev.note and d.note:
                line += f" {_esc(_cut(ev.note, d.note))}"
            lines.append(line)
        if len(e.evidence) > d.evidence:
            lines.append(f"…另有 {len(e.evidence) - d.evidence} 处")
    lines.append(f"升级风险：{_RISK[e.upgrade_risk]}")
    if not e.complete:
        lines.append("检查没做完（达到调用上限），结论仅供参考")
    return "\n".join(lines)


def _red(ci: CiStatus, d: _Detail) -> str:
    lines = ["检查没有通过，不能批准。"]
    if ci.failing_step:
        lines.append(f"失败步骤：<code>{_esc(_cut(ci.failing_step, 100))}</code>")
    if ci.error_lines:
        shown = [_cut(line, d.error_chars) for line in ci.error_lines[: d.error_lines]]
        if len(ci.error_lines) > d.error_lines:
            shown.append("…")
        lines.append("<pre>" + _esc("\n".join(shown)) + "</pre>")
    return "\n".join(lines)


def format_outcome(original_text: str, outcome: Outcome) -> str:
    """The original message (HTML as sent) plus a final line with the result.

    Used when editing the message after a tap, so the facts stay visible. If the
    combination would exceed Telegram's limit, the original is dropped and only
    the outcome line is returned (simplest option that never loses the result).
    """
    line = f"结果：{_esc(outcome.message)}"
    combined = f"{original_text}\n\n{line}"
    return combined if _fits(combined) else line


def format_denied(denied: Denied) -> str:
    return _esc(deny_reply(denied))


def _github_problem(status: int) -> str:
    if status == 0:
        return "没有响应，网络超时或连接失败"
    hint = {
        401: "，PAT 失效或过期",
        403: "，PAT 权限不够或被限流",
        404: "，PAT 看不到这个仓库，检查 Repository access",
        429: "，被 GitHub 限流",
    }.get(status, "，GitHub 服务器出错" if status >= 500 else "")
    return f"HTTP {status}{hint}"


def format_daily_failed(
    stage: str, github: Sequence[tuple[str, int]] = (), other_repos_done: int = 0
) -> str:
    """`github` is (repo or step, HTTP status) per failed lookup. Private chat only:
    public logs get the stage name alone."""
    lines = [f"每日检查失败，卡在：{_esc(_cut(stage, 100))}。请看 GitHub Actions 日志。"]
    lines += [f"- {_esc(_cut(name, 100))}：{_github_problem(status)}" for name, status in github]
    if other_repos_done:
        lines.append(f"其他 {other_repos_done} 个仓库已检查完。")
    return "\n".join(lines)


def format_heartbeat(open_prs: int) -> str:
    if open_prs == 0:
        return "每日检查正常，没有待处理的安全 PR。"
    return f"每日检查正常，有 {open_prs} 个待处理的安全 PR。"


class DeployItem(BaseModel):
    """One merged PR in the deploy report (no code, summaries or advisory text)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    pr_number: int
    package: str
    to_version: str | None
    state: DeploymentState
    url: str | None = None


_DEPLOY_STATE = {"success": "部署成功 ✅", "failed": "部署失败 ❌", "building": "还在部署"}


def _deploy_line(item: DeployItem) -> str:
    version = _esc(_cut(item.to_version, 40)) if item.to_version else "未知版本"
    pr_url = f"https://github.com/{quote(item.repo, safe='/')}/pull/{item.pr_number}"
    head = (
        f"{_esc(_cut(item.repo, 60))} · {_link(pr_url, f'PR #{item.pr_number}')} · "
        f"{_esc(_cut(item.package, 60))} → {version}"
    )
    state = _DEPLOY_STATE[item.state]
    if item.url and item.url.startswith(("https://", "http://")) and len(item.url) <= 300:
        state += f" {_link(item.url, '打开')}"
    return f"{head}\n{state}"


def format_deploy_report(items: list[DeployItem]) -> str:
    """One message for every merged PR with something to report; capped to Telegram's limit."""
    header = "合并后的部署情况"
    shown: list[str] = []
    for index, item in enumerate(items):
        candidate = [*shown, _deploy_line(item)]
        rest = len(items) - index - 1
        text = "\n\n".join([header, *candidate])
        if rest:
            text += f"\n\n…另有 {rest} 条"
        if not _fits(text):
            break
        shown = candidate
    text = "\n\n".join([header, *shown])
    if len(shown) < len(items):
        text += f"\n\n…另有 {len(items) - len(shown)} 条"
    return text
