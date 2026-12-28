# OJDB Viewer (Our Jank Database Viewer)

A Python Qt6 application for browsing and exploring SQLite database files.

## Features

- **Open any SQLite database file** - Browse .db, .sqlite, .sqlite3 files
- **Database structure view** - See tables, views, indexes, columns and foreign keys in a tree view
- **Data browsing** - View table contents with pagination
- **Search and filtering** - Search within specific columns or across all text columns
- **Cell details** - Inspect long text, pretty-printed JSON, and BLOBs as a hex dump with image preview
- **Foreign key navigation** - Jump from a foreign key value to the row it references
- **Drag and drop** - Drop a database file onto the window to open it
- **SQL query tab** - Run your own read-only SQL and browse the results
- **Copy to clipboard** - Ctrl+C copies the selected rows or cells as tab-separated text
- **CSV export** - Export the current table view, with filter and sort applied, or query results to CSV
- **Recent files** - Reopen databases from File → Open Recent; window layout is remembered between sessions
- **Schema viewer** - View the complete database schema (CREATE statements)
- **Threaded operations** - Non-blocking database operations for better UI responsiveness
- **Follows your desktop theme** - Light or dark, including when PyQt6 comes from pip (through the XDG desktop portal on Linux)

## Installation

1. Create and activate a virtual environment:
```bash
python3 -m venv venv
source venv/bin/activate  # On Linux/Mac
# or
venv\Scripts\activate     # On Windows
```

2. Install the required dependencies:
```bash
pip install -r requirements.txt
```

3. Run the application:
```bash
python sqlite_browser.py
```

## Usage

### Opening a Database
- Use File → Open Database menu, or pass a file on the command line: `python sqlite_browser.py path/to/file.db`
- Or drag a database file onto the window
- Databases are opened read-only; the viewer never creates or modifies files
- No database handy? Help → Open Sample Database opens the bundled `test.db` (see [Sample Database](#sample-database))
- Select any SQLite database file (.db, .sqlite, .sqlite3)

### Browsing Data
- Click on any table name in the left tree view to load its data
- Use the search box to filter data by entering search terms
- Select a specific column to search within, or leave "All Columns" to search every column
- Click a column header to sort the whole table by that column (click again to reverse)
- NULL values and BLOBs are shown as grey italic `NULL` / `<BLOB size>` markers
- Text that isn't valid UTF-8 is shown, copied and exported with `�` in place of the bytes that can't be read
- Tick "Exact" to match whole values instead of substrings
- Tools → Refresh (F5) rereads the database after another program changes it, keeping your search, sort and page

### Inspecting Cells and Following Foreign Keys
- Double-click a cell, or press Ctrl+D, to open the Cell Details pane: full text, pretty-printed JSON, or a hex dump with a preview for image BLOBs
- Very long text is cut short in the table (after 1,000 characters) so scrolling stays fast; Cell Details and copying always use the whole value
- Right-click a value in a foreign key column and choose "Go to ..." to jump to the row it references
- For a composite key, right-click any part to follow the full key. The key appears above the grid. Search narrows those results further, and Clear removes both filters.
- Foreign key columns are marked `(FK → table.column)` in the tree
- Navigate through large datasets using the Previous/Next pagination buttons
- Adjust rows per page using the spinner control

### Running Queries
- Open the "Query" tab, write a single SQL statement and press Ctrl+Enter (or click Run)
- The database is opened read-only, so `INSERT`, `UPDATE`, `DELETE` and similar statements fail with an error instead of changing the file
- `ATTACH` and `VACUUM INTO` are refused as well, so a query can't create or write any other file either
- Results are capped at 10,000 rows; add a `LIMIT` or `WHERE` to narrow them
- While a query is running the Run button becomes Cancel
- Click Export... (or press Ctrl+E) to save the results to a CSV file. If they were capped, the query is run again to save every row; the button cancels a long export

### Exporting Data
- Tools → Export Data (Ctrl+E) writes every row of the current view to a CSV file, not just the visible page. On the Query tab it exports the query results instead
- The active search filter and sort order are applied to the export
- NULL values are written as empty fields and BLOBs as `0x` hex strings
- An existing file is only replaced once the export has finished, and the open database can't be chosen as the target

### Viewing Schema
- Click the "Schema" tab to see all CREATE statements for the database
- This shows the complete structure including indexes, triggers, etc.

### Navigation Tips
- The tree view groups tables, views and indexes; views can be browsed just like tables
- Expand tables to see individual columns with their types and constraints
- Primary key columns are marked with (PK)
- Non-nullable columns are marked with (NOT NULL)
- Generated columns are marked with (GENERATED), and can be searched and sorted like any other

## Sample Database

`test.db` is a small fictional shop (60 customers, 25 products, 400 orders, 1,250 order items) built to exercise every feature: a table named `order`, a column name containing a space, foreign keys, two views, several indexes, NULLs, JSON text, long text and PNG image BLOBs.

```bash
python sqlite_browser.py test.db
```

It is generated by `tools/make_test_db.py`, and the output is deterministic. If you change the generator, re-run it and commit the new `test.db`; a test checks the two stay in step.

Installs made with `pip`/`uv`/`pipx` don't include the sample; grab it from the repository instead.

## Running the Tests

```bash
pip install -e ".[test]"
pytest
```

The GUI tests run headless (Qt's `offscreen` platform), so no display is needed. They are skipped if PyQt6 isn't installed. The suite also runs on every push via GitHub Actions.

## Technical Details

- Built with PyQt6 for cross-platform compatibility
- Uses SQLite3 for database operations
- Implements threading to prevent UI freezing during large queries
- Supports pagination for efficient handling of large datasets
- Includes error handling for database connection issues

## System Requirements

- Python 3.9+
- PyQt6
- SQLite3 (included with Python)
- Linux, Windows, or macOS

## Distribution & Packaging

### For End Users

#### Option 1: Install as a Python Tool (no root needed)
```bash
uv tool install git+https://github.com/ymode/ojdb-viewer
# or
pipx install git+https://github.com/ymode/ojdb-viewer
```
This puts an `ojdb-viewer` command on your PATH: `ojdb-viewer path/to/file.db`. It does not add a menu entry or file association; use the system installation below for those.

#### Option 2: System Installation
Install system-wide with desktop integration:
```bash
sudo ./install.sh
```
Supported: Arch-based distros (Arch, Omarchy, Manjaro) via `pacman`, Debian/Ubuntu via `apt`, and Fedora via `dnf`. On anything else the script skips system packages and installs PyQt6 with pip.
This creates:
- Menu entry: Applications → Development → OJDB Viewer
- Terminal command: `ojdb-viewer`
- File association for .db files

To uninstall:
```bash
sudo ./uninstall.sh
```

#### Option 3: Portable Package
Create a portable version that users can run anywhere:
```bash
./create_package.sh
```
This creates `.tar.gz` and `.zip` files containing:
- Auto-setup launchers for Linux/Mac/Windows
- All necessary files
- No system installation required

#### Option 4: Standalone Executable
Create a single-file executable (requires more disk space):
```bash
python3 build_executable.py
```
The executable will be in the `dist/` directory.

### For Developers

#### Desktop Integration Only
To create just a desktop entry (expects an `ojdb-viewer` command on your PATH, as created by `install.sh`):
```bash
cp ojdb-viewer.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/
```

### Distribution Files

- `install.sh` - System-wide installation script
- `uninstall.sh` - Removal script  
- `create_package.sh` - Creates portable packages
- `build_executable.py` - Creates standalone executable
- `ojdb-viewer.desktop` - Desktop entry file 