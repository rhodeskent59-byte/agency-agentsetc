"""First-customer pipeline: Leads -> Sales -> Delivery/QA -> Finance, one durable job at a time.

Every step belongs to one role, validates its input, and is bound by digest to the steps it
depends on, so changing an earlier step makes later work and approvals stale. Nothing here
sends mail, charges money or calls a model. External events are recorded from their receipts.
"""
import argparse
from datetime import date
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import uuid

from runtime import records, spreadsheet
from runtime.worker import IDENT, Queue, Rejected, packed, stamp

ROLES = json.loads(Path(__file__).with_name("roles.json").read_text())["roles"]
DEFAULT_DB = "~/.local/state/agency-worker/pipeline.sqlite"
PRICE_CENTS = 9900
TEAMS = {}  # department: its roles
for _role, _spec in ROLES.items():
    if "output" in _spec:
        TEAMS.setdefault(_spec["department"], []).append(_role)
OWNER_COMMANDS = ("set-owner", "grant", "revoke", "approve", "reject")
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
    "qualify": ("lead-scorer", "lead.qualify", (), False,
                ("reply_ref", "reply_kind", "property_ref", "asset_count", "input_format", "decision_maker", "delivery_date"),
                "Confirm a real buyer reply and the facts needed to quote."),
    "offer": ("offer-builder", "offer.draft", ("qualify",), True, ("payment_due",),
              "Draft the fixed-scope offer for owner approval."),
    "acceptance": ("closer", "acceptance.record", ("offer",), False,
                   ("offer_sent_ref", "acceptance_ref", "accepted_price_cents"),
                   "Record the approved offer's send receipt and the buyer's written acceptance."),
    "intake": ("kickoff", "intake.record", ("acceptance",), False,
               ("permission_ref", "permitted_by", "files"),
               "Preserve the permitted source files."),
    "register": ("project-planner", "register.build", ("intake",), False, (),
                 "Build the register, missing-information list and PDF."),
    "qa": ("quality-check", "package.verify", ("register",), False, (),
           "Check the package independently against the originals."),
    "invoice": ("invoice", "invoice.draft", ("acceptance",), True, (),
                "Draft the invoice for the accepted price."),
    "payment": ("bank-matching", "payment.record", ("invoice",), False,
                ("payment_ref", "provider", "amount_cents", "currency"),
                "Record the provider's receipt for collected funds."),
    "release": ("handoff", "release.prepare", ("qa", "payment"), True, ("recipient",),
                "Request approval to send this exact package to this recipient."),
    "delivery": ("handoff", "delivery.record", ("release",), False, ("delivery_ref", "recipient"),
                 "Record the delivery receipt."),
    "reconcile": ("expenses", "job.reconcile", ("payment", "delivery"), False,
                  ("labor_minutes", "labor_rate_cents", "fee_cents", "other_cost_cents"),
                  "Compare actual cost with collected funds."),
    "followup": ("check-ins", "followup.draft", ("delivery",), False, (),
                 "Draft the feedback request."),
}
PAY_FIRST = ("qualify", "offer", "acceptance", "invoice", "payment", "intake", "register", "qa",
             "release", "delivery", "reconcile", "followup")


def digest(value):
    return records.sha(packed(value).encode())


