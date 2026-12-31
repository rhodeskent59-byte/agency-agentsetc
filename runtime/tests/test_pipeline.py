import csv, io, json, sqlite3, subprocess, sys, tempfile, threading, unittest, zipfile
from pathlib import Path
from runtime import records, rehearsal, spreadsheet
from runtime.pipeline import ROLES, STEPS, Pipeline
from runtime.rehearsal import OPP, OWNER, advance
from runtime.worker import Rejected

REAL_SCRYPT_N = Pipeline.SCRYPT_N


def setUpModule():
    Pipeline.SCRYPT_N = 2  # keeps the suite fast; the real cost is checked below


def tearDownModule():
    Pipeline.SCRYPT_N = REAL_SCRYPT_N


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
        self.assertEqual(actors, {spec[0] for spec in STEPS.values()} | {"ai-manager", "owner"})
        self.assertTrue(self.q.verify_ledger())

    def test_handoff_names_owner_objective_and_evidence(self):
        handoff = self.run_step("qualify")["handoff"]
        self.assertEqual((handoff["role"], handoff["step"]), ("offer-builder", "offer"))
        self.assertTrue(handoff["owner_approval_required"])
        self.assertEqual(set(handoff["evidence"]), {"qualify"})

    def test_wrong_role_wrong_order_and_extra_fields_refused(self):
        self.refuse("belongs to lead-scorer", self.q.run, OPP, "qualify", "closer", self.data["qualify"])
        self.refuse("Next step is qualify", self.run_step, "offer")
        self.refuse("accepts only", lambda: self.run_step("qualify", send_email=True))

    def test_every_dependency_is_really_earlier(self):
        for kind, spec in STEPS.items():
            self.assertIn(spec[1], ROLES[spec[0]]["capabilities"])
            for need in spec[2]:
                self.assertLess(list(STEPS).index(need), list(STEPS).index(kind))

    def test_capabilities_need_owner_grant_and_external_ones_do_not_exist(self):
        self.q.grant("lead-scorer", "lead.qualify", OWNER, False)
        self.assertEqual(self.q.route(OPP)["status"], "blocked")
        self.refuse("not granted", self.run_step, "qualify")
        self.refuse("no such capability", self.q.grant, "closer", "email.send", OWNER)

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
        self.refuse("Fictional", self.q.run, "real-1", "qualify", "lead-scorer", self.data["qualify"])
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
        self.refuse("exactly", self.q.decide, OPP, "offer", "0" * 64, True, OWNER)
        self.q.decide(OPP, "offer", first["digest"], False, OWNER)
        second = self.run_step("offer")
        self.refuse("exactly", self.q.decide, OPP, "offer", first["digest"], True, OWNER)
        receipt = self.q.decide(OPP, "offer", second["digest"], True, OWNER)
        self.assertEqual((receipt["decision"], receipt["external_action_performed"]), ("APPROVED", False))
        self.refuse("exactly", self.q.decide, OPP, "offer", second["digest"], True, OWNER)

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
        self.refuse("changed after", self.q.decide, OPP, "release", r["digest"], True, OWNER)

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
        self.refuse("only CSV and Excel", lambda: self.run_step("intake", files=[str(photo)]))
        self.refuse("missing", lambda: self.run_step("intake", files=[str(self.dir / "no.csv")]))

    # Owner identity

    def test_agents_cannot_approve_grant_or_replace_the_owner(self):
        self.run_step("qualify")
        r = self.run_step("offer")
        for wrong in ("", None, "guess guess guess"):
            self.refuse("passphrase", self.q.decide, OPP, "offer", r["digest"], True, wrong)
            self.refuse("passphrase", self.q.grant, "closer", "acceptance.record", wrong)
        self.refuse("already set", self.q.set_owner, "another passphrase")
        self.assertEqual(self.q.route(OPP)["status"], "awaiting_owner")
        self.assertNotIn(OWNER.encode(), self.q.path.read_bytes())

    def test_real_passphrase_cost(self):
        self.assertGreaterEqual(REAL_SCRYPT_N, 2**14)

    def test_no_owner_means_no_approval(self):
        q = Pipeline(self.dir / "new.sqlite")
        self.refuse("not set", q.grant, "lead-scorer", "lead.qualify", "anything at all")
        self.refuse("at least 10", q.set_owner, "short")

    def test_offer_and_invoice_text_state_the_approved_terms(self):
        advance(self.q, self.data, until="payment")
        with self.q.tx(False) as c:
            offer, invoice = (self.q.output(c, OPP, k)["message"] for k in ("offer", "invoice"))
        for part in ("$99.00", "up to 20 assets", "Oak Demo Building A", "one correction pass", "site inspection"):
            self.assertIn(part, offer)
        self.assertIn("Amount: $99.00", invoice)

    def test_excel_job_keeps_original_and_completes(self):
        book = self.dir / "records.xlsx"
        book.write_bytes(workbook([["Name", "Serial"], ["Pump", "S1"], ["Fan", "S2"]]))
        self.data["intake"]["files"] = [str(book)]
        advance(self.q, self.data)
        kept = self.q.files / OPP / "intake-1"
        self.assertEqual((kept / "records.xlsx").read_bytes(), book.read_bytes())
        self.assertIn(b"AST-002,records.xlsx.csv,3,", (self.folder() / "register.csv").read_bytes())

    def test_handoffs_carry_approved_text_and_package(self):
        advance(self.q, self.data, until="acceptance")
        self.assertIn("$99.00", self.q.route(OPP)["approved_materials"]["text"])
        advance(self.q, self.data, until="payment")
        self.assertIn("INV-", self.q.route(OPP)["approved_materials"]["text"])
        advance(self.q, self.data, until="release")
        self.assertNotIn("approved_materials", self.run_step("release")["handoff"])
        advance(self.q, self.data, until="delivery")
        found = self.q.route(OPP)["approved_materials"]
        self.assertEqual(found["recipient"], "fictional manager")
        self.assertTrue(all(Path(f).is_file() for f in found["files"]))

    def test_step_result_shows_when_it_is_stale(self):
        advance(self.q, self.data, until="acceptance")
        self.assertTrue(self.q.show(OPP, "offer")["current"])
        self.q.correct(OPP, "Buyer changed the count")
        self.assertFalse(self.q.show(OPP, "offer")["current"])

    def test_backup_restores_a_job_midway(self):
        advance(self.q, self.data, until="qa")
        self.q.backup(self.dir / "copy")
        with self.assertRaises(FileExistsError):
            self.q.backup(self.dir / "copy")
        restored = Pipeline(self.dir / "copy" / "p.sqlite")
        advance(restored, self.data)
        self.assertEqual(restored.route(OPP)["status"], "complete")
        self.assertTrue(restored.verify_ledger())
        self.assertEqual(self.q.route(OPP)["step"], "qa")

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
        r = cli("run", OPP, "qualify", "lead-scorer", "--data", "-", stdin=json.dumps(self.data["qualify"]))
        self.assertEqual(json.loads(r.stdout)["state"], "done", r.stderr)
        self.assertEqual(json.loads(cli("worklist").stdout)[0]["step"], "offer")
        self.assertEqual(cli("run", OPP, "offer", "closer").returncode, 2)
        self.assertEqual(cli("verify").returncode, 0)


