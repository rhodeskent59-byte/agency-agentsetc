"""Equipment-records deliverables: build a register from permitted customer files, then check it.

build() and check() share the column-name, placeholder and sensitive-pattern tables but no parsing
or mapping logic. check() re-reads the preserved originals, so a mistake in build() is not repeated in its own review.
For Excel and PDF files, build() reads through intake.py and check() through originals.py.
"""
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import textwrap

from runtime import intake, originals
from runtime.columns import ALIASES, FIELDS, REQUIRED, BadSource, Unreadable

MAX_ASSETS = 20
MAX_BYTES = 1_000_000
# Accepted file types and how each one must begin.
SIGNATURES = {".csv": b"", ".xlsx": b"PK\x03\x04", ".xlsm": b"PK\x03\x04", ".pdf": b"%PDF-"}
UNKNOWN = "UNKNOWN"
QUARANTINED = "QUARANTINED"
COLUMNS = ("asset_id", "source_file", "source_row") + FIELDS
FILES = ("register.csv", "missing-information.csv", "handoff.pdf")
PLACEHOLDERS = frozenset(("unknown", "n/a", "na", "none", "tbd", "tba", "?", "-", "--"))
_CODE = r"(access|gate|door|alarm|lockbox|entry|keypad|security)[\s_-]*code"
SECRET_HEADER = re.compile(r"passw|passcode|\bpwd\b|credential|login|user[\s_-]*name|\bpin\b|" + _CODE, re.I)
SECRET_VALUE = re.compile(r"passw(or)?d|passcode|\bpwd\b|\bpin\b\W*(is\W*)?\d|" + _CODE, re.I)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _header(text):
    return re.sub(r"[\s_.]+", " ", text).strip().lower()


def _read(path):
    """Return (tables, skipped) as described in intake.py."""
    if path.suffix.lower() == ".csv":
        return [(path.name, *_read_csv(path))], []
    return intake.read(path)


def _where(file, line):
    return f"{file} row {line}" if str(line).isdigit() else f"{file}, {line}"


def _read_csv(path):
    try:
        text = path.read_bytes().decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error):
        raise BadSource(f"{path.name}: not a readable UTF-8 CSV") from None
    if not rows or not any(c.strip() for c in rows[0]):
        raise BadSource(f"{path.name}: no header row")
    return rows[0], [(n, r) for n, r in enumerate(rows[1:], 2) if any(c.strip() for c in r)]


def build(sources, title):
    """Return {filename: bytes} for the client package. Unknown values are named, never guessed."""
    assets, gaps, seen = [], [], {}

    def gap(asset, field, issue, where):
        gaps.append({"asset_id": asset, "field": field, "issue": issue, "source": where})

    tables, skips = [], []
    for path in sources:
        found, skipped = _read(path)
        tables += [(path.name, *t) for t in found]
        skips += skipped
    for where, item, issue in skips:
        gap("", item, issue, where)
    for file, label, head, rows in tables:
        mapping = {}
        for i, raw in enumerate(head):
            name = _header(raw)
            field = next((f for f in FIELDS if name in ALIASES[f]), None)
            if SECRET_HEADER.search(name):
                gap("", raw, "sensitive column withheld", label)
            elif field is None or field in mapping:
                gap("", raw, "column not placed in register; kept in original", label)
            else:
                mapping[field] = i
        if not mapping:  # a missing header row or another delimiter would silently lose every value
            raise BadSource(f"{label}: no recognised column headings; use a comma-separated file with a header row")
        for line, row in rows:
            where = _where(file, line)
            if len(row) != len(head):
                raise BadSource(f"{where}: column count differs from header")
            aid = f"AST-{len(assets) + 1:03d}"
            asset = {"asset_id": aid, "source_file": file, "source_row": line}
            for f in FIELDS:
                value = row[mapping[f]] if f in mapping else ""
                if isinstance(value, Unreadable):
                    gap(aid, f, value.issue, where)
                    value = UNKNOWN
                elif SECRET_VALUE.search(value):
                    value = QUARANTINED
                    gap(aid, f, "sensitive value withheld", where)
                elif not value.strip():
                    value = UNKNOWN
                    if f in REQUIRED:
                        gap(aid, f, "missing", where)
                elif value.strip().lower() in PLACEHOLDERS:
                    if f in REQUIRED:
                        gap(aid, f, "placeholder in source; confirm with customer", where)
                elif f in ("tag", "serial"):
                    first = seen.setdefault((f, value.strip().lower()), aid)
                    if first != aid:
                        gap(aid, f, f"duplicate of {first}; confirm with customer", where)
                asset[f] = value
            assets.append(asset)
    if not assets and skips:
        raise BadSource(f"{', '.join(p.name for p in sources)}: no readable equipment table; "
                        "ask the customer for a spreadsheet or a typed PDF table")
    if not 1 <= len(assets) <= MAX_ASSETS:
        raise BadSource(f"{len(assets)} assets supplied; the pilot covers 1 to {MAX_ASSETS}")
    return {"register.csv": _csv(COLUMNS, assets),
            "missing-information.csv": _csv(("asset_id", "field", "issue", "source"), gaps),
            "handoff.pdf": _pdf(_pages(title, assets, gaps))}


def _csv(columns, rows):
    out = io.StringIO(newline="")
    w = csv.DictWriter(out, columns)
    w.writeheader()
    w.writerows(rows)
    return out.getvalue().encode()


def _shown(text):
    """The text as the PDF font can show it; characters it lacks become escapes."""
    return "".join(c if c.isprintable() else " " for c in text).encode("cp1252", "backslashreplace").decode("cp1252")


