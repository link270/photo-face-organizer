"""Shared entry points for scans and spreadsheet exports."""

import csv
import io
import sqlite3
from contextlib import closing

from .catalog import Catalog
from .scanner import scan


def scan_library(database, models, root, progress):
    # A separate database holds the process-wide scan lock. Catalog reads and
    # review edits can continue between individual photo transactions.
    database.parent.mkdir(parents=True, exist_ok=True)
    lock_path = database.with_name(database.name + ".scan-lock.sqlite3")
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ValueError("A scan is already running for this catalog.") from exc
            raise
        with closing(Catalog(database)) as catalog:
            return scan(catalog, root, models, progress=progress)


def scan_summary(result):
    return (f"Scanned {result.scanned} new or changed photos, "
            f"found {result.faces} faces, reused {result.unchanged} cached photos. "
            f"{len(result.errors)} scan issues.")


def report_bytes(catalog, kind):
    headers, rows = catalog.report(kind)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        # Spreadsheet applications interpret leading formula characters even
        # in quoted CSV fields. Names and paths can contain arbitrary text.
        writer.writerow([
            "'" + value if isinstance(value, str) and
            (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")))
            else value for value in row
        ])
    return output.getvalue().encode("utf-8-sig")
