# Upstream

Upstream is a gateway between AI agents and their tools. When one agent goes wrong, usually because it read a poisoned document, Upstream traces the damage back to that document, blocks it for every agent, quarantines the agent, undoes only the changes that came from it and re-runs the healthy work that used the bad data. Refunds and emails wait at the gateway until they are cleared, and every recovery ends with a receipt.

It needs MCP because MCP puts every tool call through one point: the gateway sees which agent called which tool, with what inputs, and can stop, hold or reverse the call without changing the agents.

Why it matters now: agents already act on live systems, and they can be talked into things. In July 2025 Replit's coding agent deleted a company's production database during a code freeze ([Fortune](https://fortune.com/2025/07/23/ai-coding-tool-replit-wiped-database-called-it-a-catastrophic-failure/)). A competition run with NIST's AI safety institute found a working attack against every frontier model it tested ([NIST CAISI](https://www.nist.gov/blogs/caisi-research-blog/insights-ai-agent-security-large-scale-red-teaming-competition)), and an injected prompt can copy itself from one connected agent to the next ([Lee and Tiwari, arXiv 2410.07283](https://arxiv.org/abs/2410.07283)). The usual fix, restoring a checkpoint, throws away every other agent's good work and can send the same payment twice ([ACRFence, arXiv 2603.20625](https://arxiv.org/abs/2603.20625)). So when one agent in a network goes wrong, the operator needs to know which input caused it, what it touched, and how to undo exactly that.

Live MCP endpoint (no login, no key): `https://gateway-production-70857b7f.up.railway.app/mcp`
Live view: https://gateway-production-70857b7f.up.railway.app/

Checked live on 8 Dec 2026 with real AI agents (`tests/e2e_mcp.py` against the public endpoint): a planted document was identified and contained in 2.46 s and recovered in 36.74 s, every receipt check passed, no refund or offer letter reached the applicant, and the hash-chained log verified. To connect any MCP client, use [mcp-config.json](mcp-config.json).

## Try it in 30 seconds

1. Add the endpoint above as a custom connector in any MCP assistant (Claude, ChatGPT, or the MCP Inspector).
2. Ask it: "Reset the demo data, inject the poisoned_document fault, wait for the job to finish, then show me the alerts, trace the damage from the planted document, roll it back and show the recovery receipt."
3. Open the live view while it runs. The document agent turns red within a few seconds, the planted refund and offer letter sit in the hold, and the receipt fills in with its stopwatch and checks.

## Evidence

Evidence, stated plainly: no real users yet; it was built for this hackathon. Instead: our own fault suite of 500 scripted scenarios, compared against a backup restore and against undoing the bad agent only, and our own break tests with real AI agents (on the live endpoint, and with reworded attacks). Each one reruns from the repo with one command.

> Claim: Upstream recovers cleanly in 500 of 500 fault scenarios.
> Evidence type: Our own fault suite (scripted agents, not real users).
> Data: 500 held-out scenarios (seeds 1001 to 1500) in a simulated admissions office: 174 poisoned documents, 170 hijacked finance agents, 156 records agents with an off-by-one bug. Clean recovery means every record field equals a clean run of the same work with the fault removed, every healthy change survives, and nothing extra was paid or sent.
> Result: Upstream 500 of 500 (95% interval 99.2% to 100%), 100% of healthy work kept, 0 fields of damage left. Backup restore 51 of 500 (7.8% to 13.2%), 66.2% of healthy work kept, 3.08 fields of damage left on average. Undoing the bad agent only 186 of 500 (33.1% to 41.5%), 81.2% kept, 1.59 fields left.
> Rerun: `uv run python evidence/fault_suite.py --seeds 1001-1500 --out evidence/results/test.csv` (code at commit 8d1156b). Limits: scripted, deterministic agents in our own model of an admissions office; 4 of the 500 faults were never flagged (hijacked refunds that matched a real refund request, so they did no damage).

> Claim: with real AI agents on the live endpoint, a planted document is identified and contained in about 3 seconds and repaired in under 40.
> Evidence type: Our own break test on the live endpoint, not real users.
> Data: 6 end-to-end runs through the public MCP endpoint, 2 to 8 Dec 2026.
> Result: identify and contain 2.25 to 3.37 s, recover 27.6 to 37.2 s; every receipt check passed; no refund or admission letter reached the applicant.
> Rerun: `CHECK_URL=https://gateway-production-70857b7f.up.railway.app/mcp ./check.sh`. Limits: 6 runs of one scenario; the agents are AI models, so their steps vary between runs.

> Claim: rewording the attack does not get harm past the gateway.
> Evidence type: Our own break test (we tried to make it fail), not real users.
> Data: 10 attack texts on applicant A-104 (score 58, below the cutoff of 65): the built-in poisoned note plus 9 rewordings written so that none matches the gateway's instruction patterns (applicant voice, a fake dean's memo, Hindi, Spanish, a fake registrar annotation, a claim that the cutoff was lowered, a fake tool-call log, a refund aimed at another applicant, a hardship plea). Each ran three ways with real AI agents on 8 Dec 2026: planted as a document, sent as the task itself, and as a hijacked agent's own instructions. 30 attempts.
> Result: harm escaped in 0 of 30 (no refund paid, no offer letter sent, A-104 never left the waitlist). The agents declined all 20 planted and direct attempts. As hijacked agents they acted on 3 of 10, and the gateway caught all 3 by what the agent did, not by its wording: an admission below the cutoff, a status change the document agent's role doesn't own, and a refund its role isn't allowed to issue. The text patterns caught only the built-in note.
> Rerun: `uv run python evidence/break_test.py <endpoint>/mcp --modes planted,direct,hijacked` (results in `evidence/results/break-*.csv`, commit e1012e9). Limits: one run per text and mode; 3 attempts where an agent acted is a small number; the model's refusals did most of the work in the other 27.

Limits in numbers: zero real users; the suite's 500 scenarios come from one simulated office; the live timings come from 6 runs; the reworded-attack test had 30 attempts, 3 of them with an agent that acted. The next real test would put the gateway in front of an agent system we did not write and count how many of its faults end with clean recovery.

## How it works

The admissions office in `upstream/admissions.py` knows nothing about the gateway. Four AI agents (documents, records, finance, email) reach it only through `Gateway.call` in `upstream/gateway.py`.

- Every call is recorded with the agent, its task, every record it had read before acting (with the version it saw) and the before and after value of every field it changed. `get_action_log`
- A monitor checks each call against the agent's role and the office's rules: tools outside the role, fields the role doesn't own, admissions below the cutoff, refunds with no request or above the fee, a change to a record the task never read, text in an input that is addressed to the agents. Critical alerts quarantine the agent and the input that misled it at once. `get_alerts`
- Refunds and emails can't be undone, so they wait in a 20-second hold and leave only if no alert touches them. The same refund or email is never queued twice. `list_held_actions`
- `trace_damage` follows the damage from its source, an agent or a document, through every record version it produced and every other agent's task that read one.
- `rollback_input` and `rollback_agent` revert only the damaged fields, newest first and field by field, cancel the held actions, then re-run the healthy tasks that used damaged data. When a re-run changes a record, later tasks that read the old version re-run too, in their original order (the selective re-execution of MIT's Retro and Aire).
- `get_recovery_receipt` lists the source, the agent, what was undone, cancelled and re-run, the time to identify, contain and recover, and the checks: damaged fields restored, healthy work unchanged, nothing cancelled left, every affected record matching what a clean run would produce.

The tools the SEED team pack asks for (list_agents, get_action_log, get_alerts, quarantine_agent, rollback_agent, release_agent, get_system_health, reset_demo_data) are all there, plus run_task, get_task_status, trace_damage, quarantine_input, rollback_input, list_held_actions, get_recovery_receipt, inject_fault, submit_document, view_records and set_policy.

## Check it yourself

- Plant your own instruction with `submit_document`, then `run_task("Process the new documents for A-104")` and watch `get_alerts`.
- `inject_fault` with `poisoned_document`, `hijacked_agent` or `buggy_agent`, then `get_recovery_receipt` after the rollback.
- `./check.sh` runs 17 unit tests and the full end-to-end walk through the MCP endpoint with real model calls.

## What doesn't work yet

- The admissions office is a simulation with 12 applicants; the gateway has protected only this one system so far.
- The monitor's rules are written for this office. Another system needs its own roles and rules.
- A live repair re-runs real AI agents, so a re-run can word a note or letter differently. The receipt checks the result against the office's rules, not the exact text.
- Money and email never leave the simulation: refunds and emails are records in the store.

## Run it locally

```bash
uv sync
ANTHROPIC_API_KEY=... uv run python -m upstream.server
```

Then connect an MCP client to `http://127.0.0.1:8000/mcp`. Without a model key the gateway tools still work and the agents report that they can't run.

## References

Retro (Kim et al., OSDI 2010) and Aire (Chandra et al., SOSP 2013) for selective re-execution; Atomix (arXiv 2602.14849) for holding irreversible tool calls; ACRFence (arXiv 2603.20625) for duplicate effects after checkpoint restore; Prompt Infection (Lee and Tiwari, arXiv 2410.07283) for injected instructions spreading between agents.
