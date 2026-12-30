"""Read tables from Excel and PDF files for the register.

read() returns (tables, skipped). A table is (where, headings, [(line, cells)]), and a cell is
text or Unreadable. skipped lists every sheet, page or passage that did not reach a table, so
nothing in a file is dropped silently. originals.py re-reads the same files for QA with other
libraries and shares no reading logic with this module.
"""
from datetime import date, datetime
import io
import re
import warnings
import zipfile

from runtime.columns import ALIASES, EXACT, BadSource, Unreadable

MAX_UNPACKED = 50_000_000
MAX_PAGES = 50
MAX_CELLS = 200_000
HEADING_ROWS = 20
NEEDS = "needs extra packages: pip install -r runtime/requirements.txt"
UNDECODED = re.compile(r"\(cid:\d+\)|[\x00-\x08\x0b-\x1f\ufffd-\uffff\ue000-\uf8ff]")


def read(path):
    return (_pdf if path.suffix.lower() == ".pdf" else _excel)(path)


# Tables, whatever the file type

def _field(cell):
    name = re.sub(r"[\s_.]+", " ", cell).strip().lower() if isinstance(cell, str) else ""
    return next((f for f, names in ALIASES.items() if name in names), None)


def _filled(cell):
    return not cell.merged if isinstance(cell, Unreadable) else bool(cell.strip())


def _heading_row(rows, first_only=True):
    """Index of the heading row: two known column names, or a first row with at least one."""
    known = [{_field(c) for c in cells} - {None} for _, cells in rows[:HEADING_ROWS]]
    strong = next((i for i, k in enumerate(known) if len(k) > 1), None)
    return 0 if strong is None and first_only and known and known[0] else strong


def _table(where, heads, rows, column_name):
    """Name blank headings and drop columns that hold nothing at all."""
    keep = [i for i, h in enumerate(heads) if _filled(h) and isinstance(h, str)
            or any(_filled(cells[i]) for _, cells in rows)]
    names = [heads[i] if isinstance(heads[i], str) and heads[i].strip() else f"(no heading, column {column_name(i)})"
             for i in keep]
    return where, names, [(line, [cells[i] for i in keep]) for line, cells in rows]


# Excel

def _excel(path):
    try:
        from openpyxl import load_workbook
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise BadSource(f"{path.name}: Excel {NEEDS}") from None
    data = path.read_bytes()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise BadSource(f"{path.name}: unpacks to more than {MAX_UNPACKED // 1_000_000} MB")
            if any(b"<!DOCTYPE" in z.read(n) for n in z.namelist() if n.endswith((".xml", ".rels"))):
                raise BadSource(f"{path.name}: contains unsupported XML")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            formulas, values = (load_workbook(io.BytesIO(data), data_only=d) for d in (False, True))
    except BadSource:
        raise
    except Exception:  # the parsers raise many types on damaged files
        raise BadSource(f"{path.name}: not a readable Excel file") from None
    tables, skipped = [], []
    for name in values.sheetnames:
        sheet, where = values[name], f"{path.name}, {name}"
        if sheet.sheet_state != "visible":
            skipped.append((where, "sheet", "hidden sheet not read; confirm whether it belongs"))
            continue
        rows = _sheet_rows(path, sheet, formulas[name]) if sheet in values.worksheets else []
        at = _heading_row(rows)
        if at is None:
            skipped.append((where, "sheet", "no equipment table found; contents not in register"))
            continue
        if at:
            skipped.append((where, "rows above table", "not placed in register; kept in original"))
        tables.append(_table(where, rows[at][1], rows[at + 1:], lambda i: get_column_letter(i + 1)))
    return tables, skipped


def _sheet_rows(path, sheet, formulas):
    cells = {}
    for (r, c), cell in sheet._cells.items():  # only stored cells: a sheet's declared size can be enormous
        value = _cell(cell, formulas._cells.get((r, c)))
        if isinstance(value, Unreadable) or value.strip():
            cells[r, c] = value
    if not cells:
        return []
    lines, width = sorted({r for r, _ in cells}), max(c for _, c in cells)
    if len(lines) * width > MAX_CELLS:
        raise BadSource(f"{path.name}: a sheet is too large")
    for area in sheet.merged_cells.ranges:
        if (area.min_row, area.min_col) in cells:
            for r in lines:
                if area.min_row <= r <= area.max_row:
                    for c in range(area.min_col, min(area.max_col, width) + 1):
                        cells.setdefault((r, c), Unreadable("merged with another cell in the original", merged=True))
    rows = [(f"{sheet.title}!{r}", [cells.get((r, c), "") for c in range(1, width + 1)]) for r in lines]
    return [row for row in rows if any(map(_filled, row[1]))]


def _cell(cell, formula):
    value = cell.value
    if formula is not None and formula.data_type == "f" and value in (None, ""):
        return Unreadable("formula has no saved result")
    if value is None:
        return ""
    if cell.data_type == "e":
        return Unreadable("the original shows an error")
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(value).upper()
    shown = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.', "", cell.number_format.split(";")[0])
    if isinstance(value, (int, float)):
        return _number(value, cell.number_format.split(";"), shown)
    if isinstance(value, date):
        return _date(value, shown.lower())
    return Unreadable("a time without a date")


