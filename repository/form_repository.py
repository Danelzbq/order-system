from db.database import get_connection
from datetime import datetime


def fetch_forms(form_type=None):
    query = "SELECT id, form_type, form_name, bound_delivery_id, bound_base_id, created_at FROM form"
    params = []
    if form_type:
        query += " WHERE form_type = ?"
        params.append(form_type)
    query += " ORDER BY created_at DESC"
    with get_connection() as conn:
        rows = conn.execute(query, params).fetchall()
    return rows


def fetch_form_by_name(form_type, form_name):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, form_type, form_name, bound_delivery_id, bound_base_id, created_at FROM form WHERE form_type = ? AND form_name = ?",
            (form_type, form_name),
        ).fetchone()
    return row


def fetch_form(form_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, form_type, form_name, bound_delivery_id, bound_base_id, created_at FROM form WHERE id = ?",
            (form_id,),
        ).fetchone()
    return row


def insert_form(form_type, form_name, created_at, bound_delivery_id=None, bound_base_id=None):
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO form (form_type, form_name, bound_delivery_id, bound_base_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (form_type, form_name, bound_delivery_id, bound_base_id, created_at),
        )
    return cursor.lastrowid


def fetch_consumption_forms_by_delivery(delivery_id):
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, form_type, form_name, bound_delivery_id, created_at
            FROM form
            WHERE form_type = 'consumption' AND bound_delivery_id = ?
            ORDER BY created_at ASC
            """,
            (delivery_id,),
        ).fetchall()
    return rows


def fetch_forms_by_base(base_id, form_type=None):
    query = "SELECT id, form_type, form_name, bound_delivery_id, bound_base_id, created_at FROM form WHERE bound_base_id = ?"
    params = [base_id]
    if form_type:
        query += " AND form_type = ?"
        params.append(form_type)
    query += " ORDER BY created_at ASC"
    with get_connection() as conn:
        rows = conn.execute(query, params).fetchall()
    return rows


def update_form_binding(form_id, bound_delivery_id):
    with get_connection() as conn:
        conn.execute(
            "UPDATE form SET bound_delivery_id = ? WHERE id = ?",
            (bound_delivery_id, form_id),
        )


def update_form_base_binding(form_id, bound_base_id):
    with get_connection() as conn:
        conn.execute(
            "UPDATE form SET bound_base_id = ? WHERE id = ?",
            (bound_base_id, form_id),
        )


def delete_form(form_id):
    with get_connection() as conn:
        conn.execute("DELETE FROM form_cell WHERE form_id = ?", (form_id,))
        conn.execute("DELETE FROM form_field WHERE form_id = ?", (form_id,))
        conn.execute("DELETE FROM form_item WHERE form_id = ?", (form_id,))
        conn.execute("DELETE FROM form WHERE id = ?", (form_id,))


def fetch_form_fields(form_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, field_name, field_type, field_order FROM form_field WHERE form_id = ? ORDER BY field_order",
            (form_id,),
        ).fetchall()
    return rows


def replace_form_fields(form_id, fields):
    with get_connection() as conn:
        conn.execute("DELETE FROM form_field WHERE form_id = ?", (form_id,))
        if fields:
            conn.executemany(
                "INSERT INTO form_field (form_id, field_name, field_type, field_order) VALUES (?, ?, ?, ?)",
                [(form_id, field[0], field[1], field[2]) for field in fields],
            )


def fetch_form_cells(form_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT row_index, field_id, field_value FROM form_cell WHERE form_id = ? ORDER BY row_index, field_id",
            (form_id,),
        ).fetchall()
    return rows


def replace_form_cells(form_id, cells):
    with get_connection() as conn:
        conn.execute("DELETE FROM form_cell WHERE form_id = ?", (form_id,))
        if cells:
            conn.executemany(
                "INSERT INTO form_cell (form_id, row_index, field_id, field_value) VALUES (?, ?, ?, ?)",
                cells,
            )


def insert_form_items(form_id, items):
    if not items:
        return 0
    with get_connection() as conn:
        conn.executemany(
            "INSERT INTO form_item (form_id, material, qty, date) VALUES (?, ?, ?, ?)",
            [(form_id, item[0], item[1], item[2]) for item in items],
        )
    return len(items)


def fetch_form_items(form_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT material, qty, date FROM form_item WHERE form_id = ? ORDER BY id",
            (form_id,),
        ).fetchall()
    return rows


def delete_form_items(form_id):
    with get_connection() as conn:
        conn.execute("DELETE FROM form_item WHERE form_id = ?", (form_id,))


def upsert_material_master(rows):
    if not rows:
        return 0
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO material_master (material, pn, description, qty_ref, source_sheet, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(material) DO UPDATE SET
                pn = excluded.pn,
                description = excluded.description,
                qty_ref = excluded.qty_ref,
                source_sheet = excluded.source_sheet,
                updated_at = excluded.updated_at
            """,
            [(row[0], row[1], row[2], row[3], row[4], now) for row in rows],
        )
    return len(rows)


def replace_material_mappings(rows):
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        conn.execute("DELETE FROM material_mapping")
        if rows:
            conn.executemany(
                """
                INSERT INTO material_mapping (material, pn, description, qty_ref, source_sheet, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(row[0], row[1], row[2], row[3], row[4], now) for row in rows],
            )
    return len(rows)


def fetch_material_mappings_by_materials(materials):
    if not materials:
        return []
    placeholders = ",".join(["?"] * len(materials))
    query = (
        "SELECT id, material, pn, description, qty_ref, source_sheet, updated_at "
        f"FROM material_mapping WHERE material IN ({placeholders}) ORDER BY material, id"
    )
    with get_connection() as conn:
        rows = conn.execute(query, list(materials)).fetchall()
    return rows


def fetch_material_mappings(limit=5000):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, material, pn, description, qty_ref, source_sheet, updated_at FROM material_mapping ORDER BY material, id LIMIT ?",
            (limit,),
        ).fetchall()
    return rows


def fetch_material_master_by_materials(materials):
    if not materials:
        return []
    placeholders = ",".join(["?"] * len(materials))
    query = (
        "SELECT material, pn, description, qty_ref, source_sheet, updated_at "
        f"FROM material_master WHERE material IN ({placeholders})"
    )
    with get_connection() as conn:
        rows = conn.execute(query, list(materials)).fetchall()
    return rows


def fetch_material_master(limit=500):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT material, pn, description, qty_ref, source_sheet, updated_at FROM material_master ORDER BY material LIMIT ?",
            (limit,),
        ).fetchall()
    return rows
