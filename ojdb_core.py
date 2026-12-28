"""
OJDB Viewer core helpers
Database access and query building, kept free of Qt so it can be tested.
"""

import csv
import json
import os
import shutil
import sqlite3
import string
import uuid
from urllib.parse import quote
from typing import NamedTuple


def quote_ident(name):
    """Quote an SQL identifier so keywords, spaces and quotes are safe"""
    return '"' + name.replace('"', '""') + '"'


_FOLD_ASCII = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def name_key(name):
    """Fold an SQL name for comparison as SQLite does: case-insensitive, ASCII letters only"""
    return name.translate(_FOLD_ASCII)


def _deny_attach(action, *args):
    """Authorizer callback that refuses ATTACH and allows everything else"""
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ATTACH else sqlite3.SQLITE_OK


def decode_text(data):
    """Decode a TEXT value, marking bytes that aren't valid UTF-8 with U+FFFD.

    SQLite doesn't check the encoding of what it stores, and by default a
    single bad value makes the whole query fail.
    """
    return data.decode("utf-8", "replace")


def connect_readonly(db_path):
    """Open a database read-only; never creates or modifies a file"""
    uri = "file:" + quote(os.path.abspath(db_path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    # mode=ro only covers this file: ATTACH, and VACUUM INTO (which attaches
    # its output), could still create and write other files
    conn.set_authorizer(_deny_attach)
    conn.text_factory = decode_text
    return conn


def validate_database(db_path):
    """Raise if db_path is missing or is not an SQLite database"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"No such file: {db_path}")
    conn = connect_readonly(db_path)
    try:
        # connect() succeeds on any file; this forces the header to be read
        conn.execute("PRAGMA schema_version").fetchone()
    finally:
        conn.close()


def escape_like(text):
    """Escape LIKE wildcards so the search term is matched literally"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_condition(columns, search_text, selected_column, exact):
    """Build the text search expression without a WHERE keyword.

    columns is every column name in the table; selected_column limits the
    search to one of them. exact matches the whole value instead of a
    substring. Returns (clause, params), clause being "" when there is
    nothing to filter on.
    """
    if not exact:  # An exact match includes any surrounding spaces
        search_text = search_text.strip()
    if not search_text:
        return "", []

    if selected_column in columns:
        search_columns = [selected_column]
    else:
        search_columns = list(columns)
    if not search_columns:
        return "", []

    # CAST so numeric, untyped and VARCHAR(n) columns are searched too
    if exact:
        conditions = [f"CAST({quote_ident(col)} AS TEXT) = ?" for col in search_columns]
        pattern = search_text
    else:
        conditions = [f"CAST({quote_ident(col)} AS TEXT) LIKE ? ESCAPE '\\'"
                      for col in search_columns]
        pattern = f"%{escape_like(search_text)}%"
    return " OR ".join(conditions), [pattern] * len(search_columns)


def build_where(columns, search_text, selected_column=None, exact=False, key_filter=()):
    """Combine the text search with all (parent column, raw value) comparisons."""
    conditions, params = [], []
    for column, value in key_filter:
        if column not in columns:
            # Never drop part of a key if a column disappeared on refresh.
            return " WHERE 0", []
        # Use the parent column's affinity and collation for the raw child value.
        conditions.append(f"{quote_ident(column)} = ?")
        params.append(value)
    search, patterns = _search_condition(columns, search_text, selected_column, exact)
    if search:
        conditions.append(f"({search})" if conditions else search)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return where, params + patterns


def build_table_queries(table, columns, search_text="", selected_column=None,
                        order_by=None, descending=False, limit=100, offset=0,
                        exact=False, key_filter=()):
    """Return (data_query, count_query, params) for one page of a table.

    limit=None returns every matching row. key_filter is a sequence of
    (parent column, raw child value) pairs that also have to match.
    """
    where, params = build_where(columns, search_text, selected_column, exact, key_filter)
    base = f"FROM {quote_ident(table)}{where}"

    data_query = f"SELECT * {base}"
    if order_by in columns:
        direction = "DESC" if descending else "ASC"
        data_query += f" ORDER BY {quote_ident(order_by)} {direction}"
    if limit is not None:
        data_query += f" LIMIT {int(limit)} OFFSET {int(offset)}"

    return data_query, f"SELECT COUNT(*) {base}", params


def format_size(num_bytes):
    """Human readable byte count"""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


DISPLAY_TEXT_LIMIT = 1000  # Characters of a value shown in a grid cell


def format_cell(value):
    """Return (display_text, is_placeholder) for a cell value.

    Long text is cut short: laying out a huge string on every repaint makes
    scrolling crawl, and no column is wide enough to show it anyway. Copying
    and Cell Details still use the whole value.
    """
    if value is None:
        return "NULL", True
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<BLOB {format_size(len(value))}>", True
    text = str(value)
    if len(text) > DISPLAY_TEXT_LIMIT:
        text = text[:DISPLAY_TEXT_LIMIT] + "…"
    return text, False


def csv_value(value):
    """CSV representation of a cell: NULL is empty, BLOBs are hex"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    return value


def is_database_file(db_path, path):
    """True if path is the database, by any name, or one of SQLite's files beside it"""
    for suffix in ("", "-wal", "-shm", "-journal"):
        database_file = os.path.realpath(db_path) + suffix
        if os.path.realpath(path) == database_file:
            return True
        # Also catches hard links and case-insensitive file systems
        if os.path.exists(path) and os.path.exists(database_file) \
                and os.path.samefile(path, database_file):
            return True
    return False


def refuse_database_target(db_path, out_path):
    """Raise if an export to out_path would overwrite the database"""
    if is_database_file(db_path, out_path):
        raise ValueError("That is the database being viewed. Choose another file name.")


def _check_cancelled(is_cancelled):
    """Report cancellation the same way as SQLite's progress handler."""
    if is_cancelled is not None and is_cancelled():
        raise sqlite3.OperationalError("interrupted")


def write_csv(db_path, out_path, column_names, rows, is_cancelled=None):
    """Write rows, read from db_path, to out_path; returns row count.

    A failed or cancelled export leaves an existing file as it was.
    If is_cancelled returns True, raise sqlite3.OperationalError.
    """
    refuse_database_target(db_path, out_path)
    _check_cancelled(is_cancelled)
    out_path = os.path.realpath(out_path)  # Write through a symlink, don't replace it
    partial_path = f"{out_path}.{uuid.uuid4().hex[:8]}.part"
    try:
        with open(partial_path, "x", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(column_names)
            row_count = 0
            for row in rows:
                _check_cancelled(is_cancelled)
                writer.writerow([csv_value(v) for v in row])
                row_count += 1
        if os.path.exists(out_path):
            shutil.copymode(out_path, partial_path)
        _check_cancelled(is_cancelled)
        os.replace(partial_path, out_path)
        return row_count
    finally:
        if os.path.exists(partial_path):
            os.remove(partial_path)


def export_query_csv(db_path, out_path, sql, params=(), is_cancelled=None):
    """Run a query and write every row it returns to out_path; returns row count.

    is_cancelled is checked during both SQL execution and CSV writing.
    If it returns True, raise sqlite3.OperationalError.
    """
    refuse_database_target(db_path, out_path)  # Before running what may be a slow query
    _check_cancelled(is_cancelled)
    conn = connect_readonly(db_path)
    try:
        if is_cancelled is not None:
            conn.set_progress_handler(is_cancelled, 10000)
        cursor = conn.execute(sql, params)
        column_names = [description[0] for description in cursor.description]
        # The cursor streams, so large results aren't held in memory
        return write_csv(db_path, out_path, column_names, cursor, is_cancelled=is_cancelled)
    finally:
        conn.close()


def export_csv(db_path, out_path, table, columns, search_text="",
               selected_column=None, order_by=None, descending=False, exact=False,
               key_filter=()):
    """Write every row matching the current view to out_path; returns row count"""
    query, _, params = build_table_queries(
        table, columns, search_text, selected_column, order_by, descending, limit=None,
        key_filter=key_filter,
        exact=exact)
    return export_query_csv(db_path, out_path, query, params)


class ForeignKey(NamedTuple):
    """One SQLite constraint, with child and parent names paired in seq order."""
    id: int
    columns: tuple[str, ...]
    table: str
    targets: tuple[str, ...]


def _add_foreign_keys(conn, table, tables_by_key):
    """Attach each complete constraint to every participating child column."""
    sources = {name_key(col["name"]): col for col in table["columns"]}
    groups = {}
    for row in conn.execute(f"PRAGMA foreign_key_list({quote_ident(table['name'])})"):
        groups.setdefault(row[0], []).append(row)

    for constraint_id, rows in groups.items():
        rows.sort(key=lambda row: row[1])  # seq within this constraint
        target = tables_by_key.get(name_key(rows[0][2]))
        if not target:
            continue
        children = [sources.get(name_key(row[3])) for row in rows]
        if all(row[4] is None for row in rows):
            # REFERENCES parent follows PRIMARY KEY order, not table order.
            parents = sorted((col for col in target["columns"] if col["pk"]),
                             key=lambda col: col["pk_order"])
        else:
            by_name = {name_key(col["name"]): col for col in target["columns"]}
            parents = [by_name.get(name_key(row[4])) for row in rows if row[4] is not None]
        if len(parents) != len(rows) or None in parents or None in children:
            continue  # An unresolved constraint must never become a partial lookup.
        fk = ForeignKey(constraint_id, tuple(col["name"] for col in children),
                        target["name"], tuple(col["name"] for col in parents))
        for col in children:
            col["references"].append(fk)
            if len(children) == 1:
                col["fk"] = (fk.table, fk.targets[0])


def read_structure(db_path):
    """Describe the tables, views and indexes in a database.

    Returns {"tables": [...], "views": [...], "indexes": [...]}. Tables and
    views carry their columns, generated ones included. Each column lists
    complete ForeignKey objects in "references". Single-column keys also
    retain "fk": (referenced_table, referenced_column).
    """
    conn = connect_readonly(db_path)
    try:
        def names(object_type):
            rows = conn.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type = ? ORDER BY name",
                (object_type,)).fetchall()
            return rows

        def columns_of(name):
            # Unlike table_info, table_xinfo lists generated columns, which
            # SELECT * returns. Hidden virtual table columns (hidden = 1) are
            # left out, as SELECT * leaves them out too.
            info = conn.execute(f"PRAGMA table_xinfo({quote_ident(name)})").fetchall()
            if not info:  # SQLite before 3.26 ignores the unknown pragma
                info = [row + (0,) for row in
                        conn.execute(f"PRAGMA table_info({quote_ident(name)})")]
            return [{"name": col[1], "type": col[2], "not_null": bool(col[3]),
                     "pk": bool(col[5]), "pk_order": col[5], "generated": col[6] in (2, 3),
                     "fk": None, "references": []}
                    for col in info if col[6] != 1]

        tables = [{"name": name, "columns": columns_of(name)} for name, _ in names("table")]
        tables_by_key = {name_key(table["name"]): table for table in tables}

        for table in tables:
            _add_foreign_keys(conn, table, tables_by_key)

        views = []
        for name, _ in names("view"):
            try:
                columns = columns_of(name)
            except sqlite3.Error:
                columns = []  # A view over a dropped table can't be described
            views.append({"name": name, "columns": columns})

        indexes = []
        for name, table in names("index"):
            info = conn.execute(f"PRAGMA index_info({quote_ident(name)})").fetchall()
            unique = any(row[1] == name and row[2]
                         for row in conn.execute(f"PRAGMA index_list({quote_ident(table)})"))
            # Expression columns have no name
            indexes.append({"name": name, "table": table, "unique": bool(unique),
                            "columns": [row[2] or "<expression>" for row in info]})

        return {"tables": tables, "views": views, "indexes": indexes}
    finally:
        conn.close()


HEX_DUMP_LIMIT = 4096


def hex_dump(data, limit=HEX_DUMP_LIMIT):
    """Classic offset / hex / ASCII dump of the first limit bytes"""
    data = bytes(data)
    lines = []
    for offset in range(0, min(len(data), limit), 16):
        chunk = data[offset:offset + 16]
        hex_part = " ".join(f"{byte:02x}" for byte in chunk)
        ascii_part = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        lines.append(f"{offset:08x}  {hex_part:<47}  {ascii_part}")
    if len(data) > limit:
        lines.append(f"... {format_size(len(data) - limit)} more not shown")
    return "\n".join(lines)


def describe_value(value):
    """Return (summary, detail_text) for the cell detail pane"""
    if value is None:
        return "NULL", ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"BLOB, {format_size(len(value))}", hex_dump(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                pretty = json.dumps(json.loads(stripped), indent=2, ensure_ascii=False)
                return f"JSON text, {len(value)} characters", pretty
            except ValueError:
                pass
        return f"Text, {len(value)} characters", value
    type_name = "Integer" if isinstance(value, int) else "Real"
    return type_name, str(value)