def _wrap(text, first="", rest="    "):
    return textwrap.wrap(_shown(text), 92, initial_indent=first, subsequent_indent=rest)


def _pages(title, assets, gaps):
    lines = [*_wrap(title), f"{len(assets)} assets, {len(gaps)} items to confirm",
             "Compiled only from records the customer supplied. No inspection, diagnosis or certification.", ""]
    for a in assets:
        lines += _wrap(f"{a['asset_id']}  (source: {_where(a['source_file'], a['source_row'])})")
        for f in FIELDS:
            lines += _wrap(f"{f}: {a[f]}", "  ")
        lines.append("")
    lines.append("MISSING OR UNCONFIRMED INFORMATION")
    for g in gaps:
        lines += _wrap(f"{g['asset_id'] or 'FILE'} | {g['field']} | {g['issue']} | {g['source']}")
    return [lines[i:i + 60] for i in range(0, len(lines), 60)]


def _pdf(pages):
    """Minimal text PDF of lines already passed through _shown(); the CSV stays exact."""
    def text(s):
        return s.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>"]
    for i, lines in enumerate(pages):
        body = b"BT /F1 9 Tf 12 TL 50 750 Td\n" + b"".join(b"(" + text(s) + b") Tj T*\n" for s in lines) + b"ET"
        objects += [(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                     f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>").encode(),
                    f"<< /Length {len(body)} >>\nstream\n".encode() + body + b"\nendstream"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    return bytes(out)


def check(sources, package):
    """Independent review against the originals. Returns {check name: passed}."""
    source_rows, columns, skipped = {}, {}, []
    for path in sources:
        if path.suffix.lower() != ".csv":
            try:
                found, heads, left_out = originals.read(path)
            except Exception:  # an original QA can't read is never a pass
                found, heads, left_out = {"unreadable": ([], [])}, {}, [(path.name, "unreadable")]
            source_rows.update({(path.name, line): row for line, row in found.items()})
            columns.update(heads)
            skipped += left_out
            continue
        with open(path, encoding="utf-8-sig", newline="") as fh:
            grid = list(csv.reader(fh))
        columns[path.name] = grid[0]
        for number, cells in enumerate(grid, 1):
            if number > 1 and "".join(cells).strip():
                source_rows[(path.name, str(number))] = (grid[0], cells)
    register = list(csv.DictReader(io.StringIO(package["register.csv"].decode(), newline="")))
    gaps = list(csv.DictReader(io.StringIO(package["missing-information.csv"].decode(), newline="")))
    keys = [(r["source_file"], r["source_row"]) for r in register]
    flagged = {(g["asset_id"], g["field"]) for g in gaps}
    unreadable = {(g["asset_id"], g["field"]) for g in gaps if g["issue"].startswith("unreadable")}
    file_flags = {(g["source"], g["field"]) for g in gaps if not g["asset_id"]}

    faithful = unknown_ok = True
    accounted = all(s in file_flags for s in skipped)
    for r in register:
        raw_heads, cells = source_rows.get((r["source_file"], r["source_row"]), ([], []))
        heads = [re.sub(r"[\s_.]+", " ", h).strip().lower() for h in raw_heads]
        by_head = dict(zip(reversed(heads), reversed(cells)))
        for field in FIELDS:
            names = [h for h in heads if h in ALIASES[field]]
            source = by_head[names[0]] if names and names[0] in by_head else ""
            if isinstance(source, Unreadable) or (r["source_file"].lower().endswith(".pdf")
                                                  and (r["asset_id"], field) in unreadable):
                # Two PDF readers can differ on what is legible. UNKNOWN and listed is the safe answer.
                faithful &= r[field] == UNKNOWN
                unknown_ok &= (r["asset_id"], field) in unreadable
            elif r[field] == UNKNOWN and not source.strip():
                unknown_ok &= field == "notes" or (r["asset_id"], field) in flagged
            elif r[field] == QUARANTINED and SECRET_VALUE.search(source):
                unknown_ok &= (r["asset_id"], field) in flagged
            else:
                faithful &= r[field] == source
                if field != "notes" and source.strip().lower() in PLACEHOLDERS:
                    unknown_ok &= (r["asset_id"], field) in flagged
    for name, heads in columns.items():
        for field in FIELDS:
            extra = [h for h in heads if re.sub(r"[\s_.]+", " ", h).strip().lower() in ALIASES[field]][1:]
            accounted &= all((name, h) in file_flags for h in extra)
        known = {a for names in ALIASES.values() for a in names}
        accounted &= all((name, h) in file_flags for h in heads
                         if re.sub(r"[\s_.]+", " ", h).strip().lower() not in known)
    leaked = any(SECRET_VALUE.search(r[f]) for r in register for f in FIELDS)
    pdf = package["handoff.pdf"]
    shown = [m.decode() for m in re.findall(rb"\((AST-\d{3})  \\\(source", pdf)]
    return {"one_register_row_per_source_row": sorted(keys) == sorted(source_rows) and len(keys) == len(set(keys)),
            "asset_ids_unique": len({r["asset_id"] for r in register}) == len(register),
            "values_match_originals": faithful, "unknowns_listed": unknown_ok,
            "all_columns_accounted_for": accounted, "no_sensitive_values": not leaked,
            "pdf_lists_every_asset": pdf.startswith(b"%PDF-") and shown == [r["asset_id"] for r in register]}


def package_digest(package):
    return sha(json.dumps({k: sha(v) for k, v in sorted(package.items())}, sort_keys=True).encode())


def count_assets(package):
    return sum(1 for _ in csv.DictReader(io.StringIO(package["register.csv"].decode(), newline="")))
