"""Run one fictional 20-asset job from buyer reply to follow-up, using a throwaway database."""
import json
import os
from pathlib import Path
import sys
import tempfile
from runtime.desk import PLAYBOOKS, ROSTER, Desk, reviewer
from runtime.pipeline import PRICE_CENTS, ROLES, STEPS

OPP = "fictional-oak-demo"
OWNER = "rehearsal only passphrase"


def fixture(path, count=20):
    rows = ["Asset Tag,Equipment,Location,Make,Model No,Serial Number,Install Date,Last Service,Notes,Warranty"]
    for i in range(1, count + 1):
        serial = "" if i == 7 else "SN-0003" if i == 12 else f"SN-{i:04d}"
        note = "door code 0000" if i == 5 else "Roof unit (north), \"noisy\"" if i == 9 else ""
        quoted = '"' + note.replace('"', '""') + '"'
        rows.append(f"T-{i:02d},Air handler {i},Room {i},Fictional Make,M{i},{serial},2020-01-{i:02d},"
                    f"{'' if i % 4 == 0 else '2026-06-01'},{quoted},none")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def inputs(source):
    return {
        "qualify": {"reply_ref": "FICTION-reply-1", "reply_kind": "human", "property_ref": "Oak Demo Building A",
                    "asset_count": 20, "input_format": "spreadsheet", "decision_maker": "Fictional Manager",
                    "delivery_date": "2027-01-08"},
        "offer": {"payment_due": "before_delivery"},
        "acceptance": {"offer_sent_ref": "FICTION-offer-sent", "acceptance_ref": "FICTION-accepted",
                       "accepted_price_cents": PRICE_CENTS},
        "intake": {"permission_ref": "FICTION-accepted", "permitted_by": "Fictional Manager", "files": [str(source)]},
        "payment": {"payment_ref": "FICTION-payment", "provider": "none (fictional)", "amount_cents": PRICE_CENTS, "currency": "USD"},
        "release": {"recipient": "fictional manager"},
        "delivery": {"delivery_ref": "FICTION-delivered", "recipient": "fictional manager"},
        "reconcile": {"labor_minutes": 75, "labor_rate_cents": 2000, "fee_cents": 0, "other_cost_cents": 500},
    }


def start(db, source_name="oak-demo.csv"):
    q = Desk(db)
    q.set_owner(OWNER)
    for role, spec in ROLES.items():
        for capability in spec["capabilities"]:
            q.grant(role, capability, OWNER)
    q.open(OPP, "FICTION-thread-1", "Oak Demo (fictional)", ["FICTION-intro-sent"], fictional=True)
    return q, inputs(fixture(Path(db).parent / source_name))


def advance(q, data, until=None):
    """Follow the router, approving gates as the rehearsal owner, until a step is next or all are done."""
    trail = []
    while (task := q.route(OPP))["status"] != "complete" and task["step"] != until:
        if task["status"] == "awaiting_owner":
            q.decide(OPP, task["step"], task["approve_digest"], True, OWNER)
            trail.append(["owner", task["step"], "approved"])
        else:
            result = q.run(OPP, task["step"], task["role"], data.get(task["step"], {}))
            trail.append([task["role"], task["step"], result["state"]])
            if result["state"] in ("failed", "blocked"):
                raise RuntimeError(f"Rehearsal stopped at {task['step']}")
    return trail


def sample(role):
    """Placeholder that fits the role's required shape. It tests the route, not the quality of any draft."""
    fill = {"text": "Fictional text", "list": ["Fictional item"]}
    return {"unverified": [], **{k: fill.get(v) or ["Fictional item"] * v for k, v in ROSTER[role]["output"].items()}}


def desk(q):
    """Run every playbook, then one task for each customer-job role, following the desk's own routing."""
    for name, book in PLAYBOOKS.items():
        q.start(name, "rehearse", OPP if "after_step" in book else None)
    for role in sorted({step[0] for step in STEPS.values()}):
        q.assign(f"rehearse-{role}", role, "Fictional rehearsal")
    receipts = []
    while ready := [t for t in q.tasks() if t["status"] == "ready"]:
        for t in ready:
            mark = q.submit(t["task"], t["role"], sample(t["role"]))["digest"]
            q.review(t["task"], reviewer(t["role"]), mark, True, "Shape checked in rehearsal")
            receipts.append(q.decide_draft(t["task"], mark, True, OWNER))
    return receipts


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as d:
        q, data = start(Path(d) / "rehearsal.sqlite")
        trail = advance(q, data)
        with q.tx(False) as c:
            checks = q.output(c, OPP, "qa")["checks"]
            economics = q.output(c, OPP, "reconcile")
        receipts = desk(q)
        passed = (q.route(OPP)["status"] == "complete" and {t[1] for t in trail} == set(STEPS)
                  and len({r["role"] for r in receipts}) == len(ROSTER) == 60
                  and q.verify_ledger() and q.summary()["real"]["collected_cents"] == 0)
        print(json.dumps({"status": "pass" if passed else "fail", "fixture": "fictional", "external_calls": 0,
                          "trail": trail, "qa": checks, "illustrative_economics": economics,
                          "roles_routed": len(receipts)}, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
