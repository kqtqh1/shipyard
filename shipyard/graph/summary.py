"""The one Shipyard summary comment per PR, rendered by code from stored results.

The executor finds the existing comment by `SUMMARY_MARKER` *and* the App's login and edits it;
this module only produces the text. Text that came from the PR or a model is neutralized: `@mentions`
can't ping anyone and HTML comments can't hide content or fake the marker.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from shipyard.graph.ci import CIStatus

SUMMARY_MARKER = "<!-- shipyard:summary -->"
_MENTION = re.compile(r"@(?=[A-Za-z0-9-])")


def neutralize(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    text = _MENTION.sub("@\u200b", text).replace("|", "\\|")  # `|` would break the summary table
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ci_line(ci: CIStatus) -> str:
    if ci.state == "none":
        return "no CI runs yet"
    runs = ", ".join(f"{neutralize(w.workflow, 60)}: {w.conclusion or w.status}" for w in ci.workflows)
    return f"**{ci.state}** ({runs})"


def _review_line(review: dict[str, Any] | None) -> str:
    if review is None:
        return "not reviewed yet"
    result = review["result"]
    counts: dict[str, int] = {}
    for f in result["findings"]:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    found = ", ".join(f"{n} {sev}" for sev, n in counts.items()) or "no findings"
    extra = "" if review["complete"] else "; INCOMPLETE, some files were not reviewed"
    rev = f" (revision {review['revision']})" if review["revision"] > 1 else ""
    return f"**{result['verdict']}**{rev}: {found}{extra}"


def _rerun_line(r: dict[str, Any]) -> str:
    fix = f" Fix the test for good: {neutralize(r['suggested_fix'], 200)}" if r.get("suggested_fix") else ""
    match r["outcome"]:
        case "passed":
            return f"**confirmed flaky**: passed on attempt {r['outcome_attempt']} after one re-run.{fix}"
        case "failed_again":
            return (f"**failed again** on attempt {r['outcome_attempt']}: not a one-off failure. Shipyard does not "
                    "re-run it again.")
        case "inconclusive":
            return (f"attempt {r['outcome_attempt']} ended `{r['outcome_conclusion']}`: inconclusive. Shipyard does "
                    "not re-run it again.")
        case "not_sent":
            return "dry run: one re-run of the failed jobs would be requested."
    return f"re-run requested (from attempt {r['from_attempt']}); waiting for it to finish."


def render_summary(
    *,
    pr: int,
    head_sha: str,
    ci: CIStatus,
    triage: list[dict[str, Any]],
    review: dict[str, Any] | None,
    injection_suspected: bool,
    injection_where: list[str],
    merge: dict[str, Any],
    stale_notes: list[str],
    policy_problem: str | None,
    merge_decision: dict[str, Any] | None = None,
    reruns: list[dict[str, Any]] | None = None,
    closed: Literal["merged", "closed"] | None = None,
) -> str:
    """`merge` is {"proposed": bool, "waiting_for": [...], "blocked_because": [...]}.

    `merge_decision` is the policy engine's decision for merging the head ({outcome, rule_id, reasons,
    labels}), or None when it was not evaluated. `reruns` are the re-runs Shipyard requested for the head
    (store.reruns_for), each with its outcome once the next attempt finished. `closed` says how a PR that is
    no longer open ended; `merge_decision` is then the last one on record."""
    reruns = reruns or []
    lines = [SUMMARY_MARKER, f"### Shipyard: PR #{pr} at `{head_sha[:12]}`", "", "| | |", "|---|---|",
             f"| CI | {_ci_line(ci)} |"]
    for t in triage:
        acted = "" if t["acted"] else ", not acted on"
        lines.append(f"| CI triage: `{neutralize(t['failing_job'], 60)}` | **{t['category']}** "
                     f"({t['confidence']:.2f}{acted}): {neutralize(t['root_cause'], 200)} |")
    lines += [f"| Flaky re-run: `{neutralize(r['workflow'] or f'run {r["run_id"]}', 60)}` | {_rerun_line(r)} |"
              for r in reruns]
    lines.append(f"| Review | {_review_line(review)} |")
    if injection_suspected:
        lines.append(f"| Prompt injection | **suspected** in {', '.join(neutralize(w, 40) for w in injection_where)} |")
    else:
        lines.append("| Prompt injection | none found |")
    if closed:
        merge_line = "**merged**" if closed == "merged" else "closed without merging"
    elif merge["proposed"] and merge_decision is not None:
        merge_line = {"ALLOW": "allowed: Shipyard merges this commit",
                      "NEEDS_APPROVAL": "queued for human approval",
                      "BLOCK": "blocked: Shipyard will not merge this commit"}[merge_decision["outcome"]]
        merge_line += f" (`{merge_decision['rule_id']}`: {neutralize('; '.join(merge_decision['reasons']), 200)})"
    elif merge["proposed"]:
        merge_line = "proposed for this commit; the policy engine decides whether it is allowed"
    elif merge["blocked_because"]:
        merge_line = "not proposed: " + "; ".join(merge["blocked_because"])
    else:
        merge_line = "waiting for " + " and ".join(merge["waiting_for"])
    lines.append(f"| Merge | {merge_line} |")
    if policy_problem:
        policy_line = f"{neutralize(policy_problem, 200)}; only comments are written"
    elif merge_decision is None:
        policy_line = "not evaluated yet"
    else:
        policy_line = f"`policy.yaml` from main; merge rule `{merge_decision['rule_id']}` ({merge_decision['outcome']})"
        if closed:  # the Merge row no longer carries the reasons
            policy_line += f": {neutralize('; '.join(merge_decision['reasons']), 200)}"
        if merge_decision["labels"]:
            policy_line += "; labels " + ", ".join(f"`{label}`" for label in merge_decision["labels"])
    lines.append(f"| Policy | {policy_line} |")
    todo = ([f"Nothing: this PR is {closed}."] if closed else
            human_todo(ci, triage, review, injection_suspected, merge, merge_decision, reruns))
    lines += ["", f"**What a human needs to do:** {' '.join(todo)}"]
    if stale_notes:
        lines += ["", *[f"_{note}_" for note in stale_notes]]
    return "\n".join(lines)


def human_todo(ci: CIStatus, triage: list[dict[str, Any]], review: dict[str, Any] | None,
               injection_suspected: bool, merge: dict[str, Any],
               merge_decision: dict[str, Any] | None = None, reruns: list[dict[str, Any]] | None = None) -> list[str]:
    todo: list[str] = []
    outcomes = {r["outcome"] for r in reruns or []}
    fixes: list[str] = []  # combined into one "Fix ..., then push." sentence
    if injection_suspected:
        todo.append("Check the text flagged as prompt injection; Shipyard will not merge this PR.")
    if ci.state == "failure":
        categories = {t["category"] for t in triage if t["acted"]}
        if not triage:
            todo.append("CI failed and was not triaged; look at the failing run.")
        elif any(not t["acted"] for t in triage):
            todo.append("Triage the CI failure by hand (`needs-human-triage`).")
        if categories - {"flaky_test"}:
            fixes.append(f"the CI failure ({', '.join(sorted(categories - {'flaky_test'}))})")
        if "flaky_test" in categories and not outcomes:
            todo.append("A re-run of the flaky job is proposed; fix the flaky test as well.")
    if "failed_again" in outcomes or "inconclusive" in outcomes:
        todo.append("The re-run did not pass: investigate the failure by hand; Shipyard will not re-run it again.")
    if "passed" in outcomes:
        fixes.append("the flaky test (it passed only on a re-run)")
    if review is not None:
        if review["result"]["verdict"] == "request_changes":
            fixes.append("the blocking review findings")
        if not review["complete"]:
            todo.append("Review the files Shipyard could not review.")
    if fixes:
        todo.append(f"Fix {' and '.join(fixes)}, then push.")
    rule = merge_decision["rule_id"] if merge_decision else None
    if rule == "MERGE-T2-PROTECTED-PATH" or (merge_decision and "protected-path" in merge_decision["labels"]):
        todo.append("This PR touches a protected path: Shipyard never merges it; a maintainer decides.")
    if merge["proposed"] and merge_decision is not None and not todo:
        if merge_decision["outcome"] == "NEEDS_APPROVAL":
            todo.append("Approve or reject the merge in Shipyard's approval queue.")
        elif merge_decision["outcome"] == "ALLOW":
            todo.append("Nothing: Shipyard merges this commit (Tier 0).")
        else:
            todo.append(f"Nothing Shipyard can do: the merge is blocked by `{rule}`.")
    if merge["proposed"] and not todo:
        todo.append("Nothing yet: you may be asked to approve the merge.")
    if not todo:
        todo.append("Nothing yet: wait for " + " and ".join(merge["waiting_for"] or ["Shipyard"]) + ".")
    return todo
