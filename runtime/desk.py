"""Draft desk: one checked route for all 60 roster roles, outside a paid customer job.

ai-manager assigns a task, the role submits a draft in its own required shape, a different role
reviews it, and the owner decides. Approved drafts can feed later tasks. Drafts are written
elsewhere; nothing here calls a model, sends or publishes.
"""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from runtime.pipeline import DEFAULT_DB, ROLES, Pipeline, digest, text
from runtime.records import SECRET_VALUE
from runtime.worker import IDENT, Rejected, packed

ROSTER = {k: v for k, v in ROLES.items() if "output" in v}
PLAYBOOKS = json.loads(Path(__file__).with_name("playbooks.json").read_text())["playbooks"]
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.I)


def reviewer(role):
    """approval-desk reviews most drafts; quality-check reviews delivery, finance and approval-desk."""
    if role == "quality-check":
        return "approval-desk"
    return "quality-check" if role == "approval-desk" or ROLES[role]["department"] in ("Delivery", "Finance") else "approval-desk"


def passage(value, name):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 4000 or "\0" in value:
        raise Rejected(f"{name} must be text of up to 4000 characters")
    if SECRET_VALUE.search(value) or EMAIL.search(value):
        raise Rejected(f"{name} contains what looks like a password, entry code or email address")


def validate(role, output):
    """The draft must have exactly this role's fields, plus an honest list of unverified claims."""
    spec = {**ROSTER[role]["output"], "unverified": "list"}
    if not isinstance(output, dict) or set(output) != set(spec):
        raise Rejected(f"{role} must supply exactly: {', '.join(spec)}")
    for name, kind in spec.items():
        value = output[name]
        if kind == "text":
            passage(value, name)
            continue
        if not isinstance(value, list) or len(value) > 50:
            raise Rejected(f"{name} must be a list of up to 50 items")
        if type(kind) is int and len(value) != kind:
            raise Rejected(f"{name} must have exactly {kind} items")
        if not value and name != "unverified":
            raise Rejected(f"{name} is empty; write \"None found\" if that is the finding")
        for item in value:
            passage(item, name)