def _number(value, sections, shown):
    """The number as the sheet displays it, or Unreadable when that can't be reproduced for certain."""
    original = sections[0]
    if abs(value) >= 1e15:
        return Unreadable("Excel keeps only the first 15 digits of a number")
    whole = float(value).is_integer()
    if re.fullmatch("00+", original) and whole and value >= 0:
        return str(int(value)).zfill(len(original))
    if shown in ("General", "@") and original == shown:
        return str(int(value)) if whole else format(value, ".15g")
    other_section = value < 0 and len(sections) > 1 or value == 0 and len(sections) > 2
    plain = re.fullmatch(r"(#,##)?0(?:\.(0+))?", shown)
    if plain and '"' not in original and "\\" not in original and not other_section:
        places = len(plain[2] or "")
        if round(value, places) == value:  # otherwise the sheet shows a rounded number
            return format(value, f"{',' if plain[1] else ''}.{places}f")
    return Unreadable("number uses a special display format")


def _date(value, shown):
    if value.year < 1900:
        return Unreadable("not a date")
    if "y" not in shown:
        return Unreadable("date shown without a year")
    if "m" not in shown:
        return f"{value:%Y}"
    if "d" not in shown:
        return f"{value:%Y-%m}"
    timed = "h" in shown and isinstance(value, datetime) and (value.hour or value.minute)
    return value.strftime("%Y-%m-%d %H:%M" if timed else "%Y-%m-%d")


# PDF

def _pdf(path):
    try:
        import pdfplumber
    except ImportError:
        raise BadSource(f"{path.name}: PDF {NEEDS}") from None
    try:
        with pdfplumber.open(io.BytesIO(path.read_bytes())) as doc:
            if len(doc.pages) > MAX_PAGES:
                raise BadSource(f"{path.name}: more than {MAX_PAGES} pages")
            pages = [_page(p) for p in doc.pages]
    except BadSource:
        raise
    except Exception:  # the parser raises many types on damaged files
        raise BadSource(f"{path.name}: not a readable PDF; it may be damaged or password-protected") from None
    if not pages:
        raise BadSource(f"{path.name}: not a readable PDF; it has no pages")
    tables, skipped, previous = [], [], None
    for number, (grids, stray) in enumerate(pages, 1):
        page = f"{path.name}, page {number}"
        if not grids:
            skipped.append((page, "page", "no readable table (scan, image or unruled text); contents not in register"))
        elif stray:
            skipped.append((page, "outside table", "text or image not placed in register; kept in original"))
        carried, previous = previous, None
        for n, (edges, grid) in enumerate(grids, 1):
            where = f"{page} table {n}"
            rows = [(f"page {number} table {n} row {r}", cells) for r, cells in enumerate(grid, 1)]
            rows = [row for row in rows if any(map(_filled, row[1]))]
            continues = (n == 1 and carried and len(carried[0]) == len(edges)
                         and all(abs(a - b) < 3 for a, b in zip(carried[0], edges)))
            at = _heading_row(rows, first_only=not continues)
            if at is None and not continues:
                skipped.append((where, "table", "no known column headings; contents not in register"))
                continue
            if at:
                skipped.append((where, "rows above table", "not placed in register; kept in original"))
            heads = carried[1] if at is None else [_joined(c) for c in rows[at][1]]
            body = [(line, [_unwrapped(h, c) for h, c in zip(heads, cells)])
                    for line, cells in (rows if at is None else rows[at + 1:])]
            tables.append(_table(where, heads, body, lambda i: i + 1))
            previous = (edges, heads) if n == len(grids) else None
    return tables, skipped


def _joined(cell):
    return " ".join(cell.split()) if isinstance(cell, str) else cell


def _unwrapped(head, cell):
    """Wrapping is only layout in a description, but in a serial number it may hide a character."""
    if isinstance(cell, str) and "\n" in cell.strip() and _field(head) in EXACT:
        return Unreadable("text wraps onto another line")
    return _joined(cell)


def _page(page):
    """Return ([(column edges, rows of cells)], whether anything lies outside those tables)."""
    from pdfplumber.utils import extract_text
    page = page.dedupe_chars()
    grids = [t.rows for t in page.find_tables()]
    boxes = [cell for rows in grids for row in rows for cell in row.cells if cell]

    def owner(char):
        x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
        return next((b for b in boxes if b[0] <= x < b[2] and b[1] <= y < b[3]), None)

    inside, crossing = {b: [] for b in boxes}, set()
    for char in page.chars:
        inside.setdefault(owner(char), []).append(char)
    for word in page.extract_words(keep_blank_chars=True, x_tolerance=1, return_chars=True):
        for run in _runs(word["chars"]):
            owners = {owner(c) for c in run}
            if len(owners) > 1:
                crossing |= owners

    def cell(box):
        if box is None:
            return Unreadable("merged with another cell in the original", merged=True)
        chars = inside[box]
        if box in crossing:
            return Unreadable("text runs over a cell border")
        if not all(c["upright"] for c in chars):
            return Unreadable("rotated text")
        found = extract_text(chars, x_tolerance_ratio=0.2) if chars else ""
        return Unreadable("characters can't be decoded") if UNDECODED.search(found) else found

    out = []
    for rows in grids:
        cells = [c for row in rows for c in row.cells if c]
        edges = sorted({c[0] for c in cells}) + [max(c[2] for c in cells)]
        out.append((edges, [[cell(c) for c in row.cells] for row in rows]))
    stray = any(c["text"].strip() for c in inside.get(None, [])) or bool(page.images)
    return out, stray


def _runs(chars):
    """Split one line of characters at wide blanks, which separate columns, and drop the blanks."""
    run, blanks = [], 0
    for c in chars:
        if not c["text"].strip():
            blanks += 1
            continue
        if blanks > 1 and run:
            yield run
            run = []
        blanks = 0
        run.append(c)
    if run:
        yield run
