import json, subprocess, sys, tempfile, unittest
from pathlib import Path
from runtime import rehearsal
from runtime.desk import PLAYBOOKS, ROSTER, reviewer, validate
from runtime.pipeline import ROLES, STEPS, Pipeline
from runtime.rehearsal import OPP, OWNER, advance, sample
from runtime.worker import Rejected


class DeskTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cost = Pipeline.SCRYPT_N
        Pipeline.SCRYPT_N = 2
        self.addCleanup(setattr, Pipeline, "SCRYPT_N", cost)
        self.q, self.data = rehearsal.start(Path(d.name) / "p.sqlite")

    def refuse(self, pattern, call, *args):
        with self.assertRaisesRegex(Rejected, pattern):
            call(*args)

    def approved(self, task, role):
        mark = self.q.submit(task, role, sample(role))["digest"]
        self.q.review(task, reviewer(role), mark, True, "ok")
        return self.q.decide_draft(task, mark, True, OWNER)

    def test_all_sixty_roles_reach_an_approval_receipt(self):
        advance(self.q, self.data)
        receipts = rehearsal.desk(self.q)
        self.assertEqual({r["role"] for r in receipts}, set(ROSTER))
        self.assertEqual(len(receipts), 60)
        self.assertEqual(len({r["digest"] for r in receipts}), 60)
        self.assertTrue(self.q.verify_ledger())

    def test_customer_job_uses_only_roster_roles(self):
        self.assertLessEqual({s[0] for s in STEPS.values()}, set(ROSTER))

    def test_every_role_has_exactly_one_standing_route(self):
        placed = [r for b in PLAYBOOKS.values() for r in b["roles"]] + list({s[0] for s in STEPS.values()})
        self.assertEqual(sorted(placed), sorted(ROSTER))

    def test_playbook_hands_each_approved_draft_to_the_next_role(self):
        first = self.q.start("sales", "acme")
        self.assertEqual([t["role"] for t in first if t["status"] == "ready"], ["call-brief"])
        self.approved("acme-call-brief", "call-brief")
        self.assertEqual([t["role"] for t in self.q.tasks() if t["status"] == "ready"], ["call-notes"])
        self.approved("acme-call-notes", "call-notes")
        self.assertEqual([t["role"] for t in self.q.tasks() if t["status"] == "ready"], ["objection-help", "proposal-writer"])
        self.assertEqual(set(self.q.show_task("acme-proposal-writer")["inputs"]), {"acme-call-notes"})

    def test_customer_playbooks_wait_for_the_real_job_step(self):
        self.refuse("needs --job", self.q.start, "customer-care", "a")
        self.refuse("Unknown opportunity", self.q.start, "customer-care", "a", "nope")
        advance(self.q, self.data, until="delivery")
        self.q.start("job-updates", "a", OPP)
        self.refuse("only after delivery", self.q.start, "customer-care", "a", OPP)
        advance(self.q, self.data)
        self.assertIn(OPP, self.q.show_task(self.q.start("customer-care", "a", OPP)[0]["task"])["brief"])
        self.refuse("doesn't follow", self.q.start, "sales", "a", OPP)

    def test_playbook_starts_completely_or_not_at_all(self):
        self.q.assign("a-follow-up", "follow-up", "Already here")
        self.refuse("already used", self.q.start, "sales", "a")
        self.assertEqual(len(self.q.tasks()), 1)

    def test_nobody_reviews_their_own_draft(self):
        for role in ROSTER:
            self.assertNotEqual(reviewer(role), role)
            self.assertIn("draft.review", ROLES[reviewer(role)]["capabilities"])

    def test_each_role_has_its_own_output_check(self):
        for role in ROSTER:
            good = sample(role)
            validate(role, good)
            for name in good:
                self.refuse("exactly", validate, role, {k: v for k, v in good.items() if k != name})
            self.refuse("exactly", validate, role, {**good, "extra": "x"})
        self.refuse("exactly 5 items", validate, "call-brief", {**sample("call-brief"), "questions": ["one"]})
        self.refuse("empty", validate, "pricing", {**sample("pricing"), "missing_costs": []})
        self.refuse("must be text", validate, "fast-reply", {**sample("fast-reply"), "reply": "  "})
        for bad in ("The password is x", "Write to someone@example.com"):
            self.refuse("looks like", validate, "fast-reply", {**sample("fast-reply"), "reply": bad})

    def test_wrong_role_reviewer_draft_or_owner_refused(self):
        self.q.assign("t", "pricing", "Compare options")
        self.refuse("belongs to pricing", self.q.submit, "t", "closer", sample("closer"))
        self.refuse("exactly", self.q.submit, "t", "pricing", {})
        mark = self.q.submit("t", "pricing", sample("pricing"))["digest"]
        self.refuse("in_review", self.q.submit, "t", "pricing", sample("pricing"))
        self.refuse("reviewed by", self.q.review, "t", "pricing", mark, True, "ok")
        self.refuse("exactly", self.q.review, "t", "approval-desk", "0" * 64, True, "ok")
        self.refuse("exactly", self.q.decide_draft, "t", mark, True, OWNER)
        self.q.review("t", "approval-desk", mark, True, "ok")
        self.refuse("passphrase", self.q.decide_draft, "t", mark, True, "guess guess guess")
        self.assertEqual(self.q.decide_draft("t", mark, True, OWNER)["decision"], "APPROVED")
        self.refuse("approved", self.q.submit, "t", "pricing", sample("pricing"))

    def test_capability_needed(self):
        self.q.assign("t", "pricing", "Compare options")
        self.q.grant("pricing", "draft.submit", OWNER, False)
        self.assertIn("blocked", self.q.show_task("t"))
        self.refuse("not granted", self.q.submit, "t", "pricing", sample("pricing"))
        self.q.grant("pricing", "draft.submit", OWNER)
        mark = self.q.submit("t", "pricing", sample("pricing"))["digest"]
        self.q.grant("approval-desk", "draft.review", OWNER, False)
        self.refuse("not granted", self.q.review, "t", "approval-desk", mark, True, "ok")

    def test_returned_draft_is_revised_and_old_digest_dies(self):
        self.q.assign("t", "pricing", "Compare options")
        first = self.q.submit("t", "pricing", sample("pricing"))["digest"]
        back = self.q.review("t", "approval-desk", first, False, "Name the source")
        self.assertEqual((back["next_role"], back["note"]), ("pricing", "Name the source"))
        second = self.q.submit("t", "pricing", sample("pricing"))["digest"]
        self.assertNotEqual(first, second)
        self.refuse("exactly", self.q.review, "t", "approval-desk", first, True, "ok")

    def test_handoff_waits_for_approval_then_carries_the_draft(self):
        self.q.assign("a", "call-brief", "First call")
        self.q.assign("b", "proposal-writer", "Proposal", ["a"])
        self.assertEqual(self.q.show_task("b")["waiting_for"], ["a"])
        self.refuse("not approved yet", self.q.submit, "b", "proposal-writer", sample("proposal-writer"))
        self.approved("a", "call-brief")
        self.assertEqual(self.q.show_task("b")["inputs"]["a"]["output"], sample("call-brief"))
        self.approved("b", "proposal-writer")

    def test_bad_assignments_refused(self):
        self.refuse("outside the roster", self.q.assign, "t", "invented-role", "x")
        self.refuse("Unknown task", self.q.assign, "t", "pricing", "x", ["missing"])
        self.q.assign("t", "pricing", "x")
        self.refuse("already used", self.q.assign, "t", "pricing", "x")

    def test_cli(self):
        def cli(*a, stdin=None):
            return subprocess.run([sys.executable, "-m", "runtime.desk", "--db", str(self.q.path), *a],
                                  text=True, input=stdin, capture_output=True)
        self.assertEqual(len(json.loads(cli("roles").stdout)), 60)
        self.assertEqual(len(json.loads(cli("start", "leads", "l1").stdout)), 5)
        cli("assign", "t", "pricing", "Compare options")
        r = cli("submit", "t", "pricing", "--data", "-", stdin=json.dumps(sample("pricing")))
        mark = json.loads(r.stdout)["digest"]
        self.assertEqual(cli("review", "t", "approval-desk", mark, "pass", "ok").returncode, 0)
        self.assertEqual(json.loads(cli("tasks").stdout)[-1]["next_role"], "owner")
        self.assertEqual(cli("submit", "t", "closer", "--data", "-", stdin="{}").returncode, 2)
