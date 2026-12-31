"""The customer's PDFs: the handoff (what to confirm, then every asset) and the invoice. Standard library only.

Text is drawn as plain strings inside marked sections (Gap, Asset), so records.check() can read it
back and compare it with the register.
"""
import re
import unicodedata

NAMES = {"tag": "Asset tag", "name": "Equipment", "location": "Location", "manufacturer": "Manufacturer",
         "model": "Model", "serial": "Serial number", "installed": "Installed", "last_service": "Last service",
         "notes": "Notes"}
ORDER = ("name", "tag", "manufacturer", "model", "serial", "location", "installed", "last_service", "notes")
BLANK = "Not supplied"
WITHHELD = "Withheld for security"
ISSUES = {"missing": "Not in your records", "sensitive value withheld": "Left out: looks like a code or password",
          "sensitive column withheld": "Column left out: may hold codes or passwords",
          "column not placed in register; kept in original": "Column not used in the register",
          "placeholder in source; confirm with customer": "Your records don't give a value"}

WIDTH, HEIGHT, MARGIN, BOTTOM = 612, 792, 48, 56
INK, GREY, ACCENT, AMBER, SHADE = ("0.13 0.17 0.22", "0.40 0.45 0.51", "0.05 0.38 0.42", "0.65 0.34 0.02", "0.93 0.96 0.96")
# Helvetica advance widths for characters 32 to 126, in thousandths of the font size.
ADVANCE = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + [
    278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556,
    278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334,
    260, 334, 584]


def shown(text):
    """The text as the PDF font can show it; characters it lacks become escapes. The CSV stays exact."""
    return "".join(c if c.isprintable() else " " for c in text).encode("cp1252", "backslashreplace").decode("cp1252")


def value_text(value, unknown, quarantined):
    return {unknown: BLANK, quarantined: WITHHELD}.get(value, value)


def where(file, row):
    return f"{file} row {row}" if str(row).isdigit() else f"{file}, {row}"


def measure(text, size, bold=False):
    total = 0
    for c in text:
        base = c if " " <= c <= "~" else unicodedata.normalize("NFD", c)[0]
        total += ADVANCE[ord(base) - 32] if " " <= base <= "~" else 1000
        total += 0 if not bold else 120 if c in '"^' else 60  # never less than the bold font's own widths
    return total * size / 1000


def wrap(text, width, size, bold=False):
    lines, line = [], ""
    for word in shown(text).split():
        trial = f"{line} {word}" if line else word
        if measure(trial, size, bold) <= width:
            line = trial
            continue
        if line:
            lines.append(line)
        line = ""
        for c in word:  # a word longer than the line is broken, never clipped
            if measure(line + c, size, bold) > width:
                lines.append(line)
                line = ""
            line += c
    return lines + [line] if line else lines or [""]


def seg(x, text, size=9, color=INK, bold=False):
    return x, text, size, color, bold


def _asset(a, unknown, quarantined):
    """Rows of one asset. Short fields share a row; a long value gets full-width rows of its own."""
    source = f"From {where(a['source_file'], a['source_row'])}"
    head = [seg(MARGIN + 8, a["asset_id"], 10.5, ACCENT, True)]
    lines = wrap(source, 400, 8)
    rows = [(20, head + [seg(WIDTH - MARGIN - 8 - measure(lines[0], 8), lines[0], 8, GREY)], SHADE)]
    rows += [(11, [seg(MARGIN + 100, line, 8, GREY)], None) for line in lines[1:]]
    left = None
    for f in ORDER:
        if f == "notes" and a[f] == unknown:
            continue
        text = value_text(a[f], unknown, quarantined)
        color = INK if text == a[f] else AMBER
        lines = wrap(text, 160, 9, f == "name")
        if len(lines) == 1 and f != "notes":
            if left:
                rows.append((14, left + [seg(312, NAMES[f], 8, GREY), seg(388, lines[0], 9, color, f == "name")], None))
                left = None
            else:
                left = [seg(MARGIN + 8, NAMES[f], 8, GREY), seg(132, lines[0], 9, color, f == "name")]
            continue
        if left:
            rows.append((14, left, None))
            left = None
        lines = wrap(text, 420, 9, f == "name")
        rows.append((14, [seg(MARGIN + 8, NAMES[f], 8, GREY), seg(132, lines[0], 9, color, f == "name")], None))
        rows += [(12, [seg(132, line, 9, color, f == "name")], None) for line in lines[1:]]
    if left:
        rows.append((14, left, None))
    return rows + [(10, [], None)]


