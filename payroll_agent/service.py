"""The payroll operations the agent (and the web UI) can perform.

Everything that reads or calculates is available to the language model as a tool.
The two actions that change the world, committing a pay run and sending emails, are
deliberately NOT tools: `prepare_payments` only creates invoices and drafts plus an
approval request, and `approve` runs when the manager clicks Approve in the UI.
The model cannot pay anyone or send anything on its own.
"""
from __future__ import annotations

import datetime as dt
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from . import delivery, payrun
from .checks import Finding, Reconciliation, check_history, check_tasks, reconcile
from .reports import ApprovalReport, read_reports
from .workspace import XlsxWorkspace


def _slim(f: Finding) -> dict:
    return {"id": payrun.finding_id(f), "kind": f.kind, "severity": f.severity, "employee": f.employee,
            "message": f.message, "hours_effect": round(f.hours_effect, 2)}


def _compare(r: Reconciliation, d: payrun.PayRunDraft) -> dict:
    """One client report window: hours as logged, and after held tasks / usual-minute decisions."""
    after = next((w for l in d.lines for w in l.mismatches if w["id"] == payrun.mismatch_id(r)), None)
    out = r.to_dict()
    out.pop("source", None)
    out["id"] = payrun.mismatch_id(r)
    out["sheet_hours_as_logged"] = out.pop("sheet_hours")
    out["difference_as_logged"] = out.pop("difference_hours")
    if after:
        out["sheet_hours_after_holds"], out["difference_after_holds"], out["state"] = after["sheet_hours"], after["difference_hours"], after["state"]
    return out


@dataclass
class Approval:
    id: str
    draft: payrun.PayRunDraft
    employees: list[str]
    invoices: dict[str, Path]
    emails: list[delivery.EmailDraft]
    created: dt.datetime
    done: bool = False


