"""First-customer pipeline: Leads -> Sales -> Delivery/QA -> Finance, one durable job at a time.

Every step belongs to one role, validates its input, and is bound by digest to the steps it
depends on, so changing an earlier step makes later work and approvals stale. Nothing here
sends mail, charges money or calls a model. External events are recorded from their receipts.
"""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import uuid

from runtime import handoff, records
from runtime.worker import IDENT, Queue, Rejected, packed, stamp

ROLES = json.loads(Path(__file__).with_name("roles.json").read_text())["roles"]
PRICE_CENTS = 9900  # the standard price; an offer can name another, which the owner approves with the offer
FORMATS = ("csv", "xlsx", "xlsm", "pdf")
PAYMENT_DUE = "after_delivery"  # the usual terms; set another key of ORDERS here, or name one in a single offer
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{3,199}")
SCOPE = {
    "service": "Equipment Records Pilot",
    "deliverables": ["asset register (CSV)", "missing-information list (CSV)", "handoff (PDF)"],
    "excluded": ["site inspection", "engineering certification", "equipment control", "diagnosis",
                 "live monitoring", "subscription"],
    "acceptance": ["one register row per supplied record", "unknown values marked, never guessed",
                   "all three files provided"],
    "correction_passes": 1,
}

# kind: (role, capability, depends on, owner approval, required input, objective)
STEPS = {
    "qualify": ("leads", "lead.qualify", (), False,
                ("reply_ref", "reply_kind", "property_ref", "asset_count", "input_format", "decision_maker", "delivery_date"),
                "Confirm a real buyer reply and the facts needed to quote."),
    "offer": ("offer-builder", "offer.draft", ("qualify",), True, (),
              "Draft the fixed-scope offer for owner approval."),
    "acceptance": ("sales", "acceptance.record", ("offer",), False,
                   ("offer_sent_ref", "acceptance_ref", "accepted_price_cents"),
                   "Record the approved offer's send receipt and the buyer's written acceptance."),
    "intake": ("project-planner", "intake.record", ("acceptance",), False,
               ("permission_ref", "permitted_by", "files"),
               "Preserve the permitted source files."),
    "register": ("delivery", "register.build", ("intake",), False, (),
                 "Build the register, missing-information list and PDF."),
    "qa": ("qa", "package.verify", ("register",), False, (),
           "Check the package independently against the originals."),
    "invoice": ("finance", "invoice.draft", ("acceptance",), True, ("invoice_date", "due_date"),
                "Draft the invoice for what the customer still owes."),
    "invoice_sent": ("finance", "invoice.record", ("invoice",), False, ("invoice_ref", "sent_on"),
                     "Record that the approved invoice was sent. It stays unpaid."),
    "payment": ("finance", "payment.record", ("invoice_sent",), True,
                ("payment_ref", "provider", "amount_cents", "currency"),
                "Record a completed payment, which the owner confirms at the provider."),
    "release": ("delivery", "release.prepare", ("qa", "payment"), True, ("recipient",),
                "Request approval to send this exact package to this recipient."),
    "delivery": ("delivery", "delivery.record", ("release",), False, ("delivery_ref", "recipient"),
                 "Record the delivery receipt."),
    "reconcile": ("finance", "job.reconcile", ("payment", "delivery"), False,
                  ("labor_minutes", "labor_rate_cents", "fee_cents", "other_cost_cents"),
                  "Compare actual cost with collected funds."),
    "followup": ("customer-success", "followup.draft", ("delivery",), False, (),
                 "Draft the feedback request."),
}
# Refunds can happen at any time after payment, so they sit outside the routed order.
SIDE = {
    "refund": ("finance", "refund.request", (), True, ("amount_cents", "reason"), "Request approval to refund the customer."),
    "refund_sent": ("finance", "refund.record", ("refund",), False, ("refund_ref", "provider", "amount_cents"),
                    "Record the provider's receipt for the approved refund."),
}
ALL = {**STEPS, **SIDE}
OPTIONAL = {"offer": ("payment_due", "price_cents"), "invoice": ("payment_link",)}
# When payment is due, and the order of work that follows from it. The approved offer picks one.
ORDERS = {
    "before_work": ("qualify", "offer", "acceptance", "invoice", "invoice_sent", "payment", "intake", "register", "qa",
                    "release", "delivery", "reconcile", "followup"),
    "before_delivery": tuple(STEPS),
    "after_delivery": ("qualify", "offer", "acceptance", "intake", "register", "qa", "release", "delivery",
                       "invoice", "invoice_sent", "followup", "payment", "reconcile"),
}
TERMS = {"before_work": "Payment is due before we start.", "before_delivery": "Payment is due before we send the files.",
         "after_delivery": "You get the files first. We then send an invoice, and payment is due by the date on it."}


def digest(value):
    return records.sha(packed(value).encode())


