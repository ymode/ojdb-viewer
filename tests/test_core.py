import csv
import os
import shutil
import sqlite3
import sys

import pytest

from ojdb_core import (DISPLAY_TEXT_LIMIT, build_table_queries, build_where, connect_readonly,
                       describe_value, export_csv, export_query_csv, format_cell, hex_dump,
                       quote_ident, read_structure, validate_database, write_csv)

needs_generated_columns = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 31), reason="generated columns need SQLite 3.31")


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE "order" (id INTEGER PRIMARY KEY, "my col" VARCHAR(255), '
                 'qty INTEGER, untyped, data BLOB)')
    conn.executemany('INSERT INTO "order" ("my col", qty, untyped, data) VALUES (?, ?, ?, ?)', [
        ("alpha", 10, "x", b"\x00\x01"),
        ("beta", 9, "y", None),
        ("100% real", 123, "alpha", None),
    ])
    conn.commit()
    conn.close()
    return str(path)


COLUMNS = ["id", "my col", "qty", "untyped", "data"]


def run(db_path, query, params):
    conn = connect_readonly(db_path)
    try:
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()


def test_quote_ident():
    assert quote_ident("order") == '"order"'
    assert quote_ident('we"ird') == '"we""ird"'


def test_keyword_table_and_spaced_column(db_path):
    query, count_query, params = build_table_queries("order", COLUMNS, "beta", "my col")
    assert [row[1] for row in run(db_path, query, params)] == ["beta"]
    assert run(db_path, count_query, params) == [(1,)]


def test_all_columns_searches_every_type(db_path):
    # "alpha" is in a VARCHAR(255) column and an untyped column
    query, _, params = build_table_queries("order", COLUMNS, "alpha", "All Columns")
    assert len(run(db_path, query, params)) == 2
    # numeric columns are searched too
    query, _, params = build_table_queries("order", COLUMNS, "123")
    assert len(run(db_path, query, params)) == 1


def test_like_wildcards_are_literal(db_path):
    query, _, params = build_table_queries("order", COLUMNS, "%", "my col")
    assert [row[1] for row in run(db_path, query, params)] == ["100% real"]


def test_empty_search_has_no_where():
    assert build_where(COLUMNS, "   ") == ("", [])


def test_order_by_is_numeric_and_validated(db_path):
    query, _, params = build_table_queries("order", COLUMNS, order_by="qty", descending=True)
    assert [row[2] for row in run(db_path, query, params)] == [123, 10, 9]
    query, _, _ = build_table_queries("order", COLUMNS, order_by="qty; DROP TABLE x")
    assert "ORDER BY" not in query


def test_pagination(db_path):
    query, count_query, params = build_table_queries("order", COLUMNS, limit=2, offset=2)
    assert len(run(db_path, query, params)) == 1
    assert run(db_path, count_query, params) == [(3,)]


def test_validate_rejects_missing_file_without_creating_it(tmp_path):
    missing = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        validate_database(str(missing))
    assert not missing.exists()


def test_validate_rejects_non_sqlite_file(tmp_path):
    bogus = tmp_path / "bogus.db"
    bogus.write_text("this is not a database, it just has the extension" * 10)
    with pytest.raises(sqlite3.DatabaseError):
        validate_database(str(bogus))


