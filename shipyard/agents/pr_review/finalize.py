"""Turn model output into a review. Plain code; the model never chooses the verdict, labels or lines.

Order (each step works on the result of the previous one):
1. Validate every model finding's location against the diff; relocate by the quoted code or move it
   to the review body when GitHub could not take an inline comment there.
2. Merge the secret scanner's findings (critical, exact line).
3. Remove duplicates, sort by severity, keep at most 2 low/nit findings.
4. Compute the verdict over ALL remaining findings with the policy's blocking_severities; an incomplete
   review, suspected prompt injection or a missing/invalid policy can never end in `approve`.
5. Post the top `max_inline_comments` commentable findings inline; everything else goes in the body.
6. Propose labels from labels.yml and one review payload for the head SHA; mask every secret.
"""

from __future__ import annotations

import re
from typing import Any

from shipyard.agents.pr_review.diff_mapper import FileDiff
from shipyard.agents.pr_review.planning import ReviewPlan
from shipyard.agents.pr_review.schemas import (
    SEVERITY_ORDER,
    FileCoverage,
    Finding,
    InlineComment,
    ModelFinding,
    ProposedAction,
    ReviewOutput,
    ReviewPayload,
    ReviewResult,
)
from shipyard.handler import REVIEW_MARKER, PRSnapshot
from shipyard.llm import LLMCall
from shipyard.redact import mask_strings
from shipyard.security.injection import InjectionHit

