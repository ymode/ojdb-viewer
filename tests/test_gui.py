import csv
import os
import sqlite3
import threading
import time

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import QMimeData, QPointF, QSettings, Qt, QUrl
from PyQt6.QtGui import QColor, QDropEvent, QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

import sqlite_browser as sb
from ojdb_core import DISPLAY_TEXT_LIMIT

needs_generated_columns = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 31), reason="generated columns need SQLite 3.31")


@pytest.fixture(scope="session")
def app():
    app = QApplication.instance() or QApplication(["test"])
    app.setApplicationName("OJDB Viewer")
    app.setOrganizationName("OJDB Viewer")
    return app


@pytest.fixture
def errors(monkeypatch):
    """Collect error popups instead of blocking on them"""
    shown = []
    monkeypatch.setattr(QMessageBox, "critical",
                        staticmethod(lambda parent, title, text, *a: shown.append(text)))
    return shown


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "gui test.db"
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE "order" (id INTEGER PRIMARY KEY, "my col" VARCHAR(50), '
                 'qty INTEGER, data BLOB)')
    conn.executemany('INSERT INTO "order" ("my col", qty, data) VALUES (?, ?, ?)',
                     [(f"name{i}", i, None if i % 2 else b"\x01\x02") for i in range(1, 251)])
    conn.commit()
    conn.close()
    return str(path)


@pytest.fixture
def window(app, errors, tmp_path):
    # Keep settings out of the real user config
    QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(tmp_path / "config"))
    window = sb.SQLiteBrowser()
    window.show()
    yield window
    window.close()


SAMPLE_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "test.db")


def tree_labels(item):
    return [item.child(i).text(0) for i in range(item.childCount())]


def pump(app, condition, timeout=10):
    """Process events until condition() is true"""
    deadline = time.time() + timeout
    while time.time() < deadline and not condition():
        app.processEvents()
        time.sleep(0.01)
    assert condition(), "timed out"


def cell(model, row, col):
    return model.data(model.index(row, col))


def open_table(app, window, db_path):
    assert window.load_database(db_path)
    table_item = window.tree_widget.topLevelItem(0).child(0).child(0)
    assert table_item.text(0) == "order"
    window.tree_item_clicked(table_item, 0)
    pump(app, lambda: window.table_model.rowCount() == 100)


def run_query(app, window, sql):
    window.query_input.setPlainText(sql)
    window.run_query()
    pump(app, lambda: window.query_worker is None)
    return window.query_status.text()


def test_browse_table(app, window, db_path, errors):
    open_table(app, window, db_path)
    assert window.page_label.text() == "Page 1 of 3"
    assert cell(window.table_model, 0, 3) == "NULL"
    assert cell(window.table_model, 1, 3) == "<BLOB 2 B>"
    
    window.next_page()
    pump(app, lambda: window.table_model.headerData(0, Qt.Orientation.Vertical) == "101")
    assert not errors


def test_column_filter_survives_reload(app, window, db_path):
    open_table(app, window, db_path)
    window.column_combo.setCurrentText("qty")
    window.search_input.setText("25")
    pump(app, lambda: window.total_rows_label.text() == "Total: 4 rows")  # 25, 125, 225, 250
    assert window.column_combo.currentText() == "qty"


def test_rapid_typing_shows_only_latest_result(app, window, db_path, errors):
    open_table(app, window, db_path)
    window.column_combo.setCurrentText("my col")
    for text in ["n", "na", "nam", "name2", "name25"]:
        window.search_input.setText(text)
        app.processEvents()
    pump(app, lambda: window.total_rows_label.text() == "Total: 2 rows")  # name25, name250
    assert not errors


def test_header_click_sorts_whole_table_numerically(app, window, db_path):
    open_table(app, window, db_path)
    window.header_clicked(2)
    window.header_clicked(2)
    pump(app, lambda: cell(window.table_model, 0, 2) == "250")
    assert cell(window.table_model, 1, 2) == "249"


def test_bad_files_are_rejected(app, window, tmp_path, errors):
    missing = tmp_path / "missing.db"
    assert not window.load_database(str(missing))
    assert not missing.exists()
    
    bogus = tmp_path / "bogus.db"
    bogus.write_text("not a database " * 50)
    assert not window.load_database(str(bogus))
    assert len(errors) == 2