def _gap(g):
    issue = ISSUES.get(g["issue"])
    if issue is None:
        same = re.fullmatch(r"duplicate of (AST-\d+); confirm with customer", g["issue"])
        issue = (f"Same as {same[1]}: which is right?" if same
                 else (g["issue"][:1].upper() + g["issue"][1:]).replace("; confirm with customer", ""))
    cells = ((MARGIN + 8, 60, g["asset_id"] or "Whole file", True), (120, 110, NAMES.get(g["field"], g["field"]), False),
             (238, 190, issue, False), (436, 120, g["source"], False))
    columns = [(x, wrap(text, width, 8.5, bold), bold) for x, width, text, bold in cells]
    rows = []
    for i in range(max(len(lines) for _, lines, _ in columns)):
        rows.append((14 if i == 0 else 11, [seg(x, lines[i], 8.5, GREY if x == 436 else INK, bold)
                                            for x, lines, bold in columns if i < len(lines)], None))
    return rows


def _blocks(title, assets, gaps, unknown, quarantined):
    top = [(16, [seg(MARGIN, "EQUIPMENT RECORDS", 8.5, ACCENT, True)], None)]
    top += [(23, [seg(MARGIN, line, 17, INK, True)], None) for line in wrap(title, WIDTH - 2 * MARGIN, 17, True)]
    count = f"{len(assets)} asset{'s' * (len(assets) != 1)}, {len(gaps)} item{'s' * (len(gaps) != 1)} to confirm"
    top += [(18, [seg(MARGIN, count, 11, ACCENT, True)], None),
            (15, [seg(MARGIN, "Compiled only from the records you supplied. We did not inspect, diagnose or certify any "
                              "equipment.", 9, GREY)], None), (14, [], None)]
    yield None, top
    if gaps:
        yield None, [(20, [seg(MARGIN, "Please confirm", 13, INK, True)], None),
                     (18, [seg(x, text, 8, ACCENT, True) for x, text in
                           ((MARGIN + 8, "Asset"), (120, "Detail"), (238, "What we found"), (436, "Where"))], SHADE)]
        for g in gaps:
            yield "Gap", _gap(g)
        yield None, [(18, [], None)]
    yield None, [(22, [seg(MARGIN, "Equipment register", 13, INK, True)], None)]
    for a in assets:
        yield "Asset", _asset(a, unknown, quarantined)


def _draw(s):
    x, text, size, color, bold = s
    raw = text.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return f"{color} rg /F{2 if bold else 1} {size} Tf 1 0 0 1 {x:.1f} ".encode() + b"%b Tm (" + raw + b") Tj\n"


def money(cents):
    return f"-${-cents // 100:,}.{-cents % 100:02d}" if cents < 0 else f"${cents // 100:,}.{cents % 100:02d}"


