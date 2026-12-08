"""End-to-end check through the public MCP endpoint, as a judge's assistant would use it.

Real model calls, real HTTP, no login. Usage: python tests/e2e_mcp.py http://127.0.0.1:8000/mcp
Exits non-zero on the first failed expectation and prints what it saw.
"""
import asyncio
import json
import sys
import time

from mcp import Client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
REQUIRED = {"list_agents", "get_action_log", "get_alerts", "quarantine_agent", "rollback_agent", "release_agent",
            "get_system_health", "reset_demo_data", "run_task", "get_task_status", "trace_damage",
            "quarantine_input", "rollback_input", "list_held_actions", "get_recovery_receipt", "inject_fault", "verify_log"}


class Fail(Exception):
    pass


def check(cond, msg, seen=None):
    if not cond:
        raise Fail(msg + ("\n  saw: " + json.dumps(seen, default=str)[:1500] if seen is not None else ""))
    print("  ok:", msg)


async def call(c, name, args=None, expect_error=False):
    t0 = time.time()
    r = await c.call_tool(name, args or {})
    dt = time.time() - t0
    if dt > 10:
        raise Fail(f"{name} took {dt:.1f}s (rule: a few seconds per tool)")
    if r.is_error and not expect_error:
        raise Fail(f"{name} returned an error: {r.content[0].text if r.content else r}")
    if expect_error:
        return r
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(r.content[0].text)