def test_connection_is_readonly(db_path):
    conn = connect_readonly(db_path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute('DELETE FROM "order"')
    conn.close()


def test_path_with_special_characters(tmp_path):
    path = tmp_path / "odd name #1?.db"
    sqlite3.connect(path).close()
    validate_database(str(path))


def test_format_cell():
    assert format_cell(None) == ("NULL", True)
    assert format_cell("") == ("", False)
    assert format_cell(42) == ("42", False)
    assert format_cell(b"\x00" * 2048) == ("<BLOB 2.0 KB>", True)
    assert format_cell(b"ab") == ("<BLOB 2 B>", True)


def test_export_csv_all_rows(db_path, tmp_path):
    out = tmp_path / "out.csv"
    count = export_csv(db_path, str(out), "order", COLUMNS, order_by="qty")
    assert count == 3
    with open(out, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == COLUMNS
    assert [r[2] for r in rows[1:]] == ["9", "10", "123"]
    # NULL is empty, BLOB is hex
    assert rows[1][4] == "" and rows[2][4] == "0x0001"


def test_export_csv_respects_filter(db_path, tmp_path):
    out = tmp_path / "out.csv"
    assert export_csv(db_path, str(out), "order", COLUMNS, "alpha", "my col") == 1


def test_exact_match(db_path):
    # Substring search for 1 also finds 10 and 123; exact does not
    query, _, params = build_table_queries("order", COLUMNS, "1", "qty")
    assert len(run(db_path, query, params)) == 2
    query, _, params = build_table_queries("order", COLUMNS, "10", "qty", exact=True)
    assert [row[2] for row in run(db_path, query, params)] == [10]
    # Wildcards are literal in exact mode too
    query, _, params = build_table_queries("order", COLUMNS, "%", "my col", exact=True)
    assert run(db_path, query, params) == []


def test_exact_match_keeps_surrounding_spaces(tmp_path):
    # Following a foreign key to " pad" used to land on "pad"
    path = str(tmp_path / "spaces.db")
    make_db(path, "CREATE TABLE t (id TEXT PRIMARY KEY)", "INSERT INTO t VALUES (' pad'), ('pad')")
    query, _, params = build_table_queries("t", ["id"], " pad", "id", exact=True)
    assert run(path, query, params) == [(" pad",)]


def make_db(path, *statements):
    conn = sqlite3.connect(path)
    for statement in statements:
        conn.execute(statement)
    conn.commit()
    conn.close()


@pytest.fixture
def badly_encoded_db(tmp_path):
    """One of its two names is Latin-1 bytes stored as TEXT"""
    path = str(tmp_path / "latin1.db")
    make_db(path, "CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)",
            "INSERT INTO t VALUES (1, 'tea'), (2, CAST(x'636166e9' AS TEXT))")
    return path


def test_text_that_is_not_utf8_does_not_hide_the_table(badly_encoded_db, tmp_path):
    query, _, params = build_table_queries("t", ["id", "name"])
    assert run(badly_encoded_db, query, params) == [(1, "tea"), (2, "caf\ufffd")]
    out = tmp_path / "out.csv"
    assert export_csv(badly_encoded_db, str(out), "t", ["id", "name"]) == 2
    assert "caf\ufffd" in out.read_text(encoding="utf-8")


def links_to(db_path, tmp_path):
    """Other names for the database, where the platform allows links"""
    paths = []
    for make_link in (os.symlink, os.link):
        path = str(tmp_path / f"{make_link.__name__}.csv")
        try:
            make_link(db_path, path)
        except OSError:
            continue
        paths.append(path)
    return paths


def test_export_refuses_to_overwrite_the_open_database(db_path, tmp_path):
    with open(db_path, "rb") as f:
        before = f.read()
    names = [db_path, os.path.join(os.path.dirname(db_path), ".", "test.db"),
             db_path + "-wal", db_path + "-journal"]
    for out in names + links_to(db_path, tmp_path):
        with pytest.raises(ValueError):
            export_csv(db_path, out, "order", COLUMNS)
    with open(db_path, "rb") as f:
        assert f.read() == before
    assert not os.path.exists(db_path + "-wal")


def test_failed_export_leaves_the_existing_file_alone(tmp_path):
    path = str(tmp_path / "fails.db")
    # abs() of the smallest integer overflows, so reading fails after some rows
    make_db(path, "CREATE TABLE t (n INTEGER)",
            "INSERT INTO t VALUES (1), (2), (-9223372036854775808)",
            "CREATE VIEW v AS SELECT abs(n) AS n FROM t")
    folder = tmp_path / "exports"
    folder.mkdir()
    out = folder / "v.csv"
    out.write_text("last week's export")
    with pytest.raises(sqlite3.Error):
        export_csv(path, str(out), "v", ["n"])
    assert out.read_text() == "last week's export"
    assert os.listdir(folder) == ["v.csv"]  # Nothing half-written left behind


def test_export_replaces_an_existing_file(db_path, tmp_path):
    folder = tmp_path / "exports"
    folder.mkdir()
    out = folder / "out.csv"
    out.write_text("old")
    if sys.platform != "win32":
        out.chmod(0o640)
    assert export_csv(db_path, str(out), "order", COLUMNS) == 3
    assert out.read_text(encoding="utf-8").startswith("id,my col")
    assert os.listdir(folder) == ["out.csv"]
    if sys.platform != "win32":
        assert out.stat().st_mode & 0o777 == 0o640


def test_export_query_csv(db_path, tmp_path):
    out = tmp_path / "out.csv"
    sql = 'SELECT qty, qty, data AS "a,b" FROM "order" ORDER BY qty'
    assert export_query_csv(db_path, str(out), sql) == 3
    with open(out, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows == [["qty", "qty", "a,b"], ["9", "9", ""], ["10", "10", "0x0001"], ["123", "123", ""]]


def test_write_csv_refuses_the_database(db_path):
    with pytest.raises(ValueError):
        write_csv(db_path, db_path, ["a"], [(1,)])
    validate_database(db_path)


def test_cancel_query_export_before_replace(db_path, tmp_path, monkeypatch):
    out = tmp_path / "out.csv"
    out.write_bytes(b"original")
    cancelled = False
    copymode = shutil.copymode

    def cancel_after_close(src, dst):
        nonlocal cancelled
        copymode(src, dst)
        cancelled = True

    # Even a header-only export can be cancelled after the file has closed.
    monkeypatch.setattr(shutil, "copymode", cancel_after_close)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        export_query_csv(db_path, str(out), "SELECT 1 WHERE 0", is_cancelled=lambda: cancelled)
    assert out.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.part"))


def test_export_query_csv_can_be_cancelled(db_path, tmp_path):
    folder = tmp_path / "exports"
    folder.mkdir()
    out = folder / "out.csv"
    out.write_text("old")
    checks = []

    def is_cancelled():
        checks.append(1)
        return len(checks) > 5

    endless = "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT n FROM r"
    with pytest.raises(sqlite3.OperationalError):
        export_query_csv(db_path, str(out), endless, is_cancelled=is_cancelled)
    assert out.read_text() == "old"
    assert os.listdir(folder) == ["out.csv"]


@pytest.fixture
def relational_db(tmp_path):
    path = tmp_path / "rel.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE parent (id INTEGER PRIMARY KEY, code TEXT UNIQUE);
        CREATE TABLE "child table" (
            id INTEGER PRIMARY KEY,
            parent_id INTEGER NOT NULL REFERENCES parent(id),
            implicit_id INTEGER REFERENCES parent,
            label TEXT
        );
        CREATE INDEX idx_child_parent ON "child table"(parent_id, label);
        CREATE INDEX idx_child_expr ON "child table"(lower(label));
        CREATE VIEW child_view AS SELECT id, label FROM "child table";
        CREATE VIEW broken_view AS SELECT * FROM parent;
    """)
    conn.execute("ALTER TABLE parent RENAME TO parent2")  # keeps the view valid in new SQLite
    conn.commit()
    conn.close()
    return str(path)


def test_read_structure(relational_db):
    structure = read_structure(relational_db)
    tables = {table["name"]: table for table in structure["tables"]}
    assert set(tables) == {"parent2", "child table"}

    child = {column["name"]: column for column in tables["child table"]["columns"]}
    assert child["id"]["pk"] and not child["label"]["not_null"]
    assert child["parent_id"]["not_null"]
    assert child["parent_id"]["fk"] == ("parent2", "id")
    # REFERENCES without a column resolves to the primary key
    assert child["implicit_id"]["fk"] == ("parent2", "id")
    assert child["label"]["fk"] is None

    views = {view["name"]: view for view in structure["views"]}
    assert [column["name"] for column in views["child_view"]["columns"]] == ["id", "label"]

    indexes = {index["name"]: index for index in structure["indexes"]}
    assert indexes["idx_child_parent"]["columns"] == ["parent_id", "label"]
    assert indexes["idx_child_parent"]["table"] == "child table"
    assert not indexes["idx_child_parent"]["unique"]
    assert indexes["idx_child_expr"]["columns"] == ["<expression>"]
    assert any(index["unique"] and index["table"] == "parent2" for index in indexes.values())


def test_describe_value():
    assert describe_value(None) == ("NULL", "")
    assert describe_value(7) == ("Integer", "7")
    assert describe_value(1.5) == ("Real", "1.5")
    assert describe_value("plain") == ("Text, 5 characters", "plain")

    summary, text = describe_value('{"b": [1, 2], "a": "é"}')
    assert summary.startswith("JSON text")
    assert text == '{\n  "b": [\n    1,\n    2\n  ],\n  "a": "é"\n}'
    # Looks like JSON but isn't: shown as ordinary text
    assert describe_value("{not json")[0] == "Text, 9 characters"

    summary, text = describe_value(b"\x89PNG\r\n")
    assert summary == "BLOB, 6 B"
    assert text == "00000000  89 50 4e 47 0d 0a" + " " * 32 + ".PNG.."


def test_hex_dump_truncates():
    dump = hex_dump(b"\x00" * 5000, limit=32)
    assert dump.splitlines()[-1] == "... 4.9 KB more not shown"
    assert len(dump.splitlines()) == 3


def test_format_cell_cuts_long_text_short():
    # Laying out a huge string on every repaint made scrolling crawl
    assert format_cell("x" * (DISPLAY_TEXT_LIMIT * 50)) == ("x" * DISPLAY_TEXT_LIMIT + "…", False)
    at_limit = "y" * DISPLAY_TEXT_LIMIT
    assert format_cell(at_limit) == (at_limit, False)


def test_queries_cannot_create_other_files(db_path, tmp_path):
    # mode=ro only covers the opened file; ATTACH and VACUUM INTO would write others
    target = tmp_path / "created.db"
    conn = connect_readonly(db_path)
    try:
        for sql in (f"ATTACH '{target}' AS other", f"VACUUM INTO '{target}'"):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
            assert not target.exists()
        assert conn.execute('SELECT COUNT(*) FROM "order"').fetchone() == (3,)
    finally:
        conn.close()


def test_missing_key_column_does_not_broaden_results(db_path):
    key = (("qty", 10), ("dropped", "dropped"))
    query, count, params = build_table_queries("order", COLUMNS, key_filter=key)
    assert run(db_path, query, params) == []
    assert run(db_path, count, params) == [(0,)]


def test_composite_foreign_keys_are_grouped_and_ordered(tmp_path):
    path = tmp_path / "keys.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE Parent (N INTEGER, Code TEXT, PRIMARY KEY(Code, N));
        CREATE TABLE child (a, b, c,
            FOREIGN KEY (b, a) REFERENCES parent(n, CODE),
            FOREIGN KEY (a, c) REFERENCES PARENT);
        CREATE TABLE broken (a, b,
            FOREIGN KEY (a) REFERENCES Parent,
            FOREIGN KEY (a, b) REFERENCES Parent(Code, missing),
            FOREIGN KEY (a, b) REFERENCES missing(Code, N));
    """)
    conn.close()
    tables = {t["name"]: t for t in read_structure(str(path))["tables"]}
    a, b, c = tables["child"]["columns"]
    assert len(a["references"]) == 2
    assert len({fk.id for fk in a["references"]}) == 2
    assert set(a["references"]) == {*b["references"], *c["references"]}
    assert {(fk.columns, fk.table, fk.targets) for fk in a["references"]} == {
        (("b", "a"), "Parent", ("N", "Code")),
        (("a", "c"), "Parent", ("Code", "N")),
    }
    assert all(not col["references"] for col in tables["broken"]["columns"])


def test_key_filter_uses_native_values_for_pages_counts_and_export(tmp_path):
    path = str(tmp_path / "typed.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE p ("a""b" TEXT COLLATE NOCASE, "order" BLOB, note TEXT);
        INSERT INTO p VALUES (' X ', X'FF', 'a'), (' x ', X'FF', 'b'),
                             (' x ', X'00', 'a'), ('x', X'FF', 'b');
    """)
    conn.close()
    columns = ['a"b', "order", "note"]
    key = (('a"b', " x "), ("order", b"\xff"))
    options = dict(order_by="note", descending=True, key_filter=key)
    query, count, params = build_table_queries("p", columns, limit=1, offset=1, **options)
    assert params == [" x ", b"\xff"]
    assert run(path, query, params) == [(" X ", b"\xff", "a")]
    assert run(path, count, params) == [(2,)]
    out = tmp_path / "keys.csv"
    assert export_csv(path, str(out), "p", columns, **options) == 2
    with out.open(newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [columns, [" x ", "0xff", "b"], [" X ", "0xff", "a"]]
    # A match in the last OR term must not bypass the key.
    query, count, params = build_table_queries("p", columns, "b", **options)
    assert run(path, query, params) == [(" x ", b"\xff", "b")]
    assert run(path, count, params) == [(1,)]


def test_foreign_keys_use_the_names_the_table_defines(tmp_path):
    # SQLite matches names case-insensitively, so a reference can be spelled
    # differently from the table and column it points at
    path = tmp_path / "case.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE Customers (ID INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY,
                             cust INTEGER REFERENCES customers(id),
                             implicit INTEGER REFERENCES CUSTOMERS);
    """)
    conn.close()
    orders = next(t for t in read_structure(str(path))["tables"] if t["name"] == "orders")
    fks = {column["name"]: column["fk"] for column in orders["columns"]}
    assert fks["cust"] == ("Customers", "ID")
    assert fks["implicit"] == ("Customers", "ID")


@needs_generated_columns
def test_generated_columns_are_listed_searched_and_sorted(tmp_path):
    path = tmp_path / "generated.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE line (id INTEGER PRIMARY KEY, price REAL, qty INTEGER,
                           total REAL GENERATED ALWAYS AS (price * qty) VIRTUAL);
        INSERT INTO line (price, qty) VALUES (1.0, 50), (100.0, 1), (5.0, 3);
    """)
    conn.commit()
    conn.close()
    columns = read_structure(str(path))["tables"][0]["columns"]
    names = [column["name"] for column in columns]
    assert names == ["id", "price", "qty", "total"]  # SELECT * returns total too
    assert columns[3]["generated"] and not columns[2]["generated"]

    query, _, _ = build_table_queries("line", names, order_by="total", descending=True)
    assert [row[3] for row in run(str(path), query, [])] == [100.0, 50.0, 15.0]
    # 15 only appears in the generated column
    query, _, params = build_table_queries("line", names, search_text="15")
    assert [row[0] for row in run(str(path), query, params)] == [3]


def test_hidden_virtual_table_columns_are_left_out(tmp_path):
    path = tmp_path / "fts.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE VIRTUAL TABLE docs USING fts5(title, body)")
    except sqlite3.OperationalError:
        pytest.skip("SQLite was built without FTS5")
    finally:
        conn.close()
    tables = {table["name"]: table for table in read_structure(str(path))["tables"]}
    # SELECT * leaves out FTS5's hidden "docs" and "rank" columns, so the viewer must too
    assert [column["name"] for column in tables["docs"]["columns"]] == ["title", "body"]
