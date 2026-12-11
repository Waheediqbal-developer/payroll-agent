import datetime as dt
import json
from pathlib import Path

import pytest

from payroll_agent import payrun
from payroll_agent.agent import TOOLS, PayrollAgent
from payroll_agent.checks import check_history, check_tasks, reconcile
from payroll_agent.delivery import OutboxMailer
from payroll_agent.reports import FolderInbox, parse_window, read_reports
from payroll_agent.service import PayrollService
from payroll_agent.workspace import XlsxWorkspace, as_date

DEMO = Path(__file__).resolve().parent.parent / "data" / "demo"
START, END = dt.date(2026, 12, 1), dt.date(2026, 12, 15)


@pytest.fixture()
def svc(tmp_path):
    folder = payrun.session_copy(DEMO, tmp_path / "ws")
    return PayrollService(XlsxWorkspace(folder), FolderInbox(DEMO / "inbox"), OutboxMailer(folder / "outbox"), folder / "out")


def test_parse_window_formats():
    rec = dt.datetime(2026, 12, 16)
    assert parse_window("Nov 16-Nov 25", rec) == (dt.date(2026, 11, 16), dt.date(2026, 11, 25))
    assert parse_window("Approved hours for Nov 26-Dec 5", rec) == (dt.date(2026, 11, 26), dt.date(2026, 12, 5))
    assert parse_window("Atlas_approved_hours_December_1-15.xlsx", rec) == (dt.date(2026, 12, 1), dt.date(2026, 12, 15))
    assert parse_window("Dec 16-31", dt.datetime(2027, 1, 2)) == (dt.date(2026, 12, 16), dt.date(2026, 12, 31))   # read in January


def test_date_typos_are_not_dates():
    assert as_date("11/27/0206") is None or as_date("11/27/0206").year < 2000
    assert as_date("12/3/2026") == dt.date(2026, 12, 3)


def test_inbox_reads_both_report_types_and_skips_other_mail():
    reports, notes = read_reports(FolderInbox(DEMO / "inbox"))
    projects = {r.project for r in reports}
    assert projects == {"Atlas", "Beacon"}
    assert any("Lunch" in n for n in notes)
    beacon = [r for r in reports if r.project == "Beacon"]
    assert beacon and all(r.account == "WA-04" for r in beacon)
    assert any(r.account.startswith("VX-") for r in reports)          # other vendors' rows are read, then ignored


def test_every_seeded_problem_is_found(svc):
    ws = svc.workspace
    found = check_tasks(ws, START, END) + check_history(ws)
    recs = reconcile(ws, svc.reports(), found)
    seeded = json.loads((DEMO / "seeded_issues.json").read_text())
    missed = []
    for s in seeded:
        if s["kind"] == "hours_mismatch":
            ok = any(not r.matches and r.account == s["account"].upper() and r.report.end >= START for r in recs)
        else:
            ok = any(f.kind == s["kind"] and f.employee == s["employee"] and (not s.get("task") or any(t.ref == s["task"] for t in f.tasks)) for f in found)
        if not ok:
            missed.append(s)
    assert not missed, missed


def test_shared_account_adds_up_everyone(svc):
    recs = reconcile(svc.workspace, svc.reports(), [])
    shared = [r for r in recs if r.account == "WA-04"]
    assert shared and all(set(r.employees) == {"Hina Raza", "Sana Tariq"} for r in shared)
    assert any(r.matches for r in shared)      # the window without seeded problems matches exactly


def test_draft_holds_duplicates_and_already_paid(svc):
    d = svc.draft_pay_run()
    held = {h["ref"] for l in d["lines"] for h in l["held_tasks"]}
    seeded = json.loads((DEMO / "seeded_issues.json").read_text())
    for s in seeded:
        if s["kind"] in ("duplicate_task", "already_paid"):
            assert s["task"] in held


