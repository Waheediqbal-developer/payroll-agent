"""Verification: task-level checks and account-level reconciliation with the client's reports.

Every finding names the employee, the exact sheet row and why it matters. Severities:
  error - must be resolved (or explicitly accepted) before paying
  warn  - unusual; a person should look, but it may be fine
  info  - recorded for the audit trail (e.g. already paid, historical)
"""
from __future__ import annotations

import datetime as dt
import itertools
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .reports import ApprovalReport
from .workspace import STATUSES, Task, XlsxWorkspace

HOURS_TOLERANCE = 0.05   # reports round each figure to 2 decimals


@dataclass
class Finding:
    kind: str
    severity: str
    employee: str
    message: str
    tasks: list[Task] = field(default_factory=list)
    hours_effect: float = 0.0     # how many paid hours this finding would add if ignored
    account: str | None = None
    typical_minutes: float | None = None   # unusual_minutes: what the task would usually take

    def to_dict(self) -> dict:
        return {"kind": self.kind, "severity": self.severity, "employee": self.employee, "message": self.message,
                "rows": [t.where() for t in self.tasks], "task_refs": [t.ref for t in self.tasks],
                "hours_effect": round(self.hours_effect, 2), "account": self.account}


@dataclass
class Reconciliation:
    report: ApprovalReport
    account: str
    employees: list[str]
    sheet_tasks: int
    sheet_hours: float
    by_employee: dict[str, float]
    explained_by: list[Finding]
    note: str = ""
    tasks: list[Task] = field(default_factory=list)

    @property
    def difference(self) -> float:
        return round(self.sheet_hours - self.report.hours, 2)

    @property
    def matches(self) -> bool:
        return abs(self.difference) <= HOURS_TOLERANCE

    def to_dict(self) -> dict:
        return {"account": self.account, "project": self.report.project, "window": self.report.window,
                "employees": self.employees, "client_hours": self.report.hours, "client_tasks": self.report.tasks,
                "sheet_hours": round(self.sheet_hours, 2), "sheet_tasks": self.sheet_tasks,
                "difference_hours": self.difference, "matches": self.matches,
                "by_employee": {k: round(v, 2) for k, v in self.by_employee.items()},
                "likely_explanation": [f.message for f in self.explained_by], "note": self.note, "source": self.report.source}


def typical_minutes(tasks: list[Task]) -> dict[tuple[str, str], tuple[float, float]]:
    """Per (employee, batch): (median, spread) of minutes, learned from the data itself.
    Fixed-length batches (e.g. 80 min) give spread 0; free-length batches give a wide range,
    so the same rule works for both without hard-coding any batch."""
    groups = defaultdict(list)
    for t in tasks:
        if t.minutes and t.batch:
            groups[(t.employee, t.batch)].append(t.minutes)
    per_emp = defaultdict(list)
    for t in tasks:
        if t.minutes:
            per_emp[t.employee].append(t.minutes)
    out = {}
    for key, vals in groups.items():
        if len(vals) >= 5:
            med = statistics.median(vals)
            mad = statistics.median([abs(v - med) for v in vals])
            out[key] = (med, mad)
    for emp, vals in per_emp.items():                      # fallback for batches with few rows
        med = statistics.median(vals)
        mad = statistics.median([abs(v - med) for v in vals])
        out[(emp, "*")] = (med, mad)
    return out


def _unusual(t: Task, typical) -> tuple[bool, float]:
    med, mad = typical.get((t.employee, t.batch)) or typical.get((t.employee, "*"), (None, None))
    if med is None or t.minutes is None:
        return False, 0
    if mad == 0:     # fixed-length batch
        return abs(t.minutes - med) >= 15, med
    return abs(t.minutes - med) > 3 * 1.4826 * mad + 10, med