class Desk(Pipeline):
    def __init__(self, path):
        super().__init__(path)
        with self.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS desk(
                id TEXT PRIMARY KEY, role TEXT NOT NULL, brief TEXT NOT NULL, needs TEXT NOT NULL,
                state TEXT NOT NULL, rev INTEGER NOT NULL, output TEXT, digest TEXT, note TEXT)""")

    def task(self, c, task):
        row = c.execute("SELECT * FROM desk WHERE id=?", (task,)).fetchone()
        if row is None:
            raise Rejected("Unknown task")
        return dict(row)

    def inputs(self, c, t):
        found = {n: self.task(c, n) for n in json.loads(t["needs"])}
        return {n: {"role": r["role"], "digest": r["digest"], "output": json.loads(r["output"])}
                for n, r in found.items() if r["state"] == "approved"}

    def assign(self, task, role, brief, needs=()):
        with self.tx() as c:
            self._assign(c, task, role, brief, needs)
            return self.envelope(c, task)

    def _assign(self, c, task, role, brief, needs):
        self.allowed(c, "ai-manager", "opportunity.manage")
        if not IDENT.fullmatch(task) or role not in ROSTER:
            raise Rejected("Invalid task ID or a role outside the roster")
        if c.execute("SELECT 1 FROM desk WHERE id=?", (task,)).fetchone():
            raise Rejected("That task ID is already used")
        needs = list(dict.fromkeys(needs))
        for n in needs:
            self.task(c, n)
        c.execute("INSERT INTO desk VALUES(?,?,?,?,'ready',0,NULL,NULL,NULL)", (task, role, text(brief, "brief"), packed(needs)))
        self.log(c, task, "ai-manager", "task_assigned", role=role, needs=needs)

    def start(self, playbook, run, job=None):
        """Assign a whole playbook at once. Each role waits for the drafts it builds on."""
        if playbook not in PLAYBOOKS:
            raise Rejected("Unknown playbook")
        book = PLAYBOOKS[playbook]
        step = book.get("after_step")
        if bool(step) != bool(job):
            raise Rejected(f"{playbook} needs --job, the customer job it follows" if step else f"{playbook} doesn't follow a customer job")
        with self.tx() as c:
            if step:
                self.active(c, job)
                if not self.satisfied(c, job, step):
                    raise Rejected(f"{playbook} can start only after {step} is done for that job")
            for role, spec in book["roles"].items():
                brief = spec["brief"] + (f" Job: {job}." if job else "")
                self._assign(c, f"{run}-{role}", role, brief, [f"{run}-{r}" for r in spec.get("after", ())])
        return [t for t in self.tasks() if t["task"] in {f"{run}-{r}" for r in book["roles"]}]

    def envelope(self, c, task):
        """Who acts next, with everything they need."""
        t = self.task(c, task)
        ready = self.inputs(c, t)
        waiting = [n for n in json.loads(t["needs"]) if n not in ready]
        who, capability = {"in_review": (reviewer(t["role"]), "draft.review"), "awaiting_owner": ("owner", None),
                           "approved": (None, None)}.get(t["state"], (t["role"], "draft.submit"))
        out = {"task": task, "role": t["role"], "title": ROSTER[t["role"]]["title"], "brief": t["brief"],
               "status": "waiting" if waiting else t["state"], "next_role": who}
        if waiting:
            out["waiting_for"] = waiting
        elif capability:
            if not c.execute("SELECT 1 FROM grants WHERE role=? AND capability=?", (who, capability)).fetchone():
                out["blocked"] = f"Owner grants {capability} to {who}"
        if capability == "draft.submit":
            out.update(required_output={**ROSTER[t["role"]]["output"], "unverified": "list"}, inputs=ready)
        if t["output"]:
            out.update(revision=t["rev"], digest=t["digest"], draft=json.loads(t["output"]))
        if t["note"]:
            out["note"] = t["note"]
        return out

    def submit(self, task, role, output):
        with self.tx() as c:
            t = self.task(c, task)
            if role != t["role"]:
                raise Rejected(f"This task belongs to {t['role']}")
            self.allowed(c, role, "draft.submit")
            if t["state"] not in ("ready", "returned"):
                raise Rejected(f"This task is {t['state']}")
            ready = self.inputs(c, t)
            if len(ready) != len(json.loads(t["needs"])):
                raise Rejected("Earlier tasks are not approved yet")
            validate(role, output)
            rev = t["rev"] + 1
            mark = digest({"task": task, "role": role, "rev": rev, "brief": t["brief"], "output": output,
                           "inputs": {n: r["digest"] for n, r in ready.items()}})
            c.execute("UPDATE desk SET state='in_review',rev=?,output=?,digest=?,note=NULL WHERE id=?", (rev, packed(output), mark, task))
            self.log(c, task, role, "draft_submitted", revision=rev, digest=mark)
            return self.envelope(c, task)

    def _pending(self, c, task, state, mark):
        t = self.task(c, task)
        if t["state"] != state or t["digest"] != mark:
            raise Rejected("Decision must match the current draft exactly")
        return t

    def review(self, task, role, mark, passed, note):
        with self.tx() as c:
            t = self._pending(c, task, "in_review", mark)
            if role != reviewer(t["role"]):
                raise Rejected(f"This draft is reviewed by {reviewer(t['role'])}")
            self.allowed(c, role, "draft.review")
            c.execute("UPDATE desk SET state=?,note=? WHERE id=?",
                      ("awaiting_owner" if passed else "returned", text(note, "note"), task))
            self.log(c, task, role, "draft_reviewed", passed=passed, digest=mark, note=note)
            return self.envelope(c, task)

    def decide_draft(self, task, mark, approve, passphrase):
        self.owner(passphrase)
        with self.tx() as c:
            t = self._pending(c, task, "awaiting_owner", mark)
            c.execute("UPDATE desk SET state=? WHERE id=?", ("approved" if approve else "returned", task))
            receipt = {"schema": "ETC-DESK-APPROVAL-01", "id": str(uuid.uuid4()), "task": task, "role": t["role"],
                       "revision": t["rev"], "digest": mark, "decision": "APPROVED" if approve else "REJECTED",
                       "external_action_performed": False}
            self.log(c, task, "owner", "draft_decision", **receipt)
            return receipt

    def show_task(self, task):
        with self.tx(False) as c:
            return self.envelope(c, task)

    def tasks(self):
        with self.tx(False) as c:
            rows = [self.envelope(c, r["id"]) for r in c.execute("SELECT id FROM desk ORDER BY rowid").fetchall()]
        keep = ("task", "role", "status", "next_role", "waiting_for", "blocked")
        return [{k: r[k] for k in keep if k in r} for r in rows]


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("roles"); s.add_argument("--department")
    sub.add_parser("playbooks")
    s = sub.add_parser("start"); s.add_argument("playbook", choices=PLAYBOOKS); s.add_argument("run"); s.add_argument("--job")
    s = sub.add_parser("assign"); s.add_argument("task"); s.add_argument("role"); s.add_argument("brief")
    s.add_argument("--after", action="append", default=[], metavar="TASK")
    s = sub.add_parser("submit"); s.add_argument("task"); s.add_argument("role")
    s.add_argument("--data", type=argparse.FileType(), required=True, help="JSON draft, or - for standard input")
    s = sub.add_parser("review"); s.add_argument("task"); s.add_argument("role"); s.add_argument("digest")
    s.add_argument("result", choices=("pass", "return")); s.add_argument("note")
    for name in ("approve", "reject"):
        s = sub.add_parser(name); s.add_argument("task"); s.add_argument("digest")
    s = sub.add_parser("show"); s.add_argument("task")
    sub.add_parser("tasks")
    a = p.parse_args()
    try:
        if a.cmd == "roles":
            out = {k: v for k, v in ROSTER.items() if a.department in (None, v["department"])}
        elif a.cmd == "playbooks":
            out = PLAYBOOKS
        else:
            q = Desk(a.db)
            if a.cmd == "start": out = q.start(a.playbook, a.run, a.job)
            elif a.cmd == "assign": out = q.assign(a.task, a.role, a.brief, a.after)
            elif a.cmd == "submit": out = q.submit(a.task, a.role, json.load(a.data))
            elif a.cmd == "review": out = q.review(a.task, a.role, a.digest, a.result == "pass", a.note)
            elif a.cmd in ("approve", "reject"):
                out = q.decide_draft(a.task, a.digest, a.cmd == "approve", getpass.getpass("Owner passphrase: "))
            else: out = q.show_task(a.task) if a.cmd == "show" else q.tasks()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except (Rejected, OSError, ValueError, sqlite3.Error) as e:
        p.exit(2, f"Desk stopped: {e if isinstance(e, Rejected) else type(e).__name__}\n")


if __name__ == "__main__":
    sys.exit(main())
