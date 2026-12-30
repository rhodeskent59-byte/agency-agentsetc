import csv, io, json, sqlite3, subprocess, sys, tempfile, threading, unittest
from pathlib import Path
from runtime import records, rehearsal
from runtime.pipeline import ROLES, STEPS, Pipeline
from runtime.rehearsal import OPP, advance
from runtime.worker import Rejected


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
        self.assertEqual([t[1] for t in trail if t[0] == "owner"], ["invoice", "release"])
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
            "pdf_lists_every_asset": (pdf, good[pdf].replace(b"AST-020  ", b"AST-019  ")),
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
        for note in ("gate-code 1234", "door_code: 1234", "keypad code 1234", "PIN is 4321", "pwd: example"):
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
        pdf = records.build([self.source], "Pilot: " + "customer " * 20 + "property " * 20)["handoff.pdf"]
        self.assertLessEqual(max(len(l) for l in pdf.split(b"\n") if l.endswith(b"Tj T*")), 92 + len(b"() Tj T*") + 8)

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
        shown = [l[1:-len(b") Tj T*")].replace(b"\\\\", b"\\").replace(b"\\(", b"(").replace(b"\\)", b")")
                 for l in package["handoff.pdf"].split(b"\n") if l.endswith(b") Tj T*")]
        self.assertLessEqual(max(map(len, shown)), 92)
        self.assertEqual("".join(l.decode("cp1252").strip() for l in shown).count("\\u6c34"), 90)
        self.assertTrue(all(records.check([p], package).values()))

    def test_bad_files_refused(self):
        for i, content in enumerate([b"", b"Name\n", b"\xff\xfe", b"Name,Model\nPump\n",
                                     b"Name\n" + b"Pump\n" * 21]):
            p = self.dir / f"bad{i}.csv"
            p.write_bytes(content)
            with self.subTest(i), self.assertRaises(records.BadSource):
                records.build([p], "t")


if __name__ == "__main__":
    unittest.main()