def test_export_applies_filter_and_sort_to_all_pages(app, window, db_path, tmp_path, monkeypatch):
    open_table(app, window, db_path)
    window.column_combo.setCurrentText("my col")
    window.search_input.setText("name1")
    window.header_clicked(2)
    window.header_clicked(2)
    pump(app, lambda: window.total_rows_label.text() == "Total: 111 rows")
    
    out = tmp_path / "out.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    window.export_data()
    pump(app, lambda: "Exported 111 rows" in window.status_bar.currentMessage())
    
    with open(out, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["id", "my col", "qty", "data"]
    assert len(rows) == 112
    assert rows[1][2] == "199" and rows[1][3] == ""
    assert rows[2][3] == "0x0102"


def test_export_over_the_open_database_is_refused(app, window, db_path, errors, monkeypatch):
    open_table(app, window, db_path)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (db_path, "")))
    window.export_data()
    pump(app, lambda: errors)
    assert "database being viewed" in errors[0]
    assert window.export_action.isEnabled()
    # The table is still there to browse
    window.next_page()
    pump(app, lambda: window.table_model.headerData(0, Qt.Orientation.Vertical) == "101")
    assert len(errors) == 1


def test_browse_and_query_text_that_is_not_utf8(app, window, tmp_path, errors):
    path = str(tmp_path / "latin1.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'tea'), (2, CAST(x'636166e9' AS TEXT))")
    conn.commit()
    conn.close()
    
    assert window.load_database(path)
    window.select_table("t")
    pump(app, lambda: window.table_model.rowCount() == 2)
    assert cell(window.table_model, 1, 1) == "caf\ufffd"
    assert run_query(app, window, "SELECT name FROM t").startswith("2 rows")
    assert not errors


def test_recent_files(app, window, db_path, tmp_path, errors):
    other = tmp_path / "other.db"
    sqlite3.connect(other).close()
    
    assert window.load_database(db_path)
    assert window.load_database(str(other))
    assert window.load_database(db_path)
    assert window.recent_files() == [db_path, str(other)]
    
    # An entry that can no longer be opened is dropped
    other.unlink()
    window.open_recent_file(str(other))
    assert window.recent_files() == [db_path]
    assert len(errors) == 1
    
    # A single entry survives a round trip through QSettings
    assert sb.SQLiteBrowser().recent_files() == [db_path]


def test_query_tab(app, window, db_path, tmp_path):
    assert run_query(app, window, "SELECT 1") == "No database loaded"
    window.load_database(db_path)
    before = os.stat(db_path).st_mtime_ns
    
    status = run_query(app, window, 'SELECT id, "my col", data FROM "order" WHERE id <= 2')
    assert status.startswith("2 rows")
    assert window.query_model.columns == ["id", "my col", "data"]
    
    window.query_view.selectAll()
    sb.copy_selection(window.query_view)
    assert app.clipboard().text() == "1\tname1\t\n2\tname2\t0x0102"
    
    assert "syntax error" in run_query(app, window, "SELEC nonsense")
    assert window.query_model.rowCount() == 2  # Previous results kept on error
    
    assert "readonly" in run_query(app, window, 'DELETE FROM "order"')
    assert os.stat(db_path).st_mtime_ns == before

    # Nor can a query write some other file
    copy = tmp_path / "copy.db"
    assert "authoriz" in run_query(app, window, f"VACUUM INTO '{copy}'")
    assert not copy.exists()


def choose_file(monkeypatch, path):
    """Answer the save dialog with path; returns the names it suggested"""
    suggested = []

    def answer(parent, title, default, *args):
        suggested.append(os.path.basename(default))
        return str(path), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(answer))
    return suggested


