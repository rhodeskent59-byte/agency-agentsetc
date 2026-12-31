import csv, io, json, re, sqlite3, subprocess, sys, tempfile, threading, unittest
from datetime import date
from pathlib import Path
from runtime import handoff, records, rehearsal
from runtime.pipeline import ROLES, STEPS, Pipeline
from runtime.rehearsal import OPP, advance
from runtime.worker import Rejected


def inside_page(test, pdf):
    """Every string starts and ends between the margins, and above the bottom edge."""
    drawn = re.findall(rb"/F([12]) ([\d.]+) Tf 1 0 0 1 ([\d.]+) ([\d.]+) Tm \(((?:\\.|[^\\()])*)\)", pdf)
    test.assertEqual(len(drawn), pdf.count(b" Tj\n"))
    for font, size, x, y, raw in drawn:
        text = re.sub(rb"\\(.)", rb"\1", raw).decode("cp1252")
        test.assertGreaterEqual(float(x), handoff.MARGIN)
        test.assertGreaterEqual(float(y), 30)
        test.assertLessEqual(float(x) + handoff.measure(text, float(size), font == b"2"), handoff.WIDTH - handoff.MARGIN + 1, text)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.q, self.data = rehearsal.start(self.dir / "p.sqlite")

    def refuse(self, pattern, call, *args):
        with self.assertRaisesRegex(Rejected, pattern):
            call(*args)

    def run_step(self, kind, **changes):
        return self.q.run(OPP, kind, STEPS[kind][0], {**self.data.get(kind, {}), **changes})

    def folder(self, rev=1):
        return self.q.files / OPP / f"register-{rev}"

    # Routing and handoffs

    def test_full_job_visits_every_role_and_survives_restart(self):
        advance(self.q, self.data, until="qa")
        self.q = Pipeline(self.q.path)
        trail = advance(self.q, self.data)
        self.assertEqual(self.q.route(OPP)["status"], "complete")
        self.assertEqual([t[1] for t in trail if t[0] == "owner"], ["release", "invoice", "payment"])
        actors = {h["actor"] for h in self.q.history(OPP)}
        self.assertEqual(actors, set(ROLES) | {"owner"})
        self.assertTrue(self.q.verify_ledger())

    def test_handoff_names_owner_objective_and_evidence(self):
        handoff = self.run_step("qualify")["handoff"]
        self.assertEqual((handoff["role"], handoff["step"], handoff["seat"]), ("offer-builder", "offer", "offer-builder"))
        self.assertTrue(handoff["owner_approval_required"])
        self.assertEqual(set(handoff["evidence"]), {"qualify"})

    def test_wrong_role_wrong_order_and_extra_fields_refused(self):
        self.refuse("belongs to leads", self.q.run, OPP, "qualify", "sales", self.data["qualify"])
        self.refuse("Next step is qualify", self.run_step, "offer")
        self.refuse("accepts only", lambda: self.run_step("qualify", send_email=True))

    def test_every_dependency_is_really_earlier(self):
        for kind, spec in STEPS.items():
            self.assertIn(spec[1], ROLES[spec[0]]["capabilities"])
            for need in spec[2]:
                self.assertLess(list(STEPS).index(need), list(STEPS).index(kind))

    def test_capabilities_need_owner_grant_and_external_ones_do_not_exist(self):
        self.q.grant("leads", "lead.qualify", False)
        self.assertEqual(self.q.route(OPP)["status"], "blocked")
        self.refuse("not granted", self.run_step, "qualify")
        self.refuse("no such capability", self.q.grant, "sales", "email.send")

    def test_concurrent_runs_record_once(self):
        gate, results = threading.Barrier(2), []
        def go():
            gate.wait()
            try:
                results.append(self.run_step("qualify")["state"])
            except Rejected:
                results.append("refused")
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(sorted(results), ["done", "refused"])

    # False statuses and duplicates

    def test_outreach_or_auto_reply_is_not_a_buyer_reply(self):
        self.refuse("one receipt proves one event", lambda: self.run_step("qualify", reply_ref="FICTION-intro-sent"))
        self.refuse("automatic", lambda: self.run_step("qualify", reply_kind="automatic"))
        self.assertEqual(self.q.summary()["fictional"]["qualified"], 0)

    def test_incomplete_lead_is_blocked_then_continues(self):
        r = self.run_step("qualify", decision_maker="")
        self.assertEqual((r["state"], r["output"]["missing"]), ("blocked", ["decision_maker"]))
        self.assertEqual(self.q.route(OPP)["status"], "blocked")
        self.assertEqual(self.run_step("qualify")["state"], "done")

    def test_duplicate_conversation_refused(self):
        self.refuse("already tracked", lambda: self.q.open("other", "FICTION-thread-1", "Oak", fictional=True))

    def test_fictional_and_real_evidence_cannot_mix(self):
        self.refuse("Fictional", lambda: self.run_step("qualify", reply_ref="real-message-id"))
        self.q.open("real-1", "thread-abc", "A business")
        self.refuse("Fictional", self.q.run, "real-1", "qualify", "leads", self.data["qualify"])
        advance(self.q, self.data)
        s = self.q.summary()
        self.assertEqual((s["fictional"]["collected_cents"], s["real"]["collected_cents"]), (9900, 0))

    def test_buyer_no_closes_the_job(self):
        self.q.close(OPP, "Not interested", "FICTION-no")
        self.refuse("closed", self.run_step, "qualify")
        self.assertEqual(self.q.worklist(), [])

    # Approval

    def test_gates_wait_for_the_exact_draft(self):
        self.run_step("qualify")
        first = self.run_step("offer")
        self.assertEqual(first["handoff"]["status"], "awaiting_owner")
        self.refuse("waiting for an owner", self.run_step, "offer")
        self.refuse("Next step is offer", self.run_step, "acceptance")
        self.refuse("exactly", self.q.decide, OPP, "offer", "0" * 64, True)
        self.q.decide(OPP, "offer", first["digest"], False)
        second = self.run_step("offer")
        self.refuse("exactly", self.q.decide, OPP, "offer", first["digest"], True)
        receipt = self.q.decide(OPP, "offer", second["digest"], True)
        self.assertEqual((receipt["decision"], receipt["external_action_performed"]), ("APPROVED", False))
        self.refuse("exactly", self.q.decide, OPP, "offer", second["digest"], True)

    def test_requalifying_makes_the_offer_approval_stale(self):
        advance(self.q, self.data, until="acceptance")
        self.q.correct(OPP, "Buyer changed the asset count")
        self.assertEqual(self.q.route(OPP)["step"], "qualify")
        self.run_step("qualify", asset_count=12)
        self.assertEqual(self.q.route(OPP)["step"], "offer")
        self.assertEqual(self.run_step("offer")["output"]["asset_limit"], 12)

    # Money

    def test_price_and_payment_must_match_exactly(self):
        self.data["offer"]["payment_due"] = "before_delivery"
        advance(self.q, self.data, until="acceptance")
        self.refuse("price", lambda: self.run_step("acceptance", accepted_price_cents=5000))
        advance(self.q, self.data, until="payment")
        for bad in ({"amount_cents": 9899}, {"amount_cents": 9900.0}, {"currency": "EUR"}):
            self.refuse("does not match", lambda: self.run_step("payment", **bad))
        self.refuse("one receipt", lambda: self.run_step("payment", payment_ref="FICTION-accepted"))
        self.assertEqual(self.q.summary()["fictional"]["collected_cents"], 0)
        self.refuse("Next step is payment", self.run_step, "release")

    def test_payment_before_work_when_offer_says_so(self):
        self.data["offer"]["payment_due"] = "before_work"
        advance(self.q, self.data, until="invoice")
        self.refuse("Next step is invoice", self.run_step, "intake")
        advance(self.q, self.data)
        self.assertEqual(self.q.route(OPP)["status"], "complete")

    def test_contribution(self):
        advance(self.q, self.data, until="reconcile")
        self.assertEqual(self.run_step("reconcile")["output"]["contribution_cents"], 9900 - 2500 - 500)

    def pay(self, ref, amount, approve=True):
        r = self.run_step("payment", payment_ref=ref, amount_cents=amount)
        return self.q.decide(OPP, "payment", r["digest"], approve)

    def refund(self, amount, ref):
        r = self.q.run(OPP, "refund", "finance", {"amount_cents": amount, "reason": "Customer asked"})
        self.q.decide(OPP, "refund", r["digest"], True)
        return self.q.run(OPP, "refund_sent", "finance", {"refund_ref": ref, "provider": "none", "amount_cents": amount})

    def test_files_go_out_before_payment_and_invoice_stays_unpaid(self):
        advance(self.q, self.data, until="payment")
        task = self.q.route(OPP)
        self.assertEqual((task["status"], task["step"]), ("awaiting_payment", "payment"))
        s = self.q.summary()["fictional"]
        self.assertEqual((s["delivered"], s["collected_cents"], s["unpaid_cents"]), (1, 0, 9900))
        self.assertEqual([r["overdue"] for r in self.q.unpaid(date(2027, 1, 20)) + self.q.unpaid(date(2027, 1, 21))], [False, True])
        r = self.run_step("payment")
        self.assertEqual((r["state"], self.q.summary()["fictional"]["collected_cents"]), ("pending_owner", 0))
        self.assertEqual(len(self.q.unpaid()), 1)
        self.q.decide(OPP, "payment", r["digest"], False)
        self.assertEqual(self.q.summary()["fictional"]["collected_cents"], 0)
        self.pay("FICTION-payment", 9900)  # the same receipt can be recorded once it is real
        self.assertEqual((self.q.unpaid(), self.q.summary()["fictional"]["collected_cents"]), ([], 9900))

    def test_delivered_job_cannot_be_closed_while_money_is_owed(self):
        advance(self.q, self.data, until="followup")
        self.refuse("still owes", self.q.close, OPP, "Went quiet", "FICTION-quiet")
        self.assertEqual(len(self.q.unpaid()), 1)

    def test_payment_during_a_correction_is_recorded_at_once(self):
        advance(self.q, self.data, until="followup")
        self.q.correct(OPP, "Wrong room")
        r = self.run_step("payment")
        self.assertEqual(r["state"], "pending_owner")
        e = self.q.route(OPP)
        self.assertEqual((e["step"], e["payment"]["approve_digest"]), ("intake", r["digest"]))
        self.assertEqual(len(self.q.unpaid()), 1)
        self.q.decide(OPP, "payment", r["digest"], True)
        e = self.q.route(OPP)
        self.assertEqual((e["step"], "payment" in e, self.q.unpaid()), ("intake", False, []))
        self.refuse("Next step is intake", self.run_step, "payment")
        self.data["delivery"] = {**self.data["delivery"], "delivery_ref": "FICTION-delivery-corrected"}
        advance(self.q, self.data)
        self.assertEqual(self.q.route(OPP)["status"], "complete")
        self.assertTrue(self.q.verify_ledger())

    def test_missing_seller_details_block_the_invoice_but_not_delivery(self):
        with self.q.tx() as c:
            c.execute("DELETE FROM settings")
        advance(self.q, self.data, until="invoice")
        self.assertTrue(self.q.summary()["fictional"]["delivered"])
        self.assertEqual(self.q.route(OPP)["status"], "blocked")
        self.refuse("business name", self.run_step, "invoice")

    def test_payment_before_delivery_when_offer_says_so(self):
        self.data["offer"]["payment_due"] = "before_delivery"
        advance(self.q, self.data, until="payment")
        self.refuse("Next step is payment", self.run_step, "release")

    def test_invoice_file_states_what_is_due_and_cannot_change_after_drafting(self):
        advance(self.q, self.data, until="invoice")
        self.refuse("before invoice_date", lambda: self.run_step("invoice", due_date="2027-01-01"))
        self.refuse("https", lambda: self.run_step("invoice", payment_link="javascript:alert(1)"))
        r = self.run_step("invoice", payment_link="https://example.com/pay/1")
        path = Path(r["output"]["file"])
        pdf = path.read_bytes()
        for expected in (b"Fictional Records Co.", b"FICTIONAL SAMPLE: DO NOT PAY", b"$99.00", b"2027-01-20", b"example.com/pay/1"):
            self.assertIn(expected, pdf)
        inside_page(self, pdf)
        path.write_bytes(pdf.replace(b"$99.00", b"$90.00"))
        self.refuse("invoice on disk", self.q.decide, OPP, "invoice", r["digest"], True)
        path.write_bytes(pdf)
        self.q.decide(OPP, "invoice", r["digest"], True)

    def test_refund_needs_approval_and_exact_receipt(self):
        self.refuse("no collected money", self.q.run, OPP, "refund", "finance", {"amount_cents": 100, "reason": "x"})
        self.refuse("no approved refund", self.q.run, OPP, "refund_sent", "finance",
                    {"refund_ref": "FICTION-r1", "provider": "none", "amount_cents": 100})
        advance(self.q, self.data)
        self.refuse("amount_cents", self.q.run, OPP, "refund", "finance", {"amount_cents": 9901, "reason": "x"})
        r = self.q.run(OPP, "refund", "finance", {"amount_cents": 4000, "reason": "Partly wrong"})
        self.assertEqual(self.q.route(OPP)["refund"]["status"], "awaiting_owner")
        self.assertEqual(self.q.summary()["fictional"]["collected_cents"], 9900)
        self.q.decide(OPP, "refund", r["digest"], True)
        self.refuse("record it first", self.q.run, OPP, "refund", "finance", {"amount_cents": 1, "reason": "x"})
        sent = {"refund_ref": "FICTION-r1", "provider": "none", "amount_cents": 4000}
        self.refuse("does not match", self.q.run, OPP, "refund_sent", "finance", {**sent, "amount_cents": 3999})
        self.q.run(OPP, "refund_sent", "finance", sent)
        self.refuse("no approved refund", self.q.run, OPP, "refund_sent", "finance", {**sent, "refund_ref": "FICTION-r2"})
        self.assertEqual((self.q.route(OPP)["step"], self.q.unpaid()), ("reconcile", []))
        self.assertEqual(self.run_step("reconcile")["output"]["collected_cents"], 5900)
        self.refund(5900, "FICTION-r3")
        self.assertEqual(self.q.summary()["fictional"]["collected_cents"], 0)
        self.assertTrue(self.q.verify_ledger())

    def test_cancelled_paid_job_needs_a_refund_before_it_closes(self):
        self.data["offer"]["payment_due"] = "before_work"
        advance(self.q, self.data, until="intake")
        self.refuse("refund before closing", self.q.close, OPP, "Cancelled", "FICTION-no")
        self.refund(9900, "FICTION-r1")
        self.assertEqual(self.q.route(OPP)["step"], "invoice")  # never deliverable as paid
        self.q.close(OPP, "Cancelled", "FICTION-no")
        self.assertTrue(self.q.verify_ledger())

    def test_refund_after_closing_stays_on_the_worklist_until_sent(self):
        advance(self.q, self.data)
        self.q.close(OPP, "Finished", "FICTION-end")
        r = self.q.run(OPP, "refund", "finance", {"amount_cents": 100, "reason": "Goodwill"})
        self.assertEqual(self.q.worklist()[0]["status"], "closed")
        self.q.decide(OPP, "refund", r["digest"], True)
        self.q.run(OPP, "refund_sent", "finance", {"refund_ref": "FICTION-r1", "provider": "none", "amount_cents": 100})
        self.assertEqual(self.q.worklist(), [])

    def change_after_payment(self, price):
        self.data["offer"]["payment_due"] = "before_work"
        advance(self.q, self.data, until="intake")
        self.q.change(OPP, "New price agreed")
        self.data["offer"]["price_cents"] = price
        self.data["acceptance"] = {"offer_sent_ref": "FICTION-offer-2", "acceptance_ref": "FICTION-accepted-2",
                                   "accepted_price_cents": price}
        self.data["invoice_sent"]["invoice_ref"] = "FICTION-invoice-2"
        advance(self.q, self.data, until="invoice")

    def test_raised_price_bills_only_the_difference(self):
        self.change_after_payment(15000)
        r = self.run_step("invoice")
        self.assertEqual((r["output"]["credit_cents"], r["output"]["amount_cents"]), (9900, 5100))
        self.q.decide(OPP, "invoice", r["digest"], True)
        self.run_step("invoice_sent")
        self.refuse("does not match", lambda: self.run_step("payment", payment_ref="FICTION-p2"))
        self.pay("FICTION-p2", 5100)
        self.assertEqual(self.q.summary()["fictional"]["collected_cents"], 15000)
        advance(self.q, self.data)
        self.assertEqual(self.q.route(OPP)["status"], "complete")
        self.assertTrue(self.q.verify_ledger())

    def test_lowered_price_needs_a_refund_and_no_second_payment(self):
        self.change_after_payment(5000)
        self.assertIn("refunds $49.00", self.q.route(OPP)["next_action"])
        self.refuse("more than the new price", self.run_step, "invoice")
        self.refund(4900, "FICTION-r1")
        advance(self.q, self.data, until="payment")
        self.refuse("Nothing is due", self.run_step, "payment")
        self.data["payment"] = {}
        advance(self.q, self.data)
        self.assertEqual((self.q.route(OPP)["status"], self.q.summary()["fictional"]["collected_cents"]), ("complete", 5000))

    def test_change_refused_when_too_early_too_late_or_payment_undecided(self):
        self.refuse("Nothing is accepted", self.q.change, OPP, "x")
        advance(self.q, self.data, until="payment")
        self.refuse("Already delivered", self.q.change, OPP, "x")
        self.run_step("payment")
        self.refuse("decide it first", self.q.close, OPP, "x", "FICTION-no")

    def test_unreadable_format_is_refused_before_quoting(self):
        self.refuse("don't quote", lambda: self.run_step("qualify", input_format="photos"))

    def test_later_outreach_never_counts_as_a_reply(self):
        self.q.sent(OPP, "FICTION-second-nudge")
        self.refuse("one receipt", lambda: self.run_step("qualify", reply_ref="FICTION-second-nudge"))

    # Delivery and QA

    def test_changed_package_or_original_is_caught(self):
        advance(self.q, self.data, until="qa")
        target = self.folder() / "register.csv"
        good = target.read_bytes()
        target.write_bytes(good.replace(b"SN-0001", b"SN-9999"))
        self.refuse("changed after", self.run_step, "qa")
        target.write_bytes(good)
        original = self.q.files / OPP / "intake-1" / "oak-demo.csv"
        original.write_bytes(original.read_bytes() + b"x")
        self.refuse("original", self.run_step, "qa")

    def test_package_changed_while_awaiting_release_cannot_be_approved(self):
        advance(self.q, self.data, until="release")
        r = self.run_step("release")
        (self.folder() / "handoff.pdf").write_bytes(b"%PDF-other")
        self.refuse("changed after", self.q.decide, OPP, "release", r["digest"], True)

    def test_qa_failure_returns_to_delivery(self):
        advance(self.q, self.data, until="qa")
        real = records.check
        records.check = lambda *a: {**real(*a), "values_match_originals": False}
        try:
            r = self.run_step("qa")
        finally:
            records.check = real
        self.assertEqual((r["state"], r["handoff"]["step"]), ("failed", "register"))
        advance(self.q, self.data)
        self.assertEqual(self.q.route(OPP)["status"], "complete")

    def test_delivery_only_to_approved_recipient(self):
        advance(self.q, self.data, until="delivery")
        self.refuse("approved recipient", lambda: self.run_step("delivery", recipient="someone else"))

    def test_one_correction_after_delivery_needs_fresh_qa_and_release(self):
        advance(self.q, self.data)
        self.q.correct(OPP, "Serial number fixed")
        data = {**self.data, "delivery": {**self.data["delivery"], "delivery_ref": "FICTION-delivered-2"}}
        trail = advance(self.q, data)
        steps = [t[1] for t in trail]
        self.assertIn("qa", steps)
        self.assertIn(["owner", "release", "approved"], trail)
        self.assertNotIn("payment", steps)
        self.refuse("correction pass is used", self.q.correct, OPP, "again")

    def test_more_assets_than_accepted_refused(self):
        self.data["qualify"]["asset_count"] = 10
        advance(self.q, self.data, until="register")
        self.refuse("covers 10", self.run_step, "register")

    def test_unsupported_or_missing_files_refused(self):
        advance(self.q, self.data, until="intake")
        photo = self.dir / "scan.pdf"
        photo.write_bytes(b"x")
        self.refuse("only CSV", lambda: self.run_step("intake", files=[str(photo)]))
        self.refuse("missing", lambda: self.run_step("intake", files=[str(self.dir / "no.csv")]))

    # Audit

    def test_ledger_edit_is_detected(self):
        self.run_step("qualify")
        with sqlite3.connect(self.q.path) as c:
            c.execute("UPDATE ledger SET actor='owner' WHERE event='qualify'")
        c.close()
        self.assertFalse(self.q.verify_ledger())

    def test_edits_outside_the_ledger_are_detected(self):
        advance(self.q, self.data, until="payment")
        head = self.q.ledger_head()
        self.assertTrue(self.q.verify_ledger(head))
        edits = ("SELECT 1",
                 "UPDATE steps SET state='rejected' WHERE kind='offer'",
                 "UPDATE steps SET body=replace(body,'9900','9000') WHERE kind='offer'",
                 "DELETE FROM steps WHERE kind='invoice'",
                 "UPDATE opportunities SET fictional=0",
                 "DELETE FROM ledger WHERE seq=(SELECT MAX(seq) FROM ledger)")
        for i, edit in enumerate(edits):
            copy = self.dir / f"copy{i}.sqlite"
            self.q.backup(copy)
            with sqlite3.connect(copy) as c:
                c.execute(edit)
            c.close()
            with self.subTest(edit):
                self.assertEqual(Pipeline(copy).verify_ledger(), i == 0)
        self.run_step("payment")
        self.assertTrue(self.q.verify_ledger(head))
        self.assertFalse(self.q.verify_ledger("0" * 64))

    def test_cli(self):
        def cli(*a, stdin=None):
            return subprocess.run([sys.executable, "-m", "runtime.pipeline", "--db", str(self.q.path), *a],
                                  text=True, input=stdin, capture_output=True)
        r = cli("run", OPP, "qualify", "leads", "--data", "-", stdin=json.dumps(self.data["qualify"]))
        self.assertEqual(json.loads(r.stdout)["state"], "done", r.stderr)
        self.assertEqual(json.loads(cli("worklist").stdout)[0]["step"], "offer")
        self.assertEqual(cli("run", OPP, "offer", "sales").returncode, 2)
        self.assertEqual(cli("verify").returncode, 0)


class RecordsTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.source = rehearsal.fixture(self.dir / "s.csv")

    def rows(self, package, name):
        return list(csv.DictReader(io.StringIO(package[name].decode(), newline="")))

    def test_gaps_name_missing_duplicate_sensitive_and_unplaced(self):
        package = records.build([self.source], "t")
        gaps = {(g["asset_id"], g["field"], g["issue"].split(";")[0]) for g in self.rows(package, "missing-information.csv")}
        for expected in [("AST-007", "serial", "missing"), ("AST-012", "serial", "duplicate of AST-003"),
                         ("AST-005", "notes", "sensitive value withheld"),
                         ("", "Warranty", "column not placed in register")]:
            self.assertIn(expected, gaps)
        self.assertNotIn(b"door code", b"".join(package.values()))
        self.assertTrue(all(records.check([self.source], package).values()))

    def test_review_catches_each_kind_of_mistake(self):
        good = records.build([self.source], "t")
        reg, gap, pdf = "register.csv", "missing-information.csv", "handoff.pdf"
        lines = good[reg].splitlines(True)
        cases = {
            "values_match_originals": (reg, good[reg].replace(b"SN-0001", b"SN-0010")),
            "one_register_row_per_source_row": (reg, b"".join(lines[:-1])),
            "asset_ids_unique": (reg, good[reg].replace(b"AST-002", b"AST-001")),
            "unknowns_listed": (gap, good[gap].replace(b"AST-007,serial", b"AST-007,model")),
            "all_columns_accounted_for": (gap, good[gap].replace(b"Warranty", b"Other")),
            "no_sensitive_values": (reg, good[reg].replace(b"QUARANTINED", b"door code 0000")),
            "pdf_lists_every_asset": (pdf, good[pdf].replace(b"(SN-0004)", b"(SN-0005)")),
        }
        self.assertEqual(set(cases), set(records.check([self.source], good)))
        for name, (file, data) in cases.items():
            with self.subTest(name):
                self.assertNotEqual(data, good[file])
                self.assertFalse(records.check([self.source], {**good, file: data})[name])

    def test_sensitive_column_withheld(self):
        p = self.dir / "a.csv"
        p.write_text("Name,Gate Code\nPump,4321\n")
        package = records.build([p], "t")
        self.assertNotIn(b"4321", b"".join(package.values()))
        self.assertTrue(all(records.check([p], package).values()))

    def test_awkward_text_multiple_files_and_repeated_columns_stay_exact(self):
        a, b = self.dir / "a.csv", self.dir / "b.csv"
        a.write_text('\ufeffName,Model,Model No,Serial\n"Pump\nroof",(A\\1),alt,Ünit-№5\n\n', encoding="utf-8")
        b.write_text("Equipment\nFan\n")
        package = records.build([a, b], "t")
        rows = self.rows(package, "register.csv")
        self.assertEqual((rows[0]["name"], rows[0]["model"], rows[0]["serial"]), ("Pump\nroof", "(A\\1)", "Ünit-№5"))
        self.assertEqual(rows[1]["source_file"], "b.csv")
        self.assertTrue(all(records.check([a, b], package).values()))

    def test_entry_codes_withheld_however_they_are_written(self):
        for note in ("gate-code 1234", "door_code: 1234", "keypad code 1234", "PIN is 4321", "pwd: example", "code for gate is 1234",
                     "Lock box: the code is 1234", "combo 12-34-56"):
            p = self.dir / "n.csv"
            p.write_text(f"Name,Notes\nPump,{note}\n")
            with self.subTest(note):
                package = records.build([p], "t")
                self.assertNotIn(note.encode(), b"".join(package.values()))
                self.assertTrue(all(records.check([p], package).values()))
                leaked = {**package, "register.csv": package["register.csv"].replace(b"QUARANTINED", note.encode())}
                self.assertFalse(records.check([p], leaked)["no_sensitive_values"])

    def test_file_without_recognised_headings_refused(self):
        for i, content in enumerate(["T-1,Pump,Room 1\nT-2,Fan,Room 2\n", "Tag;Name\nT-1;Pump\n"]):
            p = self.dir / f"h{i}.csv"
            p.write_text(content)
            with self.subTest(i), self.assertRaisesRegex(records.BadSource, "no recognised column headings"):
                records.build([p], "t")

    def test_placeholder_values_are_listed_not_treated_as_known_or_duplicate(self):
        p = self.dir / "u.csv"
        p.write_text("Name,Serial\nPump,Unknown\nFan,N/A\nFan 2,n/a\n")
        package = records.build([p], "t")
        self.assertEqual([r["serial"] for r in self.rows(package, "register.csv")], ["Unknown", "N/A", "n/a"])
        issues = [g["issue"] for g in self.rows(package, "missing-information.csv") if g["field"] == "serial"]
        self.assertEqual(issues, ["placeholder in source; confirm with customer"] * 3)
        self.assertTrue(all(records.check([p], package).values()))
        cut = b"".join(l for l in package["missing-information.csv"].splitlines(True) if b"AST-002,serial" not in l)
        self.assertFalse(records.check([p], {**package, "missing-information.csv": cut})["unknowns_listed"])

    def test_long_title_wraps_inside_the_pdf_page(self):
        inside_page(self, records.build([self.source], "Pilot: " + "customer " * 20 + "W" * 90)["handoff.pdf"])

    def test_source_text_that_equals_the_withheld_marker_passes_review(self):
        p = self.dir / "q.csv"
        p.write_text("Name,Notes\nPump,QUARANTINED\nFan,door code 0000\n")
        package = records.build([p], "t")
        self.assertTrue(all(records.check([p], package).values()))
        hidden = {**package, "register.csv": package["register.csv"].replace(b"Pump", b"QUARANTINED")}
        self.assertFalse(records.check([p], hidden)["values_match_originals"])
        gaps = package["missing-information.csv"].replace(b"AST-002,notes", b"AST-002,model")
        self.assertFalse(records.check([p], {**package, "missing-information.csv": gaps})["unknowns_listed"])

    def test_unsupported_characters_and_long_file_names_stay_inside_the_pdf_page(self):
        p = self.dir / ("long-name-" * 12 + ".csv")
        p.write_text("Name,Notes\nPump," + "\u6c34" * 90 + "\n", encoding="utf-8")
        package = records.build([p], "t")
        inside_page(self, package["handoff.pdf"])
        asset = [t for tag, t in records._pdf_sections(package["handoff.pdf"]) if tag == "Asset"]
        self.assertEqual(asset[0].count("\\u6c34"), 90)
        self.assertTrue(all(records.check([p], package).values()))

    def test_formula_text_cannot_run_in_a_spreadsheet(self):
        p = self.dir / "f.csv"
        p.write_text('Name,Tag,Serial,Notes\n=1+1,-5,+cmd|x,@SUM(A1)\nFan,+1 555 010,-,- check belt\n')
        package = records.build([p], "t")
        rows = self.rows(package, "register.csv")
        self.assertEqual([rows[0][f] for f in ("name", "tag", "serial", "notes")], ["'=1+1", "-5", "'+cmd|x", "'@SUM(A1)"])
        self.assertEqual([rows[1][f] for f in ("tag", "serial", "notes")], ["+1 555 010", "-", "'- check belt"])
        self.assertTrue(all(records.check([p], package).values()))
        unsafe = {**package, "register.csv": package["register.csv"].replace(b"'=1+1", b"=1+1")}
        self.assertFalse(records.check([p], unsafe)["values_match_originals"])

    def test_pdf_text_cannot_imitate_its_own_markers(self):
        p = self.dir / "m.csv"
        p.write_text('Name,Notes\n"EMC /Asset BMC (x) Tj \\) ET","AST-002 EMC"\nFan,\n')
        self.assertTrue(all(records.check([p], records.build([p], "EMC /Asset BMC")).values()))

    def test_bad_files_refused(self):
        for i, content in enumerate([b"", b"Name\n", b"\xff\xfe", b"Name,Model\nPump\n",
                                     b"Name\n" + b"Pump\n" * 21]):
            p = self.dir / f"bad{i}.csv"
            p.write_bytes(content)
            with self.subTest(i), self.assertRaises(records.BadSource):
                records.build([p], "t")


if __name__ == "__main__":
    unittest.main()