def invoice(number, seller, contact, customer, attention, description, invoice_date, due_date, price, credit, how_to_pay, fictional):
    """Return the invoice PDF bytes. All amounts are whole US cents."""
    def right(text, size, color=INK, bold=False):
        return seg(WIDTH - MARGIN - 8 - measure(text, size, bold), text, size, color, bold)
    top = [(16, [seg(MARGIN, "INVOICE", 8.5, ACCENT, True)], None)]
    top += [(23, [seg(MARGIN, line, 17, INK, True)], None) for line in wrap(seller, WIDTH - 2 * MARGIN, 17, True)]
    top += [(13, [seg(MARGIN, line, 9, GREY)], None) for line in wrap(contact, WIDTH - 2 * MARGIN, 9)]
    if fictional:
        top.append((24, [seg(MARGIN, "FICTIONAL SAMPLE: DO NOT PAY", 11, AMBER, True)], None))
    top.append((16, [], None))
    for label, value in (("Invoice number", number), ("Invoice date", invoice_date), ("Payment due", due_date),
                         ("Bill to", customer), ("Attention", attention)):
        lines = wrap(value, 400, 9.5)
        top.append((15, [seg(MARGIN, label, 8.5, GREY), seg(140, lines[0], 9.5)], None))
        top += [(12, [seg(140, line, 9.5)], None) for line in lines[1:]]
    lines = wrap(description, 380, 9.5)
    rows = [(18, [], None), (18, [seg(MARGIN + 8, "Description", 8, ACCENT, True), right("Amount (USD)", 8, ACCENT, True)], SHADE),
            (17, [seg(MARGIN + 8, lines[0], 9.5), right(money(price), 9.5)], None)]
    rows += [(12, [seg(MARGIN + 8, line, 9.5)], None) for line in lines[1:]]
    if credit:
        rows.append((17, [seg(MARGIN + 8, "Already paid", 9.5), right(money(-credit), 9.5)], None))
    rows += [(8, [], None), (24, [seg(MARGIN + 8, "Total due", 11, INK, True), right(money(price - credit), 11, INK, True)], SHADE),
             (18, [], None), (18, [seg(MARGIN, "How to pay", 11, INK, True)], None)]
    rows += [(13, [seg(MARGIN, line, 9.5)], None) for line in wrap(how_to_pay, WIDTH - 2 * MARGIN, 9.5)]
    return _compose([(None, top), (None, rows)], f"Invoice {number}")


def render(title, assets, gaps, unknown, quarantined):
    """Return the handoff PDF bytes. assets and gaps are the rows that also go into the two CSV files."""
    return _compose(list(_blocks(title, assets, gaps, unknown, quarantined)), title)


def _compose(blocks, footer):
    pages, y, room = [bytearray()], HEIGHT - 60, HEIGHT - 60 - BOTTOM
    for n, (tag, rows) in enumerate(blocks):
        need = sum(r[0] for r in rows)
        if tag is None and n + 1 < len(blocks):  # a heading stays with what follows it
            need += min(sum(r[0] for r in blocks[n + 1][1]), 120)
        if y - need < BOTTOM and need <= room:
            pages.append(bytearray())
            y = HEIGHT - 60
        if tag:
            pages[-1] += f"/{tag} BMC\n".encode()
        for height, segs, fill in rows:
            if y - height < BOTTOM:
                if tag:
                    pages[-1] += b"EMC\n"
                pages.append(bytearray())
                y = HEIGHT - 60
                if tag:
                    pages[-1] += f"/{tag}More BMC\n".encode()
            y -= height
            if fill:
                pages[-1] += f"{fill} rg {MARGIN} {y:.1f} {WIDTH - 2 * MARGIN} {height - 2} re f\n".encode()
            if segs:
                pages[-1] += b"BT\n" + b"".join(_draw(s).replace(b"%b", f"{y + 5:.1f}".encode(), 1) for s in segs) + b"ET\n"
        if tag:
            pages[-1] += b"EMC\n"
    short = wrap(footer, 400, 8)[0]
    for i, page in enumerate(pages, 1):
        number = f"Page {i} of {len(pages)}"
        foot = b"".join(_draw(s).replace(b"%b", b"32", 1) for s in
                        (seg(MARGIN, short, 8, GREY), seg(WIDTH - MARGIN - measure(number, 8), number, 8, GREY)))
        page += b"/Artifact BMC\nBT\n" + foot + b"ET\nEMC\n"
    return _file(pages)


def _file(pages):
    kids = " ".join(f"{5 + 2 * i} 0 R" for i in range(len(pages)))
    font = "<< /Type /Font /Subtype /Type1 /BaseFont /{} /Encoding /WinAnsiEncoding >>"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
               font.format("Helvetica").encode(), font.format("Helvetica-Bold").encode()]
    for i, body in enumerate(pages):
        objects += [(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {WIDTH} {HEIGHT}] "
                     f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {6 + 2 * i} 0 R >>").encode(),
                    f"<< /Length {len(body)} >>\nstream\n".encode() + bytes(body) + b"endstream"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    return bytes(out)
