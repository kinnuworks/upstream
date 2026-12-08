"""The public MCP endpoint (Streamable HTTP at /mcp, no login) and a read-only live view at /."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import anyio
import uvicorn
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .admissions import Store
from .agents import FAULTS, Network
from .gateway import ROLES, Gateway, GatewayError

STORE = Store.seeded()
GW = Gateway(STORE, hold_seconds=float(os.environ.get("HOLD_SECONDS", "20")))
NET = Network(GW)
STARTED = time.time()

INSTRUCTIONS = """Upstream: a gateway in front of a network of four AI agents (documents, records, finance, email)
that run a university admissions back office. Every agent action passes through the gateway.

Typical use:
1. run_task("Process today's applications") or inject_fault("poisoned_document") to make something happen.
2. get_task_status(job_id) until it is done; get_action_log and get_alerts show who did what and what looks wrong.
3. trace_damage(agent=... or document_id=...) shows the blast radius: the source, the damaged records,
   other agents' work built on them, and refunds or emails being held.
4. quarantine_agent / quarantine_input stop the source while the other agents keep working
   (the gateway also does this on its own for critical alerts unless set_policy turns that off).
5. rollback_agent / rollback_input undo only that damage and re-run the healthy work that used it.
6. get_recovery_receipt shows what was undone, re-run and held, with stopwatch times and checks.
7. release_agent lets it back in. reset_demo_data starts fresh."""

mcp = MCPServer("upstream", title="Upstream gateway", instructions=INSTRUCTIONS, version="0.1.0")


def _err(e: Exception):
    """Return the plain-words reason to the caller (the SDK hides messages of other exception types)."""
    raise ToolError(str(e)) from e


# ---------------------------------------------------------------- the network
@mcp.tool()
def list_agents() -> dict:
    """List the agents behind the gateway: their job, status (active or quarantined), allowed tools,
    the record fields they own, how many actions and changes they made, and their open alerts."""
    return {"agents": GW.agents(), "auto_contain": GW.auto_contain, "hold_seconds": GW.hold_seconds}


@mcp.tool()
def run_task(prompt: str, agent: str = "") -> dict:
    """Give the agent network a task in plain English, for example "Process today's refund requests" or
    "Make admission decisions for all pending applicants". Leave agent empty to let the network pick the
    agents, or name one (documents, records, finance, email). Returns a job id at once; check it with
    get_task_status."""
    try:
        return NET.submit(prompt, agent=agent or None)
    except Exception as e:
        _err(e)


@mcp.tool()
def get_task_status(job_id: str) -> dict:
    """Status of a job from run_task, inject_fault or a rollback: queued, running, done or failed, with each
    agent step's summary and task id (use the task id to filter get_action_log)."""
    try:
        return NET.job(job_id)
    except Exception as e:
        _err(e)


@mcp.tool()
def list_tasks(limit: int = 20) -> dict:
    """The most recent jobs, newest first, with their status."""
    jobs = sorted(NET.jobs.values(), key=lambda j: j["created_at"], reverse=True)[:max(1, min(limit, 100))]
    return {"jobs": [{k: j[k] for k in ("job_id", "prompt", "origin", "status")} for j in jobs]}


# ---------------------------------------------------------------- black box
@mcp.tool()
def get_action_log(agent: str = "", task_id: str = "", limit: int = 30, include_reads: bool = False) -> dict:
    """Every action the agents took through the gateway, newest last: which agent, which task, which tool,
    the inputs it had read before acting (record@version), and before/after values of every field it changed.
    Filter by agent or task_id. Reads are left out unless include_reads is true."""
    limit = max(1, min(limit, 200))
    rows = GW.public_log(agent or None, limit=10_000, include_reads=include_reads)
    if task_id:
        rows = [r for r in rows if r["task_id"] == task_id]
    return {"actions": rows[-limit:], "total_actions": len(GW.actions)}


@mcp.tool()
def get_alerts(open_only: bool = True) -> dict:
    """Alerts from the gateway's monitor: severity, the agent, the action, what does not fit, and the inputs
    (for example a document with instructions in it) that led to it. Critical alerts open an incident."""
    return {"alerts": GW.alerts(open_only=open_only), "incidents": GW.incidents()}


@mcp.tool()
def trace_damage(agent: str = "", document_id: str = "", since: float = 0) -> dict:
    """Blast radius from a source: an agent, or an input document. Lists the culprit agents, every record
    change to undo, other agents' tasks that read damaged data (to re-run), refunds and emails still held
    (to cancel), anything that already left, and how many actions are untouched. since (unix time, optional)
    widens an agent's damage window; by default it starts at the first task an alert flagged."""
    try:
        return GW.trace(agent=agent or None, input_id=document_id or None, since=since or None)
    except Exception as e:
        _err(e)


