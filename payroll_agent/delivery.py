"""Invoices (PDF) and payment emails sent from the agent's own mailbox.

Emails are only ever sent by `send`, which the web app calls after the manager approves
the exact list of drafts. In the demo, `OutboxMailer` writes .eml files instead.
"""
from __future__ import annotations

import datetime as dt
import email.message
import email.utils
import smtplib
from dataclasses import dataclass
from pathlib import Path

from fpdf import FPDF

from .payrun import EmployeePay, PayRunDraft

INK, MUTED, RULE = (20, 38, 58), (83, 100, 119), (198, 210, 219)


def invoice_pdf(d: PayRunDraft, line: EmployeePay, owner: str, out_dir: Path, paid_on: dt.date, company: str = "") -> Path:
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, 18)
    pdf.add_page()
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 10, "Payment statement", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*MUTED)
    pdf.cell(0, 6, f"{d.id}  |  {d.start:%d %b} - {d.end:%d %b %Y}  |  issued {paid_on:%d %b %Y}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(95, 6, "Paid to")
    pdf.cell(0, 6, "From", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(95, 6, line.employee)
    pdf.cell(0, 6, company or owner, new_x="LMARGIN", new_y="NEXT")
    pdf.cell(95, 6, line.email)
    pdf.cell(0, 6, f"Project: {line.project}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    rows = [("Approved tasks", f"{len(line.tasks)}"), ("Approved hours", f"{line.hours:.2f}"), ("Rate", f"{line.rate:.2f} USD / hour"),
            ("Gross", f"{line.gross:,.2f} USD")]
    if line.fee:
        rows.append(("Fee", f"-{line.fee:,.2f} USD"))
    rows += [("Net", f"{line.net_usd:,.2f} USD"), ("Exchange rate", f"1 USD = {d.pkr_rate:g} PKR")]
    for k, v in rows:
        pdf.set_font("Helvetica", "", 11)
        pdf.cell(60, 7, k)
        pdf.cell(0, 7, v, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_draw_color(*RULE)
    pdf.line(pdf.l_margin, pdf.get_y() + 1, pdf.w - pdf.r_margin, pdf.get_y() + 1)
    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(60, 9, "Amount paid")
    pdf.cell(0, 9, f"PKR {line.net_pkr:,}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, "Tasks included", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(*MUTED)
    for w, h in [(24, "Date"), (84, "Task"), (60, "Batch"), (0, "Minutes")]:
        pdf.cell(w, 5, h, align="R" if h == "Minutes" else "L")
    pdf.ln()
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*INK)
    for t in sorted(line.tasks, key=lambda t: (t.date, t.row)):
        ref = t.ref.rsplit("/", 1)[-1]
        pdf.cell(24, 5, f"{t.date:%d %b %Y}")
        pdf.cell(84, 5, ref[:46])
        pdf.cell(60, 5, t.batch[:38])
        pdf.cell(0, 5, f"{t.minutes:g}", align="R", new_x="LMARGIN", new_y="NEXT")
    if line.held:
        pdf.ln(3)
        pdf.set_text_color(*MUTED)
        pdf.multi_cell(0, 5, f"{len(line.held)} task(s) are not included yet and will be reviewed: "
                             + "; ".join(t.ref.rsplit('/', 1)[-1] for t, _ in line.held))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{d.id}_{line.employee.replace(' ', '_')}.pdf"
    pdf.output(str(path))
    return path


@dataclass
class EmailDraft:
    to: str
    subject: str
    body: str
    attachment: Path | None

    def to_dict(self) -> dict:
        return {"to": self.to, "subject": self.subject, "body": self.body, "attachment": self.attachment.name if self.attachment else None}


def email_draft(d: PayRunDraft, line: EmployeePay, owner: str, invoice: Path | None, company: str = "") -> EmailDraft:
    first = line.employee.split()[0]
    held = f"\n{len(line.held)} task(s) are still being checked and will be included in a later payment if confirmed.\n" if line.held else ""
    body = f"""Hi {first},

Your payment for {d.start:%d %b} - {d.end:%d %b %Y} ({d.id}) has been sent.

  Project:         {line.project}
  Approved tasks:  {len(line.tasks)}
  Approved hours:  {line.hours:.2f}
  Rate:            {line.rate:.2f} USD / hour
  Net:             {line.net_usd:,.2f} USD
  Amount (PKR):    {line.net_pkr:,}  (1 USD = {d.pkr_rate:g} PKR)
{held}
The attached statement lists every task included. If anything looks wrong, reply to this email.

Thanks for your work,
{owner}{chr(10) + company if company else ""}
(sent by the payroll assistant)
"""
    return EmailDraft(line.email, f"Payment sent: {d.id} ({line.hours:.2f} h, PKR {line.net_pkr:,})", body, invoice)


def _message(sender: str, draft: EmailDraft) -> email.message.EmailMessage:
    m = email.message.EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, draft.to, draft.subject
    m["Date"] = email.utils.formatdate(localtime=True)
    m.set_content(draft.body)
    if draft.attachment:
        m.add_attachment(draft.attachment.read_bytes(), maintype="application", subtype="pdf", filename=draft.attachment.name)
    return m


class SmtpMailer:
    """Sends from the agent's dedicated Gmail account (app password from the environment)."""

    def __init__(self, user: str, password: str, host: str = "smtp.gmail.com", port: int = 465):
        self.user, self.password, self.host, self.port = user, password, host, port

    def send(self, drafts: list[EmailDraft]) -> list[str]:
        with smtplib.SMTP_SSL(self.host, self.port) as s:
            s.login(self.user, self.password)
            for d in drafts:
                s.send_message(_message(self.user, d))
        return [d.to for d in drafts]


class OutboxMailer:
    """Demo: 'sent' emails are written to a folder instead of leaving the machine."""

    def __init__(self, folder: Path, sender: str = "payroll.agent.demo@example.com"):
        self.folder, self.sender = Path(folder), sender

    def send(self, drafts: list[EmailDraft]) -> list[str]:
        self.folder.mkdir(parents=True, exist_ok=True)
        for i, d in enumerate(drafts):
            (self.folder / f"{i + 1:02d}_{d.to.split('@')[0]}.eml").write_bytes(bytes(_message(self.sender, d)))
        return [d.to for d in drafts]
