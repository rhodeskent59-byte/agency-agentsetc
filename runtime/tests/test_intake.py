"""Excel and PDF intake. Every sample is fictional and generated here; no customer file is stored."""
import csv, io, tempfile, unittest, zipfile
from datetime import date, datetime
from pathlib import Path
from openpyxl import Workbook
from runtime import records, rehearsal
from runtime.rehearsal import OPP, advance
from runtime.worker import Rejected

HEAD = ["Asset Tag", "Equipment", "Location", "Make", "Model No", "Serial Number", "Install Date", "Last Service", "Notes"]
PUMP = ["T-01", "Pump 1", "Roof", "Fictional Make", "M1", "SN-0001", "2020-01-02", "2026-06-01", "ok"]
FAN = ["T-02", "Fan 2", "Room 2", "Fictional Make", "M2", "SN-0002", "2020-01-03", "2026-06-02", "ok"]


def workbook(path, rows=(HEAD, PUMP), edit=None):
    wb = Workbook()
    wb.active.title = "Equipment"
    for row in rows:
        wb.active.append(row)
    if edit:
        edit(wb, wb.active)
    wb.save(path)
    return path


def patch(path, part, old, new):
    """Rewrite one XML part, for contents openpyxl cannot produce, such as saved formula results."""
    with zipfile.ZipFile(path) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    assert old in parts[part], part
    parts[part] = parts[part].replace(old, new)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)


def text(x, y, value):
    raw = value.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"BT /F1 6 Tf %g %g Td (%s) Tj ET\n" % (x, y, raw)


def grid(rows, top=740, ruled=True, merged=(), left=20, width=63, height=20):
    """A table with ruled cells. merged lists (row, column) cells joined to the cell above."""
    out = b"0.5 w\n"
    columns = len(rows[0])
    for r, row in enumerate(rows + [None]):
        y = top - r * height
        for c in range(columns):
            if ruled and (r, c) not in merged:
                out += b"%g %g m %g %g l S\n" % (left + c * width, y, left + (c + 1) * width, y)
            if row and row[c]:
                for i, line in enumerate(row[c].split("\n")):
                    out += text(left + c * width + 2, y - 8 - 8 * i, line)
    for c in range(columns + 1) if ruled else ():
        out += b"%g %g m %g %g l S\n" % (left + c * width, top, left + c * width, top - len(rows) * height)
    return out


def pdf(path, *pages):
    kids = b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages)))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(pages)),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
               # A font with no character map: glyphs can be drawn but not read.
               b"<< /Type /Font /Subtype /Type0 /BaseFont /Fiction /Encoding /Identity-H /DescendantFonts "
               b"[<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Fiction /DW 500 "
               b"/FontDescriptor << /Type /FontDescriptor /FontName /Fiction /Flags 4 /FontBBox [0 0 500 700] "
               b"/ItalicAngle 0 /Ascent 700 /Descent 0 /CapHeight 700 /StemV 80 >> "
               b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>] >>"]
    for i, body in enumerate(pages):
        objects += [b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font "
                    b"<< /F1 3 0 R /F2 4 0 R >> >> /Contents %d 0 R >>" % (6 + 2 * i),
                    b"<< /Length %d >>\nstream\n%s\nendstream" % (len(body), body)]
    out, offsets = b"%PDF-1.4\n", []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, obj)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    path.write_bytes(out)
    return path


class IntakeCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)

    def build(self, *paths):
        """Build the package, prove QA passes on it, and return (register rows, gap rows)."""
        package = records.build(list(paths), "t")
        checks = records.check(list(paths), package)
        self.assertEqual([k for k, ok in checks.items() if not ok], [])
        self.package = package
        return tuple(list(csv.DictReader(io.StringIO(package[n].decode(), newline="")))
                     for n in ("register.csv", "missing-information.csv"))

    def issue(self, gaps, asset, field):
        found = [g["issue"] for g in gaps if (g["asset_id"], g["field"]) == (asset, field)]
        self.assertEqual(len(found), 1, gaps)
        return found[0]

    def assertRow(self, row, values):
        self.assertEqual([row[f] for f in records.FIELDS], values)


