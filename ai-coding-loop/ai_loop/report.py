"""Human-readable run report (report.md in the run folder, and the CLI summary)."""

from __future__ import annotations

from pathlib import Path
from typing import List

from ai_loop import state as st

NEXT_STEPS = {
    st.APPROVED: "Review the branch and merge it if you're happy. To ask for another round anyway: {resume}",
    st.MAX_ITERATIONS: "Critical findings are left. To request another round: {resume}",
    st.STALLED: "The agents disagree or are stuck. Read the findings, adjust the code or the request, then: {resume}",
    st.AGENT_ERROR: "Fix the agent problem above (login, network, timeout), then retry with: {resume}",
    st.GUARDRAIL: "The offending change was discarded. Check the events above, then: {resume}",
    st.NO_CHANGES: "The main agent made no changes. Make the feature request more specific and start a new run.",
    st.ERROR: "Check the error above. If the branch is in a clean state, retry with: {resume}",
}


def resume_command(state: st.RunState) -> str:
    return f"ai-loop resume {state.run_id} --repo {state.repo} --rounds 1"


def summary_lines(state: st.RunState) -> List[str]:
    lines = [
        f"Run:     {state.run_id}",
        f"Status:  {state.status}" + (f" ({state.status_detail})" if state.status_detail else ""),
        f"Agents:  main={state.main_agent}, critic={state.critic_agent}",
        f"Branch:  {state.branch} (from {state.base_branch} at {state.base_commit[:12]})",
    ]
    for it in state.iterations:
        counts = {s: sum(f["severity"] == s for f in it.findings) for s in ("critical", "major", "minor")}
        review = (f"{counts['critical']} critical, {counts['major']} major, {counts['minor']} minor"
                  if it.critic_ok else (f"critic error: {it.critic_error}" if it.critic_error else "not reviewed"))
        change = f"{it.commit[:12]} ({len(it.files_changed)} files, +{it.lines_added}/-{it.lines_removed})" if it.commit else "no commit"
        tests = "" if not it.tests else (" | tests passed" if it.tests["passed"] else " | tests FAILED")
        lines.append(f"  #{it.number}: {change} | {review}{tests}")
        if it.main_error:
            lines.append(f"      main error: {it.main_error}")
        for event in it.events:
            lines.append(f"      ! {event}")
    open_findings = state.last_review().findings if state.last_review() else []
    blocking = [f for f in open_findings if f["severity"] in ("critical", "major")]
    if blocking:
        lines.append("Open critical/major findings:")
        for f in blocking:
            where = f"{f['file']}:{f['line']}" if f["file"] and f["line"] else (f["file"] or "-")
            lines.append(f"  [{f['severity']}] {where} {f['title']}")
    step = NEXT_STEPS.get(state.status)
    if step:
        lines.append("Next: " + step.format(resume=resume_command(state)))
    return lines


def write(state: st.RunState) -> Path:
    folder = st.run_dir(Path(state.repo), state.run_id)
    folder.mkdir(parents=True, exist_ok=True)
    out = ["# ai-loop run report", "", "```", *summary_lines(state), "```", "", "## Feature request", "", state.task.strip(), ""]
    for it in state.iterations:
        out += [f"## Iteration {it.number}", ""]
        if it.main_summary:
            out += [f"**Main ({state.main_agent}):** {it.main_summary}", ""]
        if it.main_tests_run:
            out += [f"Tests the main agent ran: {it.main_tests_run}", ""]
        for r in it.finding_responses:
            out.append(f"- {r.get('id')}: {r.get('status')}. {r.get('note', '')}")
        if it.finding_responses:
            out.append("")
        if it.critic_summary:
            out += [f"**Critic ({state.critic_agent}):** {it.critic_summary}", ""]
        for f in it.findings:
            where = f"`{f['file']}:{f['line']}`" if f["file"] and f["line"] else (f"`{f['file']}`" if f["file"] else "")
            out += [f"- **{f['id']} [{f['severity']}/{f['dimension']}]** {where} {f['title']}",
                    f"  - {f['details']}", f"  - Suggestion: {f['suggestion']}"]
        out.append("")
    path = folder / "report.md"
    path.write_text("\n".join(out))
    return path