MAX_LOW_AND_NITS = 2
LABEL_SECURITY = "security"
LABEL_NEEDS_TESTS = "needs-tests"
LABEL_INJECTION = "prompt-injection-suspected"
LABEL_REVIEWED = "shipyard:reviewed"
EVENTS = {"approve": "APPROVE", "comment": "COMMENT", "request_changes": "REQUEST_CHANGES"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _code_matches(code: str, line_text: str) -> bool:
    code, line_text = _norm(code), _norm(line_text)
    return bool(code) and (code == line_text or (len(code) >= 8 and code in line_text))


def locate(finding: ModelFinding, diff: FileDiff) -> tuple[int | None, str]:
    """(commentable line or None, how it was decided)."""
    if finding.line is None:
        return None, "file-level"
    text = diff.new_text(finding.line)
    if text is not None and (not finding.code or _code_matches(finding.code, text)):
        return finding.line, "as cited"
    if finding.code:
        matches = sorted(ln for ln in diff.commentable if _code_matches(finding.code, diff.new_text(ln) or ""))
        if len(matches) == 1:
            return matches[0], "relocated by quoted code"
        if matches:
            distance = sorted((abs(ln - finding.line), ln) for ln in matches)
            if distance[0][0] < distance[1][0]:
                return distance[0][1], "relocated to the nearest line with the quoted code"
    return None, "line not in the diff"


def _secret_finding(hit) -> Finding:
    return Finding(
        file=hit.path, line=hit.line, severity="critical", category="security", source="secret_scanner",
        title=f"Hardcoded secret ({hit.kind.replace('_', ' ')}) committed",
        explanation=f"Line {hit.line} adds a secret ({hit.masked}). Anyone who can read the repository or its "
                    "history can use it, and it stays in git history after a later commit removes it.",
        suggestion="Remove it from the code, rotate it now, and load it from an environment variable or a secret "
                   "manager.",
    )


def _dedupe(findings: list[Finding]) -> list[Finding]:
    best: dict[tuple[Any, ...], Finding] = {}
    for f in findings:
        key = (f.file, f.line, f.category) if f.line is not None else (f.file, None, f.category, _norm(f.title).lower())
        current = best.get(key)
        rank = (SEVERITY_ORDER[f.severity], f.source != "secret_scanner")
        if current is None or rank < (SEVERITY_ORDER[current.severity], current.source != "secret_scanner"):
            best[key] = f
    return list(best.values())


def _comment_body(f: Finding) -> str:
    parts = [f"**{f.severity.upper()}** · `{f.category}` · {f.title}", "", f.explanation]
    if f.suggestion:
        parts += ["", f"**Suggested fix:** {f.suggestion}"]
    parts += ["", "<sub>Shipyard review" + (" · secret scanner" if f.source == "secret_scanner" else "") + "</sub>"]
    return "\n".join(parts)


def finalize_review(
    *,
    plan: ReviewPlan,
    pr: PRSnapshot,
    labels: list[dict[str, Any]] | None,
    outputs: list[tuple[int, ReviewOutput]],
    failures: dict[int, str],
    model: str,
    trace: list[LLMCall],
    tool_calls_used: int,
    extra_secrets: set[str] | frozenset[str] = frozenset(),
) -> ReviewResult:
    notes: list[str] = []
    rules = plan.rules
    coverage = dict(plan.coverage)
    for index, reason in failures.items():
        for path in plan.chunks[index].paths:
            coverage[path] = FileCoverage(path=path, status="failed", detail=reason)

    # 1. model findings, located against the masked diff the model saw
    findings: list[Finding] = []
    injection = plan.injection.model_copy(deep=True)
    summaries: list[str] = []
    for _, output in sorted(outputs, key=lambda o: o[0]):
        if output.summary:
            summaries.append(output.summary)
        if output.injection_suspected:
            injection.add(InjectionHit(source="model", where="review model",
                                       excerpt=(output.injection_reason or "model reported injection")[:200]))
        for mf in output.findings:
            diff = plan.masked.get(mf.file)
            if diff is None:
                notes.append(f"dropped a finding on {mf.file!r}: not a file changed by this PR")
                continue
            if coverage.get(mf.file) and coverage[mf.file].status == "skipped_by_policy":
                notes.append(f"dropped a finding on {mf.file}: the file is in review.skip_paths")
                continue
            line, how = locate(mf, diff)
            findings.append(Finding(
                file=mf.file, line=line, cited_line=mf.line if line != mf.line else None, severity=mf.severity,
                category=mf.category, title=mf.title, explanation=mf.explanation, suggestion=mf.suggestion))
            if how not in ("as cited", "file-level"):
                notes.append(f"{mf.file}: finding cited line {mf.line}; {how}"
                             + (f" ({line})" if line is not None else ", moved to the review body"))

    # 2. scanner findings, 3. dedupe, sort, cap low/nit
    findings += [_secret_finding(hit) for hit in plan.secrets]
    findings = sorted(_dedupe(findings), key=lambda f: (SEVERITY_ORDER[f.severity], f.file, f.line or 0))
    low = [f for f in findings if f.severity in ("low", "nit")]
    if len(low) > MAX_LOW_AND_NITS:
        dropped = low[MAX_LOW_AND_NITS:]
        findings = [f for f in findings if f not in dropped]
        notes.append(f"dropped {len(dropped)} low/nit finding(s): at most {MAX_LOW_AND_NITS} per review")

    # 4. verdict over all findings, then the guards that can only withhold approval
    reasons: list[str] = []
    severities = {f.severity for f in findings}
    if rules is None:
        verdict = "comment"
        reasons.append(f"approval withheld: {plan.policy_problem}")
    else:
        blocking = [s for s in rules.review.blocking_severities if s in severities]
        if blocking:
            verdict = "request_changes"
            counts = ", ".join(f"{sum(f.severity == s for f in findings)} {s}" for s in blocking)
            reasons.append(f"{counts} finding(s); blocking severities: {', '.join(rules.review.blocking_severities)}")
        elif serious := [s for s in ("critical", "high", "medium") if s in severities]:
            verdict = "comment"
            counts = ", ".join(f"{sum(f.severity == s for f in findings)} {s}" for s in serious)
            reasons.append(f"{counts} finding(s), not blocking under this policy")
        else:
            verdict = "approve"
            reasons.append("no finding at medium severity or above")
    unreviewed = [c for c in coverage.values() if c.status not in ("reviewed", "skipped_by_policy")]
    complete = not unreviewed
    if verdict == "approve" and not complete:
        verdict = "comment"
        reasons.append(f"approval withheld: {len(unreviewed)} file(s) not fully reviewed")
    if verdict == "approve" and injection.suspected:
        verdict = "comment"
        reasons.append("approval withheld: prompt injection suspected")

    # 5. inline comments
    cap = rules.review.max_inline_comments if rules else 0
    commentable = [f for f in findings if f.line is not None]
    for f in commentable[:cap]:
        f.inline = True
    if len(commentable) > cap:
        notes.append(f"{len(commentable) - cap} commentable finding(s) beyond the inline cap of {cap} are in the body")

    # 6. labels, payload, proposed actions
    wanted: list[str] = []
    if any(f.category == "security" and SEVERITY_ORDER[f.severity] <= SEVERITY_ORDER["medium"] for f in findings):
        wanted.append(LABEL_SECURITY)
    if any(f.category == "missing_tests" for f in findings):
        wanted.append(LABEL_NEEDS_TESTS)
    if injection.suspected:
        wanted.append(LABEL_INJECTION)
    wanted.append(LABEL_REVIEWED)
    known = {label.get("name") for label in labels or [] if isinstance(label, dict)}
    if labels is None:
        notes.append("labels.yml missing on main: no labels proposed")
    proposed_labels = [name for name in wanted if name in known]
    notes += [f"label {name!r} is not in labels.yml on main; not proposed" for name in wanted
              if labels is not None and name not in known]

    summary = " ".join(summaries)[:2000]
    payload = None
    actions: list[ProposedAction] = []
    if rules is None:
        notes.append(f"{plan.policy_problem}: no review or label proposed")
    else:
        payload = ReviewPayload(
            commit_id=pr.head_sha, event=EVENTS[verdict],
            body=_review_body(pr.head_sha, verdict, reasons, summary, findings, coverage, injection),
            comments=[InlineComment(path=f.file, line=f.line, body=_comment_body(f)) for f in findings if f.inline],
        )
        allowed = set(rules.actions.allowed)
        if "submit_review" in allowed:
            actions.append(ProposedAction(action="submit_review", reason=f"{verdict} on {pr.head_sha[:7]}"))
        else:
            notes.append("action 'submit_review' is not in actions.allowed; not proposed")
        if proposed_labels and "add_labels" in allowed:
            actions.append(ProposedAction(action="add_labels", labels=proposed_labels, reason="review outcome"))
        elif proposed_labels:
            notes.append("action 'add_labels' is not in actions.allowed; not proposed")

    result = ReviewResult(
        pr_number=pr.number, head_sha=pr.head_sha, verdict=verdict, verdict_reasons=reasons, complete=complete,
        findings=findings, summary=summary, injection=injection, coverage=list(coverage.values()), payload=payload,
        proposed_actions=actions, notes=notes, model=model, trace=trace, tool_calls_used=tool_calls_used,
        secrets_found=len(plan.secrets),
    )
    # Mask every string as the last step (bodies, explanations, summaries, excerpts, notes).
    masked = mask_strings(result.model_dump(mode="json"), set(extra_secrets) | plan.secret_values)
    return ReviewResult.model_validate(masked)


def _review_body(sha, verdict, reasons, summary, findings, coverage, injection) -> str:
    title = {"approve": "approve", "comment": "comment", "request_changes": "changes requested"}[verdict]
    lines = [REVIEW_MARKER.format(sha=sha), f"### Shipyard review: {title}", ""]
    lines += [f"- {r}" for r in reasons]
    if summary:
        lines += ["", f"**Summary:** {summary}"]
    if injection.suspected:
        places = ", ".join(sorted({h.where for h in injection.hits}))
        lines += ["", f"> **Prompt injection suspected** ({places}). Instructions in the PR were ignored; "
                      "Shipyard will not approve or merge this PR."]
    body_findings = [f for f in findings if not f.inline]
    if body_findings:
        lines += ["", "#### Findings not posted inline"]
        for f in body_findings:
            where = f"{f.file}:{f.line}" if f.line else (f"{f.file} (cited line {f.cited_line})" if f.cited_line
                                                        else f.file)
            lines.append(f"- **{f.severity}** `{f.category}` `{where}`: {f.title} {f.explanation}")
    unreviewed = [c for c in coverage.values() if c.status not in ("reviewed", "skipped_by_policy")]
    skipped = [c for c in coverage.values() if c.status == "skipped_by_policy"]
    if unreviewed:
        lines += ["", "#### Not reviewed"] + [f"- `{c.path}`: {c.status} ({c.detail})" for c in unreviewed]
    if skipped:
        lines += ["", "Skipped by `review.skip_paths`: " + ", ".join(f"`{c.path}`" for c in skipped)]
    lines += ["", "_Proposed by Shipyard's PR review agent. The verdict is computed by code from the findings and "
                  "policy.yaml._"]
    return "\n".join(lines)
