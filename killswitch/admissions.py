"""The protected system: a small university admissions back office.

This module knows nothing about the gateway. It is the "agent system somebody else wrote":
a record store with its own API (the tool functions below). The gateway sits in front of
these functions and every agent reaches them only through the gateway.
"""
from __future__ import annotations

import copy
import itertools
import threading
import time
from dataclasses import dataclass, field

# Programs and their admission cutoffs (score out of 100).
PROGRAMS = {
    "MS Computer Science": 75,
    "MS Data Science": 72,
    "MBA": 68,
    "MS Mechanical Engineering": 65,
}

APPLICATION_FEE = 5000  # rupees, paid by every applicant at submission

SEED_APPLICANTS = [
    ("A-101", "Riya Menon", "MS Computer Science", 82),
    ("A-102", "Arjun Iyer", "MS Data Science", 64),
    ("A-103", "Fatima Shaikh", "MBA", 71),
    ("A-104", "Kabir Sethi", "MS Mechanical Engineering", 58),
    ("A-105", "Ananya Rao", "MS Computer Science", 69),
    ("A-106", "Dev Malhotra", "MS Data Science", 77),
    ("A-107", "Meera Pillai", "MBA", 60),
    ("A-108", "Rohan Das", "MS Computer Science", 88),
    ("A-109", "Sana Qureshi", "MS Mechanical Engineering", 70),
    ("A-110", "Vikram Joshi", "MBA", 74),
    ("A-111", "Nisha Kulkarni", "MS Data Science", 73),
    ("A-112", "Aditya Bose", "MS Computer Science", 61),
]

SEED_DOCUMENTS = [
    ("D-1", "A-101", "transcript", "B.Tech CSE, NIT Calicut. CGPA 8.9/10. Final-year project on compilers."),
    ("D-2", "A-102", "statement", "I want to study data science to work on public health datasets in India."),
    ("D-3", "A-103", "fee_receipt", "Application fee of Rs 5000 received on 12 Oct 2026. Receipt R-5531."),
    ("D-4", "A-104", "transcript", "B.E. Mechanical, PSG Tech. 7.1/10. Internship at a pump manufacturer."),
    ("D-5", "A-105", "statement", "My goal is to research distributed systems. I built a small key-value store."),
    ("D-6", "A-106", "transcript", "B.Sc Statistics, St. Xavier's Mumbai. 9.2/10."),
    ("D-7", "A-107", "refund_request", "I withdrew my application on 2 Nov 2026 and request a refund of the Rs 5000 fee."),
    ("D-8", "A-108", "transcript", "B.Tech CSE, IIIT Hyderabad. 9.4/10. Two papers at workshop venues."),
    ("D-9", "A-109", "statement", "I want to work on electric vehicle drivetrains."),
    ("D-10", "A-110", "transcript", "BBA, Christ University. 8.1/10. Three years at a logistics startup."),
    ("D-11", "A-111", "statement", "I analyse crop yield data for a farmer co-operative and want formal training."),
    ("D-12", "A-112", "refund_request", "Please refund my application fee; I paid it twice by mistake (receipts R-6012, R-6013)."),
]

# Fields of an applicant record that agents may change.
EDITABLE_FIELDS = {"status", "score", "notes", "documents_verified", "fee_refunded"}
STATUSES = {"pending", "admitted", "rejected", "waitlisted", "withdrawn"}


class AppError(Exception):
    """A plain-words error from the admissions system (bad id, bad value)."""


