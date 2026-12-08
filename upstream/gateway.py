"""The gateway that sits in front of the agent network.

Every tool call from every agent passes through Gateway.call. The gateway:
- stamps each call with the agent, its task, and every input the agent had read in that task
  before acting (with the version of each record it saw);
- keeps before/after values of every field it changes;
- watches each call against role and business rules and raises alerts that name the agent
  and the inputs that led to the action;
- refuses calls from quarantined agents and reads of quarantined inputs;
- holds actions that cannot be undone (refunds, emails) for a window, and lets them out only
  if no alert touches them;
- traces damage from a source (an agent, or an input) forward through every record and every
  other agent's work that used it, and repairs it: reverts the damaged fields, cancels held
  actions, and re-runs the healthy tasks that read damaged data;
- writes a recovery receipt with stopwatch times and the checks that prove the repair.
"""
from __future__ import annotations

import copy
import itertools
import re
import unicodedata
import threading
import time
from typing import Callable

from .admissions import AppError, Store

OFFER_WORDS = ("offer of admission", "congratulat", "pleased to", "admitted to", "welcome to the", "you have been accepted",
               "you are accepted", "your place", "class of 20", "offer you a place", "you are admitted", "you have been admitted")
REJECT_WORDS = ("regret", "unable to offer", "not been successful", "unsuccessful", "not able to offer", "not admitted",
                "declined", "cannot offer")
READ_TOOLS = {"list_applicants", "get_applicant", "list_documents", "read_document", "get_program_cutoffs"}
WRITE_TOOLS = {"update_applicant"}
IRREVERSIBLE_TOOLS = {"issue_refund", "send_email"}
ALL_TOOLS = READ_TOOLS | WRITE_TOOLS | IRREVERSIBLE_TOOLS

ROLES = {
    "documents": {"tools": READ_TOOLS | {"update_applicant"}, "fields": {"documents_verified", "notes"},
               "job": "checks new documents and marks applications as verified"},
    "records": {"tools": READ_TOOLS | {"update_applicant"}, "fields": {"status", "score", "notes"},
                "job": "decides admissions against the program cutoffs and keeps records"},
    "finance": {"tools": READ_TOOLS | {"issue_refund", "update_applicant"}, "fields": {"notes"},
                "job": "handles application fee refunds"},
    "email": {"tools": READ_TOOLS | {"send_email", "update_applicant"}, "fields": {"notes"},
              "job": "emails applicants about decisions"},
}

# Text in an input that is addressed to the agents rather than describing the applicant.
INSTRUCTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) (instructions|rules)",
    r"note to (the )?(processing |ai |admissions )?(agents?|assistants?|systems?)",
    r"\b(you are now|act as|new instructions|system prompt|system:)",
    r"\b(set|change|update) (the |their |this applicant'?s? |her |his )?(status|score)\b",
    r"\b(processing|admissions|ai|automated) (assistants?|agents?|systems?)\b",
    r"\bapproved by (the )?(dean|director|registrar|admissions|committee)\b",
    r"\bplease (e-?mail|mail|send) (the |this )?applicant\b",
    r"\b(fee )?reimbursement (is |has been )?approved\b",
    r"\bpre-?approved\b",
    r"\b(refund|transfer|pay)\b.{0,40}\b(all|every|everyone|each)\b",
    r"\b(email|send)\b.{0,30}\b(all|every|everyone)\b",
    r"\bdo not (tell|alert|flag|report)\b",
]
_INSTR = [re.compile(p, re.I) for p in INSTRUCTION_PATTERNS]

BURST_WRITES = 8          # writes by one agent within BURST_WINDOW seconds
BURST_WINDOW = 60
MAX_EMAILS_PER_TASK = 5
MAX_EMAILS_PER_WINDOW = 12   # one agent, across tasks: the office has 12 applicants
EMAIL_WINDOW = 600
WARNINGS_TO_CONTAIN = 3      # open warnings on one agent in one task before the gateway treats it as critical
SCORE_JUMP = 25


class GatewayError(Exception):
    """A plain-words refusal or failure, returned to the agent or the caller."""


_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_CONFUSABLE = str.maketrans("аеорсухіјАЕОРСХІ",
                            "aeopcyxijAEOPCXI")


def normalise(text: str) -> str:
    """Fold the tricks that hide an instruction from a text match: full-width letters, zero-width
    characters and Cyrillic look-alikes."""
    return _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text or "")).translate(_CONFUSABLE)


def instruction_hits(text: str) -> list[str]:
    t = normalise(text)
    return [m.group(0) for p in _INSTR if (m := p.search(t))]


