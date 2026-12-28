#!/usr/bin/env python3
"""
OJDB Viewer (Our Jank Database Viewer)
A Python Qt6 application for browsing SQLite database files.
"""

import reprlib
import sys
import os
import threading
import time
import PyQt6
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                             QHBoxLayout, QPushButton, QTableView, QAbstractItemView,
                             QTreeWidget, QTreeWidgetItem, QSplitter, QFileDialog,
                             QMessageBox, QLineEdit, QLabel, QHeaderView, QTabWidget,
                             QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QStatusBar,
                             QCheckBox, QDockWidget, QMenu)
from PyQt6.QtCore import (Qt, QAbstractTableModel, QLibraryInfo, QModelIndex, QSettings, QThread,
                          QTimer, pyqtSignal)
from PyQt6.QtGui import QColor, QFont, QIcon, QKeySequence, QPalette, QPixmap, QShortcut

from ojdb_core import (build_table_queries, connect_readonly, csv_value, describe_value,
                       export_csv, export_query_csv, format_cell, read_structure,
                       validate_database, write_csv)


class DatabaseWorker(QThread):
    """Worker thread for database operations to prevent UI freezing"""
    data_ready = pyqtSignal(int, list, list, int)  # request_id, data, column_names, total_rows
    error_occurred = pyqtSignal(int, str)  # request_id, message
    
    def __init__(self, request_id, db_path, query, count_query, params=None):
        super().__init__()
        self.request_id = request_id
        self.db_path = db_path
        self.query = query
        self.count_query = count_query
        self.params = params or []
    
    def run(self):
        conn = None
        try:
            conn = connect_readonly(self.db_path)
            cursor = conn.cursor()
            cursor.execute(self.query, self.params)
            
            data = cursor.fetchall()
            column_names = [description[0] for description in cursor.description] if cursor.description else []
            
            cursor.execute(self.count_query, self.params)
            total_rows = cursor.fetchone()[0]
            
            self.data_ready.emit(self.request_id, data, column_names, total_rows)
        except Exception as e:
            self.error_occurred.emit(self.request_id, str(e))
        finally:
            if conn:
                conn.close()


class QueryWorker(QThread):
    """Worker thread that runs a user-written SQL statement"""
    query_done = pyqtSignal(int, list, list, bool, float)  # request_id, rows, column_names, truncated, seconds
    error_occurred = pyqtSignal(int, str)  # request_id, message
    
    def __init__(self, request_id, db_path, sql, max_rows):
        super().__init__()
        self.request_id = request_id
        self.db_path = db_path
        self.sql = sql
        self.max_rows = max_rows
        self.conn = None
    
    def cancel(self):
        """Abort the running statement; safe to call from the UI thread"""
        conn = self.conn
        if conn:
            try:
                conn.interrupt()
            except Exception:
                pass  # The query finished and closed the connection first
    
    def run(self):
        try:
            started = time.monotonic()
            self.conn = connect_readonly(self.db_path)
            cursor = self.conn.execute(self.sql)
            
            column_names = [description[0] for description in cursor.description] if cursor.description else []
            rows = cursor.fetchmany(self.max_rows + 1) if column_names else []
            truncated = len(rows) > self.max_rows
            
            self.query_done.emit(self.request_id, rows[:self.max_rows], column_names,
                                 truncated, time.monotonic() - started)
        except Exception as e:
            self.error_occurred.emit(self.request_id, str(e))
        finally:
            conn, self.conn = self.conn, None
            if conn:
                conn.close()