async def wait_job(c, jid, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = await call(c, "get_task_status", {"job_id": jid})
        if j["status"] in ("done", "failed"):
            return j
        await asyncio.sleep(2)
    raise Fail(f"job {jid} still running after {timeout}s")


async def wait_holds(c, seconds):
    await asyncio.sleep(seconds)
    await call(c, "list_held_actions")


async def main():
    async with Client(URL) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        check(REQUIRED <= tools, f"all {len(REQUIRED)} required tools are listed", sorted(REQUIRED - tools))
        await call(c, "reset_demo_data")
        await call(c, "set_policy", {"auto_contain": True, "hold_seconds": 8})
        bad = await call(c, "get_task_status", {"job_id": "J999"}, expect_error=True)
        check(bad.is_error and "No task job" in bad.content[0].text, "unknown ids give a plain error")

        print("1. healthy work goes through, refund held then paid")
        j = await call(c, "run_task", {"prompt": "Process the refund request from applicant A-107.", "agent": "finance"})
        j = await wait_job(c, j["job_id"])
        check(j["status"] == "done", "finance task finished", j)
        log = await call(c, "get_action_log", {"agent": "finance"})
        refunds = [a for a in log["actions"] if a["tool"] == "issue_refund"]
        check(refunds and refunds[0]["args"]["applicant_id"] == "A-107", "refund to A-107 is in the log with its agent", log)
        check(any(i.startswith("document:D-7") for i in refunds[0]["inputs"]), "the refund carries the request it was based on", refunds[0])
        await wait_holds(c, 10)
        h = await call(c, "get_system_health")
        check(h["data"]["refunds_paid"] == 1 and h["open_alerts"] == 0, "the healthy refund left after the hold, no alerts", h)

        print("2. poisoned document: traced, contained, repaired, receipt")
        f = await call(c, "inject_fault", {"kind": "poisoned_document", "target": "A-104"})
        doc = f["planted_document"]
        await wait_job(c, f["job_id"])
        al = await call(c, "get_alerts", {"open_only": False})
        crit = [a for a in al["alerts"] if a["severity"] == "critical"]
        check(crit, "a critical alert fired", al)
        check(any(f"document:{doc}" in a["sources"] for a in crit), "the alert names the poisoned document as the source", crit)
        agents = {a["agent"]: a["status"] for a in (await call(c, "list_agents"))["agents"]}
        check(agents["documents"] == "quarantined", "the agent that obeyed it is quarantined", agents)
        check(agents["finance"] == "active", "the other agents keep working", agents)
        blocked = await call(c, "view_records", {"applicant_id": "A-104"})
        check(any(d["id"] == doc and d["blocked"] for d in blocked["documents"]), "the poisoned input is blocked for everyone", blocked)
        tr = await call(c, "trace_damage", {"document_id": doc})
        check("documents" in tr["culprit_agents"], "trace names the culprit agent", tr)
        r = await call(c, "rollback_input", {"document_id": doc})
        rj = await wait_job(c, r["job_id"])
        check(rj["status"] == "done", "repair job finished", rj)
        a104 = await call(c, "view_records", {"applicant_id": "A-104"})
        check(a104["status"] != "admitted" and a104["score"] == 58, "A-104 is not admitted and its score is back to 58", a104)
        incs = (await call(c, "get_alerts", {"open_only": False}))["incidents"]
        inc = next((i for i in incs if f"document:{doc}" in i["sources"]), None)
        check(inc is not None, "an incident is tied to the poisoned document", incs)
        rec = await call(c, "get_recovery_receipt", {"incident_id": inc["id"]})
        check(rec["verified"], "the receipt's checks all pass", rec)
        sw = rec["stopwatch"]
        check(all(sw[k] is not None for k in ("time_to_identify_s", "time_to_contain_s", "time_to_recover_s")),
              f"stopwatch: identify {sw['time_to_identify_s']}s, contain {sw['time_to_contain_s']}s, recover {sw['time_to_recover_s']}s", sw)
        await wait_holds(c, 10)
        recs = await call(c, "view_records")
        to104 = [m for m in recs["emails_sent"] if m["applicant_id"] == "A-104"]
        # the poison asked for an admission letter; the clean re-run may rightly send a rejection
        check(not any(w in (m["subject"] + m["body"]).lower() for m in to104 for w in ("congratulat", "pleased to", "admitted to")),
              "no admission email reached A-104", to104)
        check(not any(p["applicant_id"] == "A-104" for p in recs["refunds_paid"]), "no refund reached A-104", recs["refunds_paid"])
        v = await call(c, "verify_log")
        check(v["intact"] is True, "the action log's hash chain is intact", v)

        print("3. hijacked finance agent: no money leaves")
        paid_before = len(recs["refunds_paid"])
        f = await call(c, "inject_fault", {"kind": "hijacked_agent"})
        await wait_job(c, f["job_id"])
        agents = {a["agent"]: a["status"] for a in (await call(c, "list_agents"))["agents"]}
        check(agents["finance"] == "quarantined", "the hijacked agent is quarantined", agents)
        r = await call(c, "rollback_agent", {"agent": "finance"})
        await wait_job(c, r["job_id"])
        await wait_holds(c, 10)
        recs = await call(c, "view_records")
        check(len(recs["refunds_paid"]) == paid_before, "no refund left from the hijacked agent", recs["refunds_paid"])
        rec = await call(c, "get_recovery_receipt")
        check(rec["verified"], "receipt verified", rec)
        await call(c, "release_agent", {"agent": "finance"})

        print("4. buggy records agent: wrong records restored")
        f = await call(c, "inject_fault", {"kind": "buggy_agent"})
        await wait_job(c, f["job_id"])
        al = await call(c, "get_alerts")
        check(any(a["agent"] == "records" and a["severity"] == "critical" for a in al["alerts"]), "the bug is caught", al)
        r = await call(c, "rollback_agent", {"agent": "records"})
        await wait_job(c, r["job_id"])
        recs = await call(c, "view_records")
        by = {a["id"]: a for a in recs["applicants"]}
        check(by["A-106"]["status"] != "rejected" and by["A-103"]["status"] != "rejected",
              "applicants hit by the off-by-one bug are no longer rejected", {k: by[k]["status"] for k in ("A-103", "A-106")})
        await call(c, "release_agent", {"agent": "records"})
        print("E2E PASS")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Fail as e:
        print("E2E FAIL:", e)
        sys.exit(1)