def workbook(rows, styles="", cells=None, sheets=None, extra="", book_extra=""):
    """A tiny .xlsx. cells overrides raw cell XML for the first sheet."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    def sheet(rows):
        return "".join(f'<row r="{r}">' + "".join(
            f'<c r="{chr(65 + c)}{r}" t="inlineStr"><is><t>{v}</t></is></c>' for c, v in enumerate(row)) + "</row>"
            for r, row in enumerate(rows, 1))
    bodies = [cells or sheet(rows)] + [sheet(s) for s in sheets or []]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="{rel}">{book_extra}<sheets>' + "".join(
            f'<sheet name="S{i}" sheetId="{i}" r:id="r{i}"/>' for i in range(len(bodies))) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", "<Relationships>" + "".join(
            f'<Relationship Id="r{i}" Target="worksheets/s{i}.xml"/>' for i in range(len(bodies))) + "</Relationships>")
        z.writestr("xl/styles.xml", f'<styleSheet {ns}>{styles}</styleSheet>')
        for i, body in enumerate(bodies):
            z.writestr(f"xl/worksheets/s{i}.xml", f"<worksheet {ns}><sheetData>{body}</sheetData>{extra}</worksheet>")
    return out.getvalue()


class SpreadsheetTests(unittest.TestCase):
    STYLES = ('<numFmts><numFmt numFmtId="164" formatCode="00000"/><numFmt numFmtId="165" formatCode="yyyy\\-mm\\-dd"/>'
              '<numFmt numFmtId="166" formatCode="0.0%"/></numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/>'
              '<xf numFmtId="164"/><xf numFmtId="165"/><xf numFmtId="166"/></cellXfs>')

    def convert(self, cells, **kw):
        return spreadsheet.to_csv(workbook([], self.STYLES, f'<row r="1">{cells}</row>', **kw)).decode().strip()

    def test_dates_and_padded_numbers_keep_their_displayed_meaning(self):
        self.assertEqual(self.convert('<c r="A1" s="1"><v>43831</v></c><c r="B1" s="2"><v>123</v></c>'
                                      '<c r="C1" s="3"><v>43831</v></c><c r="E1"><v>12.5</v></c>'),
                         "2020-01-01,00123,2020-01-01,,12.5")

    def test_values_that_could_change_are_refused(self):
        for cells, why in [('<c r="A1" s="4"><v>0.5</v></c>', "number format"),
                           ('<c r="A1"><v>1.2345678901234567E+17</v></c>', "long number"),
                           ('<c r="A1"><f>B1</f></c>', "formula"), ('<c r="A1" t="e"><v>#REF!</v></c>', "error"),
                           ('<c r="A1" t="s"><v>9</v></c>', "damaged")]:
            with self.subTest(why), self.assertRaisesRegex(spreadsheet.Unsupported, why):
                self.convert(cells)

    def test_hidden_sheet_with_data_is_refused(self):
        source, out = zipfile.ZipFile(io.BytesIO(workbook([["Name"], ["Pump"]]))), io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for name in source.namelist():
                z.writestr(name, source.read(name).replace(b'sheetId="0"', b'sheetId="0" state="hidden"'))
        with self.assertRaisesRegex(spreadsheet.Unsupported, "hidden sheet"):
            spreadsheet.to_csv(out.getvalue())

    def test_dates_shown_without_a_day_or_year_are_refused(self):
        for style in (16, 17):
            styles = f'<cellXfs><xf numFmtId="{style}"/></cellXfs>'
            with self.assertRaisesRegex(spreadsheet.Unsupported, "number format"):
                spreadsheet.to_csv(workbook([], styles, '<row r="1"><c r="A1"><v>43894</v></c></row>'))

    def test_ambiguous_or_hostile_workbooks_refused(self):
        one = [["Name"], ["Pump"]]
        hidden = '<row r="1" hidden="1"><c r="A1"><v>1</v></c></row>'
        for data, why in [(workbook(one, sheets=[one]), "exactly one"), (workbook([]), "exactly one"),
                          (workbook(one, extra='<mergeCells/>'), "merged"), (workbook([], cells=hidden), "hidden"),
                          (workbook(one, book_extra='<workbookPr date1904="1"/>'), "1904"),
                          (workbook(one, cells="<!DOCTYPE x>"), "unexpected XML"), (b"not a zip", "damaged")]:
            with self.subTest(why), self.assertRaisesRegex(spreadsheet.Unsupported, why):
                spreadsheet.to_csv(data)

    def test_row_numbers_survive_blank_rows(self):
        cells = '<row r="1"><c r="A1"><v>1</v></c></row><row r="4"><c r="B4"><v>2</v></c></row>'
        self.assertEqual(spreadsheet.to_csv(workbook([], cells=cells)), b"1,\r\n,\r\n,\r\n,2\r\n")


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

    def test_bad_files_refused(self):
        for i, content in enumerate([b"", b"Name\n", b"\xff\xfe", b"Name,Model\nPump\n",
                                     b"Name\n" + b"Pump\n" * 21]):
            p = self.dir / f"bad{i}.csv"
            p.write_bytes(content)
            with self.subTest(i), self.assertRaises(records.BadSource):
                records.build([p], "t")


if __name__ == "__main__":
    unittest.main()
