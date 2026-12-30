"""QA's own reading of Excel and PDF originals.

It follows the same rules as intake.py but shares no reading code or parsing library with it:
Excel is read straight from its XML, and PDF tables are rebuilt from the page's drawn lines with
PDFium. A reading mistake on one side therefore shows up as a difference, not as agreement.
read() returns ({(line): (headings, cells)}, {where: headings}, [(where, item)]).
"""
from datetime import datetime, timedelta
import re
import xml.etree.ElementTree as ET
import zipfile

from runtime.columns import ALIASES, EXACT, Unreadable

KNOWN = {name: field for field, names in ALIASES.items() for name in names}
MERGED = "merged with another cell in the original"


def read(path):
    rows, columns, skipped = {}, {}, []
    previous = None
    for where, item, prefix, grid, namer, edges in (_pdf if path.suffix.lower() == ".pdf" else _excel)(path):
        if item:
            skipped.append((where, item))
        if grid is None:
            continue
        lines = [(n, cells) for n, cells in grid if any(_solid(c) for c in cells)]
        carry = previous if edges and prefix.endswith("table 1 row ") else None
        carry = carry if carry and carry[0] == edges[0] - 1 and len(carry[1]) == len(edges[1]) and all(
            abs(a - b) < 3 for a, b in zip(carry[1], edges[1])) else None
        previous = None
        counts = [len({KNOWN[k] for k in map(_key, cells) if k in KNOWN}) for _, cells in lines[:20]]
        head = next((i for i, n in enumerate(counts) if n >= 2), None)
        if head is None and not carry and counts and counts[0]:
            head = 0
        if head is None and not carry:
            skipped.append((where, "table" if edges else "sheet"))
            continue
        if head:
            skipped.append((where, "rows above table"))
        titles = carry[2] if head is None else lines[head][1]
        body = lines if head is None else lines[head + 1:]
        if edges:
            titles = [t if isinstance(t, Unreadable) else " ".join(t.split()) for t in titles]
            previous = (edges[0], edges[1], titles)
            body = [(n, [_flow(t, c) for t, c in zip(titles, cells)]) for n, cells in body]
        used = [i for i in range(len(titles)) if (isinstance(titles[i], str) and titles[i].strip())
                or any(_solid(cells[i]) for _, cells in body)]
        names = [titles[i] if isinstance(titles[i], str) and titles[i].strip()
                 else f"(no heading, column {namer(i)})" for i in used]
        columns[where] = names
        for n, cells in body:
            rows[f"{prefix}{n}"] = (names, [cells[i] for i in used])
    return rows, columns, skipped


def _key(cell):
    return re.sub(r"[\s_.]+", " ", cell).strip().lower() if isinstance(cell, str) else ""


def _solid(cell):
    return bool(cell.strip()) if isinstance(cell, str) else not cell.merged


def _flow(title, cell):
    if isinstance(cell, Unreadable):
        return cell
    if len(cell.strip().splitlines()) > 1 and KNOWN.get(_key(title)) in EXACT:
        return Unreadable("text wraps onto another line")
    return " ".join(cell.split())


# Excel, from the XML parts

def _letters(index):
    out = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        out = chr(65 + rest) + out
    return out


def _position(ref):
    letters, digits = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", ref).groups()
    column = 0
    for ch in letters:
        column = column * 26 + ord(ch) - 64
    return int(digits), column - 1


def _attribute(node, name):
    return next((v for k, v in node.attrib.items() if k.split("}")[-1] == name and k != name), None)


def _string(node):
    """Joined text runs, without the phonetic guides some languages add."""
    parts = [t.text or "" for t in node.findall("{*}t")]
    return "".join(parts + [t.text or "" for r in node.findall("{*}r") for t in r.findall("{*}t")])