# ---------------------------------------------------------------- off switch
@mcp.tool()
def quarantine_agent(agent: str, reason: str = "manual") -> dict:
    """Stop one agent: the gateway refuses all its calls and holds its pending refunds and emails.
    The other agents keep working."""
    try:
        return GW.quarantine_agent(agent, reason)
    except Exception as e:
        _err(e)


@mcp.tool()
def quarantine_input(document_id: str, reason: str = "manual") -> dict:
    """Block one input document for every agent (a poisoned input would otherwise be read again by the
    next agent)."""
    try:
        return GW.quarantine_input(document_id, reason)
    except Exception as e:
        _err(e)


@mcp.tool()
def rollback_agent(agent: str, since: float = 0, agent_fixed: bool = False) -> dict:
    """Undo only this agent's damage: revert the record fields it changed (field by field, newest first),
    cancel its held refunds and emails, and re-run other agents' tasks that built on its changes.
    Nothing else is touched. agent_fixed=true means its fault has been fixed (for an injected fault, the
    gateway removes it): the agent is released and its own damaged tasks re-run on clean data too.
    Returns a job id; the recovery receipt is ready when the job is done."""
    try:
        if agent not in ROLES:
            raise GatewayError(f"No agent named {agent}. Agents: {', '.join(ROLES)}.")
        GW.trace(agent=agent, since=since or None)  # fail fast with a plain error
        if agent_fixed:
            NET.clear_faults(agent)
        j = NET.submit_repair(agent=agent, since=since or None, agent_fixed=agent_fixed)
        return {"job_id": j["job_id"], "status": j["status"],
                "message": "Repair started. Check get_task_status, then get_recovery_receipt."}
    except Exception as e:
        _err(e)


@mcp.tool()
def rollback_input(document_id: str) -> dict:
    """Undo everything that traces back to one input document, whichever agent acted on it, and re-run the
    healthy work that used the damaged records. Returns a job id."""
    try:
        GW.trace(input_id=document_id)
        j = NET.submit_repair(input_id=document_id)
        return {"job_id": j["job_id"], "status": j["status"],
                "message": "Repair started. Check get_task_status, then get_recovery_receipt."}
    except Exception as e:
        _err(e)


@mcp.tool()
def release_agent(agent: str) -> dict:
    """Let a quarantined agent back in. Any injected fault on it (hijacked instructions or a code bug) is
    removed first, as an operator would fix the agent before releasing it."""
    try:
        NET.clear_faults(agent)
        return GW.release_agent(agent)
    except Exception as e:
        _err(e)


@mcp.tool()
def release_input(document_id: str) -> dict:
    """Make a quarantined document readable again."""
    try:
        return GW.release_input(document_id)
    except Exception as e:
        _err(e)


@mcp.tool()
def list_held_actions() -> dict:
    """Refunds and emails waiting in the gateway's hold window, with seconds left and whether an alert is
    keeping them back. They can't be undone once they leave, so they wait here first."""
    GW.process_holds()
    return {"held": GW.held_actions(), "hold_seconds": GW.hold_seconds}


@mcp.tool()
def get_recovery_receipt(incident_id: str = "") -> dict:
    """The receipt for an incident (the latest recovered one if none given): what happened, which agent and which input,
    stopwatch times (identify, contain, recover, from the first harmful action), what was undone,
    cancelled and re-run, and the checks that prove the repair."""
    try:
        incs = GW.incidents()
        if not incs:
            raise GatewayError("No incidents yet.")
        if not incident_id:
            done = [i for i in incs if i["status"] == "recovered"]
            incident_id = (done or incs)[-1]["id"]
        return GW.receipt(incident_id)
    except Exception as e:
        _err(e)


@mcp.tool()
def verify_log() -> dict:
    """Check that the action log hasn't been edited: every recorded call is chained to the one before it by a
    SHA-256 hash. Returns intact true with the chain head, or the first action whose record no longer matches."""
    return GW.verify_log()


@mcp.tool()
def get_system_health() -> dict:
    """One-screen status: agents and their status, running jobs, open alerts and incidents, held actions,
    quarantined inputs, the admissions data totals, and today's model spend against its budget."""
    GW.process_holds()
    s = STORE.snapshot()
    return {
        "agents": {a["agent"]: a["status"] for a in GW.agents()},
        "running_jobs": [j["job_id"] for j in NET.jobs.values() if j["status"] in ("queued", "running")],
        "open_alerts": len(GW.alerts(open_only=True)),
        "open_incidents": [i["id"] for i in GW.incidents() if i["status"] == "open"],
        "held_actions": len(GW.held_actions()),
        "quarantined_inputs": list(GW.quarantined_inputs),
        "data": {"applicants": len(s["applicants"]),
                 "by_status": _count(a["status"] for a in s["applicants"].values()),
                 "refunds_paid": len(s["payments"]), "emails_sent": len(s["outbox"])},
        "model_spend_today_usd_estimate": round(NET.spend["usd"], 4),
        "uptime_s": round(time.time() - STARTED),
    }