def click(button):
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def test_export_query_results(app, window, db_path, tmp_path, errors, monkeypatch):
    out = tmp_path / "out.csv"
    suggested = choose_file(monkeypatch, out)
    open_table(app, window, db_path)
    window.tab_widget.setCurrentIndex(1)
    app.processEvents()
    assert not window.export_query_button.isEnabled() and not window.export_action.isEnabled()

    run_query(app, window, 'SELECT id, data FROM "order" WHERE id <= 2')
    assert window.export_query_button.isEnabled() and window.export_action.isEnabled()
    # What's exported is what's shown, not what has been typed since
    window.query_input.setPlainText("SELECT 'something else'")
    click(window.export_query_button)
    pump(app, lambda: "Exported 2 rows" in window.status_bar.currentMessage())
    assert suggested == ["query.csv"]
    with open(out, newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [["id", "data"], ["1", ""], ["2", "0x0102"]]
    assert window.export_query_button.isEnabled()

    # Results of the last database can't be exported from the next one
    assert window.load_database(SAMPLE_DB)
    assert not window.export_query_button.isEnabled() and not window.export_action.isEnabled()
    assert not errors


def test_export_action_follows_the_tab_in_front(app, window, db_path, tmp_path, monkeypatch):
    out = tmp_path / "out.csv"
    suggested = choose_file(monkeypatch, out)
    open_table(app, window, db_path)
    run_query(app, window, "SELECT 1 AS one")
    window.export_action.trigger()
    pump(app, lambda: "Exported 250 rows" in window.status_bar.currentMessage())
    window.tab_widget.setCurrentIndex(1)
    window.export_action.trigger()
    pump(app, lambda: "Exported 1 rows" in window.status_bar.currentMessage())
    assert suggested == ["order.csv", "query.csv"]
    assert out.read_text().split() == ["one", "1"]


def test_export_writes_rows_past_the_query_cap(app, window, db_path, tmp_path, errors, monkeypatch):
    monkeypatch.setattr(sb, "MAX_QUERY_ROWS", 100)
    out = tmp_path / "out.csv"
    choose_file(monkeypatch, out)
    assert window.load_database(db_path)
    window.tab_widget.setCurrentIndex(1)
    assert "first 100 rows" in run_query(app, window, 'SELECT id FROM "order" ORDER BY id')
    click(window.export_query_button)
    pump(app, lambda: "Exported 250 rows" in window.status_bar.currentMessage())
    assert out.read_text().split()[-1] == "250"
    assert not errors


@pytest.mark.parametrize("truncated", [False, True])
def test_query_export_cancelled_before_start(db_path, tmp_path, truncated):
    out = tmp_path / "out.csv"
    worker = sb.QueryExportWorker(db_path, str(out), "SELECT 1 AS id", ["id"], [(1,)], truncated)
    worker.cancel()
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        worker.export()
    assert not out.exists()
    assert not list(tmp_path.glob("*.part"))


def test_cancel_cached_query_export(app, window, db_path, tmp_path, errors, monkeypatch):
    out = tmp_path / "out.csv"
    out.write_bytes(b"original")
    choose_file(monkeypatch, out)
    assert window.load_database(db_path)
    window.tab_widget.setCurrentIndex(1)
    run_query(app, window, "SELECT 1 UNION ALL SELECT 2")

    # Hold the first row until the UI has requested cancellation.
    writing = threading.Event()
    resume = threading.Event()
    values = []

    def pause_write(value):
        values.append(value)
        writing.set()
        assert resume.wait(10)
        return value

    monkeypatch.setattr("ojdb_core.csv_value", pause_write)
    click(window.export_query_button)
    try:
        assert writing.wait(10)
        click(window.export_query_button)
    finally:
        resume.set()
    pump(app, lambda: not window.workers)
    assert values == [1]
    assert "Export cancelled" in window.status_bar.currentMessage()
    assert window.export_action.isEnabled() and window.export_query_button.isEnabled()
    assert out.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.part"))
    assert not errors


def test_endless_query_export_can_be_cancelled(app, window, db_path, tmp_path, errors, monkeypatch):
    monkeypatch.setattr(sb, "MAX_QUERY_ROWS", 100)
    folder = tmp_path / "exports"
    folder.mkdir()
    choose_file(monkeypatch, folder / "out.csv")
    assert window.load_database(db_path)
    window.tab_widget.setCurrentIndex(1)
    run_query(app, window,
              "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT n FROM r")
    click(window.export_query_button)
    assert window.export_query_button.text() == "Cancel Export"
    assert not window.export_action.isEnabled()
    pump(app, lambda: os.listdir(folder))  # It has started writing

    click(window.export_query_button)
    pump(app, lambda: "Export cancelled" in window.status_bar.currentMessage())
    pump(app, lambda: not window.workers)
    assert os.listdir(folder) == []
    assert window.export_query_button.text() == "Export..." and window.export_query_button.isEnabled()
    assert not errors


def test_runaway_query_can_be_cancelled(app, window, db_path):
    window.load_database(db_path)
    window.query_input.setPlainText(
        "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM r) SELECT count(*) FROM r")
    window.run_query()
    assert window.run_query_button.text() == "Cancel"
    pump(app, lambda: window.query_worker is not None and window.query_worker.conn is not None)
    time.sleep(0.2)
    
    window.run_or_cancel_query()
    pump(app, lambda: window.query_worker is None)
    assert "interrupt" in window.query_status.text().lower()
    assert window.run_query_button.text() == "Run"


def test_sample_database_is_current(tmp_path):
    """test.db must match what tools/make_test_db.py generates"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "make_test_db", os.path.join(os.path.dirname(SAMPLE_DB), "tools", "make_test_db.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fresh = tmp_path / "fresh.db"
    module.build(str(fresh))
    
    def dump(path):
        conn = sqlite3.connect(path)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()
    
    assert dump(SAMPLE_DB) == dump(str(fresh))


def test_tree_shows_views_indexes_and_foreign_keys(app, window):
    assert window.load_database(SAMPLE_DB)
    root = window.tree_widget.topLevelItem(0)
    assert tree_labels(root) == ["Tables (4)", "Views (2)", "Indexes (7)"]
    
    tables, views, indexes = (root.child(i) for i in range(3))
    assert tree_labels(tables) == ["customers", "order", "order_items", "products"]
    assert "customer_id: INTEGER (NOT NULL) (FK → customers.id)" in tree_labels(tables.child(1))
    assert "order_id: INTEGER (NOT NULL) (FK → order.id)" in tree_labels(tables.child(2))
    assert tree_labels(views) == ["customer_summary", "order_totals"]
    assert "idx_customers_email on customers (UNIQUE)" in tree_labels(indexes)
    
    # Views browse like tables
    window.tree_item_clicked(views.child(1), 0)
    pump(app, lambda: window.table_model.rowCount() == 100)
    assert window.table_model.columns[:2] == ["order_id", "customer"]
    assert window.total_rows_label.text() == "Total: 400 rows"


def test_follow_foreign_key(app, window, errors):
    assert window.load_database(SAMPLE_DB)
    window.select_table("order_items")
    pump(app, lambda: window.table_model.rowCount() == 100)
    
    model = window.table_model
    order_id_column = model.columns.index("order_id")
    # Find a row whose order id is a prefix of other ids, so a substring match would be wrong
    row = next(r for r in range(model.rowCount()) if model.rows[r][order_id_column] == 4)
    index = model.index(row, order_id_column)
    assert window.reference_for(window.table_view, index) == ("order", "id", 4)
    assert window.reference_for(window.table_view, model.index(row, 0)) is None  # id is not an FK
    
    window.follow_reference("order", "id", 4)
    pump(app, lambda: window.total_rows_label.text() == "Total: 1 rows")
    assert window.current_table == "order"
    assert window.table_model.rows[0][0] == 4
    assert window.column_combo.currentText() == "id" and window.exact_checkbox.isChecked()
    assert window.tree_widget.currentItem().text(0) == "order"
    
    # Unticking Exact falls back to a substring match
    window.exact_checkbox.setChecked(False)
    pump(app, lambda: window.total_rows_label.text() != "Total: 1 rows")
    assert int(window.total_rows_label.text().split()[1]) > 1
    
    window.clear_filter()
    pump(app, lambda: window.total_rows_label.text() == "Total: 400 rows")
    assert not errors


def test_cell_details(app, window):
    assert window.load_database(SAMPLE_DB)
    window.select_table("products")
    pump(app, lambda: window.table_model.rowCount() == 25)
    model = window.table_model
    assert not window.detail_dock.isVisible()
    
    image_column = model.columns.index("image")
    window.open_details(window.table_view, model.index(0, image_column))
    assert window.detail_dock.isVisible()
    assert window.detail_summary.text().startswith("image: BLOB, ")
    assert "16x16 image" in window.detail_summary.text()
    assert window.detail_image.isVisible()
    assert window.detail_text.toPlainText().startswith("00000000  89 50 4e 47")
    
    # Selecting another cell updates the pane; row 7 has no image
    window.table_view.setCurrentIndex(model.index(6, image_column))
    assert window.detail_summary.text() == "image: NULL"
    assert not window.detail_image.isVisible()
    
    window.select_table("customers")
    pump(app, lambda: window.table_model.columns[:1] == ["id"] and window.table_model.rowCount() == 60)
    assert window.detail_summary.text() == "Select a cell to see its full contents"
    prefs = window.table_model.columns.index("preferences")
    row = next(r for r in range(60) if window.table_model.rows[r][prefs])
    window.table_view.setCurrentIndex(window.table_model.index(row, prefs))
    assert "JSON text" in window.detail_summary.text()
    assert window.detail_text.toPlainText().startswith("{\n  ")


def test_drop_file_opens_database(app, window, db_path):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(db_path)])
    event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    window.dropEvent(event)
    assert window.db_path == db_path
    assert window.tree_widget.topLevelItem(0).text(0) == "gui test.db"


def make_db(path, script):
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.commit()
    conn.close()
    return str(path)


def test_long_text_is_cut_short_in_the_grid_only(app, window, tmp_path):
    body = "lorem ipsum " * 20000  # 240 KB on one line made every scroll step take ~0.7 s
    path = tmp_path / "long.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO docs (body) VALUES (?)", (body,))
    conn.commit()
    conn.close()
    assert window.load_database(str(path))
    window.select_table("docs")
    pump(app, lambda: window.table_model.rowCount() == 1)

    index = window.table_model.index(0, 1)
    assert window.table_model.data(index) == body[:DISPLAY_TEXT_LIMIT] + "…"
    # Copying and Cell Details still get all of it
    window.table_view.setCurrentIndex(index)
    sb.copy_selection(window.table_view)
    assert app.clipboard().text() == "1\t" + body
    window.open_details(window.table_view, index)
    assert window.detail_text.toPlainText() == body


@pytest.mark.parametrize("target", ["parent(code, n)", "PARENT"])
def test_follow_composite_key(app, window, tmp_path, errors, monkeypatch, target):
    path = make_db(tmp_path / "composite.db", f"""
        CREATE TABLE Parent (N INTEGER, Code TEXT, PRIMARY KEY(Code, N));
        CREATE TABLE child (num, tag, FOREIGN KEY(tag, num) REFERENCES {target});
        INSERT INTO Parent VALUES (1, 'x'), (2, 'x'), (2, 'y');
        INSERT INTO child VALUES (2, 'x'), (NULL, 'x'), (2, NULL);
    """)
    assert window.load_database(path)
    window.select_table("child")
    model, view = window.table_model, window.table_view
    pump(app, lambda: not window.workers)
    assert all("FK → Parent(Code, N)" in label for label in tree_labels(window.table_items["child"]))
    valid = model.rows.index((2, "x"))
    for col in (0, 1):
        ref = window.reference_for(view, model.index(valid, col))
        assert ref == ("Parent", ("Code", "N"), ("x", 2))
        for row, values in enumerate(model.rows):
            if None in values:
                assert window.reference_for(view, model.index(row, col)) is None
    assert window.reference_for(window.query_view, model.index(0, 0)) is None
    window.follow_reference(*ref)
    pump(app, lambda: not window.workers)
    assert model.rows == [(2, "x")]
    assert window.total_rows_label.text() == "Total: 1 rows"
    assert not window.next_button.isEnabled()
    assert window.key_label.isVisible() and "Code = 'x' AND N = 2" in window.key_label.text()
    window.header_clicked(1)
    window.rows_spinbox.setValue(10)
    window.refresh_database()
    pump(app, lambda: not window.workers)
    assert model.rows == [(2, "x")]

    out = tmp_path / "parent.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    window.export_data()
    pump(app, lambda: not window.workers)
    with out.open(newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [["N", "Code"], ["2", "x"]]

    window.search_input.setText("y")
    window.apply_filter()
    pump(app, lambda: not window.workers)
    assert model.rows == []
    window.clear_filter_button.click()
    pump(app, lambda: not window.workers)
    assert len(model.rows) == 3 and not window.key_label.isVisible()
    window.follow_reference(*ref)
    window.select_table("child")
    pump(app, lambda: not window.workers)
    assert len(model.rows) == 3 and not window.key_label.isVisible()
    assert not errors


@pytest.mark.parametrize("number", [1, 2])
def test_composite_menu_offers_each_constraint(app, window, tmp_path, monkeypatch, errors, number):
    path = make_db(tmp_path / "shared.db", """
        CREATE TABLE p (x, y, PRIMARY KEY(x, y));
        CREATE TABLE c (x, a, b, FOREIGN KEY(x, a) REFERENCES p,
                                 FOREIGN KEY(x, b) REFERENCES p);
        INSERT INTO p VALUES ('', 1), ('', 2), ('x', 2);
        INSERT INTO c VALUES ('', 1, 2);
    """)
    assert window.load_database(path)
    window.select_table("c")
    pump(app, lambda: not window.workers)

    def choose(menu, pos):
        actions = [a for a in menu.actions() if "Go to" in a.text()]
        assert len(actions) == 2
        assert all("x =" in a.text() for a in actions)
        next(a for a in actions if f"y = {number}" in a.text()).trigger()

    monkeypatch.setattr(sb.QMenu, "exec", choose)
    view = window.table_view
    window.show_cell_menu(view, view.visualRect(window.table_model.index(0, 0)).center())
    pump(app, lambda: not window.workers)
    assert window.table_model.rows == [("", number)]
    assert not errors


def test_follow_foreign_key_spelled_in_another_case(app, window, tmp_path, errors):
    path = make_db(tmp_path / "case.db", """
        CREATE TABLE Customers (ID INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, cust INTEGER REFERENCES customers(id));
        INSERT INTO Customers (name) VALUES ('a'), ('b'), ('c'), ('d');
        INSERT INTO orders (cust) VALUES (2);
    """)
    assert window.load_database(path)
    window.select_table("orders")
    pump(app, lambda: window.table_model.rowCount() == 1)
    reference = window.reference_for(window.table_view, window.table_model.index(0, 1))
    assert reference == ("Customers", "ID", 2)

    # This used to show every customer, with the column filter left on All Columns
    window.follow_reference(*reference)
    pump(app, lambda: window.table_model.columns == ["ID", "name"])
    assert window.table_model.rows == [(2, "b")]
    assert window.column_combo.currentText() == "ID"
    assert not errors


@needs_generated_columns
def test_sort_by_generated_column(app, window, tmp_path):
    path = make_db(tmp_path / "generated.db", """
        CREATE TABLE line (id INTEGER PRIMARY KEY, price REAL, qty INTEGER,
                           total REAL GENERATED ALWAYS AS (price * qty) VIRTUAL);
        INSERT INTO line (price, qty) VALUES (1.0, 50), (100.0, 1), (5.0, 3);
    """)
    assert window.load_database(path)
    table_item = window.tree_widget.topLevelItem(0).child(0).child(0)
    assert "total: REAL (GENERATED)" in tree_labels(table_item)

    window.select_table("line")
    pump(app, lambda: window.table_model.rowCount() == 3)
    window.header_clicked(3)
    window.header_clicked(3)
    # The header used to show a sort arrow while the rows stayed unsorted
    pump(app, lambda: [row[3] for row in window.table_model.rows] == [100.0, 50.0, 15.0])
    header = window.table_view.horizontalHeader()
    assert header.sortIndicatorSection() == 3
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder


def test_refresh_reloads_rows_and_keeps_the_view(app, window, db_path, errors):
    open_table(app, window, db_path)
    window.column_combo.setCurrentText("my col")
    window.search_input.setText("name1")
    pump(app, lambda: window.total_rows_label.text() == "Total: 111 rows")
    window.next_page()
    pump(app, lambda: window.table_model.headerData(0, Qt.Orientation.Vertical) == "101")

    # Another program changes the database
    conn = sqlite3.connect(db_path)
    conn.execute("""INSERT INTO "order" ("my col", qty) VALUES ('name1000', 1)""")
    conn.execute('ALTER TABLE "order" ADD COLUMN extra TEXT')
    conn.commit()
    conn.close()

    window.refresh_database()
    pump(app, lambda: window.total_rows_label.text() == "Total: 112 rows")
    assert window.page_label.text() == "Page 2 of 2"
    assert window.column_combo.currentText() == "my col"
    assert window.search_input.text() == "name1"
    assert window.table_model.columns[-1] == "extra" and "extra" in window.current_columns
    assert window.tree_widget.currentItem().text(0) == "order"
    assert not errors


def test_refresh_after_the_table_is_dropped(app, window, db_path, errors):
    open_table(app, window, db_path)
    conn = sqlite3.connect(db_path)
    conn.execute('DROP TABLE "order"')
    conn.commit()
    conn.close()

    window.refresh_database()
    for _ in range(20):  # Give a stray query the chance to report an error
        app.processEvents()
        time.sleep(0.01)
    assert window.current_table is None
    assert window.table_model.rowCount() == 0
    assert window.total_rows_label.text() == "" and not window.next_button.isEnabled()
    assert not window.export_action.isEnabled()
    assert not errors


def test_header_click_on_a_column_the_schema_does_not_list(app, window, db_path):
    open_table(app, window, db_path)
    # Another program adds a column, which the next page shows before a refresh
    conn = sqlite3.connect(db_path)
    conn.execute('ALTER TABLE "order" ADD COLUMN extra TEXT')
    conn.commit()
    conn.close()
    window.next_page()
    pump(app, lambda: window.table_model.columns[-1:] == ["extra"])

    window.header_clicked(4)
    for _ in range(20):
        app.processEvents()
        time.sleep(0.01)
    # The query can't sort on it until the structure is reread, so don't claim it does
    assert window.sort_column is None
    assert not window.table_view.horizontalHeader().isSortIndicatorShown()


def test_column_widths_survive_paging_and_sorting(app, window, db_path):
    open_table(app, window, db_path)
    window.table_view.setColumnWidth(1, 420)
    window.next_page()
    pump(app, lambda: window.table_model.headerData(0, Qt.Orientation.Vertical) == "101")
    window.header_clicked(2)
    pump(app, lambda: window.table_model.headerData(0, Qt.Orientation.Vertical) == "1")
    assert window.table_view.columnWidth(1) == 420


def test_desktop_identity(app):
    sb.configure_app(app)
    # Wayland compositors match the window to ojdb-viewer.desktop by this
    # name, for its icon and window rules; without it they see "python3"
    assert app.desktopFileName() == "ojdb-viewer"
    assert not app.windowIcon().isNull()


@pytest.mark.parametrize("requested, bundled_qt, expected", [
    (None, True, "xdgdesktopportal"),        # e.g. Hyprland: Qt picks a theme without dark mode
    ("qtengine", True, "xdgdesktopportal"),  # a distro theme the bundled Qt can't load
    ("kde", True, "kde"),                    # one it can, so it's left alone
    ("qtengine", False, "qtengine"),         # a distro Qt loads distro themes itself
])
def test_bundled_qt_follows_the_desktop_color_scheme(monkeypatch, requested, bundled_qt, expected):
    monkeypatch.setattr(sb.sys, "platform", "linux")
    monkeypatch.setattr(sb, "qt_is_bundled", lambda: bundled_qt)
    monkeypatch.setenv("QT_QPA_PLATFORMTHEME", requested or "")  # Restored after the test
    if requested is None:
        monkeypatch.delenv("QT_QPA_PLATFORMTHEME")
    sb.follow_desktop_color_scheme()
    assert os.environ.get("QT_QPA_PLATFORMTHEME") == expected


# A stock light theme (Fusion), and a dark one (Omarchy's Tokyo Night via qtengine)
THEMES = {
    "light": {"Window": "#efefef", "WindowText": "#000000", "Base": "#ffffff",
              "Text": "#000000", "PlaceholderText": "#80000000"},
    "dark": {"Window": "#13141c", "WindowText": "#a9b1d6", "Base": "#1a1b26",
             "Text": "#a9b1d6", "PlaceholderText": "#787e9a"},
}


@pytest.mark.parametrize("theme", THEMES)
def test_status_text_is_readable_in_light_and_dark_themes(app, tmp_path, errors, theme):
    assert sb.contrast_ratio(QColor("black"), QColor("white")) == pytest.approx(21)
    original = app.palette()
    palette = QPalette(original)
    for role, color in THEMES[theme].items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    app.setPalette(palette)
    QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(tmp_path / "config"))
    window = sb.SQLiteBrowser()
    try:
        window.set_query_status("no such table: x", is_error=True)
        # Hard-coded greys and red used to fall to ~3.2:1 on the dark theme
        for label in (window.total_rows_label, window.detail_summary, window.query_status):
            label.ensurePolished()
            text = label.palette().color(QPalette.ColorRole.WindowText)
            background = label.palette().color(QPalette.ColorRole.Window)
            assert sb.contrast_ratio(text, background) >= 4.5, label.text()
        # NULL and BLOB markers use the theme's own hint color
        model = window.table_model
        model.set_results([(None,)], ["value"])
        assert model.data(model.index(0, 0), Qt.ItemDataRole.ForegroundRole) == \
            palette.color(QPalette.ColorRole.PlaceholderText)
    finally:
        window.close()
        app.setPalette(original)