def _excel(path):
    with zipfile.ZipFile(path) as z:
        names = {n.lower(): n for n in z.namelist()}

        def part(name):
            return ET.fromstring(z.read(names[name.lower()])) if name.lower() in names else None

        def links(name):
            folder, _, base = name.rpartition("/")
            rels = part(f"{folder}/_rels/{base}.rels" if folder else f"_rels/{base}.rels")
            for r in rels if rels is not None else ():
                target = r.get("Target")
                yield r, target[1:] if target.startswith("/") else f"{folder}/{target}".lstrip("/")

        book_name = next(t for r, t in links("") if r.get("Type").endswith("/officeDocument"))
        book, related = part(book_name), {r.get("Id"): t for r, t in links(book_name)}
        kinds = {r.get("Type").rsplit("/", 1)[-1]: t for r, t in links(book_name)}
        shared = part(kinds.get("sharedStrings", ""))
        strings = [_string(si) for si in shared.findall("{*}si")] if shared is not None else []
        styles = part(kinds.get("styles", ""))
        formats = ["General"]
        if styles is not None and styles.find("{*}cellXfs") is not None:
            custom = {n.get("numFmtId"): n.get("formatCode") for n in styles.iterfind("{*}numFmts/{*}numFmt")}
            formats = [custom.get(x.get("numFmtId", "0")) or BUILTIN.get(int(x.get("numFmtId", "0")), "General")
                       for x in styles.find("{*}cellXfs")]
        props = book.find("{*}workbookPr")
        late = props is not None and props.get("date1904") in ("1", "true")
        for s in book.iterfind("{*}sheets/{*}sheet"):
            where = f"{path.name}, {s.get('name')}"
            if s.get("state", "visible") != "visible":
                yield where, "sheet", "", None, None, None
                continue
            root = part(related[_attribute(s, "id")])
            yield where, None, f"{s.get('name')}!", _sheet(root, strings, formats, late), _letters, None


def _sheet(root, strings, formats, late):
    found, r = {}, 0
    for row in root.iterfind("{*}sheetData/{*}row"):
        r, c = int(row.get("r", r + 1)), -1
        for node in row.iterfind("{*}c"):
            c = _position(node.get("r"))[1] if node.get("r") else c + 1
            value = _content(node, strings, formats, late)
            if not isinstance(value, str) or value.strip():
                found.setdefault(r, {})[c] = value
    if not found:
        return []
    width = max(max(cells) for cells in found.values()) + 1
    covers = []
    for m in root.iterfind("{*}mergeCells/{*}mergeCell"):
        ends = [_position(p) for p in m.get("ref").split(":")]
        (top, left), (bottom, right) = ends[0], ends[-1]
        if left in found.get(top, {}):
            covers.append((top, bottom, left, right))
    grid = []
    for r in sorted(found):
        line = []
        for c in range(width):
            hidden = any(t <= r <= b and a <= c <= e for t, b, a, e in covers)
            line.append(found[r].get(c, Unreadable(MERGED, True) if hidden else ""))
        grid.append((r, line))
    return grid


def _content(node, strings, formats, late):
    kind, v = node.get("t", "n"), node.find("{*}v")
    raw = (v.text or "") if v is not None else ""
    if kind == "inlineStr":
        inline = node.find("{*}is")
        return _string(inline) if inline is not None else ""
    if node.find("{*}f") is not None and not raw:
        return Unreadable("formula has no saved result")
    if not raw:
        return ""
    if kind == "e":
        return Unreadable("the original shows an error")
    if kind == "s":
        return strings[int(raw)]
    if kind == "str":
        return raw
    if kind == "b":
        return "TRUE" if raw in ("1", "true") else "FALSE"
    code = formats[int(node.get("s", 0))]
    literal = code.split(";")[0]
    bare = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.', "", literal)
    if kind == "d" or (bare != "General" and re.search("[dmyhs]", bare, re.I)):
        return _calendar(raw, kind, bare.lower(), late)
    number = float(raw)
    if abs(number) >= 10 ** 15:
        return Unreadable("Excel keeps only the first 15 digits of a number")
    if set(literal) == {"0"} and len(literal) > 1 and number >= 0 and number == int(number):
        return f"{int(number):0{len(literal)}d}"
    if literal in ("General", "@"):
        return f"{int(number)}" if number == int(number) else f"{number:.15g}"
    parts = code.count(";") + 1
    if not re.search(r'["\\]', literal) and not (number < 0 and parts > 1) and not (number == 0 and parts > 2):
        head, _, decimals = bare.partition(".")
        if head in ("0", "#,##0") and not decimals.strip("0") and not bare.endswith("."):
            text = f"{number:,.{len(decimals)}f}"
            if float(text.replace(",", "")) == number:
                return text if head == "#,##0" else text.replace(",", "")
    return Unreadable("number uses a special display format")


