"""Pay runs: draft -> (human approval) -> commit -> invoices and emails.

A draft is pure calculation and changes nothing. Committing writes the Payments and
PayRuns rows and stamps each paid task, exactly once: a task that is already paid, or a
pay run that already has rows for an employee, is refused. That makes the October-style
double payment impossible.
"""
from __future__ import annotations

import datetime as dt
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

from .checks import HOURS_TOLERANCE, Finding, Reconciliation
from .workspace import Task, XlsxWorkspace

HOLD_KINDS = {"duplicate_task", "already_paid", "missing_minutes"}   # held until accepted


def pay_run_id(start: dt.date, end: dt.date) -> str:
    return f"{start:%b}".upper() + f"_{start.day:02d}_{end.day:02d}"


@dataclass
class EmployeePay:
    employee: str
    email: str
    project: str
    rate: float
    tasks: list[Task]
    held: list[tuple[Task, str]]
    hours: float
    gross: float
    fee: float
    net_usd: float
    net_pkr: int
    status: str                      # ready | needs_review
    reasons: list[str] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)   # client report windows after holds/caps

    def to_dict(self) -> dict:
        return {"employee": self.employee, "project": self.project, "tasks": len(self.tasks), "hours": round(self.hours, 2),
                "usd_per_hour": self.rate, "gross_usd": round(self.gross, 2), "fee_usd": round(self.fee, 2),
                "net_usd": round(self.net_usd, 2), "net_pkr": self.net_pkr, "status": self.status, "reasons": self.reasons,
                "held_tasks": [{"ref": t.ref, "row": t.where(), "why": why} for t, why in self.held], "client_windows": self.mismatches}


@dataclass
class PayRunDraft:
    id: str
    start: dt.date
    end: dt.date
    pkr_rate: float
    lines: list[EmployeePay]
    accepted: set[str]

    @property
    def totals(self) -> dict:
        return {"employees": len(self.lines), "hours": round(sum(l.hours for l in self.lines), 2),
                "gross_usd": round(sum(l.gross for l in self.lines), 2), "net_pkr": sum(l.net_pkr for l in self.lines),
                "ready": sum(l.status == "ready" for l in self.lines)}

    def to_dict(self) -> dict:
        return {"pay_run": self.id, "period": f"{self.start:%d %b} - {self.end:%d %b %Y}", "usd_to_pkr": self.pkr_rate,
                "totals": self.totals, "lines": [l.to_dict() for l in self.lines], "accepted_findings": sorted(self.accepted)}


def mismatch_id(r: Reconciliation) -> str:
    return f"mismatch:{r.account}:{r.report.window}"


def finding_id(f: Finding) -> str:
    return f"{f.kind}:{f.employee}:{'|'.join(t.where() for t in f.tasks) or f.account or ''}"