class ResultModel(QAbstractTableModel):
    """Read-only table model over a list of result rows"""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self.row_offset = 0
        self.placeholder_font = QFont()
        self.placeholder_font.setItalic(True)
    
    def set_results(self, rows, columns, row_offset=0):
        """Replace the model contents; row_offset numbers rows across pages"""
        self.beginResetModel()
        self.rows = rows
        self.columns = columns
        self.row_offset = row_offset
        self.endResetModel()
    
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)
    
    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)
    
    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        value = self.rows[index.row()][index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return format_cell(value)[0]
        # Distinguish NULL/BLOB markers from real text, in the theme's hint color
        if role == Qt.ItemDataRole.FontRole and format_cell(value)[1]:
            return self.placeholder_font
        if role == Qt.ItemDataRole.ForegroundRole and format_cell(value)[1]:
            return QApplication.palette().color(QPalette.ColorRole.PlaceholderText)
        return None
    
    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self.columns[section]
        return str(self.row_offset + section + 1)
    
    def value(self, index):
        """The raw database value behind a cell"""
        return self.rows[index.row()][index.column()]
    
    def copy_text(self, index):
        """Clipboard text for a cell: NULL is empty, BLOBs are hex"""
        return str(csv_value(self.rows[index.row()][index.column()]))


def create_result_view(model):
    """Create a read-only table view with Ctrl+C support"""
    view = QTableView()
    view.setModel(model)
    view.setAlternatingRowColors(True)
    view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    view.verticalHeader().setDefaultSectionSize(25)  # Row height
    copy_shortcut = QShortcut(QKeySequence.StandardKey.Copy, view)
    copy_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
    copy_shortcut.activated.connect(lambda: copy_selection(view))
    return view


def copy_selection(view):
    """Copy the selected cells to the clipboard as tab-separated text"""
    indexes = view.selectionModel().selectedIndexes()
    if not indexes:
        return
    model = view.model()
    rows = sorted({index.row() for index in indexes})
    columns = sorted({index.column() for index in indexes})
    selected = {(index.row(), index.column()) for index in indexes}
    lines = []
    for row in rows:
        lines.append("\t".join(
            model.copy_text(model.index(row, col)) if (row, col) in selected else ""
            for col in columns))
    QApplication.clipboard().setText("\n".join(lines))


def key_text(pairs):
    """Short display labels only. Navigation always uses the raw values."""
    return " AND ".join(f"{column} = {reprlib.repr(value)}" for column, value in pairs)


def size_columns(view, column_names):
    """Fit columns to their content within sensible limits"""
    header = view.horizontalHeader()
    
    # Auto-resize columns to content, but with constraints
    view.resizeColumnsToContents()
    
    # Set reasonable column width limits
    for col in range(len(column_names)):
        current_width = view.columnWidth(col)
        # Set minimum and maximum widths
        min_width = max(80, len(column_names[col]) * 8)  # Based on header text
        max_width = 300  # Maximum column width
        
        if current_width < min_width:
            view.setColumnWidth(col, min_width)
        elif current_width > max_width:
            view.setColumnWidth(col, max_width)
    
    # Set resize modes
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    
    # If we have extra space, distribute it among columns
    total_width = sum(view.columnWidth(col) for col in range(len(column_names)))
    available_width = view.viewport().width()
    
    if total_width < available_width and len(column_names) > 0:
        # Stretch the last column to fill remaining space
        header.setSectionResizeMode(len(column_names) - 1, QHeaderView.ResizeMode.Stretch)


class ExportWorker(QThread):
    """Worker thread that writes the current view to a CSV file"""
    export_done = pyqtSignal(str, int)  # out_path, row_count
    error_occurred = pyqtSignal(str)
    
    def __init__(self, db_path, out_path, **view):
        super().__init__()
        self.db_path = db_path
        self.out_path = out_path
        self.view = view
    
    def export(self):
        """Write the file; returns row count"""
        return export_csv(self.db_path, self.out_path, **self.view)
    
    def run(self):
        try:
            row_count = self.export()
            self.export_done.emit(self.out_path, row_count)
        except Exception as e:
            self.error_occurred.emit(str(e))


class QueryExportWorker(ExportWorker):
    """Worker thread that writes the results of a user-written query to a CSV file"""
    
    def __init__(self, db_path, out_path, sql, column_names, rows, truncated):
        super().__init__(db_path, out_path)
        self.sql = sql
        self.column_names = column_names
        self.rows = rows
        self.truncated = truncated
        self.cancelled = threading.Event()
    
    def cancel(self):
        """Abort the export; safe to call from the UI thread"""
        self.cancelled.set()
    
    def export(self):
        """Write the rows on screen, or run the query again if they aren't all there"""
        if self.truncated:
            return export_query_csv(self.db_path, self.out_path, self.sql,
                                    is_cancelled=self.cancelled.is_set)
        return write_csv(self.db_path, self.out_path, self.column_names, self.rows,
                         is_cancelled=self.cancelled.is_set)


def contrast_ratio(color, background):
    """WCAG contrast ratio between two opaque colors: 1 (none) to 21 (black on white)"""
    def luminance(c):
        def channel(value):
            value /= 255
            return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        return 0.2126 * channel(c.red()) + 0.7152 * channel(c.green()) + 0.0722 * channel(c.blue())
    lighter, darker = sorted((luminance(color), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def error_color(palette):
    """A red that reads well on the theme: dark red on light themes, light red on dark ones"""
    background = palette.color(QPalette.ColorRole.Window)
    return max((QColor("#c0392b"), QColor("#ff7b72")),
               key=lambda red: contrast_ratio(red, background))


MAX_RECENT_FILES = 10
MAX_QUERY_ROWS = 10000  # Cap on rows shown for a user-written query
APP_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DATABASE = os.path.join(APP_DIR, "test.db")
ICON_PATH = os.path.join(APP_DIR, "icon.png")


class SQLiteBrowser(QMainWindow):
    def __init__(self):
        super().__init__()
        self.db_path = None
        self.current_table = None
        self.current_offset = 0
        self.rows_per_page = 100
        self.updating_combo = False  # Flag to prevent recursion
        self.current_columns = []
        self.sort_column = None
        self.sort_descending = False
        self.request_id = 0  # Results from older requests are discarded
        self.workers = set()  # Keep running threads referenced until they finish
        self.settings = QSettings()
        self.query_request_id = 0
        self.query_worker = None
        self.query_sql = ""  # The statement last run
        self.query_result = None  # (sql, truncated) behind the rows in the query grid
        self.export_worker = None  # The export in progress; one at a time
        self.structure = {"tables": [], "views": [], "indexes": []}
        self.table_items = {}  # Table/view name -> tree item
        self.foreign_keys = {}  # Column of the current table -> complete constraints
        self.key_filter = ()
        self.sized_columns = None  # Column names the grid's widths were last fitted to
        
        # Debounce typing so each keystroke doesn't start a query
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(250)
        self.search_timer.timeout.connect(self.apply_filter)
        
        self.init_ui()
        
    def init_ui(self):
        self.setWindowTitle("OJDB Viewer (Our Jank Database Viewer)")
        self.setGeometry(100, 100, 1400, 900)  # Larger default window
        
        # Create menu bar
        self.create_menu_bar()
        
        # Create central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        # Create main layout
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(8, 8, 8, 8)  # Smaller margins
        main_layout.setSpacing(5)  # Minimal spacing
        
        # Create splitter for tree and content (no database info bar!)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)  # Prevent collapsing
        main_layout.addWidget(splitter)
        self.splitter = splitter
        
        # Create database tree widget
        self.tree_widget = QTreeWidget()
        self.tree_widget.setHeaderLabel("Database Structure")
        self.tree_widget.itemClicked.connect(self.tree_item_clicked)
        self.tree_widget.setMinimumWidth(250)  # Minimum width
        self.tree_widget.setMaximumWidth(400)  # Maximum width
        splitter.addWidget(self.tree_widget)
        
        # Create right panel with tabs
        self.tab_widget = QTabWidget()
        self.tab_widget.setMinimumWidth(600)  # Ensure adequate space for data
        splitter.addWidget(self.tab_widget)
        
        # Data tab
        self.create_data_tab()
        
        # Query tab
        self.create_query_tab()
        
        # Schema tab
        self.create_schema_tab()
        
        # Export acts on the tab in front
        self.tab_widget.currentChanged.connect(self.update_export_controls)
        
        # Set splitter proportions (tree: data = 1:3 ratio)
        splitter.setSizes([350, 1050])
        splitter.setStretchFactor(0, 0)  # Tree doesn't stretch
        splitter.setStretchFactor(1, 1)  # Data area stretches
        
        # Cell details dock, hidden until asked for
        self.create_detail_dock()
        
        # Open databases dropped onto the window
        self.setAcceptDrops(True)
        
        # Create status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        
        # Initialize status bar
        self.update_status_bar("No database loaded")
        
        # Restore window layout from the last session
        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)
        splitter_state = self.settings.value("splitterState")
        if splitter_state:
            self.splitter.restoreState(splitter_state)
        window_state = self.settings.value("windowState")
        if window_state:
            self.restoreState(window_state)
        
    
    def create_menu_bar(self):
        """Create the application menu bar"""
        menubar = self.menuBar()
        
        # File menu
        file_menu = menubar.addMenu('&File')
        
        # Open Database action
        open_action = file_menu.addAction('&Open Database...')
        open_action.setShortcut('Ctrl+O')
        open_action.setStatusTip('Open SQLite database file')
        open_action.triggered.connect(self.open_database)
        
        file_menu.addSeparator()
        
        # Recent files submenu
        self.recent_menu = file_menu.addMenu('Open &Recent')
        self.update_recent_menu()
        
        file_menu.addSeparator()
        
        # Exit action
        exit_action = file_menu.addAction('E&xit')
        exit_action.setShortcut('Ctrl+Q')
        exit_action.setStatusTip('Exit application')
        exit_action.triggered.connect(self.close)
        
        # Tools menu
        tools_menu = menubar.addMenu('&Tools')
        
        # Refresh action
        refresh_action = tools_menu.addAction('&Refresh')
        refresh_action.setShortcut('F5')
        refresh_action.setStatusTip('Refresh database structure')
        refresh_action.triggered.connect(self.refresh_database)
        
        tools_menu.addSeparator()
        
        # Export data action, enabled once the tab in front has something to export
        self.export_action = tools_menu.addAction('&Export Data...')
        self.export_action.setShortcut('Ctrl+E')
        self.export_action.setStatusTip('Export the current table view (all pages) or query results to CSV')
        self.export_action.triggered.connect(self.export_current_tab)
        self.export_action.setEnabled(False)
        
        # View menu
        view_menu = menubar.addMenu('&View')
        
        # Show/hide tree action
        toggle_tree_action = view_menu.addAction('&Toggle Database Tree')
        toggle_tree_action.setShortcut('Ctrl+T')
        toggle_tree_action.setStatusTip('Show/hide database structure tree')
        toggle_tree_action.triggered.connect(self.toggle_tree_visibility)
        self.view_menu = view_menu  # The cell details toggle is added once its dock exists
        
        # Help menu
        help_menu = menubar.addMenu('&Help')
        
        # Sample database, when it was installed alongside the app
        if os.path.exists(SAMPLE_DATABASE):
            sample_action = help_menu.addAction('Open &Sample Database')
            sample_action.setStatusTip('Open the test.db sample shipped with OJDB Viewer')
            sample_action.triggered.connect(lambda: self.load_database(SAMPLE_DATABASE))
            help_menu.addSeparator()
        
        # About action
        about_action = help_menu.addAction('&About')
        about_action.setStatusTip('About OJDB Viewer')
        about_action.triggered.connect(self.show_about)
    
    def recent_files(self):
        """Recently opened database paths, newest first"""
        files = self.settings.value("recentFiles") or []
        if isinstance(files, str):  # QSettings returns a bare string for one entry
            files = [files]
        return list(files)
    
    def add_recent_file(self, db_path):
        """Move db_path to the top of the recent files list"""
        files = [f for f in self.recent_files() if f != db_path]
        files.insert(0, db_path)
        self.settings.setValue("recentFiles", files[:MAX_RECENT_FILES])
        self.update_recent_menu()
    
    def remove_recent_file(self, db_path):
        """Drop db_path from the recent files list"""
        self.settings.setValue("recentFiles", [f for f in self.recent_files() if f != db_path])
        self.update_recent_menu()
    
    def clear_recent_files(self):
        """Empty the recent files list"""
        self.settings.setValue("recentFiles", [])
        self.update_recent_menu()
    
    def update_recent_menu(self):
        """Rebuild the recent files submenu"""
        self.recent_menu.clear()
        files = self.recent_files()
        if not files:
            self.recent_menu.addAction('No recent files').setEnabled(False)
            return
        
        for index, path in enumerate(files, start=1):
            action = self.recent_menu.addAction(f"&{index % 10}  {path.replace('&', '&&')}")
            action.setStatusTip(path)
            action.triggered.connect(lambda checked=False, p=path: self.open_recent_file(p))
        
        self.recent_menu.addSeparator()
        self.recent_menu.addAction('&Clear Recent Files').triggered.connect(self.clear_recent_files)
    
    def open_recent_file(self, db_path):
        """Open a recent file, forgetting it if it can no longer be opened"""
        if not self.load_database(db_path):
            self.remove_recent_file(db_path)
    
    def on_query_tab(self):
        """True while the Query tab is in front"""
        return self.tab_widget.currentIndex() == 1
    
    def update_export_controls(self):
        """Enable the export action and button when there is something to export"""
        idle = self.export_worker is None  # One export at a time
        has_results = self.query_result is not None
        self.export_action.setEnabled(
            idle and (has_results if self.on_query_tab() else self.current_table is not None))
        
        exporting_query = isinstance(self.export_worker, QueryExportWorker)
        self.export_query_button.setText("Cancel Export" if exporting_query else "Export...")
        self.export_query_button.setEnabled(exporting_query or (idle and has_results))
    
    def export_current_tab(self):
        """Export the query results from the Query tab, and the table view from the others"""
        if self.on_query_tab():
            self.export_query_results()
        else:
            self.export_data()
    
    def choose_export_path(self, name):
        """Ask where to save an export; returns "" if the user cancels"""
        default_dir = self.settings.value("exportDir") or os.path.dirname(self.db_path)
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Export Data", os.path.join(default_dir, f"{name}.csv"),
            "CSV Files (*.csv);;All Files (*)")
        if out_path:
            self.settings.setValue("exportDir", os.path.dirname(out_path))
        return out_path
    
    def start_export(self, worker, description):
        """Run an export worker"""
        worker.export_done.connect(self.export_finished)
        worker.error_occurred.connect(self.export_failed)
        worker.finished.connect(lambda w=worker: self.worker_finished(w))
        self.workers.add(worker)
        self.export_worker = worker
        self.update_export_controls()
        self.update_status_bar(f"Exporting {description}...", os.path.basename(self.db_path))
        worker.start()
    
    def export_or_cancel_query(self):
        """Export button doubles as Cancel while query results are being exported"""
        if isinstance(self.export_worker, QueryExportWorker):
            self.export_worker.cancel()
        else:
            self.export_query_results()
    
    def export_query_results(self):
        """Export every row of the last query's results to CSV"""
        if self.export_worker or not self.query_result:
            return
        # Taken before the dialog, in case a running query replaces them meanwhile
        db_path, (sql, truncated) = self.db_path, self.query_result
        column_names, rows = self.query_model.columns, self.query_model.rows
        out_path = self.choose_export_path("query")
        if out_path:
            self.start_export(
                QueryExportWorker(db_path, out_path, sql, column_names, rows, truncated),
                "query results")
    
    def export_data(self):
        """Export every row of the current view (filter and sort applied) to CSV"""
        if self.export_worker or not self.db_path or not self.current_table:
            return
        
        out_path = self.choose_export_path(self.current_table)
        if not out_path:
            return
        
        worker = ExportWorker(
            self.db_path, out_path,
            table=self.current_table, columns=self.current_columns,
            key_filter=self.key_filter,
            search_text=self.search_input.text(),
            selected_column=self.column_combo.currentText(),
            order_by=self.sort_column, descending=self.sort_descending,
            exact=self.exact_checkbox.isChecked())
        self.start_export(worker, f"'{self.current_table}'")
    
    def export_finished(self, out_path, row_count):
        """Report a completed export"""
        self.export_worker = None
        self.update_export_controls()
        db_name = os.path.basename(self.db_path) if self.db_path else None
        self.update_status_bar(f"Exported {row_count} rows to {out_path}", db_name)
    
    def export_failed(self, error_message):
        """Report a failed or cancelled export"""
        worker, self.export_worker = self.export_worker, None
        self.update_export_controls()
        if isinstance(worker, QueryExportWorker) and worker.cancelled.is_set():
            self.update_status_bar("Export cancelled", os.path.basename(self.db_path))
            return
        QMessageBox.critical(self, "Export Error", f"Failed to export data:\n{error_message}")
    
    def refresh_database(self):
        """Reread the structure and schema, and reload the rows on screen"""
        if not self.db_path:
            return
        self.populate_tree()
        self.load_schema()
        if self.current_table in self.table_items:
            # Pick up added or dropped columns, keeping the column filter if it still exists
            column = self.column_combo.currentText()
            self.update_column_combo()
            self.updating_combo = True
            self.column_combo.setCurrentText(column)
            self.updating_combo = False
            self.tree_widget.setCurrentItem(self.table_items[self.current_table])
            self.load_table_data()  # Same search, sort and page
        elif self.current_table:
            self.clear_table()  # It was dropped
        self.update_status_bar("Database refreshed", os.path.basename(self.db_path))
    
    def toggle_tree_visibility(self):
        """Toggle the visibility of the database tree"""
        self.tree_widget.setVisible(not self.tree_widget.isVisible())
    
    def show_about(self):
        """Show about dialog"""
        QMessageBox.about(self, "About OJDB Viewer (Our Jank Database Viewer)", 
                         "OJDB Viewer v1.0\n\n"
                         "A Python Qt6 application for browsing SQLite databases.\n\n"
                         "Features:\n"
                         "• Browse database structure\n"
                         "• View table data with pagination\n"
                         "• Search and filter data\n"
                         "• Run read-only SQL queries\n"
                         "• Inspect cells and follow foreign keys\n"
                         "• Export data and query results to CSV\n"
                         "• View database schema\n\n"
                         "Built with Python and PyQt6")
    
    def create_data_tab(self):
        """Create the data viewing tab"""
        data_widget = QWidget()
        layout = QVBoxLayout(data_widget)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        
        # Search and filter controls
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(10)
        
        filter_layout.addWidget(QLabel("Search:"))
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Enter search term...")
        self.search_input.textChanged.connect(self.search_timer.start)
        self.search_input.setMinimumWidth(200)
        filter_layout.addWidget(self.search_input)
        
        filter_layout.addWidget(QLabel("Column:"))
        self.column_combo = QComboBox()
        self.column_combo.currentTextChanged.connect(self.apply_filter)
        self.column_combo.setMinimumWidth(150)
        filter_layout.addWidget(self.column_combo)
        
        self.exact_checkbox = QCheckBox("Exact")
        self.exact_checkbox.setToolTip("Match the whole value instead of part of it")
        self.exact_checkbox.toggled.connect(self.apply_filter)
        filter_layout.addWidget(self.exact_checkbox)
        
        self.clear_filter_button = QPushButton("Clear")
        self.clear_filter_button.clicked.connect(self.clear_filter)
        self.clear_filter_button.setMaximumWidth(80)
        filter_layout.addWidget(self.clear_filter_button)
        
        filter_layout.addStretch()
        layout.addLayout(filter_layout)

        self.key_label = QLabel()
        self.key_label.setTextFormat(Qt.TextFormat.PlainText)
        self.key_label.setWordWrap(True)
        self.key_label.hide()
        layout.addWidget(self.key_label)
        
        # Table view
        self.table_model = ResultModel(self)
        self.table_view = create_result_view(self.table_model)
        # Sorting is done in SQL so it covers the whole table, not just this page
        self.table_view.setSortingEnabled(False)
        self.table_view.horizontalHeader().setSectionsClickable(True)
        self.table_view.horizontalHeader().sectionClicked.connect(self.header_clicked)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.connect_cell_actions(self.table_view)
        layout.addWidget(self.table_view)
        
        # Pagination controls
        pagination_layout = QHBoxLayout()
        pagination_layout.setSpacing(10)
        
        self.prev_button = QPushButton("◀ Previous")
        self.prev_button.clicked.connect(self.previous_page)
        self.prev_button.setEnabled(False)
        self.prev_button.setMaximumWidth(100)
        pagination_layout.addWidget(self.prev_button)
        
        self.page_label = QLabel("Page 1")
        self.page_label.setMinimumWidth(80)
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pagination_layout.addWidget(self.page_label)
        
        self.next_button = QPushButton("Next ▶")
        self.next_button.clicked.connect(self.next_page)
        self.next_button.setEnabled(False)
        self.next_button.setMaximumWidth(100)
        pagination_layout.addWidget(self.next_button)
        
        pagination_layout.addWidget(QLabel("Rows per page:"))
        self.rows_spinbox = QSpinBox()
        self.rows_spinbox.setRange(10, 1000)
        self.rows_spinbox.setValue(100)
        self.rows_spinbox.valueChanged.connect(self.change_rows_per_page)
        self.rows_spinbox.setMaximumWidth(80)
        pagination_layout.addWidget(self.rows_spinbox)
        
        pagination_layout.addStretch()
        
        self.total_rows_label = QLabel("")
        self.total_rows_label.setStyleSheet("font-weight: bold;")
        pagination_layout.addWidget(self.total_rows_label)
        
        layout.addLayout(pagination_layout)
        
        self.tab_widget.addTab(data_widget, "Data")
    
    def create_query_tab(self):
        """Create the SQL query tab"""
        query_widget = QWidget()
        layout = QVBoxLayout(query_widget)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        
        query_splitter = QSplitter(Qt.Orientation.Vertical)
        query_splitter.setChildrenCollapsible(False)
        layout.addWidget(query_splitter)
        
        # Editor with run controls
        editor_widget = QWidget()
        editor_layout = QVBoxLayout(editor_widget)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(8)
        
        self.query_input = QPlainTextEdit()
        self.query_input.setFont(QFont("Courier", 10))
        self.query_input.setPlaceholderText(
            "Write a single SQL statement and press Ctrl+Enter to run it.\n"
            "The database is opened read-only, so statements that modify it will fail.")
        editor_layout.addWidget(self.query_input)
        
        controls_layout = QHBoxLayout()
        controls_layout.setSpacing(10)
        
        self.run_query_button = QPushButton("Run")
        self.run_query_button.setToolTip("Run the statement (Ctrl+Enter)")
        self.run_query_button.clicked.connect(self.run_or_cancel_query)
        self.run_query_button.setMaximumWidth(100)
        controls_layout.addWidget(self.run_query_button)
        
        self.query_status = QLabel("")
        self.query_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.query_status.setWordWrap(True)
        controls_layout.addWidget(self.query_status, 1)
        
        self.export_query_button = QPushButton("Export...")
        self.export_query_button.setToolTip(
            f"Save every row of these results to CSV, including any past the {MAX_QUERY_ROWS:,} shown")
        self.export_query_button.clicked.connect(self.export_or_cancel_query)
        self.export_query_button.setEnabled(False)
        controls_layout.addWidget(self.export_query_button)
        
        editor_layout.addLayout(controls_layout)
        query_splitter.addWidget(editor_widget)
        
        for keys in ("Ctrl+Return", "Ctrl+Enter"):
            shortcut = QShortcut(QKeySequence(keys), self.query_input)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(self.run_query)
        
        # Results
        self.query_model = ResultModel(self)
        self.query_view = create_result_view(self.query_model)
        self.connect_cell_actions(self.query_view)
        query_splitter.addWidget(self.query_view)
        
        query_splitter.setSizes([200, 500])
        query_splitter.setStretchFactor(0, 0)
        query_splitter.setStretchFactor(1, 1)
        
        self.tab_widget.addTab(query_widget, "Query")
    
    def set_query_status(self, message, is_error=False):
        """Show a message beside the Run button, in red for errors"""
        self.query_status.setStyleSheet(
            f"color: {error_color(self.palette()).name()};" if is_error else "")
        self.query_status.setText(message)
    
    def run_or_cancel_query(self):
        """Run button doubles as Cancel while a query is running"""
        if self.query_worker:
            self.query_worker.cancel()
        else:
            self.run_query()
    
    def run_query(self):
        """Run the statement in the query editor"""
        if self.query_worker:
            return
        if not self.db_path:
            self.set_query_status("No database loaded", is_error=True)
            return
        sql = self.query_input.toPlainText().strip()
        if not sql:
            return
        
        self.query_request_id += 1
        self.query_sql = sql
        worker = QueryWorker(self.query_request_id, self.db_path, sql, MAX_QUERY_ROWS)
        worker.query_done.connect(self.query_finished)
        worker.error_occurred.connect(self.query_failed)
        worker.finished.connect(lambda w=worker: self.query_worker_finished(w))
        self.workers.add(worker)
        self.query_worker = worker
        self.run_query_button.setText("Cancel")
        self.set_query_status("Running...")
        worker.start()
    
    def query_worker_finished(self, worker):
        """Re-arm the Run button once the query thread has stopped"""
        if self.query_worker is worker:
            self.query_worker = None
            self.run_query_button.setText("Run")
        self.worker_finished(worker)
    
    def query_finished(self, request_id, rows, column_names, truncated, seconds):
        """Show query results unless the database changed underneath them"""
        if request_id != self.query_request_id:
            return
        self.query_model.set_results(rows, column_names)
        self.query_result = (self.query_sql, truncated) if column_names else None
        self.update_export_controls()
        size_columns(self.query_view, column_names)
        
        if not column_names:
            message = f"Statement returned no result set ({seconds:.3f}s)"
        elif truncated:
            message = f"Showing first {len(rows)} rows ({seconds:.3f}s) - add a LIMIT to narrow the results"
        else:
            message = f"{len(rows)} rows ({seconds:.3f}s)"
        self.set_query_status(message)
    
    def query_failed(self, request_id, error_message):
        """Show a query error inline rather than in a popup"""
        if request_id == self.query_request_id:
            self.set_query_status(error_message, is_error=True)
    
    def create_detail_dock(self):
        """Create the dock that shows the full contents of one cell"""
        self.detail_dock = QDockWidget("Cell Details", self)
        self.detail_dock.setObjectName("cellDetailsDock")
        
        detail_widget = QWidget()
        layout = QVBoxLayout(detail_widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        
        self.detail_summary = QLabel("Select a cell to see its full contents")
        self.detail_summary.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.detail_summary)
        
        self.detail_image = QLabel()
        self.detail_image.hide()
        layout.addWidget(self.detail_image)
        
        self.detail_text = QPlainTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setFont(QFont("Courier", 10))
        layout.addWidget(self.detail_text)
        
        self.detail_dock.setWidget(detail_widget)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.detail_dock)
        self.detail_dock.hide()
        
        toggle_details_action = self.detail_dock.toggleViewAction()
        toggle_details_action.setText('Cell &Details')
        toggle_details_action.setShortcut('Ctrl+D')
        toggle_details_action.setStatusTip('Show/hide the full contents of the selected cell')
        self.view_menu.addAction(toggle_details_action)
        # Fill the pane in when it is opened with a cell already selected
        self.detail_dock.visibilityChanged.connect(lambda visible: visible and self.refresh_details())
    
    def connect_cell_actions(self, view):
        """Wire a result view up to the details dock and the cell context menu"""
        view.selectionModel().currentChanged.connect(
            lambda current, previous, v=view: self.show_details(v, current))
        view.model().modelReset.connect(lambda v=view: self.show_details(v, QModelIndex()))
        view.doubleClicked.connect(lambda index, v=view: self.open_details(v, index))
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        view.customContextMenuRequested.connect(lambda pos, v=view: self.show_cell_menu(v, pos))
    
    def refresh_details(self):
        """Show the current cell of whichever result view is on screen"""
        view = self.query_view if self.on_query_tab() else self.table_view
        self.show_details(view, view.currentIndex())
    
    def open_details(self, view, index):
        """Open the details dock on a cell"""
        self.detail_dock.show()
        self.show_details(view, index)
    
    def show_details(self, view, index):
        """Fill the details dock from a cell"""
        if not self.detail_dock.isVisible():
            return
        self.detail_image.hide()
        if not index.isValid():
            self.detail_summary.setText("Select a cell to see its full contents")
            self.detail_text.setPlainText("")
            return
        
        model = view.model()
        value = model.value(index)
        summary, text = describe_value(value)
        
        if isinstance(value, (bytes, bytearray)):
            pixmap = QPixmap()
            if pixmap.loadFromData(bytes(value)):
                summary += f", {pixmap.width()}x{pixmap.height()} image"
                # Keep previews a sensible size: shrink photos, enlarge icons
                longest = max(pixmap.width(), pixmap.height())
                if longest > 256:
                    pixmap = pixmap.scaled(256, 256, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation)
                elif longest < 64:
                    pixmap = pixmap.scaled(64, 64, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.FastTransformation)
                self.detail_image.setPixmap(pixmap)
                self.detail_image.show()
        
        self.detail_summary.setText(f"{model.columns[index.column()]}: {summary}")
        self.detail_text.setPlainText(text)
    
    def references_for(self, view, index):
        """Yield complete parent lookups for this cell, including overlapping keys."""
        model = self.table_model
        if view is not self.table_view or not index.isValid() or index.model() is not model:
            return
        row = dict(zip(model.columns, model.rows[index.row()]))
        for fk in self.foreign_keys.get(model.columns[index.column()], ()):
            values = tuple(row.get(name) for name in fk.columns)
            if None in values:
                continue  # SQLite requires no parent if any child component is NULL.
            if len(values) == 1:
                yield fk.table, fk.targets[0], values[0]
            else:
                yield fk.table, fk.targets, values

    def reference_for(self, view, index):
        """The unique (table, column, value) lookup, or None if absent or ambiguous."""
        references = list(self.references_for(view, index))
        return references[0] if len(references) == 1 else None
    
    def show_cell_menu(self, view, pos):
        """Context menu for a result cell"""
        index = view.indexAt(pos)
        if not index.isValid():
            return
        
        menu = QMenu(view)
        menu.addAction("&Copy").triggered.connect(lambda: copy_selection(view))
        menu.addAction("View Cell &Details").triggered.connect(lambda: self.open_details(view, index))
        
        for i, reference in enumerate(self.references_for(view, index)):
            if i == 0:
                menu.addSeparator()
            table, column, value = reference
            condition = (key_text(zip(column, value)) if isinstance(column, tuple)
                         else f"{column} = {value}")
            label = f"{table} where {condition}".replace("&", "&&")
            action = menu.addAction(f"&Go to {label}")
            action.triggered.connect(lambda checked, ref=reference: self.follow_reference(*ref))
        
        menu.exec(view.viewport().mapToGlobal(pos))
    
    def follow_reference(self, table, column, value):
        """Jump to the row a foreign key points at"""
        if isinstance(column, tuple):
            if column and len(column) == len(value):
                self.select_table(table, search_text="", key_filter=tuple(zip(column, value)))
        else:
            self.select_table(table, column=column, search_text=str(value), exact=True)
    
    def dragEnterEvent(self, event):
        """Accept files dragged onto the window"""
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
    
    def dropEvent(self, event):
        """Open the first dropped file as a database"""
        for url in event.mimeData().urls():
            if url.isLocalFile():
                event.acceptProposedAction()
                self.load_database(url.toLocalFile())
                break
    
    def create_schema_tab(self):
        """Create the schema viewing tab"""
        self.schema_text = QTextEdit()
        self.schema_text.setReadOnly(True)
        self.schema_text.setFont(QFont("Courier", 10))
        self.tab_widget.addTab(self.schema_text, "Schema")
    
    def open_database(self):
        """Open file dialog to select database"""
        # Start in the folder of the most recent database
        recent = self.recent_files()
        start_dir = os.path.dirname(recent[0]) if recent else ""
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Open SQLite Database", start_dir, "SQLite Files (*.db *.sqlite *.sqlite3);;All Files (*)")
        
        if file_path:
            self.load_database(file_path)
    
    def update_status_bar(self, message, db_name=None):
        """Update status bar with database info and current message"""
        if db_name:
            status_text = f"Database: {db_name} | {message}"
        else:
            status_text = message
        self.status_bar.showMessage(status_text)
    
    def load_database(self, db_path):
        """Load database and populate tree; returns True on success"""
        try:
            validate_database(db_path)
            
            self.db_path = os.path.abspath(db_path)
            self.query_result = None
            self.clear_table()  # Also drops results still in flight for the old database
            # Results from the previous database no longer apply
            self.query_request_id += 1
            if self.query_worker:
                self.query_worker.cancel()
            self.query_model.set_results([], [])
            self.set_query_status("")
            self.add_recent_file(self.db_path)
            db_name = os.path.basename(db_path)
            self.populate_tree()
            self.load_schema()
            self.update_status_bar(f"Loaded successfully", db_name)
            return True
            
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to open database:\n{str(e)}")
            return False
    
    def clear_table(self):
        """Show no table: empty grid, column list and page counts"""
        self.current_table = None
        self.current_columns = []
        self.foreign_keys = {}
        self.set_key_filter(())
        self.request_id += 1  # Drop results still in flight
        self.table_model.set_results([], [])
        self.updating_combo = True
        self.column_combo.clear()
        self.updating_combo = False
        self.page_label.setText("Page 1")
        self.total_rows_label.setText("")
        self.prev_button.setEnabled(False)
        self.next_button.setEnabled(False)
        self.update_export_controls()

    def populate_tree(self):
        """Populate tree widget with database structure"""
        if not self.db_path:
            return
        
        self.tree_widget.clear()
        self.table_items = {}
        
        try:
            self.structure = read_structure(self.db_path)
        except Exception as e:
            self.structure = {"tables": [], "views": [], "indexes": []}
            QMessageBox.critical(self, "Error", f"Failed to read database structure:\n{str(e)}")
            return
        
        # Create root item
        root = QTreeWidgetItem(self.tree_widget)
        root.setText(0, os.path.basename(self.db_path))
        root.setExpanded(True)
        
        # Tables and views are both browsable, so they share an item type
        for label, key in (("Tables", "tables"), ("Views", "views")):
            entries = self.structure[key]
            if key == "views" and not entries:
                continue
            group_item = QTreeWidgetItem(root)
            group_item.setText(0, f"{label} ({len(entries)})")
            group_item.setExpanded(True)
            
            for entry in entries:
                table_item = QTreeWidgetItem(group_item)
                table_item.setText(0, entry["name"])
                table_item.setData(0, Qt.ItemDataRole.UserRole, {'type': 'table', 'name': entry["name"]})
                self.table_items[entry["name"]] = table_item
                
                for column in entry["columns"]:
                    is_pk = " (PK)" if column["pk"] else ""
                    is_nullable = " (NOT NULL)" if column["not_null"] else ""
                    is_generated = " (GENERATED)" if column["generated"] else ""
                    is_fk = ""
                    for fk in column["references"]:
                        if len(fk.targets) == 1:
                            is_fk += f" (FK → {fk.table}.{fk.targets[0]})"
                        else:
                            is_fk += f" (FK → {fk.table}({', '.join(fk.targets)}))"

                    column_item = QTreeWidgetItem(table_item)
                    column_item.setText(0, f"{column['name']}: {column['type']}"
                                           f"{is_pk}{is_nullable}{is_generated}{is_fk}")
                    column_item.setData(0, Qt.ItemDataRole.UserRole,
                                        {'type': 'column', 'table': entry["name"], 'name': column["name"]})
        
        indexes = self.structure["indexes"]
        if indexes:
            indexes_item = QTreeWidgetItem(root)
            indexes_item.setText(0, f"Indexes ({len(indexes)})")
            
            for index in indexes:
                is_unique = " (UNIQUE)" if index["unique"] else ""
                index_item = QTreeWidgetItem(indexes_item)
                index_item.setText(0, f"{index['name']} on {index['table']}{is_unique}")
                for column_name in index["columns"]:
                    QTreeWidgetItem(index_item).setText(0, column_name)
    
    def load_schema(self):
        """Load database schema into schema tab"""
        if not self.db_path:
            return
        
        try:
            conn = connect_readonly(self.db_path)
            cursor = conn.cursor()
            
            cursor.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name")
            schema_statements = cursor.fetchall()
            
            schema_text = "-- Database Schema\n\n"
            for sql, in schema_statements:
                schema_text += sql + ";\n\n"
            
            self.schema_text.setPlainText(schema_text)
            conn.close()
            
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to load schema:\n{str(e)}")
    
    def tree_item_clicked(self, item, column):
        """Handle tree item click"""
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data and data.get('type') == 'table':
            self.select_table(data['name'])
    
    def set_key_filter(self, pairs):
        """Keep composite navigation separate from the editable text search."""
        self.key_filter = pairs
        self.key_label.setText("Foreign key: " + key_text(pairs))
        self.key_label.setVisible(bool(pairs))

    def select_table(self, name, column=None, search_text=None, exact=False, key_filter=()):
        """Show a table or view, optionally filtered.
        
        search_text=None keeps whatever is in the search box.
        """
        self.set_key_filter(key_filter)
        self.current_table = name
        self.current_offset = 0
        self.sort_column = None
        self.sort_descending = False
        self.update_column_combo()
        
        # Set the filter widgets without each one triggering its own reload
        self.updating_combo = True
        if search_text is not None:
            self.search_input.setText(search_text)
        if column in self.current_columns:
            self.column_combo.setCurrentText(column)
        self.exact_checkbox.setChecked(exact)
        self.updating_combo = False
        
        if name in self.table_items:
            self.tree_widget.setCurrentItem(self.table_items[name])
        self.load_table_data()
        self.tab_widget.setCurrentIndex(0)  # Switch to data tab
        self.update_export_controls()
    
    def load_table_data(self):
        """Load data for current table"""
        if not self.db_path or not self.current_table:
            return
        
        self.search_timer.stop()
        
        query, count_query, params = build_table_queries(
            self.current_table, self.current_columns,
            key_filter=self.key_filter,
            search_text=self.search_input.text(),
            selected_column=self.column_combo.currentText(),
            order_by=self.sort_column, descending=self.sort_descending,
            limit=self.rows_per_page, offset=self.current_offset,
            exact=self.exact_checkbox.isChecked())
        
        # Execute query in worker thread
        self.request_id += 1
        worker = DatabaseWorker(self.request_id, self.db_path, query, count_query, params)
        worker.data_ready.connect(self.handle_results)
        worker.error_occurred.connect(self.handle_error)
        worker.finished.connect(lambda w=worker: self.worker_finished(w))
        self.workers.add(worker)
        worker.start()
    
    def worker_finished(self, worker):
        """Release a finished worker thread"""
        self.workers.discard(worker)
        worker.deleteLater()
    
    def handle_results(self, request_id, data, column_names, total_rows):
        """Show query results unless a newer request has superseded them"""
        if request_id != self.request_id:
            return
        self.populate_table(data, column_names)
        self.update_pagination_info(total_rows)
    
    def handle_error(self, request_id, error_message):
        """Show a query error unless a newer request has superseded it"""
        if request_id == self.request_id:
            self.show_error(error_message)
    
    def header_clicked(self, index):
        """Sort by the clicked column, toggling direction on repeat clicks"""
        if not self.current_table or index >= len(self.table_model.columns):
            return
        column = self.table_model.columns[index]
        if column not in self.current_columns:
            return  # The query can't sort on a column the schema doesn't list; don't pretend
        if column == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = False
        self.current_offset = 0
        self.load_table_data()
    
    def populate_table(self, data, column_names):
        """Show a page of table data"""
        self.table_model.set_results(data, column_names, self.current_offset)
        # Fit the columns when a different set is shown, but keep the widths
        # the user chose while they page, sort and search
        if column_names != self.sized_columns:
            size_columns(self.table_view, column_names)
            # An empty page has nothing to measure, so fit again once rows arrive
            self.sized_columns = column_names if data else None
        
        # Show which column the query is sorted by
        header = self.table_view.horizontalHeader()
        if self.sort_column in column_names:
            header.setSortIndicator(column_names.index(self.sort_column),
                                    Qt.SortOrder.DescendingOrder if self.sort_descending else Qt.SortOrder.AscendingOrder)
            header.setSortIndicatorShown(True)
        else:
            header.setSortIndicatorShown(False)
        
        # Update status with database info
        db_name = os.path.basename(self.db_path) if self.db_path else "Unknown"
        message = f"Loaded {len(data)} rows from table '{self.current_table}'"
        self.update_status_bar(message, db_name)
    
    def update_column_combo(self):
        """Update column combo box with current table columns"""
        if not self.db_path or not self.current_table:
            return
        
        entry = next((e for e in self.structure["tables"] + self.structure["views"]
                      if e["name"] == self.current_table), None)
        columns = entry["columns"] if entry else []
        self.current_columns = [column["name"] for column in columns]
        self.foreign_keys = {column["name"]: column["references"] for column in columns
                             if column["references"]}
        
        # Set flag to prevent recursion
        self.updating_combo = True
        self.column_combo.clear()
        self.column_combo.addItem("All Columns")
        self.column_combo.addItems(self.current_columns)
        self.updating_combo = False
    
    def update_pagination_info(self, total_rows):
        """Update pagination controls with total count"""
        current_page = (self.current_offset // self.rows_per_page) + 1
        total_pages = max(1, (total_rows + self.rows_per_page - 1) // self.rows_per_page)
        
        self.page_label.setText(f"Page {current_page} of {total_pages}")
        self.total_rows_label.setText(f"Total: {total_rows} rows")
        
        self.prev_button.setEnabled(self.current_offset > 0)
        self.next_button.setEnabled(self.current_offset + self.rows_per_page < total_rows)
    
    def previous_page(self):
        """Go to previous page"""
        if self.current_offset > 0:
            self.current_offset = max(0, self.current_offset - self.rows_per_page)
            self.load_table_data()
    
    def next_page(self):
        """Go to next page"""
        self.current_offset += self.rows_per_page
        self.load_table_data()
    
    def change_rows_per_page(self, value):
        """Change number of rows per page"""
        self.rows_per_page = value
        self.current_offset = 0
        if self.current_table:
            self.load_table_data()
    
    def apply_filter(self):
        """Apply search filter"""
        if self.current_table and not self.updating_combo:
            self.current_offset = 0
            self.load_table_data()
    
    def clear_filter(self):
        """Clear search filter"""
        self.set_key_filter(())
        self.updating_combo = True  # Reload once below, not once per widget
        self.search_input.clear()
        self.column_combo.setCurrentIndex(0)
        self.exact_checkbox.setChecked(False)
        self.updating_combo = False
        if self.current_table:
            self.current_offset = 0
            self.load_table_data()
    
    def show_error(self, error_message):
        """Show error message"""
        QMessageBox.critical(self, "Database Error", error_message)
    
    def closeEvent(self, event):
        """Let running queries finish so their threads aren't destroyed mid-run"""
        self.search_timer.stop()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitterState", self.splitter.saveState())
        self.settings.setValue("windowState", self.saveState())
        for worker in list(self.workers):
            if hasattr(worker, "cancel"):
                worker.cancel()  # Don't let a runaway query block exit
            worker.wait()
        super().closeEvent(event)


# Platform themes the Qt bundled in pip's PyQt6 wheel can load: the plugins the
# wheel ships, and the themes built into Qt itself
BUNDLED_QT_THEMES = {"xdgdesktopportal", "flatpak", "snap", "gtk3", "gnome", "kde", "generic"}


def qt_is_bundled():
    """True when PyQt6 runs on the copy of Qt in its own wheel, as pip installs it"""
    plugins = os.path.realpath(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
    return plugins.startswith(os.path.realpath(os.path.dirname(PyQt6.__file__)) + os.sep)


def follow_desktop_color_scheme():
    """Let the Qt bundled with pip's PyQt6 follow the desktop's light/dark setting.

    That Qt only has the theme plugins its wheel ships, so it can't load a
    distro theme such as Omarchy's qtengine or qt6ct, and on desktops like
    Hyprland it falls back to a theme that ignores dark mode. The XDG desktop
    portal theme reads the setting instead. Must run before the QApplication
    exists.
    """
    if (sys.platform.startswith("linux")
            and os.environ.get("QT_QPA_PLATFORMTHEME", "") not in BUNDLED_QT_THEMES
            and qt_is_bundled()):
        os.environ["QT_QPA_PLATFORMTHEME"] = "xdgdesktopportal"


def configure_app(app):
    """Names for the settings file, and the identity the desktop knows the app by"""
    app.setApplicationName("OJDB Viewer")
    app.setApplicationVersion("1.0")
    app.setOrganizationName("OJDB Viewer")
    # Wayland compositors match windows to ojdb-viewer.desktop by this name,
    # for its icon and window rules; without it the app id is "python3"
    app.setDesktopFileName("ojdb-viewer")
    if os.path.exists(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))


def main():
    follow_desktop_color_scheme()  # Must come before the QApplication
    app = QApplication(sys.argv)
    configure_app(app)

    window = SQLiteBrowser()
    window.show()
    
    # Open a database passed on the command line (e.g. via "Open With")
    args = app.arguments()[1:]
    if args:
        window.load_database(args[0])
    
    sys.exit(app.exec())


if __name__ == "__main__":
    main() 