def _calendar(raw, kind, bare, late):
    if kind == "d":
        moment = datetime.fromisoformat(raw.rstrip("Z"))
    else:
        serial = float(raw)
        if serial < 1 or serial >= 2_958_466:
            return Unreadable("not a date")
        # Excel's 1900 calendar has a 29 February that never existed.
        start = datetime(1904, 1, 1) if late else datetime(1899, 12, 31 if serial < 60 else 30)
        try:
            moment = start + timedelta(seconds=round(serial * 86400))
        except OverflowError:
            return Unreadable("not a date")
    if "y" not in bare:
        return Unreadable("date shown without a year")
    shape = "%Y" + ("-%m" if "m" in bare else "") + ("-%d" if "m" in bare and "d" in bare else "")
    if shape.endswith("d") and "h" in bare and (moment.hour or moment.minute):
        shape += " %H:%M"
    return moment.strftime(shape)


# Formats Excel stores by number. The rest of the numbered formats display as General would.
BUILTIN = {1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 5: '"$"#,##0', 6: '"$"#,##0', 7: '"$"#,##0.00',
           8: '"$"#,##0.00', 9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 14: "mm-dd-yy",
           15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy", 18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm",
           21: "h:mm:ss", 22: "m/d/yy h:mm", 37: "#,##0_);(#,##0)", 38: "#,##0_);(#,##0)",
           39: "#,##0.00_);(#,##0.00)", 40: "#,##0.00_);(#,##0.00)", 41: '_(* #,##0_);_(* (#,##0);_(* "-"_)',
           42: '_("$"* #,##0_)', 43: '_(* #,##0.00_);_(* (#,##0.00);_(* "-"_)', 44: '_("$"* #,##0.00_)',
           45: "mm:ss", 46: "[h]:mm:ss", 47: "mmss.0", 48: "##0.0E+0", 49: "@"}


# PDF, from drawn lines and character positions

NEAR = 3


def _pdf(path):
    import pypdfium2
    with pypdfium2.PdfDocument(path.read_bytes()) as doc:
        for number in range(1, len(doc) + 1):
            page = doc[number - 1]
            tables, stray = _tables(page)
            where = f"{path.name}, page {number}"
            if not tables:
                yield where, "page", "", None, None, None
            elif stray:
                yield where, "outside table", "", None, None, None
            for n, (edges, grid) in enumerate(tables, 1):
                yield (f"{where} table {n}", None, f"page {number} table {n} row ", list(enumerate(grid, 1)),
                       lambda i: i + 1, (number, edges))


