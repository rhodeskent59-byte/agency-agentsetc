"""Convert a one-sheet .xlsx file to CSV bytes without guessing at displayed values.

Excel stores dates and padded numbers as plain numbers plus a format. Formats this module
can't reproduce exactly are refused, so a customer's value is never silently changed.
"""
import csv
from datetime import datetime, timedelta
import io
import re
import xml.etree.ElementTree as ET
import zipfile

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MAX_XML = 5_000_000
MAX_CELLS = 20_000
DATES = {14, 15, 22}  # built-in formats that show day, month and year


class Unsupported(Exception):
    """Messages name a cell or a reason, never cell contents."""


def _part(book, name):
    try:
        info = book.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_XML:
        raise Unsupported("the workbook is too large")
    data = book.read(info)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise Unsupported("the workbook contains unexpected XML")
    return ET.fromstring(data)


def _text(node):
    """Join text runs, leaving out phonetic hints."""
    return "".join(t.text or "" for child in ([node.find(MAIN + "t")] + [r.find(MAIN + "t") for r in node.findall(MAIN + "r")])
                   if child is not None for t in [child])


def _formats(styles):
    if styles is None:
        return ["General"]
    custom = {int(n.get("numFmtId")): n.get("formatCode", "") for n in styles.iter(MAIN + "numFmt")}
    xfs = styles.find(MAIN + "cellXfs")
    ids = [int(x.get("numFmtId", 0)) for x in xfs] if xfs is not None else [0]
    names = {0: "General", 1: "0", 49: "@", **dict.fromkeys(DATES, "date"), **custom}
    return [names.get(i, "unsupported") for i in ids]


def _number(raw, code, where):
    if code in ("General", "@"):
        # Excel writes binary noise such as 0.30000000000000004; it displays at most 15 digits.
        if len(re.sub(r"\D", "", raw)) > 15 or "E" in raw.upper():
            raise Unsupported(f"cell {where} is a long number that Excel may have rounded")
        return raw
    plain = re.sub(r"\[[^\]]*\]|\\.|\"[^\"]*\"", "", code).split(";")[0]
    if re.fullmatch(r"0+", plain) and plain == code and re.fullmatch(r"\d+", raw):
        return raw.zfill(len(code))
    if code == "date" or (re.search("y", plain, re.I) and re.search("d", plain, re.I) and re.fullmatch(r"[ymdhs/\-.,: AP@]+", plain, re.I)):
        value = float(raw)
        if value < 61:  # Excel counts a 29 February 1900 that never existed
            raise Unsupported(f"cell {where} has an unusable date")
        moment = datetime(1899, 12, 30) + timedelta(seconds=round(value * 86400))
        return moment.date().isoformat() if value == int(value) else moment.isoformat(" ")
    raise Unsupported(f"cell {where} uses a number format that can't be copied exactly; save that sheet as CSV instead")


def _column(ref):
    n = 0
    for ch in re.match(r"[A-Z]{1,3}", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def to_csv(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            return _convert(book)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, IndexError, AttributeError,
            TypeError, OverflowError, NotImplementedError, RuntimeError):
        raise Unsupported("the workbook is damaged, encrypted or not a normal .xlsx file") from None


def _convert(book):
    workbook = _part(book, "xl/workbook.xml")
    properties = workbook.find(MAIN + "workbookPr")
    if properties is not None and properties.get("date1904") in ("1", "true"):
        raise Unsupported("the workbook uses the 1904 date system")
    shared = _part(book, "xl/sharedStrings.xml")
    strings = [_text(s) for s in shared.findall(MAIN + "si")] if shared is not None else []
    formats = _formats(_part(book, "xl/styles.xml"))
    targets = {r.get("Id"): r.get("Target") for r in _part(book, "xl/_rels/workbook.xml.rels")}
    filled = []
    for sheet in workbook.iter(MAIN + "sheet"):
        target = targets[sheet.get(REL + "id")]
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        root = _part(book, path)
        grid = _grid(root, strings, formats)
        if grid:
            if sheet.get("state", "visible") != "visible":
                raise Unsupported("the workbook has a hidden sheet with data; ask the customer which to use")
            if any(n.get("hidden") in ("1", "true") for tag in ("row", "col") for n in root.iter(MAIN + tag)):
                raise Unsupported("the sheet has hidden rows or columns; ask the customer whether to include them")
            if root.find(MAIN + "mergeCells") is not None:
                raise Unsupported("the sheet has merged cells")
            filled.append(grid)
    if len(filled) != 1:
        raise Unsupported(f"{len(filled)} sheets contain data; supply exactly one")
    grid = filled[0]
    width = max(c for _, c in grid) + 1
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    # Keep blank rows, so row numbers in the register match the customer's workbook.
    writer.writerows([[grid.get((r, c), "") for c in range(width)] for r in range(max(r for r, _ in grid) + 1)])
    return out.getvalue().encode()


def _grid(root, strings, formats):
    grid = {}
    for row in root.iter(MAIN + "row"):
        for cell in row.findall(MAIN + "c"):
            where, kind = cell.get("r"), cell.get("t", "n")
            value = cell.find(MAIN + "v")
            if kind == "inlineStr":
                text = _text(cell.find(MAIN + "is"))
            elif cell.find(MAIN + "f") is not None and (value is None or value.text is None):
                raise Unsupported(f"cell {where} has a formula with no saved result")
            elif value is None or value.text is None:
                continue
            elif kind == "s":
                text = strings[int(value.text)]
            elif kind == "str":
                text = value.text
            elif kind == "b":
                text = "TRUE" if value.text == "1" else "FALSE"
            elif kind == "n":
                text = _number(value.text, formats[int(cell.get("s", 0))], where)
            else:
                raise Unsupported(f"cell {where} holds an error or unsupported value")
            if text:
                r = int(re.search(r"\d+$", where).group()) - 1
                grid[(r, _column(where))] = text
                if len(grid) > MAX_CELLS or r > MAX_CELLS:
                    raise Unsupported("the sheet is too large")
    return grid
