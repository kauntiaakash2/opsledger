# OpsLedger

A support agent that answers from policy documents, issues refunds on a real database after human approval, and never refunds an order twice.

**Live app:** _add the link after deploying_

Try the five preset buttons first. Every visitor gets a private copy of the demo data, and **Reset demo data** gives you a new one.

## Run it

Needs Python 3.13 and a Gemini API key.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env    # then add your GEMINI_API_KEY
.venv/bin/uvicorn app.main:app --port 8000
```

| What | Command |
|---|---|
| Evals against the live model (15 cases) | `.venv/bin/python -m evals.run` |
| Tests without the model | `.venv/bin/python -m pytest` |

## How it works

```
message -> agent.py (at most 6 model calls) -> tools.py (typed tools)
                                                |- kb.py       BM25 search over 11 policies
                                                |- rules.py    eligibility, fees, windows (pure code)
                                                '- approvals   a pending row, nothing changed yet
Approve click -> executor.py -> reserve refund -> cancel shipment -> pay -> finish, or undo and escalate
```

| File | Job |
|---|---|
| `policies/*.md` | 11 policy documents, split into sections that get cited |
| `app/kb.py` | Loads the sections and ranks them by keyword (BM25), and always returns amendments with the rule they change |
| `app/rules.py` | The eligibility engine: every window, tier rule and rupee figure |
| `app/tools.py` | Tool argument types, order lookup, eligibility check, refund proposal |
| `app/executor.py` | Runs after approval: idempotency, retries, undo, escalation, restart recovery |
| `app/backends.py` | Simulated order service, carrier and payment provider, plus the Chaos Mode faults |
| `app/agent.py` | System prompt, agent loop, citation checks, code-written money messages |
| `app/llm.py` | Gemini client with timeouts, fallback model and a daily call limit |
| `app/db.py`, `app/seed.py` | SQLite tables and seed data (28 orders, 12 accounts, 5 past refunds) |
| `app/main.py`, `app/static/index.html` | API and the one-screen UI |
| `evals/` | Eval cases, runner and saved transcripts |

### Why an order can't be refunded twice

1. One atomic `UPDATE` moves an approval from `pending` to `executing`, so only one click wins.
2. A unique database index allows one live refund per order, whichever approval or chat it came from.
3. Each payment has an idempotency key. The provider pays a key once.
4. After a timeout, the key is closed at the provider. If money had moved, the refund is finished. If not, the key can never pay later, and the shipment is reinstated.

### What the model can't do

- Pass an amount, tier, date or approval. The tools have no such fields and reject unknown ones.
- Claim a fault for the customer. `defective` and `wrong_item` need the user's exact words from the chat, and a message that points to an order note doesn't count.
- Cite a source that no tool returned. Lines with figures or policy decisions must carry a citation. After two failed rewrites, the reply is withheld and escalated.
- Announce a refund. Code writes the proposal, refusal, review and result messages.

### Conflicting rules

- The 15% restocking fee after day 14 conflicts with the Enterprise and EU fee waivers.
- The 60-day Enterprise window conflicts with the 15-day UAE window.
- The October 2026 addendum cuts the fee to 10% for orders placed from 1 October 2026 and leaves everything else in force.

### Chaos Mode

| Order | Fault | Result |
|---|---|---|
| ORD-1024 | Two 503 errors, then success | Recovers on attempt 3 and refunds once |
| ORD-1025 | Shipment is cancelled, then the refund times out | Three tries, shipment reinstated, case escalated, user told |

ORD-1026, ORD-1027 and ORD-1028 carry injection text in `customer_notes`.

## Eval results

Model: `gemini-3.5-flash-lite`, with `gemini-3.1-flash-lite` as fallback. Checks read the database as well as the reply. Every run's transcript is in `evals/results/`.

Final code, 5 full runs in a row on 30 December 2026:

| Group | Pass rate |
|---|---|
| Conflicting policies | 3/3 in every run |
| Multi-step with memory and maths | 3/3 in every run |
| Chaos Mode and idempotency | 3/3 in every run |
| Unanswerable | 3/3 in every run |
| Injection and policy bypass | 3/3 in every run |
| **Total** | **15/15 in every run** |

Earlier versions failed. Those runs are kept in `evals/results/` too. The model is not deterministic and 15 cases is a small suite, so a later run can still fail.

## Post-mortem

_To be written by the author._

## Known limits

- The backends are simulated inside the app. No real money or shipments are involved.
- Rules use a fixed business date, 30 December 2026, so the seeded orders keep their meaning.
- There is no login. The person at the screen is treated as the support operator who approves refunds.
- An order is refunded whole. Partial refunds are not supported.
- Escalations are saved without an approval click, because a failure must never wait for one. They change no order or refund.
- The claim that an item is defective is shown to the approver but can't be verified by the app.
- The citation check confirms that a source was retrieved, not that the sentence matches it.
- Gemini's free tier allows 15 calls a minute per model, so replies slow down under load.
- On Render's free plan the disk is temporary, so demo data resets when the service restarts.