def _tables(page):
    import pypdfium2.raw as raw
    turn = _turn(page)
    horizontal, vertical = _lines(page, raw, turn)
    grids = [g for g in (_cells(h, v) for h, v in _groups(horizontal, vertical)) if len(g) > 1]
    grids.sort(key=lambda g: min((t, a) for a, t, _, _ in g))
    boxes = [b for g in grids for b in g]

    def home(x, y):
        return next((b for b in boxes if b[0] <= x < b[2] and b[1] <= y < b[3]), None)

    chars, inside, bad = _chars(page, raw, turn), {}, {}
    for ch in chars:
        ch["home"] = home(ch["x"], ch["y"])
        inside.setdefault(ch["home"], []).append(ch)
    for line in _by_line(chars):
        run, last, blanks = [], None, 0
        for ch in line + [None]:
            if ch and not ch["text"].strip():
                blanks += 1
                last = ch
                continue
            if ch is None or last is None or ch["x0"] - last["x1"] > 1 or blanks > 1:
                homes = {c["home"] for c in run}
                if len(homes) > 1:
                    bad.update(dict.fromkeys(homes, "text runs over a cell border"))
                run = []
            run.append(ch)
            last, blanks = ch, 0

    def content(box):
        if box is None:
            return Unreadable(MERGED, True)
        mine = inside.get(box, [])
        if box in bad:
            return Unreadable(bad[box])
        if any(c["tilted"] for c in mine):
            return Unreadable("rotated text")
        if any(c["unknown"] for c in mine):
            return Unreadable("characters can't be decoded")
        return "\n".join(filter(None, (_words(line) for line in _by_line(mine))))

    out = []
    for g in grids:
        tops, lefts = sorted({b[1] for b in g}), sorted({b[0] for b in g})
        at = {(b[1], b[0]): b for b in g}
        out.append((lefts + [max(b[2] for b in g)], [[content(at.get((t, a))) for a in lefts] for t in tops]))
    stray = any(c["text"].strip() for c in inside.get(None, [])) or any(
        True for _ in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE]))
    return out, stray


def _turn(page):
    """Map page coordinates to what a reader sees: y grows downwards, page rotation applied."""
    left, bottom, right, top = page.get_mediabox()
    return {0: lambda x, y: (x - left, top - y), 90: lambda x, y: (y - bottom, x - left),
            180: lambda x, y: (right - x, y - bottom), 270: lambda x, y: (top - y, right - x)}[page.get_rotation()]


def _lines(page, raw, turn):
    """Horizontal (y, x0, x1) and vertical (x, y0, y1) strokes and rectangle sides."""
    import ctypes
    horizontal, vertical = [], []
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH]):
        fill, stroke = ctypes.c_int(), ctypes.c_int()
        raw.FPDFPath_GetDrawMode(obj, fill, stroke)
        if not fill.value and not stroke.value:
            continue
        chain, holder = [obj.get_matrix()], obj.container
        while holder:
            chain.append(holder.get_matrix())
            holder = holder.container

        def place(x, y):
            for m in chain:
                x, y = m.a * x + m.c * y + m.e, m.b * x + m.d * y + m.f
            return turn(x, y)

        start = here = None
        for i in range(raw.FPDFPath_CountSegments(obj)):
            seg, x, y = raw.FPDFPath_GetPathSegment(obj, i), ctypes.c_float(), ctypes.c_float()
            raw.FPDFPathSegment_GetPoint(seg, x, y)
            point, kind = place(x.value, y.value), raw.FPDFPathSegment_GetType(seg)
            sides = [(here, point)] if kind == raw.FPDF_SEGMENT_LINETO and here else []
            if kind == raw.FPDF_SEGMENT_MOVETO:
                start = point
            if raw.FPDFPathSegment_GetClose(seg) and start:
                sides.append((point, start))
            for (x0, y0), (x1, y1) in sides:
                if abs(y0 - y1) < 0.5 and abs(x0 - x1) > 0:
                    horizontal.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))
                elif abs(x0 - x1) < 0.5 and abs(y0 - y1) > 0:
                    vertical.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))
            here = point
    return _join(horizontal), _join(vertical)


def _join(lines):
    """Snap nearly aligned strokes together and join the ones that touch, such as dashes."""
    level, last = {}, None
    for at in sorted({line[0] for line in lines}):
        level[at] = last if last is not None and at - last <= NEAR else at
        last = level[at]
    out = []
    for at, a, b in sorted((level[at], a, b) for at, a, b in lines):
        if out and out[-1][0] == at and a - out[-1][2] <= NEAR:
            out[-1][2] = max(out[-1][2], b)
        else:
            out.append([at, a, b])
    return [tuple(line) for line in out if line[2] - line[1] > NEAR]