def draft(ws: XlsxWorkspace, start: dt.date, end: dt.date, findings: list[Finding], recs: list[Reconciliation],
          accepted: set[str] | None = None, pkr_rate: float | None = None, capped: set[str] | None = None) -> PayRunDraft:
    """accepted: finding ids the manager accepted (held tasks are paid, mismatches allowed).
    capped: unusual_minutes finding ids to pay at the employee's usual minutes for that batch."""
    accepted, capped = accepted or set(), capped or set()
    run = pay_run_id(start, end)
    rate_pkr = pkr_rate or ws.pkr_rate
    holds: dict[int, str] = {}
    for f in findings:
        if f.kind in HOLD_KINDS and f.severity == "error" and finding_id(f) not in accepted:
            for t in f.tasks:
                holds[id(t)] = f.message
    cap: dict[int, float] = {}
    for f in findings:
        if f.kind == "unusual_minutes" and finding_id(f) in capped and f.typical_minutes:
            for t in f.tasks:
                cap[id(t)] = f.typical_minutes / 60

    def paid_hours(t: Task) -> float:
        return 0.0 if id(t) in holds else cap.get(id(t), t.hours)

    lines = []
    for e in ws.employees.values():
        if not e.active:
            continue
        for project, rate in e.rates.items():
            cands = [t for t in ws.tasks_of(e.name, project)
                     if not t.archived and t.status == "Approved" and not t.paid and t.date and t.date <= end and (t.minutes or 0) > 0]
            if not cands:
                continue
            pay = [t for t in cands if id(t) not in holds]
            held = [(t, holds[id(t)]) for t in cands if id(t) in holds]
            hours = round(sum(paid_hours(t) for t in pay), 2)
            gross = round(hours * rate, 2)
            fee = round(gross * e.fee_value / 100, 2) if e.fee_type.startswith("%") or e.fee_type.lower().startswith("percent") else \
                round(e.fee_value, 2) if e.fee_type.upper().startswith("USD") or e.fee_type.lower().startswith("fixed") else 0.0
            net = round(gross - fee, 2)
            reasons, windows = [], []
            if any(p.pay_run == run and p.employee == e.name and p.project == project for p in ws.payments):
                reasons.append(f"{run} already has a Payments row for {e.name} ({project}); it will not be paid twice.")
            for f in findings:
                if f.employee == e.name and f.severity == "error" and finding_id(f) not in accepted and f.kind not in HOLD_KINDS and f.kind != "duplicate_payment":
                    reasons.append(f.message)
            pay_days = {t.date for t in pay}
            for r in recs:
                if e.name not in r.employees or r.report.project != project or not any(r.report.start <= d_ <= r.report.end for d_ in pay_days):
                    continue
                adjusted = round(sum(paid_hours(t) for t in r.tasks), 2)     # after holds and caps
                diff = round(adjusted - r.report.hours, 2)
                windows.append({"id": mismatch_id(r), "account": r.account, "window": r.report.window, "shared_with": [x for x in r.employees if x != e.name],
                                "client_hours": r.report.hours, "sheet_hours": adjusted, "difference_hours": diff,
                                "state": "matches" if abs(diff) <= HOURS_TOLERANCE else "accepted" if mismatch_id(r) in accepted else "open"})
                if abs(diff) > HOURS_TOLERANCE and mismatch_id(r) not in accepted:
                    who = f"shared account {r.account} ({', '.join(r.employees)})" if len(r.employees) > 1 else f"account {r.account}"
                    reasons.append(f"The client approved {r.report.hours} h on {who} for {r.report.window}; the sheet claims {adjusted} h, "
                                   f"{abs(diff):.2f} h {'more' if diff > 0 else 'less'} than the client approved.")

            status = "needs_review" if reasons else "ready"
            if held:                                            # held tasks are simply not paid yet; not blocking
                reasons.append(f"{len(held)} task(s) held back and not included until you accept them.")
            lines.append(EmployeePay(e.name, e.email, project, rate, pay, held, hours, gross, fee, net, round(net * rate_pkr), status, reasons, windows))
    return PayRunDraft(run, start, end, rate_pkr, lines, accepted)


# ---------------- commit (only after approval) ----------------
class AlreadyPaid(Exception):
    pass


def commit(ws: XlsxWorkspace, d: PayRunDraft, employees: list[str], paid_on: dt.date) -> list[str]:
    """Write Payments/PayRuns rows and stamp the tasks as paid. Refuses anything that would
    pay a task or a (pay run, employee, project) twice. Returns a log of what was written."""
    lines = [l for l in d.lines if l.employee in employees]
    log = []
    for l in lines:
        if any(p.pay_run == d.id and p.employee == l.employee and p.project == l.project for p in ws.payments):
            raise AlreadyPaid(f"{d.id} already has a Payments row for {l.employee} ({l.project}).")
        if any(t.paid for t in l.tasks):
            raise AlreadyPaid(f"Some of {l.employee}'s tasks are already marked paid.")
    wb = openpyxl.load_workbook(ws.master_path)
    pay_ws, runs_ws = wb["Payments"], wb["PayRuns"]
    for l in lines:
        pay_ws.append([d.id, l.employee, l.project, d.start, d.end, l.hours, l.hours, 0, None, l.rate, l.gross, "OK", "Paid",
                       f"{len(l.tasks)} approved tasks counted by the payroll agent"])
        runs_ws.append([d.id, l.employee, l.gross, ws.employees[l.employee].fee_type, ws.employees[l.employee].fee_value, l.fee, None,
                        l.net_usd, d.pkr_rate, l.net_pkr, paid_on, "Y", "Paid", "agent"])
        log.append(f"{l.employee}: {l.hours} h, {l.net_usd:,.2f} USD = PKR {l.net_pkr:,}")
    wb.save(ws.master_path)
    by_sheet: dict[str, list[EmployeePay]] = {}
    for l in lines:
        by_sheet.setdefault(ws.employees[l.employee].sheet, []).append(l)
    for sheet, ls in by_sheet.items():
        path = ws.folder / "employees" / sheet
        wb = openpyxl.load_workbook(path)
        for l in ls:
            tab = wb[l.project]
            for t in l.tasks:
                tab.cell(row=t.row, column=7, value=f"Paid {paid_on.day} {paid_on:%b %Y} | {d.id}")
        wb.save(path)
    ws.reload()
    return log


def session_copy(src: Path, dst: Path) -> Path:
    """The web demo works on a private copy so visitors can't change each other's data."""
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("inbox"))
    return dst