@dataclass
class PayrollService:
    workspace: XlsxWorkspace
    inbox: object
    mailer: object
    out_dir: Path
    accepted: set[str] = field(default_factory=set)
    capped: set[str] = field(default_factory=set)
    approvals: dict[str, Approval] = field(default_factory=dict)
    _reports: list[ApprovalReport] | None = None
    _notes: list[str] = field(default_factory=list)

    # ---------- shared state ----------
    def reports(self) -> list[ApprovalReport]:
        if self._reports is None:
            self._reports, self._notes = read_reports(self.inbox)
        return self._reports

    def _verify(self, start: dt.date, end: dt.date) -> tuple[list[Finding], list[Reconciliation]]:
        f = check_tasks(self.workspace, start, end) + check_history(self.workspace)
        return f, reconcile(self.workspace, self.reports(), f)

    @staticmethod
    def _period(start: str | None, end: str | None, today: dt.date) -> tuple[dt.date, dt.date]:
        if start and end:
            return dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        # default: the half-month that ended most recently
        if today.day > 15:
            return today.replace(day=1), today.replace(day=15)
        last = today.replace(day=1) - dt.timedelta(days=1)
        return last.replace(day=16), last

    # ---------- tools (read / calculate) ----------
    def list_team(self) -> dict:
        ws = self.workspace
        return {"today": str(ws.today), "usd_to_pkr": ws.pkr_rate, "employees": [
            {"name": e.name, "active": e.active, "email": e.email, "rates_usd_per_hour": e.rates,
             "fee": None if e.fee_type == "None" else f"{e.fee_type} {e.fee_value}",
             "work_accounts": [{"account": a.account, "project": a.project, "from": str(a.start) if a.start else None,
                                  "to": str(a.end) if a.end else None,
                                  "shared_with": [x.employee for x in ws.assignments if x.account == a.account and x.employee != e.name]}
                                 for a in ws.accounts_of(e.name)]}
            for e in ws.employees.values()]}

    def check_inbox(self) -> dict:
        self._reports = None
        reps = self.reports()
        ours = {a.account for a in self.workspace.assignments}
        mine = [r for r in reps if r.account in ours]
        return {"reports_for_our_accounts": [{"project": r.project, "account": r.account,
                                              "window": r.window, "approved_hours": r.hours, "tasks": r.tasks, "source": r.source} for r in sorted(mine, key=lambda r: (r.project, r.start))],
                "other_rows_ignored": len(reps) - len(mine), "skipped_messages": self._notes}

    def verify(self, start: str | None = None, end: str | None = None) -> dict:
        s, e = self._period(start, end, self.workspace.today)
        f, recs = self._verify(s, e)
        relevant = [r for r in recs if r.report.end >= s - dt.timedelta(days=20)]
        d = payrun.draft(self.workspace, s, e, f, recs, self.accepted, capped=self.capped)
        return {"period": f"{s} to {e}",
                "pay_run_status": [{"employee": l.employee, "status": l.status, "blocking_reasons": [r for r in l.reasons if "held back" not in r] if l.status != "ready" else [],
                                    "held_automatically": [f"{t.label} ({t.where()})" for t, _ in l.held]} for l in d.lines],
                "summary": {k: sum(x.severity == k for x in f) for k in ("error", "warn", "info")},
                "findings": [_slim(x) for x in f if x.severity != "info" and x.kind != "duplicate_payment"],
                "past_pay_run_problems": [x.message for x in f if x.kind == "duplicate_payment"],
                "info_findings": len([x for x in f if x.severity == "info"]),
                "client_comparison": [_compare(r, d) for r in relevant]}

    def employee_report(self, name: str, start: str | None = None, end: str | None = None) -> dict:
        ws = self.workspace
        match = next((n for n in ws.employees if n.lower() == name.lower()), None) or \
            next((n for n in ws.employees if name.lower() in n.lower()), None)
        if not match:
            return {"error": f"No employee called {name}. Team: {', '.join(ws.employees)}"}
        s, e = self._period(start, end, ws.today)
        f, recs = self._verify(s, e)
        tasks = [t for t in ws.tasks_of(match) if not t.archived]
        by_status: dict[str, list] = {}
        for t in tasks:
            by_status.setdefault(t.status or "(no status)", []).append(t)
        return {"employee": match, "live_tab_by_status": {k: {"tasks": len(v), "hours": round(sum(t.hours for t in v), 2)} for k, v in by_status.items()},
                "approved_unpaid_up_to_period_end": round(sum(t.hours for t in tasks if t.status == "Approved" and not t.paid and t.date and t.date <= e), 2),
                "findings": [dict(x.to_dict(), id=payrun.finding_id(x)) for x in f if x.employee == match or match in x.employee],
                "client_comparison": [dict(r.to_dict(), id=payrun.mismatch_id(r)) for r in recs if match in r.employees],
                "payment_history": [{"pay_run": p.pay_run, "project": p.project, "hours": p.company_hours, "gross_usd": p.gross, "payments_row": p.row}
                                    for p in ws.payments if p.employee == match]}

    def payment_history(self, name: str | None = None) -> dict:
        ws = self.workspace
        runs = [{"pay_run": r.pay_run, "employee": r.employee, "gross_usd": r.gross, "net_usd": r.net_usd, "net_pkr": r.net_pkr,
                 "transfer_date": str(r.transfer_date) if r.transfer_date else None, "status": r.status}
                for r in ws.payruns if not name or name.lower() in r.employee.lower()]
        return {"pay_runs": runs, "history_problems": [x.to_dict() for x in check_history(ws) if not name or name.lower() in x.employee.lower()]}

    def decide(self, finding_ids: list[str], decision: str) -> dict:
        """decision: accept (pay held tasks / allow a mismatch), pay_usual_minutes (unusual_minutes only), undo."""
        known = set()
        s, e = self._period(None, None, self.workspace.today)
        f, recs = self._verify(s, e)
        known |= {payrun.finding_id(x) for x in f} | {payrun.mismatch_id(r) for r in recs}
        bad = [i for i in finding_ids if i not in known]
        ok = [i for i in finding_ids if i in known]
        for i in ok:
            if decision == "accept":
                self.accepted.add(i)
            elif decision == "pay_usual_minutes" and i.startswith("unusual_minutes:"):
                self.capped.add(i)
            elif decision == "undo":
                self.accepted.discard(i)
                self.capped.discard(i)
        return {"recorded": ok, "decision": decision, "unknown_ids": bad, "accepted": sorted(self.accepted), "paid_at_usual_minutes": sorted(self.capped)}

    def draft_pay_run(self, start: str | None = None, end: str | None = None) -> dict:
        s, e = self._period(start, end, self.workspace.today)
        f, recs = self._verify(s, e)
        return payrun.draft(self.workspace, s, e, f, recs, self.accepted, capped=self.capped).to_dict()

    def prepare_payments(self, employees: list[str], start: str | None = None, end: str | None = None) -> dict:
        """Invoices + email drafts for the named employees, and an approval request.
        Nothing is written to the sheets and nothing is sent until the manager approves."""
        s, e = self._period(start, end, self.workspace.today)
        f, recs = self._verify(s, e)
        d = payrun.draft(self.workspace, s, e, f, recs, self.accepted, capped=self.capped)
        names = {l.employee for l in d.lines}
        chosen = [n for n in names if any(n.lower() == x.lower() or x.lower() in n.lower() for x in employees)]
        lines = [l for l in d.lines if l.employee in chosen]
        blocked = [l.employee for l in lines if l.status != "ready"]
        if blocked:
            return {"error": "Not ready: " + "; ".join(f"{l.employee}: {' '.join(l.reasons)}" for l in lines if l.status != "ready"),
                    "hint": "Resolve or accept these first (decide tool), then prepare again."}
        if not lines:
            return {"error": f"Nobody to pay among {employees}. Payable: {sorted(names)}"}
        paid_on = self.workspace.today
        inv, mails = {}, []
        for l in lines:
            pdf = delivery.invoice_pdf(d, l, self.workspace.owner, self.out_dir / "invoices", paid_on, self.workspace.company)
            inv[l.employee] = pdf
            mails.append(delivery.email_draft(d, l, self.workspace.owner, pdf, self.workspace.company))
        a = Approval(secrets.token_urlsafe(8), d, [l.employee for l in lines], inv, mails, dt.datetime.now())
        self.approvals[a.id] = a
        return {"approval_id": a.id, "status": "waiting_for_manager_approval", "pay_run": d.id,
                "payments": [l.to_dict() for l in lines], "emails": [m.to_dict() for m in mails],
                "total_pkr": sum(l.net_pkr for l in lines),
                "note": "The manager must click Approve. Approving writes the pay run to the sheets, stamps each task as paid and sends these emails."}

    # ---------- human-only action ----------
    def approve(self, approval_id: str) -> dict:
        a = self.approvals.get(approval_id)
        if not a or a.done:
            return {"error": "Unknown or already used approval."}
        log = payrun.commit(self.workspace, a.draft, a.employees, self.workspace.today)
        sent = self.mailer.send(a.emails)
        a.done = True
        return {"committed": log, "emails_sent_to": sent}

    def reject(self, approval_id: str) -> dict:
        a = self.approvals.pop(approval_id, None)
        return {"cancelled": bool(a)}