def _groups(horizontal, vertical):
    """Sets of lines that touch each other: one set per table or box."""
    waiting = [("h", h) for h in horizontal] + [("v", v) for v in vertical]

    def touch(p, q):
        if p[0] == q[0]:
            return False
        (y, x0, x1), (x, y0, y1) = (p[1], q[1]) if p[0] == "h" else (q[1], p[1])
        return x0 - NEAR <= x <= x1 + NEAR and y0 - NEAR <= y <= y1 + NEAR

    while waiting:
        group, queue = [], [waiting.pop()]
        while queue:
            line = queue.pop()
            group.append(line)
            near = [w for w in waiting if touch(line, w)]
            waiting = [w for w in waiting if w not in near]
            queue += near
        yield [g for k, g in group if k == "h"], [g for k, g in group if k == "v"]


def _cells(horizontal, vertical):
    """Boxes (left, top, right, bottom) enclosed on all four sides, joined where no line divides them."""
    xs, ys = sorted({v[0] for v in vertical}), sorted({h[0] for h in horizontal})

    def drawn(lines, at, a, b):
        return any(p == at and s - NEAR <= a and b <= e + NEAR for p, s, e in lines)

    across = {(r, c): drawn(horizontal, ys[r], xs[c], xs[c + 1]) for r in range(len(ys)) for c in range(len(xs) - 1)}
    down = {(r, c): drawn(vertical, xs[c], ys[r], ys[r + 1]) for r in range(len(ys) - 1) for c in range(len(xs))}
    out, seen = [], set()
    for r in range(len(ys) - 1):
        for c in range(len(xs) - 1):
            if (r, c) in seen:
                continue
            block, queue, closed = {(r, c)}, [(r, c)], True
            while queue:
                i, j = queue.pop()
                for wall, ni, nj in ((across[i, j], i - 1, j), (across[i + 1, j], i + 1, j),
                                     (down[i, j], i, j - 1), (down[i, j + 1], i, j + 1)):
                    if wall or (ni, nj) in block:
                        continue
                    if not (0 <= ni < len(ys) - 1 and 0 <= nj < len(xs) - 1):
                        closed = False
                        continue
                    block.add((ni, nj))
                    queue.append((ni, nj))
            seen |= block
            rows, cols = [i for i, _ in block], [j for _, j in block]
            if closed and len(block) == (max(rows) - min(rows) + 1) * (max(cols) - min(cols) + 1):
                out.append((xs[min(cols)], ys[min(rows)], xs[max(cols) + 1], ys[max(rows) + 1]))
    return out


def _chars(page, raw, turn):
    text, out = page.get_textpage(), []
    spin = page.get_rotation()
    for i in range(text.count_chars()):
        if raw.FPDFText_IsGenerated(text, i) == 1:
            continue
        a, b, c, d = text.get_charbox(i, loose=True)
        (x0, y0), (x1, y1) = turn(a, b), turn(c, d)
        x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        code = raw.FPDFText_GetUnicode(text, i)
        angle = (raw.FPDFText_GetCharAngle(text, i) * 57.29578 + spin) % 360
        out.append({"text": chr(code), "x0": x0, "x1": x1, "x": (x0 + x1) / 2, "y": (y0 + y1) / 2, "size": y1 - y0,
                    "tilted": min(angle, 360 - angle) > 1,
                    "unknown": code < 9 or 10 < code < 32 and code != 13 or 0xE000 <= code <= 0xF8FF or 0xFFFD <= code <= 0xFFFF
                    or raw.FPDFText_HasUnicodeMapError(text, i) == 1})
    return out


def _by_line(chars):
    lines = []
    for ch in sorted(chars, key=lambda c: c["y"]):
        if lines and ch["y"] - lines[-1][-1]["y"] <= NEAR:
            lines[-1].append(ch)
        else:
            lines.append([ch])
    return [sorted(line, key=lambda c: c["x0"]) for line in lines]


def _words(line):
    out = ""
    for before, ch in zip([None] + line, line):
        if before and ch["x0"] - before["x1"] > 0.2 * ch["size"]:
            out += " "
        out += ch["text"]
    return " ".join(out.split())