def test_usual_minutes_resolves_the_explained_mismatches(svc):
    v = svc.verify()
    caps = [f["id"] for f in v["findings"] if f["kind"] == "unusual_minutes"]
    svc.decide(caps, "pay_usual_minutes")
    lines = {l["employee"]: l for l in svc.draft_pay_run()["lines"]}
    assert lines["Hina Raza"]["status"] == "ready" and lines["Sana Tariq"]["status"] == "ready"
    assert lines["Omar Farooq"]["status"] == "needs_review"      # 2 h the client never approved stays a decision


def test_approval_is_single_use_and_nobody_is_paid_twice(svc):
    v = svc.verify()
    svc.decide([f["id"] for f in v["findings"] if f["kind"] == "unusual_minutes"], "pay_usual_minutes")
    prep = svc.prepare_payments(["Hina Raza", "Sana Tariq"])
    assert prep["status"] == "waiting_for_manager_approval"
    assert not (svc.workspace.folder / "outbox").exists()             # nothing sent before approval
    out = svc.approve(prep["approval_id"])
    assert len(out["emails_sent_to"]) == 2
    assert "error" in svc.approve(prep["approval_id"])
    again = svc.prepare_payments(["Hina Raza"])
    assert "error" in again
    paid = [t for t in svc.workspace.tasks_of("Hina Raza") if t.paid and not t.archived]
    assert paid and all(payrun.pay_run_id(START, END) in t.paid_note for t in paid)


def test_blocked_employee_cannot_be_prepared(svc):
    assert "error" in svc.prepare_payments(["Omar Farooq"])


def test_history_finds_the_double_payment(svc):
    probs = svc.payment_history()["history_problems"]
    assert any(p["kind"] == "duplicate_payment" and "OCT_01_31" in p["message"] for p in probs)


# ---------- agent loop with a scripted model ----------
class ScriptedLLM:
    def __init__(self, script):
        self.script, self.seen_tools = list(script), None

    def complete(self, messages, tools, **_):
        self.seen_tools = {t["function"]["name"] for t in tools}
        step = self.script.pop(0)
        if isinstance(step, str):
            return {"role": "assistant", "content": step}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(step)]}


def test_agent_calls_tools_and_cannot_approve(svc):
    llm = ScriptedLLM([[("verify", {})], [("prepare_payments", {"employees": ["Omar Farooq"]})], "Omar is blocked."])
    turn = PayrollAgent(svc, llm).ask("Pay Omar")
    assert [s["tool"] for s in turn.steps] == ["verify", "prepare_payments"]
    assert turn.approval is None and turn.answer == "Omar is blocked."
    assert "approve" not in llm.seen_tools and "approve" not in {t["function"]["name"] for t in TOOLS}


def test_agent_reports_tool_errors_instead_of_crashing(svc):
    llm = ScriptedLLM([[("employee_report", {"nme": "x"})], [("no_such_tool", {})], "ok"])
    turn = PayrollAgent(svc, llm).ask("?")
    assert [s["ok"] for s in turn.steps] == [False, False]


def test_history_moves_between_providers():
    from payroll_agent.llm import SKIP_SIGNATURE, _for_provider
    hist = [{"role": "assistant", "content": "", "_provider": "groq/x", "reasoning": "…",
             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "verify", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"}]
    g = _for_provider(hist, "gemini")
    assert g[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SKIP_SIGNATURE
    assert "_provider" not in g[0] and "reasoning" not in g[0]
    own = [{"role": "assistant", "content": "", "tool_calls": [dict(hist[0]["tool_calls"][0], extra_content={"google": {"thought_signature": "abc"}})]}]
    assert _for_provider(own, "gemini")[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "abc"
    assert "extra_content" not in _for_provider(own, "groq")[0]["tool_calls"][0]


def test_verify_reports_after_holds_numbers(svc):
    omar = next(r for r in svc.verify()["client_comparison"] if r["account"] == "WA-02" and r["window"].startswith("01 Dec"))
    assert omar["difference_as_logged"] > omar["difference_after_holds"] > 0      # the held, already-paid task is out
