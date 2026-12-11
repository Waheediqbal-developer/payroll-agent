# Payroll agent: payroll that checks itself before anyone is paid

An AI agent for month-end payroll at a services company. Employees log their tasks in their own sheets, and the client reports which hours it approved. The agent:

1. reads the client's reports from its own inbox,
2. checks every employee's tasks against them,
3. explains each difference down to the sheet row,
4. prepares statements and payment emails.

Nothing is paid or sent until the manager clicks **Approve**.

**[Live demo](https://payroll-agent-phi.vercel.app)** · demo company: *Nimbus AI* (fictional)

![CI](https://github.com/Waheediqbal-developer/payroll-agent/actions/workflows/ci.yml/badge.svg)

## The problem

The team delivers task-based work for a client on several projects:

- Each employee logs every task in their own sheet: date, task id, minutes and status.
- The client approves work per *work account*, not per person, and reports approved hours differently per project: a spreadsheet twice a month, or a summary email per account.
- Several employees can share one account.

At month end, all of this has to be matched up before anyone is paid. A single mistake costs real money. For example, one payment recorded twice adds a whole extra month of pay for that person. The demo history contains exactly that, and the agent finds it.

## How it works

```
agent inbox ──► report parsers ──► approved hours per account and period
                                              │
employee sheets ──► task checks ──────────────┤──► reconciliation (shared accounts summed)
                                              │          │
                                              ▼          ▼
                              findings with sheet rows + likely cause of each difference
                                              │
                              manager decides (accept / hold / pay usual length)
                                              │
                              draft pay run ──► statements + emails ──► [Approve] ──► sheets updated, emails sent
```

- **Deterministic core, AI on top.** Parsing, checks, matching and money are plain Python (`payroll_agent/`), so every number can be traced and tested. The language model (Groq `gpt-oss-120b`, Gemini as fallback) chooses tools and explains results. It never computes or invents figures.
- **A human gate in code, not just in the prompt.** The model's tools can read, calculate and *prepare*. Committing a pay run and sending emails happen only through the Approve endpoint, which only a person can reach, and each approval works once. A test asserts that the model cannot call `approve`.
- **Never pay twice.** A task already marked paid, or an employee who already has a row for this pay run, is refused at commit time.
- **Checks learn from the data.** Fixed-length and variable-length work use the same rule: a robust median and spread per employee and batch. A 110-minute task in an 80-minute batch is flagged, while normal variation in free-length work is not. Unusual length is a warning, never a block.
- **Differences are explained, not just reported.** For each account and period that doesn't match, the agent searches the flagged tasks for the combination that accounts for the difference: duplicates, re-claimed paid tasks, inflated minutes, or tasks approved after the client's report was sent. Whatever is left is reported as unexplained.
- **Provider fallback that survives tool calls.** If Groq hits its rate limit mid-conversation, the client moves to the next model or to Gemini, rewriting earlier tool calls to each provider's rules (Gemini thought signatures).
- **Stateless demo.** Serverless requests land on different instances, so the browser carries the visitor's own demo state, and the server rebuilds the same result from it on every request.

### Checks

| Check | Severity | What happens |
|---|---|---|
| Same task entered twice | error | duplicate held back |
| Task already paid in an earlier pay run | error | held back |
| Client's hours differ from the sheets (per account and period) | error | blocks the employee until resolved or accepted |
| Payment recorded twice in an earlier pay run | error | reported in the history |
| No work account assigned | error | blocks the employee |
| Approval date not a valid date (e.g. year `0206`) | warn | counted, date should be fixed |
| Approved before the task date | warn | shown |
| Unusual length for that employee and batch | warn | option to pay the usual length |
| Missing status or minutes | warn | not counted |
| Task id that breaks the usual pattern | info | recorded |

## Evaluation

Runs on every push in CI (`python -m eval.run_eval`), no API key needed:

| | Result |
|---|---|
| Known problems in the demo data (14) | **14/14 found**, 100% precision |
| Injected mistakes (7 types, one at a time) | **343/348 detected (98.6%)**, 0 false alarms on untouched rows |
| Duplicates, re-claimed paid tasks, bad dates, missing status, early approvals, changed client hours | all detected |
| Inflated minutes | 45/50; the misses are moderate increases on variable-length tasks, where those lengths also occur naturally |

`python -m eval.run_eval --agent` checks the model's answers to five questions. Each answer must use the right tool, contain the facts, and never claim that someone was paid or emailed.

## Demo data

*Nimbus AI*, its employees, projects (Atlas, Beacon), work accounts, rates, payment history, task ids and the client's report formats are all fictional. Realistic task patterns (dates, lengths, statuses and data-entry quirks) were kept so that the checks face real-world messiness. `data/demo/seeded_issues.json` lists the problems in the demo data.

## Run it

```bash
pip install -r requirements-dev.txt
pytest -q
python -m eval.run_eval
GROQ_API_KEY=... uvicorn index:app --reload      # http://localhost:8000
```

### Real use

- **Inbox:** a dedicated mailbox for the agent. Forward the client's reports to it. `ImapInbox` reads it read-only and `SmtpMailer` sends the approved emails, both with an app password from the environment.
- **Accounts:** the `Accounts` tab maps each work account to the employees using it, with from/to dates.
- **Report formats:** each client format is one small parser in `reports.py`.
- **Sheets:** the demo reads exported `.xlsx` files. A Google Sheets backend only has to return the same rows.

## License

MIT. Demo data is fictional.
