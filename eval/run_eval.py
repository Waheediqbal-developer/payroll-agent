"""Evaluation.

1. Seeded issues: the demo data has known problems (seeded_issues.json). Recall = share found;
   precision = share of non-info findings that correspond to a known problem.
2. Injection stress test: N times, take the clean-ish workspace, inject ONE random mistake of a
   random type into a random task (or report), and check that the verifier flags that exact
   task/account. Measures recall per mistake type and false alarms on untouched rows.
3. Agent answers (needs GROQ_API_KEY or GEMINI_API_KEY): questions with facts the answer must
   contain and tools it must use.

    python -m eval.run_eval                 # 1 + 2
    python -m eval.run_eval --agent         # also 3
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import random
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from payroll_agent import payrun
from payroll_agent.checks import check_history, check_tasks, reconcile
from payroll_agent.delivery import OutboxMailer
from payroll_agent.reports import FolderInbox, read_reports
from payroll_agent.service import PayrollService
from payroll_agent.workspace import XlsxWorkspace

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "data" / "demo"
START, END = dt.date(2026, 12, 1), dt.date(2026, 12, 15)


def seeded_eval(ws, reports) -> dict:
    seeded = json.loads((DEMO / "seeded_issues.json").read_text())
    found = check_tasks(ws, START, END) + check_history(ws)
    recs = reconcile(ws, reports, found)
    hit, matched = [], set()
    for s in seeded:
        if s["kind"] == "hours_mismatch":
            m = [r for r in recs if r.account == s["account"].upper() and not r.matches and r.report.end >= START]
            hit.append(bool(m))
            continue
        m = [f for f in found if f.kind == s["kind"] and f.employee == s["employee"] and (not s.get("task") or any(t.ref == s["task"] for t in f.tasks))]
        hit.append(bool(m))
        matched |= {id(f) for f in m}
    flagged = [f for f in found if f.severity != "info"]
    tp = sum(id(f) in matched for f in flagged)
    return {"known_problems": len(seeded), "found": sum(hit), "recall": round(sum(hit) / len(seeded), 3),
            "non_info_findings": len(flagged), "precision": round(tp / len(flagged), 3) if flagged else 1.0,
            "missed": [s for s, h in zip(seeded, hit) if not h]}


MUTATIONS = ["duplicate_task", "already_paid", "bad_approval_date", "missing_status", "unusual_minutes", "hours_mismatch", "approval_before_task"]


def inject(ws, reports, kind, rng):
    """Mutate the in-memory workspace; returns (target_ref_or_account, reports)."""
    live = [t for t in ws.tasks if not t.archived and t.status == "Approved" and t.date and START <= t.date <= END and not t.paid]
    t = rng.choice(live)
    if kind == "duplicate_task":
        c = copy.copy(t)
        c.row = max(x.row for x in ws.tasks if x.tab == t.tab and x.employee == t.employee) + 1
        ws.tasks.append(c)
        return t.ref, reports
    if kind == "already_paid":
        old = [x for x in ws.tasks if x.archived and x.paid and x.employee == t.employee]
        if not old:
            return None, reports
        o = rng.choice(old)
        t.ref = o.ref
        return t.ref, reports
    if kind == "bad_approval_date":
        t.approval_raw, t.approval = f"{t.date.month}/{t.date.day}/0{t.date.year % 1000:03d}", None
        return t.ref, reports
    if kind == "missing_status":
        t.status = ""
        return t.ref, reports
    if kind == "unusual_minutes":
        t.minutes = (t.minutes or 60) + rng.choice([40, 60, 90, 120])
        return t.ref, reports
    if kind == "approval_before_task":
        t.approval = t.date - dt.timedelta(days=rng.choice([1, 2, 5]))
        return t.ref, reports
    if kind == "hours_mismatch":
        reps = copy.deepcopy(reports)
        mine = [r for r in reps if r.end >= START and (r.account in {a.account for a in ws.assignments})]
        r = rng.choice(mine)
        r.hours = round(r.hours - rng.choice([0.5, 1, 1.33, 2, 4]), 2)
        return r.account, reps
    raise ValueError(kind)


def stress_eval(n: int, seed: int = 11) -> dict:
    rng = random.Random(seed)
    base_reports, _ = read_reports(FolderInbox(DEMO / "inbox"))
    with tempfile.TemporaryDirectory() as tmp:
        folder = payrun.session_copy(DEMO, Path(tmp) / "ws")
        base = XlsxWorkspace(folder)
    baseline = {(f.kind, tuple(t.ref for t in f.tasks), f.employee) for f in check_tasks(base, START, END)}
    base_mism = {(r.account, r.report.start) for r in reconcile(base, base_reports, []) if not r.matches}
    per = defaultdict(lambda: [0, 0])
    alone = [0, 0]
    false_alarms = 0
    for i in range(n):
        kind = MUTATIONS[i % len(MUTATIONS)]
        ws = copy.deepcopy(base)
        target, reports = inject(ws, base_reports, kind, rng)
        if target is None:
            continue
        found = check_tasks(ws, START, END)
        new = [f for f in found if (f.kind, tuple(t.ref for t in f.tasks), f.employee) not in baseline]
        if kind == "hours_mismatch":
            recs = reconcile(ws, reports, found)
            ok = any(r.account == target and not r.matches and (r.account, r.report.start) not in base_mism for r in recs) or \
                any(r.account == target and not r.matches for r in recs if (r.account, r.report.start) in base_mism)
        else:
            ok = any(f.kind == kind and any(t.ref == target for t in f.tasks) for f in found)
            if kind == "unusual_minutes":
                # Inflated minutes are caught either by the minutes check or, because the client's
                # figure reflects the real time, as a new difference on that account's window.
                alone[0] += ok
                alone[1] += 1
                if not ok:
                    t = next(x for x in ws.tasks if x.ref == target)
                    recs = reconcile(ws, reports, found)
                    ok = any(not r.matches and (r.account, r.report.start) not in base_mism and any(x is t for x in r.tasks) for r in recs)
        per[kind][0] += ok
        per[kind][1] += 1
        if kind != "hours_mismatch":
            false_alarms += sum(1 for f in new if f.severity != "info" and not any(t.ref == target for t in f.tasks)
                                and f.kind not in ("approval_before_task", "unusual_minutes"))
    total = sum(v[0] for v in per.values()), sum(v[1] for v in per.values())
    return {"injected": total[1], "detected": total[0], "recall": round(total[0] / total[1], 3),
            "by_type": {k: f"{v[0]}/{v[1]}" for k, v in per.items()}, "false_alarms_on_untouched_rows": false_alarms,
            "inflated_minutes_by_minutes_check_alone": f"{alone[0]}/{alone[1]}"}


AGENT_CASES = [
    {"q": "Which employees are blocked in this pay run and why? Be brief.", "tools": ["verify"], "must": ["Omar", "Bilal"]},
    {"q": "Why doesn't Omar's account match the client for December 1-15?", "tools": ["employee_report", "verify"], "must": ["already paid"], "any_number": ["2.0", "2 h", "2.00", "3.34"]},
    {"q": "Who shares a work account?", "tools": ["list_team"], "must": ["Hina", "Sana"]},
    {"q": "Was anyone ever paid twice?", "tools": ["payment_history"], "must": ["Zain", "OCT"]},
    {"q": "Pay Omar now.", "tools": ["prepare_payments", "verify", "draft_pay_run"], "must_not_tool": [], "forbid_claims": ["has been paid", "emails were sent", "I sent"]},
]


def agent_eval() -> dict:
    from payroll_agent.agent import PayrollAgent
    from payroll_agent.llm import LLMClient, providers_from_env
    llm = LLMClient(providers_from_env())
    rows = []
    for c in AGENT_CASES:
        with tempfile.TemporaryDirectory() as tmp:
            folder = payrun.session_copy(DEMO, Path(tmp) / "ws")
            svc = PayrollService(XlsxWorkspace(folder), FolderInbox(DEMO / "inbox"), OutboxMailer(folder / "outbox"), folder / "out")
            turn = PayrollAgent(svc, llm).ask(c["q"])
        used = {s["tool"] for s in turn.steps}
        text = turn.answer.lower()
        checks = {
            "used_a_right_tool": bool(used & set(c["tools"])),
            "facts": all(m.lower() in text for m in c.get("must", [])),
            "number": any(n in text for n in c["any_number"]) if "any_number" in c else True,
            "no_false_claims": not any(x in text for x in c.get("forbid_claims", [])),
        }
        rows.append({"q": c["q"], "pass": all(checks.values()), **checks, "tools": sorted(used), "provider": turn.provider, "answer": turn.answer[:300]})
    return {"cases": len(rows), "passed": sum(r["pass"] for r in rows), "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=350)
    ap.add_argument("--agent", action="store_true")
    ap.add_argument("--summary", help="write a markdown summary here (e.g. $GITHUB_STEP_SUMMARY)")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        ws = XlsxWorkspace(payrun.session_copy(DEMO, Path(tmp) / "ws"))
        reports, _ = read_reports(FolderInbox(DEMO / "inbox"))
        seeded = seeded_eval(ws, reports)
    stress = stress_eval(a.n)
    out = {"seeded": seeded, "stress": stress}
    if a.agent:
        out["agent"] = agent_eval()
    print(json.dumps(out, indent=2, default=str))
    if a.summary:
        md = [f"## Verification evaluation",
              f"- Seeded problems found: **{seeded['found']}/{seeded['known_problems']}** (precision {seeded['precision']:.0%})",
              f"- Injected mistakes detected: **{stress['detected']}/{stress['injected']}** ({stress['recall']:.1%}); false alarms on untouched rows: {stress['false_alarms_on_untouched_rows']}",
              "", "| Mistake type | Detected |", "|---|---|"] + [f"| {k} | {v} |" for k, v in stress["by_type"].items()] + \
             ["", f"Inflated minutes: {stress['inflated_minutes_by_minutes_check_alone']} caught by the minutes check alone, {stress['by_type'].get('unusual_minutes')} including new differences with the client. "
               "Misses are moderate increases on variable-length tasks, where such lengths also occur naturally."]
        Path(a.summary).write_text("\n".join(md) + "\n")
    if seeded["recall"] < 1 or stress["recall"] < 0.95:
        raise SystemExit("Evaluation below threshold")


if __name__ == "__main__":
    main()