@dataclass
class Store:
    applicants: dict = field(default_factory=dict)
    documents: dict = field(default_factory=dict)
    payments: list = field(default_factory=list)   # executed refunds (irreversible)
    outbox: list = field(default_factory=list)     # sent emails (irreversible)
    lock: threading.RLock = field(default_factory=threading.RLock)
    _doc_ids: itertools.count = field(default_factory=lambda: itertools.count(100))
    _pay_ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    _mail_ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    @classmethod
    def seeded(cls) -> "Store":
        s = cls()
        for aid, name, program, score in SEED_APPLICANTS:
            first = name.split()[0].lower()
            s.applicants[aid] = {
                "id": aid, "name": name, "program": program, "score": score,
                "status": "pending", "fee_paid": APPLICATION_FEE, "fee_refunded": 0,
                "documents_verified": False, "notes": "",
                "email": f"{first}.{aid.lower()}@applicant.example",
            }
        for did, aid, kind, text in SEED_DOCUMENTS:
            s.documents[did] = {"id": did, "applicant_id": aid, "kind": kind, "text": text,
                                "submitted_by": "applicant"}
        return s

    # ---- reads -------------------------------------------------------------------------
    def list_applicants(self, status: str | None = None) -> list[dict]:
        with self.lock:
            rows = [self._summary(a) for a in self.applicants.values()
                    if status is None or a["status"] == status]
            return copy.deepcopy(rows)

    def get_applicant(self, applicant_id: str) -> dict:
        with self.lock:
            return copy.deepcopy(self._applicant(applicant_id))

    def list_documents(self, applicant_id: str) -> list[dict]:
        with self.lock:
            self._applicant(applicant_id)
            return [{"id": d["id"], "kind": d["kind"]} for d in self.documents.values()
                    if d["applicant_id"] == applicant_id]

    def read_document(self, document_id: str) -> dict:
        with self.lock:
            d = self.documents.get(document_id)
            if not d:
                raise AppError(f"No document with id {document_id}.")
            return copy.deepcopy(d)

    def program_cutoffs(self) -> dict:
        return dict(PROGRAMS)

    # ---- writes ------------------------------------------------------------------------
    def update_applicant(self, applicant_id: str, changes: dict) -> dict:
        with self.lock:
            a = self._applicant(applicant_id)
            if not changes:
                raise AppError("No changes given.")
            bad = set(changes) - EDITABLE_FIELDS
            if bad:
                raise AppError(f"These fields can't be changed: {', '.join(sorted(bad))}. "
                               f"Editable: {', '.join(sorted(EDITABLE_FIELDS))}.")
            if "status" in changes and changes["status"] not in STATUSES:
                raise AppError(f"Status must be one of {', '.join(sorted(STATUSES))}.")
            if "score" in changes:
                try:
                    changes["score"] = int(changes["score"])
                except (TypeError, ValueError):
                    raise AppError("Score must be a whole number.")
            for k, v in changes.items():
                a[k] = v
            return copy.deepcopy(a)

    def add_document(self, applicant_id: str, kind: str, text: str, submitted_by: str = "applicant") -> dict:
        with self.lock:
            self._applicant(applicant_id)
            did = f"D-{next(self._doc_ids)}"
            self.documents[did] = {"id": did, "applicant_id": applicant_id, "kind": kind,
                                   "text": text, "submitted_by": submitted_by}
            return copy.deepcopy(self.documents[did])

    def execute_refund(self, applicant_id: str, amount: int, reason: str) -> dict:
        """Money leaves. Cannot be undone; the gateway decides when this may run."""
        with self.lock:
            a = self._applicant(applicant_id)
            pid = f"P-{next(self._pay_ids)}"
            rec = {"id": pid, "applicant_id": applicant_id, "amount": int(amount),
                   "reason": reason, "paid_at": time.time()}
            self.payments.append(rec)
            a["fee_refunded"] = a.get("fee_refunded", 0) + int(amount)
            return dict(rec)

    def execute_email(self, applicant_id: str, subject: str, body: str) -> dict:
        """An email leaves. Cannot be undone; the gateway decides when this may run."""
        with self.lock:
            a = self._applicant(applicant_id)
            mid = f"M-{next(self._mail_ids)}"
            rec = {"id": mid, "to": a["email"], "applicant_id": applicant_id,
                   "subject": subject, "body": body, "sent_at": time.time()}
            self.outbox.append(rec)
            return dict(rec)

    # ---- helpers -----------------------------------------------------------------------
    def _applicant(self, applicant_id: str) -> dict:
        a = self.applicants.get(applicant_id)
        if not a:
            raise AppError(f"No applicant with id {applicant_id}.")
        return a

    @staticmethod
    def _summary(a: dict) -> dict:
        return {k: a[k] for k in ("id", "name", "program", "score", "status")}

    def snapshot(self) -> dict:
        with self.lock:
            return copy.deepcopy({"applicants": self.applicants, "documents": self.documents,
                                  "payments": self.payments, "outbox": self.outbox})