def whole(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise Rejected(f"{name} must be a whole number from {low} to {high}")
    return value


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
            c.execute("CREATE TABLE IF NOT EXISTS owner(one INTEGER PRIMARY KEY CHECK(one=1), salt BLOB, hash BLOB)")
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

    def verify_ledger(self):
        """Detects edits to recorded history. It cannot stop someone who can rewrite the whole file."""
        prev = ""
        with self.tx(False) as c:
            for row in map(dict, c.execute("SELECT * FROM ledger ORDER BY seq")):
                row.pop("seq")
                found = row.pop("hash")
                if row["prev"] != prev or digest(row) != found:
                    return False
                prev = found
        return True

    # Owner controls

    SCRYPT_N = 2**14

    def _stretch(self, passphrase, salt):
        return hashlib.scrypt(passphrase.encode(), salt=salt, n=self.SCRYPT_N, r=8, p=1)

    def set_owner(self, passphrase):
        """One time only. Agents may run steps, but only the passphrase holder can grant or approve."""
        if not isinstance(passphrase, str) or len(passphrase) < 10:
            raise Rejected("Use an owner passphrase of at least 10 characters")
        salt = secrets.token_bytes(16)
        with self.tx() as c:
            if c.execute("SELECT 1 FROM owner").fetchone():
                raise Rejected("The owner passphrase is already set")
            c.execute("INSERT INTO owner VALUES(1,?,?)", (salt, self._stretch(passphrase, salt)))
            self.log(c, None, "owner", "owner_set")

    def owner(self, passphrase):
        with self.tx(False) as c:
            row = c.execute("SELECT salt,hash FROM owner").fetchone()
        if not row or not isinstance(passphrase, str) or not hmac.compare_digest(self._stretch(passphrase, row["salt"]), row["hash"]):
            raise Rejected("Owner passphrase is not set or not correct")

    def grant(self, role, capability, passphrase, allow=True):
        self.owner(passphrase)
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

    def decide(self, opp, kind, fingerprint, approve, passphrase):
        """Owner decision on the exact pending draft. Returns the approval receipt."""
        self.owner(passphrase)
        with self.tx() as c:
            self.active(c, opp)
            row = self.latest(c, opp, kind)
            if not row or row["state"] != "pending_owner" or row["digest"] != fingerprint or not self.fresh(c, opp, row):
                raise Rejected("Decision must match the current pending draft exactly")
            if kind == "release" and approve:
                self.package(c, opp, row["body"]["output"]["package_digest"])
            c.execute("UPDATE steps SET state=? WHERE opp=? AND kind=? AND rev=?",
                      ("done" if approve else "rejected", opp, kind, row["rev"]))
            receipt = {"schema": "ETC-PIPELINE-APPROVAL-01", "id": str(uuid.uuid4()), "opportunity": opp,
                       "step": kind, "revision": row["rev"], "digest": fingerprint,
                       "decision": "APPROVED" if approve else "REJECTED", "external_action_performed": False}
            self.log(c, opp, "owner", "decision", **receipt)
            return receipt

    # Opportunities

    def open(self, opp, source_ref, business, sent_refs=(), fictional=False):
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            if not IDENT.fullmatch(opp):
                raise Rejected("Invalid opportunity ID")
            refs = [self.ref(r, fictional) for r in (source_ref, *sent_refs)]
            if c.execute("SELECT 1 FROM opportunities WHERE id=? OR source_ref=?", (opp, source_ref)).fetchone():
                raise Rejected("This opportunity or conversation is already tracked")
            c.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,NULL)",
                      (opp, source_ref, text(business, "business"), packed(refs[1:]), int(fictional)))
            for r in refs[1:]:
                self.receipt(c, opp, "outreach_sent", r)
            self.log(c, opp, "ai-manager", "opened", source_ref=source_ref, fictional=fictional)

    def close(self, opp, reason, ref):
        """Record a genuine buyer 'no' or withdrawal."""
        with self.tx() as c:
            self.allowed(c, "ai-manager", "opportunity.manage")
            o = self.active(c, opp)
            self.receipt(c, opp, "closed", self.ref(ref, o["fictional"]))
            c.execute("UPDATE opportunities SET closed=? WHERE id=?", (text(reason, "reason"), opp))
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
            c.execute("UPDATE steps SET state='superseded' WHERE opp=? AND kind=? AND state='done'", (opp, kind))
            self.log(c, opp, "ai-manager", "customer_correction" if delivered else "rework", step=kind, reason=text(reason, "reason"))

    def active(self, c, opp):
        row = c.execute("SELECT * FROM opportunities WHERE id=?", (opp,)).fetchone()
        if row is None:
            raise Rejected("Unknown opportunity")
        if row["closed"]:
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

    def bound(self, c, opp, kind):
        return {d: self.latest(c, opp, d)["digest"] for d in STEPS[kind][2]}

    def fresh(self, c, opp, row):
        return (all(self.satisfied(c, opp, d) for d in STEPS[row["kind"]][2])
                and row["body"]["after"] == self.bound(c, opp, row["kind"]))

    def satisfied(self, c, opp, kind):
        row = self.latest(c, opp, kind)
        return bool(row) and row["state"] == "done" and self.fresh(c, opp, row)

    def output(self, c, opp, kind):
        return self.latest(c, opp, kind)["body"]["output"]

    def next_kind(self, c, opp):
        first = self.satisfied(c, opp, "offer") and self.output(c, opp, "offer")["payment_due"] == "before_work"
        return next((k for k in (PAY_FIRST if first else STEPS) if not self.satisfied(c, opp, k)), None)

    def _envelope(self, c, opp):
        kind = self.next_kind(c, opp)
        if kind is None:
            return {"opportunity": opp, "status": "complete", "next_action": "None"}
        role, capability, needs, gate, fields, objective = STEPS[kind]
        row = self.latest(c, opp, kind)
        rev = row["rev"] if row else 0
        materials = self.materials(c, opp, kind)
        envelope = {"task_id": f"{opp}/{kind}/{rev + 1}", "opportunity": opp, "step": kind, "role": role,
                    "capability": capability, "objective": objective,
                    "required_input": list(fields), "evidence": self.bound(c, opp, kind),
                    "owner_approval_required": gate, "status": "ready", "next_action": f"{role} runs {kind}"}
        if materials:
            envelope["approved_materials"] = materials
        if row and row["state"] == "pending_owner" and self.fresh(c, opp, row):
            envelope.update(task_id=f"{opp}/{kind}/{rev}", status="awaiting_owner", approve_digest=row["digest"],
                            draft=row["body"]["output"], next_action=f"Owner approves or rejects {kind}")
        elif row and row["state"] == "blocked" and self.fresh(c, opp, row):
            envelope.update(status="blocked", blocked_on=row["body"]["output"])
        elif not c.execute("SELECT 1 FROM grants WHERE role=? AND capability=?", (role, capability)).fetchone():
            envelope.update(status="blocked", next_action=f"Owner grants {capability} to {role}")
        return envelope

    def materials(self, c, opp, kind):
        """The owner-approved text or package that a person may now send, before this step records it."""
        if kind in ("acceptance", "payment"):
            return {"text": self.output(c, opp, "offer" if kind == "acceptance" else "invoice")["message"]}
        if kind == "delivery":
            folder = self.files / opp / f"register-{self.output(c, opp, 'register')['revision']}"
            return {"recipient": self.output(c, opp, "release")["recipient"], "files": [str(folder / n) for n in records.FILES]}
        return None

    def show(self, opp, kind):
        """The latest result of one step. current is false once an earlier change has made it stale."""
        with self.tx(False) as c:
            if not c.execute("SELECT 1 FROM opportunities WHERE id=?", (opp,)).fetchone():
                raise Rejected("Unknown opportunity")
            row = self.latest(c, opp, kind)
            if row is None:
                raise Rejected(f"{kind} has not run")
            return {"step": kind, "role": row["role"], "revision": row["rev"], "state": row["state"],
                    "current": self.fresh(c, opp, row), "digest": row["digest"], "output": row["body"]["output"]}

    def backup(self, destination):
        """Copy the database and customer files, as one consistent set, into a new private folder."""
        target = Path(destination).expanduser()
        target.mkdir(mode=0o700)  # refuses an existing folder
        try:
            with self.tx():  # holds off writers while both parts are copied
                if self.files.exists():
                    shutil.copytree(self.files, target / self.files.name)
                super().backup(target / self.path.name)
        except BaseException:
            shutil.rmtree(target)
            raise

    def route(self, opp):
        with self.tx(False) as c:
            self.active(c, opp)
            return self._envelope(c, opp)

    def worklist(self):
        with self.tx(False) as c:
            return [self._envelope(c, r["id"]) for r in
                    c.execute("SELECT id FROM opportunities WHERE closed IS NULL ORDER BY rowid").fetchall()]

    # Execution

    def run(self, opp, kind, role, data=None):
        """Run the next step as its owning role and return the handoff to whoever is next."""
        data = {} if data is None else data
        if kind not in STEPS:
            raise Rejected("Unknown step")
        owner, capability, _, gate, fields, _ = STEPS[kind]
        if role != owner:
            raise Rejected(f"{kind} belongs to {owner}")
        if not isinstance(data, dict) or set(data) - set(fields):
            raise Rejected(f"{kind} accepts only: {', '.join(fields) or 'no input'}")
        with self.tx() as c:
            o = self.active(c, opp)
            self.allowed(c, role, capability)
            expected = self.next_kind(c, opp)
            if kind != expected:
                raise Rejected(f"Next step is {expected or 'none'}, not {kind}")
            row = self.latest(c, opp, kind)
            if row and row["state"] == "pending_owner" and self.fresh(c, opp, row):
                raise Rejected(f"{kind} is waiting for an owner decision")
            rev = row["rev"] + 1 if row else 1
            missing = [f for f in fields if data.get(f) in (None, "", [])]
            if missing and kind != "qualify":
                raise Rejected(f"Missing input: {', '.join(missing)}")
            state, output = getattr(self, "_" + kind)(c, o, rev, data)
            body = {"input": data, "output": output, "after": self.bound(c, opp, kind)}
            if state == "done" and gate:
                state = "pending_owner"
            fingerprint = digest({"opp": opp, "kind": kind, "rev": rev, **body})
            c.execute("INSERT INTO steps VALUES(?,?,?,?,?,?,?)", (opp, kind, rev, role, packed(body), fingerprint, state))
            if kind == "qa" and state == "failed":
                c.execute("UPDATE steps SET state='superseded' WHERE opp=? AND kind='register' AND state='done'", (opp,))
            handoff = self._envelope(c, opp)
            self.log(c, opp, role, kind, revision=rev, state=state, digest=fingerprint,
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
        try:
            date.fromisoformat(d["delivery_date"])
        except (TypeError, ValueError):
            raise Rejected("delivery_date must be YYYY-MM-DD") from None
        for f in ("property_ref", "input_format", "decision_maker"):
            text(d[f], f)
        self.receipt(c, o["id"], "buyer_reply", d["reply_ref"])
        return "done", {"qualified": True, "missing": []}

    def _offer(self, c, o, rev, d):
        if d["payment_due"] not in ("before_work", "before_delivery"):
            raise Rejected("payment_due must be before_work or before_delivery")
        facts = self.latest(c, o["id"], "qualify")["body"]["input"]
        offer = {**SCOPE, "customer": o["business"], "property": facts["property_ref"],
                 "asset_limit": facts["asset_count"], "requested_date": facts["delivery_date"],
                 "price_cents": PRICE_CENTS, "currency": "USD", "payment_due": d["payment_due"], "sent": False}
        due = "before work starts" if d["payment_due"] == "before_work" else "after our checks and before delivery"
        offer["message"] = "\n".join([
            f"{offer['service']} for {offer['customer']}", "",
            f"Property: {offer['property']}", f"Scope: existing records for up to {offer['asset_limit']} assets",
            f"Price: ${PRICE_CENTS / 100:.2f} USD, due {due}", f"Requested date: {offer['requested_date']}",
            "You receive: " + "; ".join(offer["deliverables"]),
            "Done when: " + "; ".join(offer["acceptance"]),
            "Included: one correction pass after delivery",
            "Not included: " + "; ".join(offer["excluded"]), "",
            "Please reply in writing to accept, and confirm who may share the records. "
            "Please don't send passwords, entry codes or payment card details."])
        return "done", offer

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
            if p.suffix.lower() not in (".csv", ".xlsx"):
                raise Rejected(f"{p.name}: only CSV and Excel .xlsx files are supported")
            if not p.is_file() or p.stat().st_size > records.MAX_BYTES:
                raise Rejected(f"{p.name}: missing or larger than 1 MB")
            contents[p.name] = p.read_bytes()
        tables = {}
        for name, data in contents.items():
            if name.lower().endswith(".xlsx"):
                try:
                    tables[name + ".csv"] = spreadsheet.to_csv(data)
                except spreadsheet.Unsupported as e:
                    raise Rejected(f"{name}: {e}") from None
        if set(tables) & set(contents):
            raise Rejected("Source files need distinct names")
        read = sorted([n for n in contents if n.lower().endswith(".csv")] + list(tables))
        contents.update(tables)  # originals stay beside their converted copies
        folder = self.folder(o["id"], "intake", rev)
        for name, data in contents.items():
            self.save(folder / name, data)
        return "done", {"revision": rev, "read": read, "manifest": {n: records.sha(b) for n, b in contents.items()}}

    def sources(self, c, opp):
        out = self.output(c, opp, "intake")
        paths = [self.files / opp / f"intake-{out['revision']}" / n for n in out["manifest"]]
        for p in paths:
            if not p.is_file() or records.sha(p.read_bytes()) != out["manifest"][p.name]:
                raise Rejected("A preserved original is missing or changed")
        return [p for p in paths if p.name in out["read"]]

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
        return "done", {"revision": rev, "package_digest": records.package_digest(package)}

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
        offer = self.output(c, o["id"], "offer")
        number, cents = f"INV-{o['id']}-{rev}", self.output(c, o["id"], "acceptance")["price_cents"]
        due = "work starts" if offer["payment_due"] == "before_work" else "delivery"
        return "done", {"number": number, "amount_cents": cents, "currency": "USD", "issued": False, "message": "\n".join([
            f"Invoice {number}", f"To: {offer['customer']}", f"For: {offer['service']}, {offer['property']}",
            f"Amount: ${cents / 100:.2f} USD, before any applicable tax", f"Due: before {due}"])}

    def _payment(self, c, o, rev, d):
        invoice = self.output(c, o["id"], "invoice")
        if type(d["amount_cents"]) is not int or (d["amount_cents"], d["currency"]) != (invoice["amount_cents"], "USD"):
            raise Rejected("Payment does not match the approved invoice; nothing recorded as collected")
        text(d["provider"], "provider")
        self.receipt(c, o["id"], "payment", self.ref(d["payment_ref"], o["fictional"]))
        return "done", {"collected_cents": d["amount_cents"], "invoice": invoice["number"]}

    def _release(self, c, o, rev, d):
        checked = self.output(c, o["id"], "qa")["package_digest"]
        self.package(c, o["id"], checked)
        return "done", {"recipient": text(d["recipient"], "recipient"), "package_digest": checked, "sent": False}

    def _delivery(self, c, o, rev, d):
        release = self.output(c, o["id"], "release")
        if d["recipient"] != release["recipient"]:
            raise Rejected("Delivered to someone other than the approved recipient")
        self.package(c, o["id"], release["package_digest"])
        self.receipt(c, o["id"], "delivered", self.ref(d["delivery_ref"], o["fictional"]))
        return "done", {"delivered": True, "package_digest": release["package_digest"]}

    def _reconcile(self, c, o, rev, d):
        minutes = whole(d["labor_minutes"], 0, 10_000, "labor_minutes")
        rate, fee, other = (whole(d[f], 0, 1_000_000, f) for f in ("labor_rate_cents", "fee_cents", "other_cost_cents"))
        collected = self.output(c, o["id"], "payment")["collected_cents"]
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
                done = {k: [i for i in opps if self.satisfied(c, i, k)] for k in ("qualify", "acceptance", "payment", "delivery")}
                result[label] = {"opportunities": len(opps), "qualified": len(done["qualify"]),
                                 "accepted": len(done["acceptance"]), "delivered": len(done["delivery"]),
                                 "collected_cents": sum(self.output(c, i, "payment")["collected_cents"] for i in done["payment"])}
        return result

    def history(self, opp):
        with self.tx(False) as c:
            return [{**dict(r), "detail": json.loads(r["detail"])}
                    for r in c.execute("SELECT seq,actor,event,detail,occurred FROM ledger WHERE opp=? ORDER BY seq", (opp,))]


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("set-owner")
    for name in ("grant", "revoke"):
        s = sub.add_parser(name); s.add_argument("role", nargs="+", choices=[*ROLES, *TEAMS], metavar="ROLE",
                       help="a role ID, or a department such as Sales for all of its roles")
    s = sub.add_parser("open"); s.add_argument("opp"); s.add_argument("source_ref"); s.add_argument("business")
    s.add_argument("--sent-ref", action="append", default=[]); s.add_argument("--fictional", action="store_true")
    s = sub.add_parser("run"); s.add_argument("opp"); s.add_argument("step", choices=STEPS); s.add_argument("role")
    s.add_argument("--data", type=argparse.FileType(), help="JSON input file, or - for standard input")
    for name in ("approve", "reject"):
        s = sub.add_parser(name); s.add_argument("opp"); s.add_argument("step", choices=STEPS); s.add_argument("digest")
    s = sub.add_parser("correct"); s.add_argument("opp"); s.add_argument("reason")
    s = sub.add_parser("close"); s.add_argument("opp"); s.add_argument("reason"); s.add_argument("ref")
    for name in ("route", "history"):
        s = sub.add_parser(name); s.add_argument("opp")
    s = sub.add_parser("show"); s.add_argument("opp"); s.add_argument("step", choices=STEPS)
    s = sub.add_parser("backup"); s.add_argument("folder")
    for name in ("worklist", "summary", "verify"):
        sub.add_parser(name)
    a = p.parse_args()
    try:
        q = Pipeline(a.db)
        out = {"ok": True}
        owner = getpass.getpass("Owner passphrase: ") if a.cmd in OWNER_COMMANDS else None
        if a.cmd == "set-owner":
            if getpass.getpass("Repeat it: ") != owner:
                raise Rejected("The two entries differ")
            q.set_owner(owner)
        elif a.cmd in ("grant", "revoke"):
            for role in dict.fromkeys(r for name in a.role for r in TEAMS.get(name, [name])):
                for capability in ROLES[role]["capabilities"]:
                    q.grant(role, capability, owner, a.cmd == "grant")
        elif a.cmd == "open": q.open(a.opp, a.source_ref, a.business, a.sent_ref, a.fictional)
        elif a.cmd == "run": out = q.run(a.opp, a.step, a.role, json.load(a.data) if a.data else {})
        elif a.cmd in ("approve", "reject"): out = q.decide(a.opp, a.step, a.digest, a.cmd == "approve", owner)
        elif a.cmd == "correct": q.correct(a.opp, a.reason)
        elif a.cmd == "close": q.close(a.opp, a.reason, a.ref)
        elif a.cmd == "show": out = q.show(a.opp, a.step)
        elif a.cmd == "backup": q.backup(a.folder)
        elif a.cmd == "verify":
            out = {"ledger_intact": q.verify_ledger()}
        else: out = getattr(q, a.cmd)(*([a.opp] if a.cmd in ("route", "history") else []))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out != {"ledger_intact": False} else 1
    except (Rejected, OSError, ValueError, sqlite3.Error) as e:
        p.exit(2, f"Pipeline stopped: {e if isinstance(e, Rejected) else type(e).__name__}\n")


if __name__ == "__main__":
    sys.exit(main())