def check_tasks(ws: XlsxWorkspace, period_start: dt.date, period_end: dt.date) -> list[Finding]:
    f: list[Finding] = []
    typical = typical_minutes(ws.tasks)
    for emp in ws.employees:
        tasks = ws.tasks_of(emp)
        live = [t for t in tasks if not t.archived]
        in_scope = [t for t in live if t.date and t.date <= period_end]

        # same task logged twice (within the live tab, or by two people)
        by_key = defaultdict(list)
        for t in live:
            if t.ref:
                by_key[t.key].append(t)
        for key, ts in by_key.items():
            if len(ts) > 1:
                f.append(Finding("duplicate_task", "error", emp, f"{ts[0].label} is entered {len(ts)} times ({', '.join(t.where() for t in ts)}). The client pays it once.",
                                 ts[1:], sum(t.hours for t in ts[1:] if t.status == "Approved")))

        # a task paid in an earlier run claimed again
        paid_before = {t.key: t for t in tasks if t.archived and t.paid}
        for t in live:
            if t.key in paid_before and t.ref:
                p = paid_before[t.key]
                f.append(Finding("already_paid", "error", emp, f"{t.label} ({t.where()}) was already paid: {p.paid_note} ({p.where()}).",
                                 [t], t.hours if t.status == "Approved" else 0))

        for t in in_scope:
            if not t.status:
                f.append(Finding("missing_status", "warn", emp, f"{t.label} ({t.where()}, {t.date:%d %b}) has no status, so it is not counted as approved.", [t]))
            elif t.status not in STATUSES:
                f.append(Finding("unknown_status", "warn", emp, f"{t.label} ({t.where()}) has status '{t.status}'.", [t]))
            if t.status == "Approved":
                if t.approval is None or t.approval.year < 2000 or t.approval > ws.today + dt.timedelta(days=1):
                    f.append(Finding("bad_approval_date", "warn", emp, f"{t.label} ({t.where()}) has approval date '{_show(t.approval_raw)}', which is not a valid date; it is still counted, but the date should be fixed.", [t]))
                elif t.date and t.approval < t.date:
                    f.append(Finding("approval_before_task", "warn", emp, f"{t.label} ({t.where()}) was approved on {t.approval:%d %b}, before its task date {t.date:%d %b}.", [t]))
            if t.minutes is None or t.minutes <= 0:
                f.append(Finding("missing_minutes", "warn" if t.status != "Approved" else "error", emp, f"{t.label} ({t.where()}) has no minutes.", [t]))
            else:
                odd, med = _unusual(t, typical)
                if odd:
                    f.append(Finding("unusual_minutes", "warn", emp, f"{t.label} ({t.where()}) is {t.minutes:g} min; {emp}'s '{t.batch or 'tasks'}' are usually about {med:g} min.",
                                     [t], (t.minutes - med) / 60 if t.status == "Approved" else 0, typical_minutes=med))

        # task id that doesn't follow this employee's usual pattern (e.g. ATX- among ATL-)
        shapes = Counter(_shape(t.ref) for t in tasks if t.ref)
        if shapes:
            common, n = shapes.most_common(1)[0]
            for t in tasks:
                if t.ref and _shape(t.ref) != common and n >= 10 and shapes[_shape(t.ref)] <= max(3, n // 20) and "task" not in t.ref.lower()[-5:]:
                    f.append(Finding("id_format", "info", emp, f"{t.label} ({t.where()}) doesn't follow the usual id pattern ({_example(tasks, common)}).", [t]))

        # archived rows with broken dates, for the audit trail
        for t in tasks:
            if t.archived and t.status == "Approved" and (t.approval is None or t.approval.year < 2000) and t.approval_raw:
                f.append(Finding("bad_approval_date", "info", emp, f"{t.label} ({t.where()}) has approval date '{_show(t.approval_raw)}' (archived, {t.paid_note or 'not paid'}).", [t]))

        # employee with work but no work account assigned
        if in_scope and not ws.accounts_of(emp):
            f.append(Finding("no_account", "error", emp, f"{emp} has tasks but no work account in the Accounts tab, so their hours can't be verified."))
    return f


def check_history(ws: XlsxWorkspace) -> list[Finding]:
    """Past pay runs: identical Payments rows and pay runs whose gross doesn't add up."""
    f = []
    seen = defaultdict(list)
    for p in ws.payments:
        seen[(p.pay_run, p.employee, p.project, p.start, p.end, round(p.company_hours, 2), round(p.gross, 2))].append(p)
    for key, rows in seen.items():
        if len(rows) > 1:
            extra = sum(r.gross for r in rows[1:])
            f.append(Finding("duplicate_payment", "error", key[1],
                             f"{key[0]}: the same {key[2]} payment ({key[5]} h, {key[6]:,.2f} USD) appears {len(rows)} times in Payments (rows {', '.join(str(r.row) for r in rows)}). "
                             f"That adds {extra:,.2f} USD to the pay run.", hours_effect=sum(r.company_hours for r in rows[1:])))
    return f


def _show(v) -> str:
    return v.strftime("%d %b %Y") if isinstance(v, (dt.date, dt.datetime)) else str(v)


def _shape(ref: str) -> str:
    """ATL-104823 -> ATL-9 (letters kept, so ATX- stands out among ATL-);
    URLs -> url_task; free text keeps its words."""
    r = ref.strip().rsplit("/", 1)[-1]
    if r.endswith("_task"):
        return "url_task"
    return re.sub(r"\d+", "9", r)


def _example(tasks, shape) -> str:
    return next(t.ref for t in tasks if t.ref and _shape(t.ref) == shape)


# ---------------- reconciliation ----------------
def reconcile(ws: XlsxWorkspace, reports: list[ApprovalReport], findings: list[Finding]) -> list[Reconciliation]:
    out = []
    ours = {a.account for a in ws.assignments}
    for r in reports:
        acct = r.account
        if acct not in ours:
            continue                                        # other vendors' accounts in a shared report
        days = [r.start + dt.timedelta(days=i) for i in range((r.end - r.start).days + 1)]
        emps = sorted({e for d in days for e in ws.employees_on(acct, d)})
        counted, by_emp, seen = [], defaultdict(float), set()
        for t in ws.tasks:
            if t.project != r.project or t.status != "Approved" or not t.date or not (r.start <= t.date <= r.end):
                continue
            if t.employee not in ws.employees_on(acct, t.date):
                continue
            if t.archived and not t.paid:                   # "Carried forward" copies: the live row is the claim
                continue
            counted.append(t)
            by_emp[t.employee] += t.hours
        hours = sum(t.hours for t in counted)
        rec = Reconciliation(r, acct, emps, len(counted), hours, dict(by_emp), [], tasks=counted)
        if not rec.matches:
            rec.explained_by = _explain(rec, counted, findings)
            if not rec.explained_by:
                rec.note = "No flagged task explains this difference; compare the task list with the client's records for this window."
            elif abs(sum(f.hours_effect for f in rec.explained_by) - rec.difference) > HOURS_TOLERANCE:
                rest = round(rec.difference - sum(f.hours_effect for f in rec.explained_by), 2)
                rec.note = f"The flagged tasks explain part of it; {rest:+.2f} h is still unexplained (possibly tasks marked approved on the sheet that the client has not approved)."
        out.append(rec)
    return sorted(out, key=lambda x: (x.report.project, x.account, x.report.start))


def _explain(rec: Reconciliation, counted: list[Task], findings: list[Finding]) -> list[Finding]:
    """Findings touching this account's tasks in this window whose hour effects best add up to
    the difference. Small search: there are rarely more than a handful of candidates."""
    keys = {id(t) for t in counted}
    cands = [f for f in findings if f.hours_effect and any(id(t) in keys for t in f.tasks)]
    if rec.report.received:                                 # approved after the client sent this report
        received = rec.report.received.date()
        late = [t for t in counted if t.approval and t.approval >= received and not t.paid]
        if late:
            cands.append(Finding("approved_after_report", "info", ", ".join(sorted({t.employee for t in late})),
                                 f"{len(late)} task{'s were' if len(late) > 1 else ' was'} approved on the sheet after the client's report was sent "
                                 f"({', '.join(t.label for t in late[:4])}{'…' if len(late) > 4 else ''}), so the client hasn't confirmed {'them' if len(late) > 1 else 'it'} yet.",
                                 late, sum(t.hours for t in late), rec.account))
    if not cands:
        return []
    best, best_gap = [], abs(rec.difference)
    for n in range(1, min(len(cands), 6) + 1):
        for combo in itertools.combinations(cands, n):
            gap = abs(rec.difference - sum(f.hours_effect for f in combo))
            if gap < best_gap - 1e-9:
                best, best_gap = list(combo), gap
        if best_gap <= HOURS_TOLERANCE:
            break
    return best