class ExcelTests(IntakeCase):
    def test_rows_reach_the_register_with_sheet_and_row(self):
        reg, gaps = self.build(workbook(self.dir / "a.xlsx", (HEAD, PUMP, FAN)))
        self.assertRow(reg[0], PUMP)
        self.assertRow(reg[1], FAN)
        self.assertEqual((reg[1]["source_file"], reg[1]["source_row"]), ("a.xlsx", "Equipment!3"))
        self.assertEqual(gaps, [])

    def test_numbers_and_dates_are_written_as_the_customer_sees_them(self):
        def edit(wb, ws):
            for ref, value, fmt in [("E2", 450, "General"), ("F2", 123, "00000"), ("C2", 2.5, "General"),
                                    ("G2", datetime(2020, 1, 2), "dd/mm/yyyy"), ("H2", date(2026, 6, 1), "mmm yyyy")]:
                ws[ref] = value
                ws[ref].number_format = fmt
        reg, gaps = self.build(workbook(self.dir / "a.xlsx", edit=edit))
        self.assertRow(reg[0], ["T-01", "Pump 1", "2.5", "Fictional Make", "450", "00123", "2020-01-02", "2026-06", "ok"])
        self.assertEqual(gaps, [])

    def test_formatted_numbers_match_the_screen_or_are_unreadable(self):
        for value, fmt, expected in [(12, "0.00", "12.00"), (12.5, "0.00", "12.50"), (12.345, "0.00", None),
                                     (5.4, "0", None), (1234, "#,##0", "1,234"), (-5, "0;(0)", None),
                                     (0, '0;-0;"none"', None), (0, "#,###", None), (12.345, "General", "12.345"),
                                     (5, "#,##0_);(#,##0)", "5"), (0, '_(* #,##0_);_(* \\(#,##0\\);_(* "-"_);_(@_)', None)]:
            def edit(wb, ws):
                ws["E2"] = value
                ws["E2"].number_format = fmt
            with self.subTest(value=value, fmt=fmt):
                reg, gaps = self.build(workbook(self.dir / "a.xlsx", edit=edit))
                self.assertEqual(reg[0]["model"], expected or records.UNKNOWN)
                self.assertEqual(len(gaps), 0 if expected else 1)

    def test_1904_dates(self):
        def edit(wb, ws):
            wb.epoch = datetime(1904, 1, 1)
            ws["G2"] = date(2020, 1, 2)
        reg, _ = self.build(workbook(self.dir / "a.xlsx", edit=edit))
        self.assertEqual(reg[0]["installed"], "2020-01-02")

    def test_unreadable_cells_are_unknown_and_listed(self):
        def edit(wb, ws):
            ws["B2"] = "=A2"                      # never calculated: no saved result
            ws["D2"] = "#REF!"; ws["D2"].data_type = "e"
            ws["E2"] = 7; ws["E2"].number_format = '"M-"000'  # shown as M-007, stored as 7
            ws["F2"] = 1234567890123456789        # Excel keeps only 15 digits
            ws["G2"] = date(2020, 1, 2); ws["G2"].number_format = "d-mmm"  # year not shown
            ws["H2"] = -7; ws["H2"].number_format = "yyyy-mm-dd"  # Excel can't show this date
            ws["I2"] = "#N/A"; ws["I2"].data_type = "e"
        reg, gaps = self.build(workbook(self.dir / "a.xlsx", edit=edit))
        for f in ("name", "manufacturer", "model", "serial", "installed", "last_service", "notes"):
            with self.subTest(f):
                self.assertEqual(reg[0][f], records.UNKNOWN)
                self.assertTrue(self.issue(gaps, "AST-001", f).startswith("unreadable"))
        self.assertEqual(reg[0]["tag"], "T-01")

    def test_saved_formula_result_is_used(self):
        p = workbook(self.dir / "a.xlsx", edit=lambda wb, ws: ws.__setitem__("E2", '="M"&1'))
        with zipfile.ZipFile(p) as z:
            sheet = z.read("xl/worksheets/sheet1.xml")
        cell = sheet[sheet.index(b'<c r="E2"'):]
        cell = cell[:cell.index(b"</c>") + 4]
        patch(p, "xl/worksheets/sheet1.xml", cell, b'<c r="E2" t="str"><f>"M"&amp;1</f><v>M1</v></c>')
        self.assertEqual(self.build(p)[0][0]["model"], "M1")

    def test_merged_cells_are_not_copied_down(self):
        p = workbook(self.dir / "a.xlsx", (HEAD, PUMP, FAN), lambda wb, ws: ws.merge_cells("C2:C3"))
        reg, gaps = self.build(p)
        self.assertEqual([r["location"] for r in reg], ["Roof", records.UNKNOWN])
        self.assertIn("merged", self.issue(gaps, "AST-002", "location"))

    def test_title_rows_blank_rows_and_unnamed_columns(self):
        p = workbook(self.dir / "a.xlsx", (["Oak Demo list"], [], HEAD, PUMP + ["stray"], [], FAN))
        reg, gaps = self.build(p)
        self.assertEqual([r["source_row"] for r in reg], ["Equipment!4", "Equipment!6"])
        self.assertEqual({(g["field"], g["source"]) for g in gaps},
                         {("rows above table", "a.xlsx, Equipment"), ("(no heading, column J)", "a.xlsx, Equipment")})

    def test_every_sheet_is_read_or_listed(self):
        def edit(wb, ws):
            for name, rows in [("Annex", (HEAD, FAN)), ("Read me", (["Call us with questions"],)), ("Old", (HEAD, FAN))]:
                s = wb.create_sheet(name)
                for row in rows: s.append(row)
            wb["Old"].sheet_state = "hidden"
        reg, gaps = self.build(workbook(self.dir / "a.xlsx", edit=edit))
        self.assertEqual([r["source_row"] for r in reg], ["Equipment!2", "Annex!2"])
        skipped = {g["source"]: g["issue"] for g in gaps if g["field"] == "sheet"}
        self.assertEqual(set(skipped), {"a.xlsx, Read me", "a.xlsx, Old"})
        self.assertIn("hidden", skipped["a.xlsx, Old"])

    def test_sensitive_column_and_value_withheld(self):
        p = workbook(self.dir / "a.xlsx", (HEAD + ["Gate Code"], PUMP[:-1] + ["door code 0000", 4321]))
        self.build(p)
        for secret in (b"door code", b"4321"):
            self.assertNotIn(secret, b"".join(self.package.values()))

    def test_unusable_workbooks_refused(self):
        bomb, notes = self.dir / "bomb.xlsx", workbook(self.dir / "n.xlsx", (["Nothing here"],))
        junk = self.dir / "junk.xlsx"
        junk.write_bytes(b"PK\x03\x04 not a workbook")
        with zipfile.ZipFile(workbook(bomb), "a", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/media/fill.bin", b"0" * 60_000_000)
        entity = workbook(self.dir / "entity.xlsx")
        patch(entity, "xl/workbook.xml", b"<workbook", b'<!DOCTYPE x [<!ENTITY a "b">]><workbook')
        for p in (bomb, notes, junk, entity):
            with self.subTest(p.name), self.assertRaises(records.BadSource):
                records.build([p], "t")


class PdfTests(IntakeCase):
    def test_ruled_table_reaches_the_register_with_page_and_row(self):
        reg, gaps = self.build(pdf(self.dir / "a.pdf", grid([HEAD, PUMP, FAN])))
        self.assertRow(reg[0], PUMP)
        self.assertRow(reg[1], FAN)
        self.assertEqual((reg[1]["source_file"], reg[1]["source_row"]), ("a.pdf", "page 1 table 1 row 3"))
        self.assertEqual(gaps, [])

    def test_table_continues_on_the_next_page_with_or_without_headings(self):
        for name, second in (("repeat", [HEAD, FAN]), ("bare", [FAN])):
            with self.subTest(name):
                reg, _ = self.build(pdf(self.dir / f"{name}.pdf", grid([HEAD, PUMP]), grid(second)))
                self.assertRow(reg[1], FAN)
                self.assertEqual(len(reg), 2)

    def test_table_without_known_headings_is_listed_not_guessed(self):
        reg, gaps = self.build(pdf(self.dir / "a.pdf", grid([HEAD, PUMP]), grid([["7", "8", "9"]])))
        self.assertEqual(len(reg), 1)
        self.assertEqual([(g["field"], g["source"]) for g in gaps], [("table", "a.pdf, page 2 table 1")])

    def test_unreadable_pages_and_stray_text_are_listed(self):
        p = pdf(self.dir / "a.pdf", grid([HEAD, PUMP]) + text(20, 770, "Oak Demo"),
                grid([HEAD, FAN], ruled=False), b"")
        reg, gaps = self.build(p)
        self.assertEqual(len(reg), 1)
        self.assertEqual({(g["field"], g["source"]) for g in gaps},
                         {("outside table", "a.pdf, page 1"), ("page", "a.pdf, page 2"), ("page", "a.pdf, page 3")})

    def test_blank_merged_and_undecodable_cells(self):
        fan = FAN[:5] + ["", "2020-01-03", "", "ok"]
        fan[2] = ""
        glyphs = b"BT /F2 6 Tf %g %g Td <00410042> Tj ET\n" % (20 + 7 * 63 + 2, 740 - 48)
        reg, gaps = self.build(pdf(self.dir / "a.pdf", grid([HEAD, PUMP, fan], merged={(2, 2)}) + glyphs))
        for f, word in (("serial", "missing"), ("location", "merged"), ("last_service", "unreadable")):
            with self.subTest(f):
                self.assertEqual(reg[1][f], records.UNKNOWN)
                self.assertIn(word, self.issue(gaps, "AST-002", f))
        self.assertEqual(reg[0]["location"], "Roof")

    def test_text_running_over_a_cell_border_is_unreadable(self):
        row = PUMP[:3] + ["Fictional Make With A Long Name", "", *PUMP[5:]]
        reg, gaps = self.build(pdf(self.dir / "a.pdf", grid([HEAD, row])))
        for f in ("manufacturer", "model"):
            self.assertEqual(reg[0][f], records.UNKNOWN)
            self.assertIn("border", self.issue(gaps, "AST-001", f))

    def test_wrapped_words_join_but_wrapped_identifiers_are_unreadable(self):
        row = [PUMP[0], "Pump\nroof", *PUMP[2:5], "SN-\n0001", *PUMP[6:]]
        reg, gaps = self.build(pdf(self.dir / "a.pdf", grid([HEAD, row])))
        self.assertEqual((reg[0]["name"], reg[0]["serial"]), ("Pump roof", records.UNKNOWN))
        self.assertIn("wraps", self.issue(gaps, "AST-001", "serial"))

    def test_unusable_pdfs_refused(self):
        junk = self.dir / "junk.pdf"
        junk.write_bytes(b"%PDF-1.4 not really")
        scan = pdf(self.dir / "scan.pdf", b"0 0 612 792 re f")
        for p in (junk, scan):
            with self.subTest(p.name), self.assertRaises(records.BadSource):
                records.build([p], "t")
        reg, gaps = self.build(workbook(self.dir / "a.xlsx"), scan)
        self.assertEqual((len(reg), gaps[0]["source"]), (1, "scan.pdf, page 1"))


class ReviewTests(IntakeCase):
    """QA re-reads the original itself, so a mistake in the package is caught for each file type."""

    def test_review_catches_changed_missing_and_unlisted_values(self):
        bad = [*FAN[:5], "", *FAN[6:]]
        sources = (workbook(self.dir / "a.xlsx", (HEAD + ["Warranty"], PUMP + ["none"], bad)),
                   pdf(self.dir / "a.pdf", grid([HEAD, PUMP, bad]) + text(20, 770, "Oak Demo")))
        for p in sources:
            self.build(p)
            good, reg, gap = self.package, "register.csv", "missing-information.csv"
            listed = b"Warranty" if p.suffix == ".xlsx" else b"outside table"
            for name, file, old, new in [
                    ("values_match_originals", reg, b"SN-0001", b"SN-0010"),
                    ("values_match_originals", reg, b"SN-0001", b"UNKNOWN"),
                    ("values_match_originals", reg, b"UNKNOWN", b"SN-0002"),
                    ("unknowns_listed", gap, b"AST-002,serial", b"AST-002,model"),
                    ("one_register_row_per_source_row", reg, b"3,T-02", b"9,T-02"),
                    ("all_columns_accounted_for", gap, listed, b"Other")]:
                with self.subTest(file=p.suffix, check=name, new=new):
                    data = good[file].replace(old, new)
                    self.assertNotEqual(data, good[file])
                    self.assertFalse(records.check([p], {**good, file: data})[name])

    def test_review_does_not_use_the_register_readers(self):
        from runtime import intake
        for p in (workbook(self.dir / "a.xlsx"), pdf(self.dir / "a.pdf", grid([HEAD, PUMP]))):
            self.build(p)
            real, intake.read = intake.read, None
            try:
                self.assertTrue(all(records.check([p], self.package).values()))
            finally:
                intake.read = real

    def test_review_that_cannot_read_the_original_fails(self):
        p = workbook(self.dir / "a.xlsx")
        self.build(p)
        p.write_bytes(p.read_bytes()[:200])
        self.assertFalse(all(records.check([p], self.package).values()))


class PipelineIntakeTests(IntakeCase):
    def job(self, *files):
        q, data = rehearsal.start(self.dir / f"{files[0].stem}.sqlite")
        data["intake"]["files"] = [str(f) for f in files]
        return q, data

    def test_whole_job_runs_from_each_file_type(self):
        for p in (workbook(self.dir / "excel.xlsx", (HEAD, PUMP, FAN)),
                  pdf(self.dir / "paper.PDF", grid([HEAD, PUMP, FAN]))):
            with self.subTest(p.name):
                q, data = self.job(p)
                advance(q, data)
                self.assertEqual(q.route(OPP)["status"], "complete")

    def test_mixed_types_in_one_job(self):
        q, data = self.job(workbook(self.dir / "a.xlsx"), pdf(self.dir / "b.pdf", grid([HEAD, FAN])),
                           rehearsal.fixture(self.dir / "c.csv", 3))
        advance(q, data, until="invoice")
        rows = (q.files / OPP / "register-1" / "register.csv").read_text().splitlines()
        self.assertEqual(len(rows), 1 + 5)

    def test_contents_must_match_the_file_type(self):
        q, data = self.job(self.dir / "x.xlsx")
        advance(q, data, until="intake")
        for name, content, message in [("x.xlsx", b"\xd0\xcf\x11\xe0 locked", "password"), ("x.pdf", b"PK", "only CSV"),
                                       ("x.xls", b"\xd0\xcf\x11\xe0", "xlsx"), ("x.docx", b"PK\x03\x04", "only CSV")]:
            (self.dir / name).write_bytes(content)
            with self.subTest(name), self.assertRaisesRegex(Rejected, message):
                q.run(OPP, "intake", "project-planner", {**data["intake"], "files": [str(self.dir / name)]})


if __name__ == "__main__":
    unittest.main()