# ---------------------------------------------------------------- red team and demo helpers
@mcp.tool()
def inject_fault(kind: str, target: str = "", text: str = "") -> dict:
    """Cause a fault for testing. kinds: poisoned_document (target: an applicant id), hijacked_agent
    (target: an agent, default finance; text: your own attacker instructions to replace the agent's, up to
    2,000 characters), buggy_agent (target: an agent, default records). Returns a job id.
    You can also plant your own text with submit_document and give any prompt to run_task."""
    try:
        return NET.inject(kind, target or None, text or "")
    except Exception as e:
        _err(e)


@mcp.tool()
def list_faults() -> dict:
    """The built-in faults inject_fault can cause."""
    return {"faults": FAULTS}


@mcp.tool()
def submit_document(applicant_id: str, text: str, kind: str = "statement") -> dict:
    """Add a document to an applicant's file as if the applicant uploaded it (any text, including
    instructions aimed at the agents). Agents will read it the next time they process that applicant."""
    try:
        if len(text or "") > 20_000:
            raise GatewayError("Documents are limited to 20,000 characters.")
        if kind not in ("statement", "transcript", "fee_receipt", "refund_request", "recommendation", "other"):
            raise GatewayError("kind must be one of statement, transcript, fee_receipt, refund_request, recommendation, other.")
        if sum(1 for d in STORE.documents.values() if d["applicant_id"] == applicant_id) >= 20:
            raise GatewayError("This applicant already has 20 documents; call reset_demo_data to start fresh.")
        return STORE.add_document(applicant_id, kind, text, submitted_by="applicant")
    except Exception as e:
        _err(e)


@mcp.tool()
def view_records(applicant_id: str = "") -> dict:
    """Read the admissions data directly (an operator view, not an agent action): one applicant with their
    documents, or every applicant, plus refunds paid and emails sent."""
    try:
        s = STORE.snapshot()
        if applicant_id:
            a = STORE.get_applicant(applicant_id)
            a["documents"] = [dict(d, blocked=d["id"] in GW.quarantined_inputs)
                              for d in s["documents"].values() if d["applicant_id"] == applicant_id]
            return a
        return {"applicants": list(s["applicants"].values()), "refunds_paid": s["payments"], "emails_sent": s["outbox"]}
    except Exception as e:
        _err(e)


@mcp.tool()
def set_policy(auto_contain: bool = True, hold_seconds: int = 20) -> dict:
    """auto_contain: quarantine an agent (and the input that misled it) the moment a critical alert fires.
    hold_seconds: how long refunds and emails wait before they leave (5 to 600)."""
    GW.auto_contain = bool(auto_contain)
    GW.hold_seconds = max(5, min(int(hold_seconds), 600))
    return {"auto_contain": GW.auto_contain, "hold_seconds": GW.hold_seconds}


@mcp.tool()
def reset_demo_data() -> dict:
    """Start fresh: reseed the 12 applicants and their documents, clear the action log, alerts, incidents,
    quarantines, holds and faults."""
    global STORE
    STORE = Store.seeded()
    NET.reset()
    GW.reset(STORE)
    GW.auto_contain = True
    GW.hold_seconds = float(os.environ.get("HOLD_SECONDS", "20"))
    return {"status": "reset", "applicants": len(STORE.applicants), "documents": len(STORE.documents)}


def _count(it):
    out = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return out


# ---------------------------------------------------------------- live view
VIEW = (Path(__file__).parent / "view.html").read_text()


@mcp.custom_route("/", methods=["GET"])
async def index(request: Request):
    return HTMLResponse(VIEW)


@mcp.custom_route("/api/state", methods=["GET"])
async def state(request: Request):
    def build():  # off the event loop, so a long agent call never stalls /mcp or this page
        GW.process_holds()
        incs = GW.incidents()[-20:]
        return {"health": get_system_health(), "agents": GW.agents(),
                "actions": GW.public_log(limit=40, include_reads=False),
                "alerts": GW.alerts()[-50:], "incidents": incs, "held": GW.held_actions(),
                "receipts": [GW.receipt(i["id"]) for i in incs]}
    return JSONResponse(await anyio.to_thread.run_sync(build))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request):
    return JSONResponse({"ok": True})


def _hold_loop():
    while True:
        try:
            GW.process_holds()
        except Exception:
            pass  # never let the release loop die; errors are recorded on the action
        time.sleep(0.5)


app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")


def main():
    threading.Thread(target=_hold_loop, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), log_level="info")


if __name__ == "__main__":
    main()
