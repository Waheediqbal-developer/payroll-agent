"""Load the payroll workspace: master sheet, employee task logs, account assignments.

The layout mirrors a real Google Sheets setup (one master sheet plus one task log per
employee). `XlsxWorkspace` reads exported .xlsx files from a folder, which is how the demo
and the tests run; a Google Sheets backend only has to produce the same rows.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

TASK_HEADER = ["Date", "Task reference (ID or URL)", "Batch / notes", "Minutes", "Status", "Approval date", "Paid (automatic)"]
STATUSES = {"Approved", "Under-Review", "Rework", "Rejected", "Transferred Next"}


@dataclass
class Task:
    employee: str
    project: str
    tab: str               # live tab or archived tab such as Atlas_NOV
    row: int               # 1-based sheet row, so a person can find it
    date: dt.date | None
    ref: str
    batch: str
    minutes: float | None
    status: str
    approval_raw: object   # kept raw: typos such as "11/27/0206" are evidence
    approval: dt.date | None
    paid_note: str

    @property
    def archived(self) -> bool:
        return self.tab != self.project

    @property
    def paid(self) -> bool:
        return self.paid_note.startswith("Paid")

    @property
    def hours(self) -> float:
        return (self.minutes or 0) / 60

    @property
    def key(self) -> str:
        """Task identity: the id at the end of a URL, case-insensitive."""
        return self.ref.strip().rstrip("/").rsplit("/", 1)[-1].lower()

    @property
    def label(self) -> str:
        """Short form for messages: the task key of a URL, or the id as written."""
        r = self.ref.strip()
        return r.rstrip("/").rsplit("/", 1)[-1] if r.startswith("http") else r

    def where(self) -> str:
        return f"{self.tab} row {self.row}"


@dataclass
class Employee:
    name: str
    email: str
    sheet: str
    fee_type: str
    fee_value: float
    active: bool
    rates: dict[str, float] = field(default_factory=dict)   # project -> USD/hour


@dataclass
class Assignment:
    account: str
    label: str
    project: str
    employee: str
    start: dt.date | None
    end: dt.date | None

    def covers(self, day: dt.date) -> bool:
        return (self.start is None or self.start <= day) and (self.end is None or day <= self.end)


@dataclass
class PaymentRow:
    pay_run: str
    employee: str
    project: str
    start: dt.date | None
    end: dt.date | None
    company_hours: float
    sheet_hours: float
    usd_per_hour: float
    gross: float
    status: str
    row: int


@dataclass
class PayRunRow:
    pay_run: str
    employee: str
    gross: float
    net_usd: float
    pkr_rate: float
    net_pkr: float
    transfer_date: dt.date | None
    status: str
    row: int


def as_date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, str):
        m = re.fullmatch(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*", v)
        if m:
            try:
                d = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
                return d
            except ValueError:
                return None
    return None


def _f(v, default=0.0) -> float:
    try:
        return float(str(v).replace(",", "")) if v not in (None, "") else default
    except ValueError:
        return default


class XlsxWorkspace:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.master_path = self.folder / "master.xlsx"
        self.reload()

    # ---------- loading ----------
    def reload(self) -> None:
        wb = openpyxl.load_workbook(self.master_path, data_only=True)
        settings = {r[0]: r[1] for r in wb["Settings"].iter_rows(min_row=2, values_only=True) if r[0]}
        self.owner = settings.get("Your name (email signature)", "Manager")
        self.company = settings.get("Company", "the company")
        self.pkr_rate = _f(settings.get("Default USD to PKR rate"), 0)
        self.today = as_date(settings.get("Demo today")) or dt.date.today()

        self.employees: dict[str, Employee] = {}
        for r in wb["Employees"].iter_rows(min_row=2, values_only=True):
            if r[0]:
                self.employees[r[0]] = Employee(r[0], r[1] or "", r[2] or "", r[3] or "None", _f(r[4]), str(r[5]).upper() == "Y")
        for r in wb["Rates"].iter_rows(min_row=2, values_only=True):
            if r[0] in self.employees:
                self.employees[r[0]].rates[r[1]] = _f(r[2])
        self.assignments = [Assignment(str(r[0]).strip().upper(), r[1] or "", r[2], r[3], as_date(r[4]), as_date(r[5]))
                            for r in wb["Accounts"].iter_rows(min_row=2, values_only=True) if r[0]]
        self.payments = [PaymentRow(r[0], r[1], r[2], as_date(r[3]), as_date(r[4]), _f(r[5]), _f(r[6]), _f(r[9]), _f(r[10]), r[12] or "", i)
                         for i, r in enumerate(wb["Payments"].iter_rows(min_row=2, values_only=True), start=2) if r[0]]
        self.payruns = [PayRunRow(r[0], r[1], _f(r[2]), _f(r[7]), _f(r[8]), _f(r[9]), as_date(r[10]), r[12] or "", i)
                        for i, r in enumerate(wb["PayRuns"].iter_rows(min_row=2, values_only=True), start=2) if r[0]]
        self.tasks: list[Task] = []
        for e in self.employees.values():
            if e.sheet:
                self.tasks += self._load_tasks(e)

    def _load_tasks(self, e: Employee) -> list[Task]:
        path = self.folder / "employees" / e.sheet
        if not path.exists():
            return []
        wb = openpyxl.load_workbook(path, data_only=True)
        projects = set(e.rates)
        out = []
        for ws in wb.worksheets:
            project = next((p for p in projects if ws.title == p or ws.title.startswith(p + "_")), None)
            if not project:
                continue
            for i, r in enumerate(ws.iter_rows(min_row=2, max_col=7, values_only=True), start=2):
                if not r[1] and not r[0]:
                    continue
                out.append(Task(e.name, project, ws.title, i, as_date(r[0]), str(r[1] or "").strip(), str(r[2] or "").strip(),
                                _f(r[3], None), str(r[4] or "").strip(), r[5], as_date(r[5]), str(r[6] or "").strip()))
        return out

    # ---------- queries ----------
    def tasks_of(self, employee: str | None = None, project: str | None = None) -> list[Task]:
        return [t for t in self.tasks if (employee is None or t.employee == employee) and (project is None or t.project == project)]

    def employees_on(self, account: str, day: dt.date) -> list[str]:
        account = account.upper()
        return [a.employee for a in self.assignments if a.account == account and a.covers(day)]

    def accounts_of(self, employee: str) -> list[Assignment]:
        return [a for a in self.assignments if a.employee == employee]

