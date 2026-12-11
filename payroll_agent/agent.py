"""Tool-calling agent over PayrollService.

The model decides which tools to call and explains the results; every number it states
comes from a tool result. Paying and emailing require the manager's click (see service.py).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from .llm import LLMClient, LLMError
from .service import PayrollService

log = logging.getLogger(__name__)

SYSTEM = """You are the payroll assistant for {owner} at {company}. The company's employees deliver task-based work on
client projects. Each employee logs every task (date, task id, minutes, status) in their own sheet. The client reports
approved hours per work account (codes such as WA-02): by spreadsheet for some projects, by summary email for others.
Several employees can share one work account. Employees are paid per approved hour at their own rate, in USD converted
to PKR.

Today is {today}. The default pay period is {period}.

How to work:
- Use the tools for every fact and number. Never estimate or invent hours, money, names or task ids.
- To check a pay period: call verify. What blocks payment is in pay_run_status.blocking_reasons; report those per employee,
  most serious first, naming the sheet row and task id. Differences with the client's approved hours matter most: money
  would be paid for work the client has not approved (or vice versa); say which flagged tasks explain each difference.
- In client_comparison, "as logged" counts every row on the sheet; "after holds" leaves out the held tasks and applies
  the manager's decisions. Use the after-holds numbers for what still blocks payment, and say which one you quote.
- Duplicate tasks and tasks already paid are held back automatically (held_automatically); they don't block, they just
  aren't paid. Warnings such as unusual minutes don't block on their own.
- past_pay_run_problems are about earlier pay runs. Mention them only when asked about history or double payments, and
  never as a blocker for the current pay run.
- Only the manager decides. Offer only the options that fit the problem:
  * difference with the client: accept the difference (pay the sheet's hours), or keep the employee blocked until fixed;
  * unusual minutes: pay the usual minutes, or leave it as logged;
  * held duplicate or already-paid task: keep it held (default), or pay it anyway.
  Use the decide tool only when the manager has told you what to do, with the exact ids from the tool results.
- Describe differences in words, as the tools do ("2.00 h more than the client approved"), not with plus or minus signs.
- prepare_payments creates invoices and email drafts and asks the manager to approve. You cannot pay anyone or send any
  email yourself; after preparing, tell the manager to review and click Approve.
- Be brief and concrete: a sentence or two, then short bullet lists. No tables and no headings. Money: USD with
  2 decimals, PKR with thousands separators.
"""


def _tool(name: str, desc: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


PERIOD = {"start": {"type": "string", "description": "YYYY-MM-DD, optional (default: latest half-month)"},
          "end": {"type": "string", "description": "YYYY-MM-DD, optional"}}

TOOLS = [
    _tool("list_team", "Employees, rates, fees and which work accounts each one uses (including shared accounts)."),
    _tool("check_inbox", "Read the client's approval reports from the agent's inbox (spreadsheets and summary emails)."),
    _tool("verify", "Check every employee's sheet for a pay period and compare with the client's approved hours.", PERIOD),
    _tool("employee_report", "Everything about one employee: tasks by status, unpaid approved hours, problems, comparison with the client, payment history.",
          {"name": {"type": "string"}, **PERIOD}, ["name"]),
    _tool("payment_history", "Past pay runs and problems in them (e.g. a payment recorded twice).", {"name": {"type": "string", "description": "optional employee"}}),
    _tool("decide", "Record the manager's decision on findings or differences with the client, using ids from verify.",
          {"finding_ids": {"type": "array", "items": {"type": "string"}},
           "decision": {"type": "string", "enum": ["accept", "pay_usual_minutes", "undo"]}}, ["finding_ids", "decision"]),
    _tool("draft_pay_run", "Calculate the pay run (hours, USD, PKR, held tasks, who is ready) without changing anything.", PERIOD),
    _tool("prepare_payments", "Create invoices and payment email drafts for ready employees and request the manager's approval.",
          {"employees": {"type": "array", "items": {"type": "string"}}, **PERIOD}, ["employees"]),
]


@dataclass
class AgentTurn:
    answer: str
    steps: list[dict] = field(default_factory=list)
    approval: dict | None = None
    provider: str | None = None


class PayrollAgent:
    def __init__(self, service: PayrollService, llm: LLMClient, max_steps: int = 8):
        self.service, self.llm, self.max_steps = service, llm, max_steps
        self.history: list[dict] = []

    def _system(self) -> str:
        ws = self.service.workspace
        s, e = self.service._period(None, None, ws.today)
        return SYSTEM.format(owner=ws.owner, company=ws.company, today=f"{ws.today:%A %d %B %Y}", period=f"{s:%d %b} - {e:%d %b %Y}")

    def _call(self, name: str, args: dict) -> dict:
        fn = getattr(self.service, name, None)
        if name not in {t["function"]["name"] for t in TOOLS} or fn is None:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**args)
        except TypeError as e:
            return {"error": f"bad arguments for {name}: {e}"}
        except Exception as e:                       # a tool failure is reported to the model, not raised
            log.exception("tool %s failed", name)
            return {"error": f"{type(e).__name__}: {e}"}

    def ask(self, question: str, history: list[dict] | None = None) -> AgentTurn:
        """history: earlier user/assistant turns (the web demo keeps them in the browser)."""
        prior = [{"role": h["role"], "content": str(h["content"])[:4000]} for h in (history if history is not None else self.history)[-12:]
                 if h.get("role") in ("user", "assistant") and h.get("content")]
        msgs = [{"role": "system", "content": self._system()}, *prior, {"role": "user", "content": question}]
        steps, approval, provider = [], None, None
        for _ in range(self.max_steps):
            msg = self.llm.complete(msgs, TOOLS)
            provider = msg.get("_provider", provider)
            calls = msg.get("tool_calls") or []
            if not calls:
                answer = (msg.get("content") or "").strip()
                self.history += [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
                return AgentTurn(answer, steps, approval, provider)
            msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = self._call(name, args)
                if name == "prepare_payments" and "approval_id" in result:
                    approval = result
                steps.append({"tool": name, "args": args, "ok": "error" not in result})
                msgs.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result, default=str)[:24000]})
        raise LLMError("The assistant needed too many steps; try a narrower question.")
