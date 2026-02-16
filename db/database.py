import sqlite3

from config import DATA_DIR, DB_PATH


def get_connection():
    return sqlite3.connect(DB_PATH)


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS form (
                id INTEGER PRIMARY KEY,
                form_type TEXT NOT NULL,
                form_name TEXT NOT NULL,
                bound_delivery_id INTEGER,
                bound_base_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        ensure_form_binding_columns(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS form_field (
                id INTEGER PRIMARY KEY,
                form_id INTEGER NOT NULL,
                field_name TEXT NOT NULL,
                field_type TEXT NOT NULL,
                field_order INTEGER NOT NULL,
                FOREIGN KEY(form_id) REFERENCES form(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS form_cell (
                id INTEGER PRIMARY KEY,
                form_id INTEGER NOT NULL,
                row_index INTEGER NOT NULL,
                field_id INTEGER NOT NULL,
                field_value TEXT,
                FOREIGN KEY(form_id) REFERENCES form(id),
                FOREIGN KEY(field_id) REFERENCES form_field(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS form_item (
                id INTEGER PRIMARY KEY,
                form_id INTEGER NOT NULL,
                material TEXT NOT NULL,
                qty REAL NOT NULL,
                date TEXT NOT NULL,
                FOREIGN KEY(form_id) REFERENCES form(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS material_master (
                material TEXT PRIMARY KEY,
                pn TEXT,
                description TEXT,
                qty_ref REAL,
                source_sheet TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS material_mapping (
                id INTEGER PRIMARY KEY,
                material TEXT NOT NULL,
                pn TEXT,
                description TEXT,
                qty_ref REAL,
                source_sheet TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        migrate_legacy_items(conn)


def migrate_legacy_items(conn):
    form_item_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='form_item'"
    ).fetchone()
    if not form_item_exists:
        return
    existing_fields = conn.execute("SELECT COUNT(*) FROM form_field").fetchone()[0]
    if existing_fields > 0:
        return

    forms = conn.execute("SELECT id FROM form ORDER BY id").fetchall()
    for (form_id,) in forms:
        field_rows = [
            (form_id, "material", "text", 0),
            (form_id, "qty", "decimal", 1),
            (form_id, "date", "date", 2),
        ]
        conn.executemany(
            "INSERT INTO form_field (form_id, field_name, field_type, field_order) VALUES (?, ?, ?, ?)",
            field_rows,
        )
        field_ids = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT field_name, id FROM form_field WHERE form_id = ? ORDER BY field_order",
                (form_id,),
            ).fetchall()
        }
        legacy_rows = conn.execute(
            "SELECT material, qty, date FROM form_item WHERE form_id = ? ORDER BY id",
            (form_id,),
        ).fetchall()
        cells = []
        for row_index, (material, qty, date_value) in enumerate(legacy_rows):
            cells.append((form_id, row_index, field_ids["material"], str(material)))
            cells.append((form_id, row_index, field_ids["qty"], str(qty)))
            cells.append((form_id, row_index, field_ids["date"], str(date_value)))
        if cells:
            conn.executemany(
                "INSERT INTO form_cell (form_id, row_index, field_id, field_value) VALUES (?, ?, ?, ?)",
                cells,
            )


def ensure_form_binding_columns(conn):
    columns = conn.execute("PRAGMA table_info(form)").fetchall()
    column_names = [col[1] for col in columns]
    if "bound_delivery_id" not in column_names:
        conn.execute("ALTER TABLE form ADD COLUMN bound_delivery_id INTEGER")
    if "bound_base_id" not in column_names:
        conn.execute("ALTER TABLE form ADD COLUMN bound_base_id INTEGER")