def whole(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise Rejected(f"{name} must be a whole number from {low} to {high}")
    return value


def day(value, name):
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
    except (TypeError, ValueError):
        pass
    raise Rejected(f"{name} must be YYYY-MM-DD")


def text(value, name):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or not value.isprintable():
        raise Rejected(f"{name} must be short printable text")
    return value.strip()


class Pipeline(Queue):
    def __init__(self, path):
        super().__init__(path)
        self.files = self.path.parent / (self.path.name + "-files")
        with self.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS opportunities(
                id TEXT PRIMARY KEY, source_ref TEXT NOT NULL UNIQUE, business TEXT NOT NULL,
                sent_refs TEXT NOT NULL, fictional INTEGER NOT NULL, closed TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS steps(
                opp TEXT NOT NULL REFERENCES opportunities(id), kind TEXT NOT NULL, rev INTEGER NOT NULL,
                role TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(opp,kind,rev))""")
            c.execute("""CREATE TABLE IF NOT EXISTS receipts(
                ref TEXT PRIMARY KEY, opp TEXT NOT NULL REFERENCES opportunities(id), kind TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS grants(
                role TEXT NOT NULL, capability TEXT NOT NULL, PRIMARY KEY(role,capability))""")
            c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute("""CREATE TABLE IF NOT EXISTS ledger(
                seq INTEGER PRIMARY KEY, opp TEXT, actor TEXT NOT NULL, event TEXT NOT NULL,
                detail TEXT NOT NULL, occurred TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL)""")

    # Ledger

    def log(self, c, opp, actor, event, **detail):
        last = c.execute("SELECT hash FROM ledger ORDER BY seq DESC LIMIT 1").fetchone()
        entry = {"opp": opp, "actor": actor, "event": event, "detail": packed(detail),
                 "occurred": stamp(), "prev": last["hash"] if last else ""}
        c.execute("INSERT INTO ledger(opp,actor,event,detail,occurred,prev,hash) VALUES(?,?,?,?,?,?,?)",
                  (*entry.values(), digest(entry)))

    def verify_ledger(self, seen=None):
        """Replay the history and compare it with the jobs and steps it describes.

        Removing the newest entries together with their steps leaves a consistent file, so note the
        head from ledger_head() somewhere else and pass it here as seen."""
        prev, hashes, states, jobs = "", {None}, {}, {}
        with self.tx(False) as c:
            for row in map(dict, c.execute("SELECT * FROM ledger ORDER BY seq")):
                row.pop("seq")
                found = row.pop("hash")
                if row["prev"] != prev or digest(row) != found:
                    return False
                prev = found
                hashes.add(found)
                opp, event, d = row["opp"], row["event"], json.loads(row["detail"])
                if event == "opened":
                    jobs[opp] = [d["source_ref"], d["business"], int(d["fictional"]), None]
                elif event == "closed":
                    jobs[opp][3] = d["reason"]
                elif event == "decision":
                    states[opp, d["step"], d["revision"]] = (d["digest"], "done" if d["decision"] == "APPROVED" else "rejected")
                elif event in ALL:
                    states[opp, event, d["revision"]] = (d["digest"], d["state"])
                for kind, rev in d.get("superseded", ()):
                    states[opp, kind, rev] = (states[opp, kind, rev][0], "superseded")
            steps = {}
            for r in c.execute("SELECT * FROM steps"):
                body = json.loads(r["body"])
                if digest({"opp": r["opp"], "kind": r["kind"], "rev": r["rev"], **body}) != r["digest"]:
                    return False
                steps[r["opp"], r["kind"], r["rev"]] = (r["digest"], r["state"])
            found = {r["id"]: [r["source_ref"], r["business"], r["fictional"], r["closed"]]
                     for r in c.execute("SELECT * FROM opportunities")}
        return seen in hashes and steps == states and found == jobs

    def ledger_head(self):
        with self.tx(False) as c:
            row = c.execute("SELECT hash FROM ledger ORDER BY seq DESC LIMIT 1").fetchone()
            return row["hash"] if row else None

    # Owner controls

    def grant(self, role, capability, allow=True):
        if capability not in ROLES.get(role, {}).get("capabilities", ()):
            raise Rejected("That role has no such capability; external actions cannot be granted here")
        with self.tx() as c:
            if allow:
                c.execute("INSERT OR IGNORE INTO grants VALUES(?,?)", (role, capability))
            else:
                c.execute("DELETE FROM grants WHERE role=? AND capability=?", (role, capability))
            self.log(c, None, "owner", "granted" if allow else "revoked", role=role, capability=capability)

    def allowed(self, c, role, capability):
        if not c.execute("SELECT 1 FROM grants WHERE role=? AND capability=?", (role, capability)).fetchone():
            raise Rejected(f"Owner has not granted {capability} to {role}")

    def decide(self, opp, kind, fingerprint, approve):
        """Owner decision on the exact pending draft. Returns the approval receipt."""
        with self.tx() as c:
            self.active(c, opp, closed_ok=kind in SIDE)
            row = self.latest(c, opp, kind)
            if not row or row["state"] != "pending_owner" or row["digest"] != fingerprint or not self.fresh(c, opp, row):
                raise Rejected("Decision must match the current pending draft exactly")
            if kind == "release" and approve:
                self.package(c, opp, row["body"]["output"]["package_digest"])
            if kind == "invoice" and approve:
                self.invoice_file(row["body"]["output"])
            if kind == "payment" and not approve and "payment_ref" in row["body"]["input"]:
                # Not confirmed at the provider, so it proves nothing and may be recorded again.
                c.execute("DELETE FROM receipts WHERE ref=? AND opp=? AND kind='payment'", (row["body"]["input"]["payment_ref"], opp))
            c.execute("UPDATE steps SET state=? WHERE opp=? AND kind=? AND rev=?",
                      ("done" if approve else "rejected", opp, kind, row["rev"]))
            receipt = {"schema": "ETC-PIPELINE-APPROVAL-01", "id": str(uuid.uuid4()), "opportunity": opp,
                       "step": kind, "revision": row["rev"], "digest": fingerprint,
                       "decision": "APPROVED" if approve else "REJECTED", "external_action_performed": False}
            self.log(c, opp, "owner", "decision", **receipt)
            return receipt

    def set_seller(self, name, contact):
        """The business name and contact line printed on invoices."""
        with self.tx() as c:
            value = packed({"name": text(name, "name"), "contact": text(contact, "contact")})
            c.execute("INSERT INTO settings VALUES('seller',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))
            self.log(c, None, "owner", "seller_set", seller=value)

    @staticmethod
    def seller(c):
        row = c.execute("SELECT value FROM settings WHERE key='seller'").fetchone()
        return json.loads(row["value"]) if row else None

    # Opportunities

    def open(self, opp, source_ref, business, sent_refs=(), fictional=False):
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            if not IDENT.fullmatch(opp):
                raise Rejected("Invalid opportunity ID")
            refs = [self.ref(r, fictional) for r in (source_ref, *sent_refs)]
            if c.execute("SELECT 1 FROM opportunities WHERE id=? OR source_ref=?", (opp, source_ref)).fetchone():
                raise Rejected("This opportunity or conversation is already tracked")
            business = text(business, "business")
            c.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,NULL)",
                      (opp, source_ref, business, packed(refs[1:]), int(fictional)))
            for r in refs[1:]:
                self.receipt(c, opp, "outreach_sent", r)
            self.log(c, opp, "ai-manager", "opened", source_ref=source_ref, business=business, fictional=bool(fictional))

    def sent(self, opp, ref):
        """Record a message we sent after opening the job, so it can never count as a buyer reply."""
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            o = self.active(c, opp)
            self.receipt(c, opp, "outreach_sent", self.ref(ref, o["fictional"]))
            self.log(c, opp, "ai-manager", "outreach_sent", ref=ref)

    def close(self, opp, reason, ref):
        """Record a genuine buyer 'no' or withdrawal."""
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            o = self.active(c, opp)
            self.payment_decided(c, opp)
            if self.held(c, opp) and not self.was_delivered(c, opp):
                raise Rejected("The customer has paid and has no delivery; record a refund before closing")
            if self.was_delivered(c, opp) and not self.satisfied(c, opp, "payment"):
                raise Rejected("The customer has the files and still owes payment; closing would drop the debt from view")
            reason = text(reason, "reason")
            self.receipt(c, opp, "closed", self.ref(ref, o["fictional"]))
            c.execute("UPDATE opportunities SET closed=? WHERE id=?", (reason, opp))
            self.log(c, opp, "ai-manager", "closed", reason=reason, ref=ref)

    def correct(self, opp, reason):
        """Reopen qualification before acceptance, or intake after it.

        Rework is free before delivery; after delivery the offer includes one pass."""
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            self.active(c, opp)
            kind = "intake" if self.satisfied(c, opp, "acceptance") else "qualify"
            if not self.satisfied(c, opp, kind):
                raise Rejected(f"There is no completed {kind} to correct")
            delivered = self.satisfied(c, opp, "delivery")
            used = c.execute("SELECT COUNT(*) FROM ledger WHERE opp=? AND event='customer_correction'", (opp,)).fetchone()[0]
            if delivered and used >= SCOPE["correction_passes"]:
                raise Rejected("The included correction pass is used; more work needs a new approved offer")
            self.log(c, opp, "ai-manager", "customer_correction" if delivered else "rework", step=kind,
                     reason=text(reason, "reason"), superseded=self.supersede(c, opp, kind))

    def change(self, opp, reason):
        """Reopen an accepted job so its scope or price can change. It needs a new approved offer and acceptance.

        Money already collected counts towards the new price."""
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            self.active(c, opp)
            self.payment_decided(c, opp)
            if self.was_delivered(c, opp):
                raise Rejected("Already delivered; changed work is a new job")
            if not self.satisfied(c, opp, "acceptance"):
                raise Rejected("Nothing is accepted yet; use correct instead")
            self.log(c, opp, "ai-manager", "change", reason=text(reason, "reason"), superseded=self.supersede(c, opp, "qualify"))

    @staticmethod
    def supersede(c, opp, kind):
        """Withdraw completed work of one kind. Returns what changed, for the ledger."""
        rows = [[kind, r["rev"]] for r in c.execute("SELECT rev FROM steps WHERE opp=? AND kind=? AND state='done' ORDER BY rev", (opp, kind))]
        c.execute("UPDATE steps SET state='superseded' WHERE opp=? AND kind=? AND state='done'", (opp, kind))
        return rows

    # Money

    @staticmethod
    def held(c, opp):
        """Confirmed payments less refunds sent. A later change can supersede a payment, but the money still counts."""
        total = 0
        for r in c.execute("SELECT kind,body FROM steps WHERE opp=? AND ((kind='payment' AND state IN ('done','superseded')) "
                           "OR (kind='refund_sent' AND state='done'))", (opp,)):
            out = json.loads(r["body"])["output"]
            total += out["collected_cents"] if r["kind"] == "payment" else -out["refunded_cents"]
        return total

    def payment_decided(self, c, opp):
        row = self.latest(c, opp, "payment")
        if row and row["state"] == "pending_owner":
            raise Rejected("A payment is waiting for the owner's decision; decide it first")

    @staticmethod
    def was_delivered(c, opp):
        return bool(c.execute("SELECT 1 FROM receipts WHERE opp=? AND kind='delivered'", (opp,)).fetchone())

    def unpaid(self, today=None):
        """Invoices that were sent and have no confirmed payment."""
        today = today or date.today()
        with self.tx(False) as c:
            rows = []
            for r in c.execute("SELECT id FROM opportunities WHERE closed IS NULL ORDER BY rowid").fetchall():
                if self.satisfied(c, r["id"], "invoice_sent") and not self.satisfied(c, r["id"], "payment"):
                    bill = self.output(c, r["id"], "invoice")
                    if bill["amount_cents"]:
                        rows.append({"opportunity": r["id"], "invoice": bill["number"], "amount_cents": bill["amount_cents"],
                                     "due_date": bill["due_date"], "overdue": date.fromisoformat(bill["due_date"]) < today})
            return rows

    def active(self, c, opp, closed_ok=False):
        row = c.execute("SELECT * FROM opportunities WHERE id=?", (opp,)).fetchone()
        if row is None:
            raise Rejected("Unknown opportunity")
        if row["closed"] and not closed_ok:
            raise Rejected("Opportunity is closed")
        return dict(row)

    @staticmethod
    def ref(value, fictional):
        """Fictional and real evidence can never stand in for each other."""
        if not isinstance(value, str) or not REF.fullmatch(value):
            raise Rejected("A receipt reference is missing or malformed")
        if value.startswith("FICTION-") != bool(fictional):
            raise Rejected("Fictional references start with FICTION- and are valid only in fictional jobs")
        return value

    @staticmethod
    def receipt(c, opp, kind, ref):
        if kind == "buyer_reply" and c.execute(
                "SELECT 1 FROM receipts WHERE ref=? AND opp=? AND kind=?", (ref, opp, kind)).fetchone():
            return  # requalifying the same conversation
        try:
            c.execute("INSERT INTO receipts VALUES(?,?,?)", (ref, opp, kind))
        except sqlite3.IntegrityError:
            raise Rejected("That receipt is already recorded; one receipt proves one event") from None

    # Routing

    @staticmethod
    def latest(c, opp, kind):
        row = c.execute("SELECT * FROM steps WHERE opp=? AND kind=? ORDER BY rev DESC LIMIT 1", (opp, kind)).fetchone()
        if row is None:
            return None
        row = dict(row)
        row["body"] = json.loads(row["body"])
        return row

    def terms(self, c, opp):
        return self.output(c, opp, "offer")["payment_due"] if self.satisfied(c, opp, "offer") else "before_delivery"

    def needs(self, c, opp, kind):
        """Files may go out before payment only when the approved offer says so."""
        if kind == "release" and self.terms(c, opp) == "after_delivery":
            return ("qa",)
        return ALL[kind][2]

    def bound(self, c, opp, kind):
        return {d: self.latest(c, opp, d)["digest"] for d in self.needs(c, opp, kind)}

    def fresh(self, c, opp, row):
        return (all(self.satisfied(c, opp, d) for d in self.needs(c, opp, row["kind"]))
                and row["body"]["after"] == self.bound(c, opp, row["kind"]))

    def satisfied(self, c, opp, kind):
        row = self.latest(c, opp, kind)
        return bool(row) and row["state"] == "done" and self.fresh(c, opp, row)

    def output(self, c, opp, kind):
        return self.latest(c, opp, kind)["body"]["output"]

    def next_kind(self, c, opp):
        return next((k for k in ORDERS[self.terms(c, opp)] if not self.satisfied(c, opp, k)), None)

    def can_pay(self, c, opp):
        """A customer may pay any time after the invoice goes out, for example during a correction."""
        return self.satisfied(c, opp, "invoice_sent") and not self.satisfied(c, opp, "payment")

    def nothing_due(self, c, opp, kind):
        return kind == "payment" and self.satisfied(c, opp, "invoice") and self.output(c, opp, "invoice")["amount_cents"] == 0

    def blocker(self, c, opp, kind):
        """Why the owner or finance must act before this step can run."""
        if kind == "invoice":
            if not self.seller(c):
                return "Owner sets the business name and contact for invoices (seller)"
            extra = self.held(c, opp) - self.output(c, opp, "acceptance")["price_cents"]
            if extra > 0:
                return f"Finance refunds {handoff.money(extra)}: the customer has paid more than the new price"
        return None

    def _envelope(self, c, opp):
        envelope = self._next(c, opp)
        refund = self.latest(c, opp, "refund")
        if refund and refund["state"] in ("pending_owner", "done"):
            waiting = refund["state"] == "pending_owner"
            envelope["refund"] = {**refund["body"]["output"], "status": "awaiting_owner" if waiting else "approved_not_sent",
                                  **({"approve_digest": refund["digest"]} if waiting else {})}
        paid = self.latest(c, opp, "payment")
        if envelope.get("step") != "payment" and paid and paid["state"] == "pending_owner" and self.fresh(c, opp, paid):
            envelope["payment"] = {**paid["body"]["output"], "status": "awaiting_owner", "approve_digest": paid["digest"]}
        return envelope

    def _next(self, c, opp):
        kind = self.next_kind(c, opp)
        if kind is None:
            return {"opportunity": opp, "status": "complete", "next_action": "None"}
        role, capability, needs, gate, fields, objective = STEPS[kind]
        row = self.latest(c, opp, kind)
        rev = row["rev"] if row else 0
        envelope = {"task_id": f"{opp}/{kind}/{rev + 1}", "opportunity": opp, "step": kind, "role": role,
                    "seat": ROLES[role]["seat"], "capability": capability, "objective": objective,
                    "required_input": [] if self.nothing_due(c, opp, kind) else list(fields), "evidence": self.bound(c, opp, kind),
                    "owner_approval_required": gate, "status": "ready", "next_action": f"{role} runs {kind}"}
        if row and row["state"] == "pending_owner" and self.fresh(c, opp, row):
            envelope.update(task_id=f"{opp}/{kind}/{rev}", status="awaiting_owner", approve_digest=row["digest"],
                            draft=row["body"]["output"], next_action=f"Owner approves or rejects {kind}")
        elif row and row["state"] == "blocked" and self.fresh(c, opp, row):
            envelope.update(status="blocked", blocked_on=row["body"]["output"])
        elif not c.execute("SELECT 1 FROM grants WHERE role=? AND capability=?", (role, capability)).fetchone():
            envelope.update(status="blocked", next_action=f"Owner grants {capability} to {role}")
        elif self.blocker(c, opp, kind):
            envelope.update(status="blocked", next_action=self.blocker(c, opp, kind))
        elif kind == "payment" and not self.nothing_due(c, opp, kind):
            bill = self.output(c, opp, "invoice")
            envelope.update(status="awaiting_payment", next_action=(
                f"{bill['number']} is unpaid: {handoff.money(bill['amount_cents'])} due {bill['due_date']}. Record a payment "
                "only after the provider shows it as completed"))
        return envelope

    def route(self, opp):
        with self.tx(False) as c:
            self.active(c, opp)
            return self._envelope(c, opp)

    def worklist(self):
        with self.tx(False) as c:
            jobs = [(r["closed"], self._envelope(c, r["id"])) for r in
                    c.execute("SELECT id,closed FROM opportunities ORDER BY rowid").fetchall()]
            for closed, e in jobs:
                if closed:
                    e.update(status="closed", next_action="Finish the refund")
            return [e for closed, e in jobs if not closed or "refund" in e]

    # Execution

    def run(self, opp, kind, role, data=None):
        """Run the next step as its owning role and return the handoff to whoever is next."""
        data = {} if data is None else data
        if kind not in ALL:
            raise Rejected("Unknown step")
        owner, capability, _, gate, fields, _ = ALL[kind]
        accepts = fields + OPTIONAL.get(kind, ())
        if role != owner:
            raise Rejected(f"{kind} belongs to {owner}")
        if not isinstance(data, dict) or set(data) - set(accepts):
            raise Rejected(f"{kind} accepts only: {', '.join(accepts) or 'no input'}")
        with self.tx() as c:
            o = self.active(c, opp, closed_ok=kind in SIDE)
            self.allowed(c, role, capability)
            if kind in STEPS:
                expected = self.next_kind(c, opp)
                if kind != expected and not (kind == "payment" and self.can_pay(c, opp)):
                    raise Rejected(f"Next step is {expected or 'none'}, not {kind}")
            elif not all(self.satisfied(c, opp, d) for d in self.needs(c, opp, kind)):
                raise Rejected("There is no approved refund to record")
            row = self.latest(c, opp, kind)
            if row and row["state"] == "pending_owner" and self.fresh(c, opp, row):
                raise Rejected(f"{kind} is waiting for an owner decision")
            rev = row["rev"] + 1 if row else 1
            missing = [f for f in fields if data.get(f) in (None, "", [])]
            if missing and kind != "qualify" and not self.nothing_due(c, opp, kind):
                raise Rejected(f"Missing input: {', '.join(missing)}")
            if self.blocker(c, opp, kind):
                raise Rejected(self.blocker(c, opp, kind))
            state, output = getattr(self, "_" + kind)(c, o, rev, data)
            body = {"input": data, "output": output, "after": self.bound(c, opp, kind)}
            if state == "done" and gate:
                state = "pending_owner"
            fingerprint = digest({"opp": opp, "kind": kind, "rev": rev, **body})
            c.execute("INSERT INTO steps VALUES(?,?,?,?,?,?,?)", (opp, kind, rev, role, packed(body), fingerprint, state))
            superseded = []
            if kind == "qa" and state == "failed":
                superseded = self.supersede(c, opp, "register")
            elif kind == "refund_sent":
                # Before delivery the customer owes the refunded amount again; afterwards only the job's result changes.
                superseded = self.supersede(c, opp, "refund") + self.supersede(
                    c, opp, "reconcile" if self.was_delivered(c, opp) else "invoice")
            handoff = self._envelope(c, opp)
            self.log(c, opp, role, kind, revision=rev, state=state, digest=fingerprint, superseded=superseded,
                     handoff={k: handoff.get(k) for k in ("task_id", "role", "status", "next_action")})
            return {"step": kind, "state": state, "digest": fingerprint, "output": output, "handoff": handoff}

    def _qualify(self, c, o, rev, d):
        if d.get("reply_ref"):
            self.ref(d["reply_ref"], o["fictional"])
        missing = [f for f in STEPS["qualify"][4] if d.get(f) in (None, "")]
        if missing:
            return "blocked", {"qualified": False, "missing": missing}
        if d["reply_kind"] != "human":
            raise Rejected("An automatic acknowledgement is not a buyer reply")
        whole(d["asset_count"], 1, records.MAX_ASSETS, "asset_count (larger scopes need an owner exception)")
        day(d["delivery_date"], "delivery_date")
        if not isinstance(d["input_format"], str) or d["input_format"].lower() not in FORMATS:
            raise Rejected(f"We can't read that format, so don't quote it. Supported: {', '.join(FORMATS)}")
        for f in ("property_ref", "decision_maker"):
            text(d[f], f)
        self.receipt(c, o["id"], "buyer_reply", d["reply_ref"])
        return "done", {"qualified": True, "missing": []}

    def _offer(self, c, o, rev, d):
        due = d.get("payment_due", PAYMENT_DUE)
        if due not in ORDERS:
            raise Rejected(f"payment_due must be one of: {', '.join(ORDERS)}")
        price = whole(d.get("price_cents", PRICE_CENTS), 100, 1_000_000, "price_cents")
        facts = self.latest(c, o["id"], "qualify")["body"]["input"]
        count = facts["asset_count"]
        return "done", {**SCOPE, "customer": o["business"], "property": facts["property_ref"],
                        "asset_limit": count, "requested_date": facts["delivery_date"],
                        "price_cents": price, "currency": "USD", "payment_due": due, "sent": False,
                        "message": (
                            f"We can turn your equipment records for {facts['property_ref']} into one clean register, for "
                            f"{handoff.money(price)}. You'll get:\n\n"
                            f"- a register of up to {count} asset{'s' * (count != 1)}, as a spreadsheet\n"
                            "- a list of missing or doubtful details to confirm\n- a PDF with both\n\n"
                            f"{TERMS[due]} One round of corrections is included. We work only from the records "
                            "you send, so this doesn't include a site visit, inspection or certification.\n\n"
                            f"To go ahead, please reply that you accept this offer at {handoff.money(price)}.")}

    def _acceptance(self, c, o, rev, d):
        price = self.output(c, o["id"], "offer")["price_cents"]
        if type(d["accepted_price_cents"]) is not int or d["accepted_price_cents"] != price:
            raise Rejected("Accepted price differs from the approved offer")
        for f, kind in (("offer_sent_ref", "offer_sent"), ("acceptance_ref", "buyer_accepted")):
            self.receipt(c, o["id"], kind, self.ref(d[f], o["fictional"]))
        return "done", {"accepted": True, "offer_digest": self.bound(c, o["id"], "acceptance")["offer"], "price_cents": price}

    def folder(self, opp, kind, rev):
        path = self.files / opp / f"{kind}-{rev}"
        if path.exists():  # left by a run that never committed
            shutil.rmtree(path)
        path.mkdir(parents=True, mode=0o700)
        return path

    @staticmethod
    def save(path, data):
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(data)

    def _intake(self, c, o, rev, d):
        self.ref(d["permission_ref"], o["fictional"])
        text(d["permitted_by"], "permitted_by")
        if not isinstance(d["files"], list) or not 1 <= len(d["files"]) <= records.MAX_ASSETS:
            raise Rejected("files must list 1 to 20 paths")
        paths = [Path(str(p)) for p in d["files"]]
        if len({p.name for p in paths}) != len(paths):
            raise Rejected("Source files need distinct names")
        contents = {}
        for p in paths:
            kind = p.suffix.lower()
            if kind not in records.SIGNATURES:
                raise Rejected(f"{p.name}: only CSV, Excel (.xlsx) and PDF are supported; save older .xls files as .xlsx")
            if not p.is_file() or p.stat().st_size > records.MAX_BYTES:
                raise Rejected(f"{p.name}: missing or larger than 1 MB")
            contents[p.name] = p.read_bytes()
            if not contents[p.name].startswith(records.SIGNATURES[kind]):
                raise Rejected(f"{p.name}: not a readable {kind} file; only CSV, Excel (.xlsx) and PDF are supported, "
                               "without a password")
        folder = self.folder(o["id"], "intake", rev)
        for name, data in contents.items():
            self.save(folder / name, data)
        return "done", {"revision": rev, "manifest": {n: records.sha(b) for n, b in contents.items()}}

    def sources(self, c, opp):
        out = self.output(c, opp, "intake")
        paths = [self.files / opp / f"intake-{out['revision']}" / n for n in out["manifest"]]
        for p in paths:
            if not p.is_file() or records.sha(p.read_bytes()) != out["manifest"][p.name]:
                raise Rejected("A preserved original is missing or changed")
        return paths

    def _register(self, c, o, rev, d):
        offer = self.output(c, o["id"], "offer")
        try:
            package = records.build(self.sources(c, o["id"]), f"{offer['service']}: {offer['customer']}, {offer['property']}")
        except records.BadSource as e:
            raise Rejected(str(e)) from None
        rows = records.count_assets(package)
        if rows > offer["asset_limit"]:
            raise Rejected(f"{rows} assets supplied; the accepted offer covers {offer['asset_limit']}")
        folder = self.folder(o["id"], "register", rev)
        for name, data in package.items():
            self.save(folder / name, data)
        return "done", {"revision": rev, "package_digest": records.package_digest(package), "folder": str(folder)}

    def package(self, c, opp, expected):
        folder = self.files / opp / f"register-{self.output(c, opp, 'register')['revision']}"
        try:
            found = {n: (folder / n).read_bytes() for n in records.FILES}
        except OSError:
            raise Rejected("The package is incomplete on disk") from None
        if records.package_digest(found) != expected:
            raise Rejected("The package on disk changed after it was built")
        return found

    def _qa(self, c, o, rev, d):
        built = self.output(c, o["id"], "register")["package_digest"]
        checks = records.check(self.sources(c, o["id"]), self.package(c, o["id"], built))
        passed = all(checks.values())
        return "done" if passed else "failed", {"passed": passed, "checks": checks, "package_digest": built}

    def _invoice(self, c, o, rev, d):
        issued, due = day(d["invoice_date"], "invoice_date"), day(d["due_date"], "due_date")
        if due < issued:
            raise Rejected("due_date is before invoice_date")
        link = d.get("payment_link")
        if link is not None and (not isinstance(link, str) or not re.fullmatch(r"https://[!-~]{4,190}", link)):
            raise Rejected("payment_link must be an https:// address")
        price, credit = self.output(c, o["id"], "acceptance")["price_cents"], self.held(c, o["id"])
        offer, seller = self.output(c, o["id"], "offer"), self.seller(c)
        number, amount = f"INV-{o['id']}-{rev}", price - credit
        pay = ("Nothing is due." if not amount else f"Pay online: {link}" if link
               else f"We will send payment instructions separately. Please quote {number}.")
        pdf = handoff.invoice(number, seller["name"], seller["contact"], o["business"],
                              self.latest(c, o["id"], "qualify")["body"]["input"]["decision_maker"],
                              f"{offer['service']}: {offer['property']}, up to {offer['asset_limit']} assets",
                              d["invoice_date"], d["due_date"], price, credit, pay, o["fictional"])
        path = self.folder(o["id"], "invoice", rev) / f"{number}.pdf"
        self.save(path, pdf)
        return "done", {"number": number, "price_cents": price, "credit_cents": credit, "amount_cents": amount,
                        "currency": "USD", "due_date": d["due_date"], "file": str(path), "file_digest": records.sha(pdf),
                        "issued": False, "message": f"Invoice {number} for {handoff.money(amount)} is attached. "
                                                    f"Payment is due by {d['due_date']}. {pay}"}

    @staticmethod
    def invoice_file(output):
        path = Path(output["file"])
        if not path.is_file() or records.sha(path.read_bytes()) != output["file_digest"]:
            raise Rejected("The invoice on disk is missing or changed after it was drafted")

    def _invoice_sent(self, c, o, rev, d):
        bill = self.output(c, o["id"], "invoice")
        self.invoice_file(bill)
        day(d["sent_on"], "sent_on")
        self.receipt(c, o["id"], "invoice_sent", self.ref(d["invoice_ref"], o["fictional"]))
        return "done", {"invoice": bill["number"], "amount_cents": bill["amount_cents"], "due_date": bill["due_date"], "paid": False}

    def _payment(self, c, o, rev, d):
        bill = self.output(c, o["id"], "invoice")
        if not bill["amount_cents"]:
            if d:
                raise Rejected("Nothing is due on this invoice, so there is no payment to record")
            return "done", {"collected_cents": 0, "invoice": bill["number"], "confirm": ["Nothing is due; earlier payments cover it"]}
        if type(d["amount_cents"]) is not int or (d["amount_cents"], d["currency"]) != (bill["amount_cents"], "USD"):
            raise Rejected("Payment does not match the approved invoice; nothing recorded as collected")
        text(d["provider"], "provider")
        self.receipt(c, o["id"], "payment", self.ref(d["payment_ref"], o["fictional"]))
        return "done", {"collected_cents": d["amount_cents"], "invoice": bill["number"], "confirm": [
            f"The provider shows {d['payment_ref']} as completed, not pending",
            f"It is a live payment of exactly {handoff.money(d['amount_cents'])} USD from this customer for {bill['number']}",
            "It has no refund or dispute"]}

    def _refund(self, c, o, rev, d):
        self.payment_decided(c, o["id"])
        if self.satisfied(c, o["id"], "refund"):
            raise Rejected("An approved refund is not recorded as sent yet; record it first")
        held = self.held(c, o["id"])
        if not held:
            raise Rejected("There is no collected money to refund")
        amount = whole(d["amount_cents"], 1, held, "amount_cents")
        return "done", {"amount_cents": amount, "held_cents": held, "reason": text(d["reason"], "reason"), "sent": False}

    def _refund_sent(self, c, o, rev, d):
        amount = self.output(c, o["id"], "refund")["amount_cents"]
        if type(d["amount_cents"]) is not int or d["amount_cents"] != amount:
            raise Rejected("Refund does not match the approved amount; nothing recorded")
        text(d["provider"], "provider")
        self.receipt(c, o["id"], "refund", self.ref(d["refund_ref"], o["fictional"]))
        return "done", {"refunded_cents": amount}

    def _release(self, c, o, rev, d):
        checked = self.output(c, o["id"], "qa")["package_digest"]
        self.package(c, o["id"], checked)
        confirm = ["You have read all three files, because the check for codes and passwords only knows common patterns"]
        confirm.append("The payment has no refund or dispute" if self.terms(c, o["id"]) != "after_delivery"
                       else "The files go out before payment, as the offer says")
        return "done", {"recipient": text(d["recipient"], "recipient"), "package_digest": checked, "sent": False,
                        "folder": self.output(c, o["id"], "register")["folder"], "confirm": confirm, "message": (
                            "Your equipment records are ready. The PDF starts with the details we'd like you to confirm. The two "
                            "spreadsheets hold the full register and the same list. If anything is wrong, reply with the "
                            "correction; one round is included.")}

    def _delivery(self, c, o, rev, d):
        release = self.output(c, o["id"], "release")
        if text(d["recipient"], "recipient") != release["recipient"]:
            raise Rejected("Delivered to someone other than the approved recipient")
        self.package(c, o["id"], release["package_digest"])
        self.receipt(c, o["id"], "delivered", self.ref(d["delivery_ref"], o["fictional"]))
        return "done", {"delivered": True, "package_digest": release["package_digest"]}

    def _reconcile(self, c, o, rev, d):
        minutes = whole(d["labor_minutes"], 0, 10_000, "labor_minutes")
        rate, fee, other = (whole(d[f], 0, 1_000_000, f) for f in ("labor_rate_cents", "fee_cents", "other_cost_cents"))
        collected = self.held(c, o["id"])
        labor = (minutes * rate + 30) // 60
        return "done", {"collected_cents": collected, "labor_cents": labor, "fee_cents": fee,
                        "other_cost_cents": other, "contribution_cents": collected - labor - fee - other}

    def _followup(self, c, o, rev, d):
        return "done", {"sent": False, "draft": (
            "Your equipment register, missing-information list and PDF have been delivered. Did they solve the "
            "records problem you described? Please tell us about any corrections; one correction pass is included.")}

    # Reporting

    def summary(self):
        """Evidence counts. Fictional rehearsals are reported apart and never count as revenue."""
        result = {}
        with self.tx(False) as c:
            for label, flag in (("real", 0), ("fictional", 1)):
                opps = [r["id"] for r in c.execute("SELECT id FROM opportunities WHERE fictional=?", (flag,))]
                done = {k: [i for i in opps if self.satisfied(c, i, k)] for k in ("qualify", "acceptance")}
                result[label] = {"opportunities": len(opps), "qualified": len(done["qualify"]),
                                 "accepted": len(done["acceptance"]), "delivered": sum(self.was_delivered(c, i) for i in opps),
                                 "collected_cents": sum(self.held(c, i) for i in opps), "unpaid_cents": 0}
        for label in result:
            result[label]["unpaid_cents"] = sum(r["amount_cents"] for r in self.unpaid() if self.is_fictional(r["opportunity"]) == (label == "fictional"))
        return result

    def is_fictional(self, opp):
        with self.tx(False) as c:
            return bool(self.active(c, opp, closed_ok=True)["fictional"])

    def history(self, opp):
        with self.tx(False) as c:
            return [{**dict(r), "detail": json.loads(r["detail"])}
                    for r in c.execute("SELECT seq,actor,event,detail,occurred FROM ledger WHERE opp=? ORDER BY seq", (opp,))]


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="~/.local/state/agency-worker/pipeline.sqlite")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("grant", "revoke"):
        s = sub.add_parser(name); s.add_argument("role"); s.add_argument("capability")
    s = sub.add_parser("open"); s.add_argument("opp"); s.add_argument("source_ref"); s.add_argument("business")
    s.add_argument("--sent-ref", action="append", default=[]); s.add_argument("--fictional", action="store_true")
    s = sub.add_parser("run"); s.add_argument("opp"); s.add_argument("step", choices=ALL); s.add_argument("role")
    s.add_argument("--data", type=argparse.FileType(), help="JSON input file, or - for standard input")
    for name in ("approve", "reject"):
        s = sub.add_parser(name); s.add_argument("opp"); s.add_argument("step", choices=ALL); s.add_argument("digest")
    for name in ("correct", "change"):
        s = sub.add_parser(name); s.add_argument("opp"); s.add_argument("reason")
    s = sub.add_parser("sent"); s.add_argument("opp"); s.add_argument("ref")
    s = sub.add_parser("seller"); s.add_argument("name"); s.add_argument("contact")
    s = sub.add_parser("close"); s.add_argument("opp"); s.add_argument("reason"); s.add_argument("ref")
    for name in ("route", "history"):
        s = sub.add_parser(name); s.add_argument("opp")
    for name in ("worklist", "unpaid", "summary"):
        sub.add_parser(name)
    s = sub.add_parser("verify"); s.add_argument("--seen", help="a head that an earlier verify printed and you noted elsewhere")
    a = p.parse_args()
    try:
        q = Pipeline(a.db)
        out = {"ok": True}
        if a.cmd in ("grant", "revoke"): q.grant(a.role, a.capability, a.cmd == "grant")
        elif a.cmd == "open": q.open(a.opp, a.source_ref, a.business, a.sent_ref, a.fictional)
        elif a.cmd == "run": out = q.run(a.opp, a.step, a.role, json.load(a.data) if a.data else {})
        elif a.cmd in ("approve", "reject"): out = q.decide(a.opp, a.step, a.digest, a.cmd == "approve")
        elif a.cmd == "correct": q.correct(a.opp, a.reason)
        elif a.cmd == "change": q.change(a.opp, a.reason)
        elif a.cmd == "sent": q.sent(a.opp, a.ref)
        elif a.cmd == "seller": q.set_seller(a.name, a.contact)
        elif a.cmd == "close": q.close(a.opp, a.reason, a.ref)
        elif a.cmd == "verify":
            out = {"ledger_intact": q.verify_ledger(a.seen), "head": q.ledger_head()}
        else: out = getattr(q, a.cmd)(*([a.opp] if a.cmd in ("route", "history") else []))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1 if a.cmd == "verify" and not out["ledger_intact"] else 0
    except (Rejected, OSError, ValueError, sqlite3.Error) as e:
        p.exit(2, f"Pipeline stopped: {e if isinstance(e, Rejected) else type(e).__name__}\n")


if __name__ == "__main__":
    sys.exit(main())
