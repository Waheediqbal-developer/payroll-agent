"""Read the client's approval reports from the agent's inbox.

Two formats arrive:
  * a spreadsheet ("CLIENT APPROVED HOURS") with one row per work account: approved tasks
    and approved hours for a period named in the title or file name;
  * a summary email per account: "Approved tasks: N / Approved hours: X" for a window
    such as "Nov 26-Dec 5".

Both become `ApprovalReport` rows: account, project, window, tasks, approved hours. The inbox
is a folder of .eml files (demo, tests) or an IMAP mailbox (real use). Report layouts differ
between clients, so each format is one small parser.
"""
from __future__ import annotations

import datetime as dt
import email
import email.policy
import email.utils
import imaplib
import io
import re
from dataclasses import dataclass
from pathlib import Path

import openpyxl

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


@dataclass
class ApprovalReport:
    source: str            # which email / file it came from
    project: str
    account: str           # work account code, e.g. WA-02
    start: dt.date
    end: dt.date
    tasks: int | None
    hours: float
    received: dt.datetime | None = None

    @property
    def window(self) -> str:
        return f"{self.start:%d %b}-{self.end:%d %b %Y}"


@dataclass
class Mail:
    id: str
    subject: str
    sender: str
    date: dt.datetime | None
    body: str
    attachments: list[tuple[str, bytes]]


# ---------------- inboxes ----------------
def _parse(raw: bytes, mid: str) -> Mail:
    m = email.message_from_bytes(raw, policy=email.policy.default)
    body = m.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    if body is not None and body.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    atts = [(p.get_filename(), p.get_payload(decode=True)) for p in m.iter_attachments() if p.get_filename()]
    try:
        date = email.utils.parsedate_to_datetime(m["Date"]) if m["Date"] else None
    except (TypeError, ValueError):
        date = None
    return Mail(mid, str(m["Subject"] or ""), str(m["From"] or ""), date, text, atts)


class FolderInbox:
    """A folder of .eml files; used by the demo and the tests."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def messages(self) -> list[Mail]:
        return [_parse(p.read_bytes(), p.name) for p in sorted(self.folder.glob("*.eml"))]


class ImapInbox:
    """The agent's own mailbox. Use a dedicated account with an app password; credentials
    come from the environment. Opened read-only: the agent never changes the inbox."""

    def __init__(self, user: str, password: str, host: str = "imap.gmail.com", folder: str = "INBOX", limit: int = 200):
        self.user, self.password, self.host, self.folder, self.limit = user, password, host, folder, limit

    def messages(self) -> list[Mail]:
        with imaplib.IMAP4_SSL(self.host) as box:
            box.login(self.user, self.password)
            box.select(self.folder, readonly=True)
            _, data = box.search(None, "ALL")
            ids = data[0].split()[-self.limit:]
            out = []
            for i in ids:
                _, msg = box.fetch(i, "(RFC822)")
                out.append(_parse(msg[0][1], i.decode()))
            return out


# ---------------- period parsing ----------------
def _year_for(month: int, received: dt.datetime | None) -> int:
    ref = (received or dt.datetime.now()).date()
    return ref.year - 1 if month > ref.month + 1 else ref.year   # a December report read in January


def parse_window(text: str, received: dt.datetime | None = None) -> tuple[dt.date, dt.date] | None:
    """'Nov 16-Nov 25', 'Nov 26-Dec 5', 'December 1-15', 'November_16-30' -> dates."""
    t = text.replace("_", " ")
    for m in re.finditer(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*[-–]\s*(?:([A-Za-z]{3,9})\.?\s+)?(\d{1,2})", t):
        if m.group(1)[:3].lower() not in MONTHS:
            continue
        m1 = MONTHS[m.group(1)[:3].lower()]
        m2 = MONTHS.get((m.group(3) or m.group(1))[:3].lower(), m1)
        y1 = _year_for(m1, received)
        y2 = y1 + 1 if m2 < m1 else y1
        try:
            return dt.date(y1, m1, int(m.group(2))), dt.date(y2, m2, int(m.group(4)))
        except ValueError:
            return None
    return None


_PROJECT = re.compile(r"Project\s+([A-Z][\w-]+)")


# ---------------- report parsers ----------------
def parse_hours_xlsx(data: bytes, name: str, received: dt.datetime | None, subject: str = "") -> list[ApprovalReport]:
    ws = openpyxl.load_workbook(io.BytesIO(data), data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    if not rows or str(rows[0][0] or "").strip().upper() != "CLIENT APPROVED HOURS":
        return []
    title = str(rows[1][0] or "") if len(rows) > 1 else ""
    window = parse_window(title, received) or parse_window(name, received) or parse_window(subject, received)
    proj = _PROJECT.search(title) or _PROJECT.search(subject) or re.match(r"([A-Za-z]+)_", name)
    if not window or not proj:
        return []
    header = next(i for i, r in enumerate(rows) if r and str(r[0]).strip() == "Account")
    cols = {str(c).strip(): j for j, c in enumerate(rows[header]) if c}
    out = []
    for r in rows[header + 1:]:
        if not r or not r[0]:
            continue
        tasks = r[cols["Approved tasks"]] if "Approved tasks" in cols else None
        out.append(ApprovalReport(name, proj.group(1), str(r[0]).strip().upper(), *window,
                                  int(tasks) if tasks is not None else None, round(float(r[cols["Approved hours"]] or 0), 2), received))
    return out


_HOURS = re.compile(r"Approved hours:\s*([\d.]+)", re.I)
_TASKS = re.compile(r"Approved tasks:\s*(\d+)", re.I)
_ACCOUNT = re.compile(r"\baccount\s+([A-Z]{1,4}-\d{1,4})\b", re.I)
_WINDOW = re.compile(r"\bfor\s+([A-Za-z]{3,9}\s+\d{1,2}\s*[-–]\s*(?:[A-Za-z]{3,9}\s+)?\d{1,2})")


def parse_summary_email(mail: Mail) -> list[ApprovalReport]:
    text = mail.body
    h, a, w, p = _HOURS.search(text), _ACCOUNT.search(text), _WINDOW.search(text), _PROJECT.search(text)
    if not (h and a and w and p):
        return []
    window = parse_window(w.group(1), mail.date)
    if not window:
        return []
    t = _TASKS.search(text)
    return [ApprovalReport(mail.subject, p.group(1), a.group(1).upper(), *window, int(t.group(1)) if t else None, float(h.group(1)), mail.date)]


def read_reports(inbox) -> tuple[list[ApprovalReport], list[str]]:
    """All approval reports in the inbox; the newest copy wins per (account, project, window).
    Returns (reports, notes about messages that were skipped)."""
    reports, notes = [], []
    for mail in inbox.messages():
        found = []
        for name, data in mail.attachments:
            if name.lower().endswith(".xlsx"):
                found += parse_hours_xlsx(data, name, mail.date, mail.subject)
        found += parse_summary_email(mail)
        if not found:
            notes.append(f"Skipped '{mail.subject}' ({mail.id}): not an approval report")
        reports += found
    latest: dict[tuple, ApprovalReport] = {}
    for r in sorted(reports, key=lambda r: r.received or dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
        latest[(r.account, r.project, r.start, r.end)] = r
    return list(latest.values()), notes
