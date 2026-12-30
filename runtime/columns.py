"""What the register reader and the QA reader agree on: column names and how to say "can't read this"."""
FIELDS = ("tag", "name", "location", "manufacturer", "model", "serial", "installed", "last_service", "notes")
REQUIRED = tuple(f for f in FIELDS if f != "notes")
EXACT = ("tag", "model", "serial", "installed", "last_service")  # a stray space or break changes the meaning
ALIASES = {
    "tag": ("tag", "asset tag", "asset id", "asset", "equipment id", "id"),
    "name": ("name", "equipment", "equipment name", "description", "asset name", "type"),
    "location": ("location", "room", "area", "site location"),
    "manufacturer": ("manufacturer", "make", "brand", "mfr"),
    "model": ("model", "model number", "model no"),
    "serial": ("serial", "serial number", "serial no", "s/n"),
    "installed": ("installed", "install date", "installation date"),
    "last_service": ("last service", "last serviced", "last service date", "service date"),
    "notes": ("notes", "comments", "remarks"),
}


class BadSource(Exception):
    """The supplied file cannot be used as is. Messages never quote cell contents."""


class Unreadable:
    """A cell that holds something we can't read for certain. It becomes UNKNOWN and is listed."""

    def __init__(self, why, merged=False):
        self.issue, self.merged = f"unreadable: {why}; confirm with customer", merged