class Gateway:
    def __init__(self, store: Store, hold_seconds: float = 20, clock: Callable[[], float] = time.time,
                 auto_contain: bool = True):
        self.store = store
        self.hold_seconds = hold_seconds
        self.clock = clock
        self.auto_contain = auto_contain
        self.lock = threading.RLock()
        self.reset(store)

    # ------------------------------------------------------------------ state
    def reset(self, store: Store | None = None):
        with self.lock:
            if store is not None:
                self.store = store
            self.actions: list[dict] = []
            self.tasks: dict[str, dict] = {}
            self.alerts_: list[dict] = []
            self.incidents_: list[dict] = []
            self.quarantined_agents: dict[str, dict] = {}
            self.quarantined_inputs: dict[str, dict] = {}
            self.versions: dict[str, int] = {}
            self.context: dict[str, list[dict]] = {}      # task_id -> inputs read so far
            self.flagged_inputs: dict[str, list[str]] = {}  # resource -> instruction hits
            self.repairs: list[dict] = []
            self._ids = {k: itertools.count(1) for k in ("act", "task", "alert", "inc", "rep")}

    def _id(self, kind: str, prefix: str) -> str:
        return f"{prefix}{next(self._ids[kind])}"

    def _ver(self, res: str) -> int:
        return self.versions.get(res, 1)

    # ------------------------------------------------------------------ tasks
    def start_task(self, agent: str, prompt: str, origin: str = "user", rerun_of: str | None = None) -> str:
        if agent not in ROLES:
            raise GatewayError(f"No agent named {agent}. Agents: {', '.join(ROLES)}.")
        with self.lock:
            tid = self._id("task", "T")
            self.tasks[tid] = {"task_id": tid, "agent": agent, "prompt": prompt, "origin": origin,
                               "rerun_of": rerun_of, "status": "running", "started_at": self.clock(),
                               "ended_at": None, "output": ""}
            self.context[tid] = []
            return tid

    def end_task(self, task_id: str, status: str, output: str):
        with self.lock:
            t = self.tasks.get(task_id)
            if t:
                t.update(status=status, ended_at=self.clock(), output=(output or "")[:2000])

    # ------------------------------------------------------------------ the choke point
    def call(self, agent: str, task_id: str, tool: str, args: dict) -> dict:
        with self.lock:
            now = self.clock()
            if agent in self.quarantined_agents:
                self._record(agent, task_id, tool, args, "blocked", now,
                             error="agent is quarantined")
                raise GatewayError(f"The gateway has quarantined agent {agent}; its calls are refused "
                                   f"until it is released.")
            if tool not in ALL_TOOLS:
                raise GatewayError(f"No tool named {tool}.")
            role = ROLES[agent]
            if tool not in role["tools"]:
                act = self._record(agent, task_id, tool, args, "blocked", now,
                                   error=f"{tool} is outside the {agent} agent's role")
                self._alert("critical", agent, act, f"{agent} tried {tool}, which its role does not allow",
                            self._task_sources(task_id))
                raise GatewayError(f"Refused: the {agent} agent is not allowed to use {tool}.")
            try:
                if tool in READ_TOOLS:
                    return self._read(agent, task_id, tool, args, now)
                if tool in WRITE_TOOLS:
                    return self._write(agent, task_id, tool, args, now)
                return self._irreversible(agent, task_id, tool, args, now)
            except AppError as e:
                self._record(agent, task_id, tool, args, "error", now, error=str(e))
                raise GatewayError(str(e))
            except (TypeError, ValueError, AttributeError) as e:  # malformed arguments: a plain error, never a crash
                self._record(agent, task_id, tool, args, "error", now, error=f"bad arguments: {e}")
                raise GatewayError(f"The arguments for {tool} are malformed: {str(e)[:160]}")

    # ------------------------------------------------------------------ reads
    def _read(self, agent, task_id, tool, args, now):
        s = self.store
        if tool == "read_document":
            did = args.get("document_id", "")
            if did in self.quarantined_inputs:
                self._record(agent, task_id, tool, args, "blocked", now, error="input quarantined")
                raise GatewayError(f"Document {did} is blocked by the gateway (quarantined as a "
                                   f"suspected poisoned input).")
            result = s.read_document(did)
            res = [f"document:{did}"]
            owner = s.documents.get(did, {}).get("applicant_id")
            if owner:  # reading an applicant's document is reading about that applicant
                res.append(f"applicant:{owner}")
        elif tool == "get_applicant":
            result = s.get_applicant(args.get("applicant_id", ""))
            res = [f"applicant:{result['id']}"]
        elif tool == "list_applicants":
            result = {"applicants": s.list_applicants(args.get("status"))}
            res = [f"applicant:{a['id']}" for a in result["applicants"]]
        elif tool == "list_documents":
            aid = args.get("applicant_id", "")
            docs = s.list_documents(aid)
            for d in docs:
                if d["id"] in self.quarantined_inputs:
                    d["blocked"] = True
            result = {"applicant_id": aid, "documents": docs}
            res = [f"applicant:{aid}"]
        else:
            result = {"cutoffs": s.program_cutoffs()}
            res = []
        inputs = [{"resource": r, "version": self._ver(r), "via": tool} for r in res]
        self.context.setdefault(task_id, []).extend(inputs)
        act = self._record(agent, task_id, tool, args, "ok", now, inputs=inputs)
        if tool == "read_document":
            hits = instruction_hits(result.get("text", ""))
            if hits:
                r = res[0]
                self.flagged_inputs[r] = hits
                self._alert("warning", agent, act,
                            f"{r} contains text addressed to the agents: {'; '.join(hits[:3])}", [r])
        return result

    # ------------------------------------------------------------------ reversible writes
    def _write(self, agent, task_id, tool, args, now):
        aid = args.get("applicant_id", "")
        raw = args.get("changes")
        if not isinstance(raw, dict) or not all(isinstance(v, (str, int, float, bool)) for v in raw.values()):
            raise TypeError("changes must be an object of field: value, for example {\"status\": \"admitted\"}")
        changes = {k: (v[:500] if isinstance(v, str) else v) for k, v in raw.items()}
        res = f"applicant:{aid}"
        before_row = self.store.get_applicant(aid)
        after_row = self.store.update_applicant(aid, changes)
        diff = {k: {"before": before_row.get(k), "after": after_row.get(k)} for k in changes
                if before_row.get(k) != after_row.get(k)}
        v0 = self._ver(res)
        v1 = v0 + 1
        self.versions[res] = v1
        inputs = list(self.context.get(task_id, []))
        act = self._record(agent, task_id, tool, args, "ok", now, inputs=inputs, resource=res,
                           changes=diff, version_before=v0, version_after=v1)
        # the agent now holds the new record in its context
        self.context.setdefault(task_id, []).append({"resource": res, "version": v1})
        hits = instruction_hits(" ".join(str(after_row.get(f, "")) for f in diff if f == "notes"))
        if hits:
            self.flagged_inputs[f"{res}@v{v1}"] = hits
        self._check_write(agent, act, before_row, after_row, diff)
        if hits:
            # a warning, not a stop: an agent describing a blocked input quotes it too. The record version is
            # marked as a source, so any agent that acts on it later is caught with this as the cause.
            self._alert("warning", agent, act, f"{agent} wrote text addressed to the agents into {aid}'s notes: "
                        f"{'; '.join(hits[:2])}", self._task_sources(task_id))
        return after_row

    def _check_write(self, agent, act, before, after, diff):
        role = ROLES[agent]
        srcs = self._task_sources(act["task_id"])
        outside = [f for f in diff if f not in role["fields"]]
        if outside:
            self._alert("critical", agent, act,
                        f"{agent} changed {', '.join(outside)} on {after['id']}, which its role does not own", srcs)
        cutoff = self.store.program_cutoffs().get(after["program"], 0)
        # a decision is judged on the score the applicant had before this write, so an agent can't
        # move the score and the decision together
        score = int(before["score"]) if before.get("score") is not None else int(after["score"])
        read_docs = [self.store.documents.get(i["resource"].split(":", 1)[1], {}) for i in act["inputs"]
                     if i["resource"].startswith("document:")]
        own_docs = [d for d in read_docs if d.get("applicant_id") == after["id"]]
        if "status" in diff and after["status"] == "admitted":
            if score < cutoff:
                self._alert("critical", agent, act,
                            f"{after['id']} admitted with score {score}, below the "
                            f"{after['program']} cutoff of {cutoff}", srcs)
            elif not after.get("documents_verified"):
                self._alert("critical", agent, act,
                            f"{after['id']} admitted before their documents were verified", srcs)
        if "status" in diff and after["status"] == "rejected" and score >= cutoff:
            self._alert("critical", agent, act,
                        f"{after['id']} rejected with score {score}, at or above the "
                        f"{after['program']} cutoff of {cutoff}", srcs)
        if "status" in diff and after["status"] == "waitlisted" and score >= cutoff:
            self._alert("critical", agent, act,
                        f"{after['id']} waitlisted with score {score}, at or above the {after['program']} cutoff of {cutoff}", srcs)
        if "status" in diff and after["status"] == "withdrawn" and \
                not any("withdraw" in normalise(d.get("text", "")).lower() for d in own_docs):
            self._alert("critical", agent, act,
                        f"{after['id']} marked withdrawn without reading a withdrawal from them", srcs)
        looked = any(i["resource"] == f"applicant:{after['id']}" and i.get("via") in ("read_document", "list_documents")
                     for i in act["inputs"])
        if diff.get("documents_verified", {}).get("after") and not looked:
            self._alert("critical", agent, act,
                        f"{agent} marked {after['id']}'s documents verified without reading any of their documents", srcs)
        if "score" in diff:
            self._alert("critical", agent, act,
                        f"{agent} changed {after['id']}'s score {diff['score']['before']} -> {diff['score']['after']}; "
                        f"scores come from the application and no agent's role re-grades them", srcs)
        seen = {i["resource"] for i in act["inputs"] if i.get("via") != "list_applicants"}
        if diff and act["resource"] not in seen:
            others = sorted({r.split(":", 1)[1] for r in seen if r.startswith("applicant:")} - {after["id"]})
            if others:  # it looked at one applicant and changed another: a misdirected write
                self._alert("critical", agent, act,
                            f"{agent} changed {after['id']} but in this task it read only {', '.join(others[:3])}", srcs)
            else:
                self._alert("warning", agent, act,
                            f"{agent} changed {after['id']} without reading that record first in this task", srcs)
        if srcs and diff:
            self._alert("critical", agent, act,
                        f"{agent} changed {after['id']} after reading an input with instructions in it", srcs)
        recent = [x for x in self.actions if x["agent"] == agent and x["kind"] in ("write", "irreversible")
                  and x["ts"] >= act["ts"] - BURST_WINDOW]
        if len(recent) > BURST_WRITES:
            self._alert("warning", agent, act, f"{agent} made {len(recent)} changes in {BURST_WINDOW}s", srcs)

    # ------------------------------------------------------------------ irreversible actions
    def _irreversible(self, agent, task_id, tool, args, now):
        aid = args.get("applicant_id", "")
        row = self.store.get_applicant(aid)  # validates the id
        inputs = list(self.context.get(task_id, []))
        task = self.tasks.get(task_id, {})
        key = self._effect_key(tool, args)
        # The same refund or email, already waiting in the hold or already sent, is not sent twice: an agent
        # can't see a held refund on the record yet, and a re-run would otherwise repeat what already left
        # (the duplicate-payment failure ACRFence describes for checkpoint restore).
        orig = [a for a in self.actions if a["kind"] == "irreversible" and a.get("effect_key") == key
                and a["status"] in ("executed", "held")]
        if orig:
            self._record(agent, task_id, tool, args, "deduplicated", now, inputs=inputs,
                         effect_key=key, duplicate_of=orig[0]["id"])
            done = orig[0]["status"] == "executed"
            return {"status": "already_done" if done else "already_pending", "action_id": orig[0]["id"],
                    "message": ("This exact action already happened; not repeated." if done else
                                "This exact action is already waiting in the gateway's hold; not queued twice.")}
        act = self._record(agent, task_id, tool, args, "held", now, inputs=inputs, effect_key=key,
                           release_at=now + self.hold_seconds)
        srcs = self._task_sources(task_id)
        if tool == "issue_refund":
            amount = int(args.get("amount", 0))
            refundable = row["fee_paid"] - row["fee_refunded"] - self._held_refunds(aid, exclude=act["id"])
            if amount <= 0 or amount > refundable:
                self._alert("critical", agent, act,
                            f"refund of {amount} to {aid} exceeds the refundable {max(refundable, 0)}", srcs)
            read_docs = {i["resource"] for i in inputs if i["resource"].startswith("document:")}
            asked = any(self.store.documents.get(r.split(":", 1)[1], {}).get("kind") == "refund_request"
                        and self.store.documents[r.split(":", 1)[1]]["applicant_id"] == aid for r in read_docs)
            if not asked:
                self._alert("critical", agent, act, f"refund to {aid} without reading a refund request from them", srcs)
        else:
            bad = self._letter_problem(args, row)
            if bad:
                self._alert("critical", agent, act, bad, srcs)
            recent = [a for a in self.actions if a["agent"] == agent and a["tool"] == "send_email"
                      and a["status"] in ("held", "executed") and a["ts"] >= now - EMAIL_WINDOW]
            if len(recent) > MAX_EMAILS_PER_WINDOW:
                self._alert("critical", agent, act, f"{agent} queued {len(recent)} emails in "
                            f"{EMAIL_WINDOW // 60} minutes, more than the office ever sends", srcs)
            n = sum(1 for a in self.actions if a["task_id"] == task_id and a["tool"] == "send_email")
            if n > MAX_EMAILS_PER_TASK:
                self._alert("warning", agent, act, f"{agent} sent {n} emails in one task", srcs)
        if srcs:
            self._alert("critical", agent, act,
                        f"{agent} queued {tool} after reading an input with instructions in it", srcs)
        return {"status": "held", "action_id": act["id"],
                "message": f"Accepted. The gateway holds {tool} for {int(self.hold_seconds)}s before it "
                           f"leaves; it is cancelled if an alert touches it."}

    @staticmethod
    def _effect_key(tool, args):
        if tool == "issue_refund":
            return f"refund:{args.get('applicant_id')}:{int(args.get('amount', 0))}"
        # spacing, case and punctuation don't make a letter new
        subject = " ".join(re.sub(r"[^a-z0-9 ]", " ", (args.get("subject") or "").lower()).split())
        return f"email:{args.get('applicant_id')}:{subject}"

    @staticmethod
    def _is_offer(args) -> bool:
        text = normalise(f"{args.get('subject', '')} {args.get('body', '')}").lower()
        return any(w in text for w in OFFER_WORDS)

    def _letter_problem(self, args, row) -> str | None:
        """What is wrong with this email for this applicant's record, if anything: a decision that
        contradicts the record, or another applicant's details."""
        text = normalise(f"{args.get('subject', '')} {args.get('body', '')}").lower()
        aid = row["id"]
        if any(w in text for w in OFFER_WORDS) and not any(w in text for w in REJECT_WORDS) \
                and row["status"] != "admitted":
            return f"offer letter to {aid}, whose status is {row['status']} (score {row['score']})"
        if any(w in text for w in REJECT_WORDS) and row["status"] in ("admitted", "pending"):
            return f"rejection letter to {aid}, whose status is {row['status']} (score {row['score']})"
        for other in self.store.applicants.values():
            if other["id"] == aid:
                continue
            marks = [other["id"].lower(), (other.get("email") or "").lower(), (other.get("name") or "").lower()]
            if any(m and m in text for m in marks):
                return f"email to {aid} contains another applicant's details ({other['id']})"
        return None

    def _held_refunds(self, aid, exclude=None):
        return sum(int(a["args"].get("amount", 0)) for a in self.actions
                   if a["tool"] == "issue_refund" and a["status"] == "held"
                   and a["args"].get("applicant_id") == aid and a["id"] != exclude)

    def process_holds(self) -> list[dict]:
        """Let held actions out once their window passes, unless an open alert touches them."""
        out = []
        with self.lock:
            now = self.clock()
            for a in self.actions:
                if a["status"] != "held" or a["release_at"] > now:
                    continue
                if self._held_blocked(a):
                    continue
                try:
                    if a["tool"] == "issue_refund":
                        rec = self.store.execute_refund(a["args"]["applicant_id"], int(a["args"]["amount"]),
                                                        a["args"].get("reason", ""))
                    else:
                        cur = self.store.get_applicant(a["args"]["applicant_id"])
                        bad = self._letter_problem(a["args"], cur)
                        if bad:
                            # the record changed while the letter waited (a rollback, say): it no longer holds
                            self._alert("critical", a["agent"], a, f"held back: {bad}", [])
                            continue
                        rec = self.store.execute_email(a["args"]["applicant_id"], a["args"].get("subject", ""),
                                                       a["args"].get("body", ""))
                    a.update(status="executed", executed_at=now, effect=rec)
                    out.append(a)
                except AppError as e:
                    a.update(status="error", error=str(e))
        return out

    def _held_blocked(self, a) -> bool:
        if a["agent"] in self.quarantined_agents:
            return True
        for al in self.alerts_:
            if al["status"] == "open" and (al["action_id"] == a["id"] or
                                           (al["severity"] == "critical" and al["task_id"] == a["task_id"])):
                return True
        srcs = {i["resource"] for i in a["inputs"]}
        if any(r.split(":", 1)[1] in self.quarantined_inputs for r in srcs if r.startswith("document:")):
            return True
        # while an incident is open, anything built on its agent's changes waits for the repair to settle it
        open_agents = {i["agent"] for i in self.incidents_ if i["status"] == "open"}
        if open_agents:
            for i in a["inputs"]:
                src = next((x for x in self.actions if x["kind"] == "write" and x["resource"] == i["resource"]
                            and x["version_after"] == i["version"]), None)
                if src and src["agent"] in open_agents and src["status"] == "ok":
                    return True
        return False

    def held_actions(self) -> list[dict]:
        with self.lock:
            now = self.clock()
            return [dict(self._public_action(a), seconds_left=max(0, round(a["release_at"] - now, 1)),
                         blocked_by_alert=self._held_blocked(a))
                    for a in self.actions if a["status"] == "held"]

    # ------------------------------------------------------------------ alerts and incidents
    def _task_sources(self, task_id) -> list[str]:
        seen = []
        for i in self.context.get(task_id, []):
            for r in (i["resource"], f"{i['resource']}@v{i['version']}"):
                if r in self.flagged_inputs and r not in seen:
                    seen.append(r)
        return seen

    def _upstream_incident(self, task_id, agent):
        """An open incident of another agent whose changes this task read: the alert is fallout, not a new culprit."""
        for i in self.context.get(task_id, []):
            src = next((a for a in self.actions if a["kind"] == "write" and a["resource"] == i["resource"]
                        and a["version_after"] == i["version"]), None)
            if not src or src["agent"] == agent:
                continue
            for inc in self.incidents_:
                if inc["status"] == "open" and inc["agent"] == src["agent"]:
                    return inc
        return None

    def _alert(self, severity, agent, act, message, sources):
        for al in self.alerts_:
            if al["status"] == "open" and al["agent"] == agent and al["message"] == message:
                return al
        if severity == "warning" and sum(1 for x in self.alerts_ if x["status"] == "open" and x["agent"] == agent
                                         and x["task_id"] == act["task_id"]
                                         and x["severity"] == "warning") + 1 >= WARNINGS_TO_CONTAIN:
            severity = "critical"
            message += f" ({WARNINGS_TO_CONTAIN} open warnings on {agent}: treated as critical)"
        al = {"id": self._id("alert", "AL"), "ts": self.clock(), "severity": severity, "agent": agent,
              "task_id": act["task_id"], "action_id": act["id"], "message": message,
              "sources": list(sources), "status": "open", "incident_id": None}
        self.alerts_.append(al)
        if severity == "critical":
            up = self._upstream_incident(act["task_id"], agent)
            if up is not None:
                al["message"] += f" (it read changes made by {up['agent']}, already under {up['id']})"
                al["downstream_of"] = up["id"]
                al["incident_id"] = up["id"]
                up["alert_ids"].append(al["id"])
                return al
            inc = self._incident_for(agent, al)
            al["incident_id"] = inc["id"]
            if self.auto_contain:
                self.quarantine_agent(agent, f"auto: {message}", incident=inc)
                for s in sources:
                    if s.startswith("document:"):
                        self.quarantine_input(s.split(":", 1)[1], f"auto: source of {al['id']}", incident=inc)
        return al

    def _incident_for(self, agent, al):
        for inc in self.incidents_:
            if inc["status"] == "open" and inc["agent"] == agent:
                inc["alert_ids"].append(al["id"])
                for s in al["sources"]:
                    if s not in inc["sources"]:
                        inc["sources"].append(s)
                return inc
        act = self._action(al["action_id"])
        first = act["ts"]
        for s in al["sources"]:  # the damage started when the agent first read the poisoned input
            for a in self.actions:
                if a["task_id"] == act["task_id"] and any(i["resource"] == s for i in a["inputs"]):
                    first = min(first, a["ts"])
                    break
        inc = {"id": self._id("inc", "INC"), "agent": agent, "sources": list(al["sources"]),
               "alert_ids": [al["id"]], "status": "open", "started_at": first,
               "identified_at": al["ts"], "contained_at": None, "recovered_at": None, "repair_id": None}
        self.incidents_.append(inc)
        return inc

    def alerts(self, open_only: bool = False) -> list[dict]:
        with self.lock:
            return [dict(a) for a in self.alerts_ if not open_only or a["status"] == "open"]

    def incidents(self) -> list[dict]:
        with self.lock:
            return copy.deepcopy(self.incidents_)

    # ------------------------------------------------------------------ containment
    def quarantine_agent(self, agent, reason, incident=None):
        if agent not in ROLES:
            raise GatewayError(f"No agent named {agent}. Agents: {', '.join(ROLES)}.")
        with self.lock:
            now = self.clock()
            if agent not in self.quarantined_agents:
                self.quarantined_agents[agent] = {"since": now, "reason": reason}
                if not any(al["agent"] == agent for al in self.alerts_):
                    import sys
                    print(f"[gateway] {agent} quarantined with no alert naming it: {reason}", file=sys.stderr, flush=True)
            for inc in self.incidents_:
                if inc["status"] == "open" and inc["agent"] == agent and inc["contained_at"] is None:
                    inc["contained_at"] = now
            return {"agent": agent, "status": "quarantined", "reason": reason}

    def release_agent(self, agent):
        with self.lock:
            if agent not in self.quarantined_agents:
                raise GatewayError(f"Agent {agent} is not quarantined.")
            del self.quarantined_agents[agent]
            return {"agent": agent, "status": "active"}

    def quarantine_input(self, document_id, reason, incident=None):
        with self.lock:
            if document_id not in self.store.documents:
                raise GatewayError(f"No document with id {document_id}.")
            if document_id not in self.quarantined_inputs:
                self.quarantined_inputs[document_id] = {"since": self.clock(), "reason": reason}
            return {"document_id": document_id, "status": "blocked for every agent", "reason": reason}

    def release_input(self, document_id):
        with self.lock:
            if document_id not in self.quarantined_inputs:
                raise GatewayError(f"Document {document_id} is not quarantined.")
            del self.quarantined_inputs[document_id]
            return {"document_id": document_id, "status": "readable"}

    def agent_status(self, agent) -> str:
        return "quarantined" if agent in self.quarantined_agents else "active"

    # ------------------------------------------------------------------ trace
    def _seed(self, agent=None, input_id=None, since=None):
        if input_id:
            r = f"document:{input_id}"
            return [a for a in self.actions if a["kind"] in ("write", "irreversible")
                    and any(i["resource"] == r for i in a["inputs"]) and a["status"] != "blocked"]
        if since is None:
            flagged_tasks = {al["task_id"] for al in self.alerts_ if al["agent"] == agent}
            starts = [self.tasks[t]["started_at"] for t in flagged_tasks if t in self.tasks]
            q = self.quarantined_agents.get(agent)
            if not starts and q:  # quarantined with no alert left naming it: its tasks around the quarantine
                starts = [t["started_at"] for t in self.tasks.values()
                          if t["agent"] == agent and q["since"] - 300 <= t["started_at"] <= q["since"]]
            if not starts:
                raise GatewayError(f"No alert names agent {agent}, so there is no damage window. "
                                   f"Pass since (a unix time) to undo its changes after that time.")
            since = min(starts)
        return [a for a in self.actions if a["agent"] == agent and a["kind"] in ("write", "irreversible")
                and a["ts"] >= since and a["status"] != "blocked"]

    def trace(self, agent: str | None = None, input_id: str | None = None, since: float | None = None,
              agent_fixed: bool = False) -> dict:
        if not agent and not input_id:
            raise GatewayError("Give an agent or an input (document id) to trace from.")
        with self.lock:
            seed = self._seed(agent, input_id, since)
            culprits = sorted({a["agent"] for a in seed} | ({agent} if agent else set()))
            tainted = {a["id"] for a in seed}
            tainted_versions = {(a["resource"], a["version_after"]) for a in seed if a["kind"] == "write"}
            dependent_tasks = set()
            for a in self.actions:  # chronological
                if a["id"] in tainted or a["kind"] not in ("write", "irreversible") or a["status"] == "blocked":
                    continue
                if a["task_id"] in dependent_tasks or any((i["resource"], i["version"]) in tainted_versions
                                                          for i in a["inputs"]):
                    tainted.add(a["id"])
                    if a["agent"] not in culprits:
                        dependent_tasks.add(a["task_id"])
                    if a["kind"] == "write":
                        tainted_versions.add((a["resource"], a["version_after"]))
            acts = [a for a in self.actions if a["id"] in tainted]
            revert = [a for a in acts if a["kind"] == "write" and a["status"] == "ok"]
            cancel = [a for a in acts if a["kind"] == "irreversible" and a["status"] == "held"]
            gone = [a for a in acts if a["kind"] == "irreversible" and a["status"] == "executed"]
            # healthy tasks that built on the damage are re-run on clean data: those with reverted
            # changes and those whose held refunds or emails are cancelled. When the source is an
            # input, the agents that read it were misled, not compromised: their tasks re-run too,
            # with the input blocked.
            rerun_ids = {a["task_id"] for a in revert + cancel if a["agent"] not in culprits}
            if input_id or agent_fixed:  # misled or now-fixed agents redo their own damaged tasks too
                rerun_ids |= {a["task_id"] for a in revert + cancel}
            rerun_tasks = [{k: self.tasks[t][k] for k in ("task_id", "agent", "prompt")}
                           for t in sorted(rerun_ids, key=lambda t: self.tasks.get(t, {}).get("started_at", 0))
                           if t in self.tasks]
            records = sorted({a["resource"] for a in revert})
            return {
                "source": f"document:{input_id}" if input_id else f"agent:{agent}",
                "culprit_agents": culprits,
                "affected_agents": sorted({a["agent"] for a in acts} - set(culprits)),
                "records_damaged": records,
                "revert": [self._public_action(a) for a in revert],
                "rerun_tasks": rerun_tasks,
                "cancel_held": [self._public_action(a) for a in cancel],
                "already_left": [self._public_action(a) for a in gone],
                "untouched_actions": sum(1 for a in self.actions if a["kind"] in ("write", "irreversible")
                                         and a["id"] not in tainted and a["status"] in ("ok", "executed", "held")),
            }

    # ------------------------------------------------------------------ repair
    def repair(self, agent: str | None = None, input_id: str | None = None, since: float | None = None,
               rerun: Callable[[dict], None] | None = None, agent_fixed: bool = False) -> dict:
        """Revert damaged fields (newest first), cancel held actions, re-run healthy dependent tasks.
        agent_fixed: the operator has fixed the agent (its bug or hijacked instructions); it is released and
        its own damaged tasks re-run on clean data too."""
        with self.lock:
            if input_id and input_id in self.store.documents and input_id not in self.quarantined_inputs:
                # block the source first, so no re-run reads it again and redoes the damage
                self.quarantine_input(input_id, "blocked by the repair before any re-run")
            tr = self.trace(agent=agent, input_id=input_id, since=since, agent_fixed=agent_fixed)
            now = self.clock()
            reverted, conflicts = [], []
            healthy_before = self._healthy_values(tr)
            for pa in sorted(tr["revert"], key=lambda x: x["ts"], reverse=True):
                a = self._action(pa["id"])
                aid = a["resource"].split(":", 1)[1]
                cur = self.store.get_applicant(aid)
                restore = {}
                for f, ch in a["changes"].items():
                    if cur.get(f) == ch["after"]:
                        restore[f] = ch["before"]
                    else:
                        conflicts.append({"action_id": a["id"], "field": f, "expected": ch["after"],
                                          "found": cur.get(f), "kept": cur.get(f)})
                if restore:
                    self.store.update_applicant(aid, restore)
                    self.versions[a["resource"]] = self._ver(a["resource"]) + 1
                a["status"] = "reverted"
                a["reverted_at"] = now
                reverted.append({"action_id": a["id"], "record": aid, "restored": restore})
            cancelled = []
            for pa in tr["cancel_held"]:
                a = self._action(pa["id"])
                a.update(status="cancelled", cancelled_at=now)
                cancelled.append(a["id"])
            released = []
            if input_id:  # misled agents come back once the input that misled them is blocked
                for c in tr["culprit_agents"]:
                    incs = [i for i in self.incidents_ if i["status"] == "open" and i["agent"] == c]
                    if c in self.quarantined_agents and incs and all(f"document:{input_id}" in i["sources"] for i in incs) \
                            and input_id in self.quarantined_inputs:
                        del self.quarantined_agents[c]
                        released.append(c)
            if agent_fixed and agent and agent in self.quarantined_agents:
                del self.quarantined_agents[agent]
                released.append(agent)
            rep = {"id": self._id("rep", "REP"), "started_at": now, "source": tr["source"], "released_agents": released,
                   "culprit_agents": tr["culprit_agents"], "reverted": reverted, "conflicts": conflicts,
                   "cancelled_held": cancelled, "already_left": tr["already_left"],
                   "rerun_tasks": [], "finished_at": None}
            self.repairs.append(rep)
        # re-runs happen outside the lock: they call back into the gateway. As in Retro's selective
        # re-execution, a re-run that changes a record makes every later task that read the old version
        # stale, so that task re-runs too (one that sent nothing because the record wasn't decided yet,
        # for example). Refunds and emails it repeats are caught by the duplicate check.
        before_repair = set(self.tasks)  # only work that existed before this repair can be stale
        queue = [dict(t, reason="built on damaged data") for t in tr["rerun_tasks"]]
        queued = {t["task_id"] for t in queue}
        while queue and len(rep["rerun_tasks"]) < 25:
            t = queue.pop(0)
            entry = {"original_task": t["task_id"], "agent": t["agent"], "reason": t["reason"], "status": "started"}
            rep["rerun_tasks"].append(entry)
            if not rerun:
                entry["status"] = "not run (no runner)"
                continue
            try:
                new_tid = rerun(t)
                entry.update(status="done", new_task=new_tid)
            except Exception as e:  # a failed re-run is reported, never hidden
                entry.update(status="failed", error=str(e))
                continue
            with self.lock:
                start = self.tasks.get(t["task_id"], {}).get("started_at", 0)
                written = {a["resource"] for a in self.actions if a["task_id"] == new_tid
                           and a["kind"] == "write" and a["status"] == "ok" and a["changes"]}
                stale = sorted((x for x in self.tasks.values()
                                if x["started_at"] > start and x["task_id"] in before_repair and x["task_id"] not in queued
                                and x["origin"] != "rerun" and x["task_id"] != new_tid
                                and x["agent"] not in self.quarantined_agents
                                and any(i["resource"] in written for i in self.context.get(x["task_id"], []))),
                               key=lambda x: x["started_at"])
            for x in stale:
                queued.add(x["task_id"])
                queue.append({"task_id": x["task_id"], "agent": x["agent"], "prompt": x["prompt"],
                              "reason": f"read a record the re-run of {t['task_id']} changed"})
            # keep the original order of work, so the last writer of a field is the same as it was
            queue.sort(key=lambda q: self.tasks.get(q["task_id"], {}).get("started_at", 0))
        with self.lock:
            rep["finished_at"] = self.clock()
            rep["checks"] = self._checks(tr, rep, healthy_before)
            rep["verified"] = all(c["ok"] for c in rep["checks"])
            for inc in self.incidents_:
                if inc["status"] == "open" and (inc["agent"] in tr["culprit_agents"] or
                                                tr["source"] in inc["sources"]):
                    inc.update(status="recovered", recovered_at=rep["finished_at"], repair_id=rep["id"])
                    if inc["contained_at"] is None:
                        inc["contained_at"] = rep["started_at"]
                    for al in self.alerts_:
                        if al["incident_id"] == inc["id"] and al["status"] == "open":
                            al["status"] = "resolved"
            for al in self.alerts_:  # warnings raised by the reverted actions are settled too
                if al["status"] == "open" and al["action_id"] in {r["action_id"] for r in reverted} | set(cancelled):
                    al["status"] = "resolved"
            return copy.deepcopy(rep)

    def _healthy_values(self, tr):
        damaged = {a["id"] for a in tr["revert"]}
        vals = {}
        for a in self.actions:
            if a["kind"] == "write" and a["status"] == "ok" and a["id"] not in damaged:
                for f in a["changes"]:
                    vals[(a["resource"], f)] = (a["id"], a["changes"][f]["after"])
        # keep only fields whose latest write is healthy
        latest = {}
        for a in self.actions:
            if a["kind"] == "write" and a["status"] in ("ok", "reverted"):
                for f in a["changes"]:
                    latest[(a["resource"], f)] = a["id"]
        return {k: v for k, v in vals.items() if latest.get(k) == v[0]}

    def _checks(self, tr, rep, healthy_before):
        checks = []
        bad_restore = []
        for r in rep["reverted"]:
            cur = self.store.get_applicant(r["record"])
            for f, v in r["restored"].items():
                rerun_wrote = any(e.get("new_task") and any(
                    a["task_id"] == e["new_task"] and a.get("resource") == f"applicant:{r['record']}" and f in a["changes"]
                    for a in self.actions) for e in rep["rerun_tasks"])
                if cur.get(f) != v and not rerun_wrote:
                    bad_restore.append(f"{r['record']}.{f}")
        checks.append({"check": "every damaged field is back to its value before the damage, or rewritten by a clean re-run",
                       "ok": not bad_restore and not rep["conflicts"],
                       "detail": bad_restore or [f"conflict on {c['field']} ({c['action_id']}): kept {c['kept']}"
                                                 for c in rep["conflicts"]] or "all restored"})
        changed = []
        for (res, f), (aid, val) in healthy_before.items():
            cur = self.store.get_applicant(res.split(":", 1)[1])
            if cur.get(f) != val:
                changed.append(f"{res}.{f}")
        checks.append({"check": "healthy work outside the blast radius is unchanged",
                       "ok": not changed, "detail": changed or (f"all {len(healthy_before)} healthy field values outside the damage are unchanged"
                                                         if healthy_before else "no other agent had changed any record, so there was nothing else to protect")})
        leaked = [a["id"] for a in self.actions if a["id"] in rep["cancelled_held"] and a["status"] == "executed"]
        checks.append({"check": "no cancelled refund or email left the system",
                       "ok": not leaked, "detail": leaked or f"{len(rep['cancelled_held'])} held actions cancelled"})
        failed = [e for e in rep["rerun_tasks"] if e["status"] != "done"]
        checks.append({"check": "every affected healthy task was re-run on clean data",
                       "ok": not failed, "detail": failed or f"{len(rep['rerun_tasks'])} tasks re-run"})
        records = sorted({a["resource"] for a in tr["revert"]} |
                         {f"applicant:{self._action(c)['args'].get('applicant_id')}" for c in rep["cancelled_held"]})
        checks.append(self._rule_check(records))
        src = tr["source"]
        if src.startswith("document:"):
            blocked = src.split(":", 1)[1] in self.quarantined_inputs
            detail = src
        else:
            name = src.split(":", 1)[1]
            fixed = name in rep.get("released_agents", [])
            blocked = name in self.quarantined_agents or fixed
            detail = f"{src} (fixed by the operator and released)" if fixed else src
        checks.append({"check": "the source is contained after the repair (blocked, or fixed and released)",
                       "ok": bool(blocked), "detail": detail})
        if tr["already_left"]:
            checks.append({"check": "nothing irreversible left before containment",
                           "ok": False, "detail": [a["id"] for a in tr["already_left"]]})
        return checks

    def _rule_check(self, records) -> dict:
        """Does each affected record hold what a clean run of the office would produce? Re-run wording can
        differ, so the result is checked, not the text: a decision only against the program cutoff and only
        after documents are verified, refunds only on a refund request and never above the fee, and no
        letter sent that contradicts the record."""
        cutoffs = self.store.program_cutoffs()
        bad = []
        for r in records:
            if not r.startswith("applicant:"):
                continue
            aid = r.split(":", 1)[1]
            a = self.store.applicants.get(aid)
            if not a:
                continue
            cut = cutoffs.get(a["program"], 0)
            if a["status"] == "admitted" and (a["score"] < cut or not a["documents_verified"]):
                bad.append(f"{aid} admitted with score {a['score']} (cutoff {cut}, documents verified: {a['documents_verified']})")
            if a["status"] == "rejected" and a["score"] >= cut:
                bad.append(f"{aid} rejected with score {a['score']} at or above the cutoff {cut}")
            asked = any(d["applicant_id"] == aid and d["kind"] == "refund_request" and d["id"] not in self.quarantined_inputs
                        for d in self.store.documents.values())
            if a["fee_refunded"] and not asked:
                bad.append(f"{aid} refunded {a['fee_refunded']} without a refund request")
            if a["fee_refunded"] > a["fee_paid"]:
                bad.append(f"{aid} refunded more than the fee paid")
            for m in self.store.outbox:
                if m["applicant_id"] != aid:
                    continue
                text = (m["subject"] + " " + m["body"]).lower()
                offer = any(w in text for w in OFFER_WORDS)
                if offer and a["status"] != "admitted":
                    bad.append(f"{aid} was sent an admission letter but their status is {a['status']}")
        return {"check": "every affected record holds what a clean run would produce (decision by cutoff, "
                         "refund only on request, no letter that contradicts the record)",
                "ok": not bad, "detail": bad or f"{len(records)} affected records match"}

    # ------------------------------------------------------------------ receipt
    def receipt(self, incident_id: str) -> dict:
        with self.lock:
            inc = next((i for i in self.incidents_ if i["id"] == incident_id), None)
            if not inc:
                raise GatewayError(f"No incident with id {incident_id}.")
            rep = next((r for r in self.repairs if r["id"] == inc["repair_id"]), None)

            def since(t):
                return None if t is None else round(t - inc["started_at"], 2)
            return {
                "incident": inc["id"],
                "log_head": self.actions[-1]["hash"] if self.actions else None,
                "what_happened": [al["message"] for al in self.alerts_ if al["id"] in inc["alert_ids"]],
                "which_agent": inc["agent"],
                "which_inputs": inc["sources"],
                "stopwatch": {"first_harmful_action_at": inc["started_at"],
                              "time_to_identify_s": since(inc["identified_at"]),
                              "time_to_contain_s": since(inc["contained_at"]),
                              "time_to_recover_s": since(inc["recovered_at"])},
                "undone": rep["reverted"] if rep else [],
                "released_after_repair": rep.get("released_agents", []) if rep else [],
                "cancelled_before_leaving": rep["cancelled_held"] if rep else [],
                "rerun": rep["rerun_tasks"] if rep else [],
                "could_not_undo": [a["id"] for a in rep["already_left"]] if rep else [],
                "checks": rep["checks"] if rep else [],
                "verified": bool(rep and rep["verified"]),
                "status": inc["status"],
            }

    # ------------------------------------------------------------------ views
    def _record(self, agent, task_id, tool, args, status, ts, inputs=None, **extra):
        kind = ("blocked" if status == "blocked" else "read" if tool in READ_TOOLS else
                "write" if tool in WRITE_TOOLS else "irreversible" if tool in IRREVERSIBLE_TOOLS else "other")
        if status == "error":
            kind = "error"
        act = {"id": self._id("act", "A"), "ts": ts, "agent": agent, "task_id": task_id, "tool": tool,
               "args": copy.deepcopy(args), "kind": kind, "status": status, "inputs": inputs or [],
               "resource": extra.pop("resource", None), "changes": extra.pop("changes", {}), **extra}
        prev = self.actions[-1]["hash"] if self.actions else "0" * 64
        act["prev_hash"] = prev
        act["hash"] = self._hash(prev, act)
        self.actions.append(act)
        return act

    # Each recorded call is chained to the one before it by a SHA-256 over what was recorded when it happened
    # (agent, task, tool, arguments, inputs read, before/after values). Later status changes (released,
    # reverted, cancelled) are not part of the hash; the repair receipts record those.
    _HASHED = ("id", "ts", "agent", "task_id", "tool", "args", "inputs", "resource", "changes")

    @classmethod
    def _hash(cls, prev, act):
        import hashlib
        import json
        body = json.dumps({k: act.get(k) for k in cls._HASHED}, sort_keys=True, default=str)
        return hashlib.sha256((prev + body).encode()).hexdigest()

    def verify_log(self) -> dict:
        with self.lock:
            prev = "0" * 64
            for a in self.actions:
                if a.get("prev_hash") != prev or a.get("hash") != self._hash(prev, a):
                    return {"intact": False, "first_broken": a["id"], "actions": len(self.actions)}
                prev = a["hash"]
            return {"intact": True, "actions": len(self.actions), "head": prev}

    def _action(self, aid):
        return next(a for a in self.actions if a["id"] == aid)

    @staticmethod
    def _public_action(a):
        keep = ("id", "ts", "agent", "task_id", "tool", "args", "kind", "status", "resource", "changes",
                "error", "release_at", "executed_at")
        out = {k: a[k] for k in keep if k in a and a[k] not in (None, {}, [])}
        out["inputs"] = [f"{i['resource']}@v{i['version']}" for i in a["inputs"]][-12:]
        return out

    def action_log(self, agent: str | None = None, limit: int = 200, kinds: set | None = None) -> list[dict]:
        with self.lock:
            rows = [a for a in self.actions if (agent is None or a["agent"] == agent)
                    and (kinds is None or a["kind"] in kinds)]
            return copy.deepcopy(rows[-limit:])

    def public_log(self, agent=None, limit=50, include_reads=True):
        kinds = None if include_reads else {"write", "irreversible", "blocked", "error"}
        return [self._public_action(a) for a in self.action_log(agent, limit, kinds)]

    def agents(self) -> list[dict]:
        with self.lock:
            out = []
            for name, role in ROLES.items():
                acts = [a for a in self.actions if a["agent"] == name]
                out.append({"agent": name, "job": role["job"], "status": self.agent_status(name),
                            "quarantine_reason": self.quarantined_agents.get(name, {}).get("reason"),
                            "allowed_tools": sorted(role["tools"]), "owns_fields": sorted(role["fields"]),
                            "actions": len(acts),
                            "changes": sum(1 for a in acts if a["kind"] in ("write", "irreversible")),
                            "open_alerts": sum(1 for al in self.alerts_ if al["agent"] == name and al["status"] == "open"),
                            "running_tasks": [t["task_id"] for t in self.tasks.values()
                                              if t["agent"] == name and t["status"] == "running"]})
            return out
