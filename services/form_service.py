from datetime import datetime
import io

import pandas as pd

from repository.form_repository import (
    delete_form,
    fetch_form,
    fetch_form_by_name,
    fetch_form_cells,
    fetch_form_fields,
    fetch_forms,
    fetch_forms_by_base,
    fetch_material_mappings,
    fetch_material_mappings_by_materials,
    insert_form,
    replace_material_mappings,
    replace_form_cells,
    replace_form_fields,
    update_form_base_binding,
)


FIELD_TYPES = ["text", "int", "decimal", "date"]
DEFAULT_FIELDS = [
    ("P/N", "text"),
    ("material", "text"),
    ("qty", "decimal"),
    ("description", "text"),
    ("date", "date"),
]
MAPPING_FIELDS = [
    ("material", "text"),
    ("P/N", "text"),
    ("description", "text"),
]


def create_form(form_type, form_name, bound_base_id=None):
    existing = fetch_form_by_name(form_type, form_name)
    if existing:
        return existing[0], False
    if form_type in ("delivery", "consumption") and not bound_base_id:
        raise ValueError("送货单/消耗单必须绑定基础表。")
    form_id = insert_form(
        form_type,
        form_name,
        datetime.utcnow().isoformat(),
        bound_delivery_id=None,
        bound_base_id=bound_base_id,
    )
    _ensure_default_fields(form_id)
    return form_id, True


def get_form_meta(form_id):
    row = fetch_form(form_id)
    if not row:
        return None
    return {
        "id": row[0],
        "form_type": row[1],
        "form_name": row[2],
        "bound_delivery_id": row[3],
        "bound_base_id": row[4],
        "created_at": row[5],
    }


def remove_form(form_id):
    meta = get_form_meta(form_id)
    if not meta:
        raise ValueError("表单不存在。")
    if meta["form_type"] == "base":
        bound = [row for row in fetch_forms_by_base(form_id) if row[1] in ("delivery", "consumption")]
        if bound:
            raise ValueError("该基础表已被送货单/消耗单绑定，不能删除。请先删除相关单据。")
    delete_form(form_id)
    return True


def bind_form_to_base(form_id, base_form_id):
    form_meta = get_form_meta(form_id)
    if not form_meta:
        raise ValueError("表单不存在。")
    if form_meta["form_type"] not in ("delivery", "consumption"):
        raise ValueError("只有送货单/消耗单可以绑定基础表。")

    base_meta = get_form_meta(base_form_id)
    if not base_meta or base_meta["form_type"] != "base":
        raise ValueError("目标基础表不存在。")

    _, df = get_form_data(form_id)
    rows = _normalize_rows_dynamic(df, get_form_fields(form_id))
    _validate_bound_base_materials(rows, base_form_id)

    update_form_base_binding(form_id, base_form_id)
    return True


def _ensure_default_fields(form_id):
    fields = fetch_form_fields(form_id)
    if fields:
        return
    meta = get_form_meta(form_id)
    field_template = MAPPING_FIELDS if meta and meta.get("form_type") == "mapping" else DEFAULT_FIELDS
    default_rows = [(name, field_type, index) for index, (name, field_type) in enumerate(field_template)]
    replace_form_fields(form_id, default_rows)


def get_form_fields(form_id):
    _ensure_default_fields(form_id)
    rows = fetch_form_fields(form_id)
    return [
        {
            "id": row[0],
            "name": row[1],
            "type": row[2],
            "order": row[3],
        }
        for row in rows
    ]


def get_form_data(form_id):
    fields = get_form_fields(form_id)
    field_map = {field["id"]: field["name"] for field in fields}
    cells = fetch_form_cells(form_id)
    row_map = {}
    for row_index, field_id, field_value in cells:
        row = row_map.setdefault(row_index, {})
        row[field_map.get(field_id, str(field_id))] = field_value

    ordered_names = [field["name"] for field in fields]
    if not row_map:
        return fields, pd.DataFrame(columns=ordered_names)

    rows = [row_map[index] for index in sorted(row_map)]
    df = pd.DataFrame(rows).reindex(columns=ordered_names)
    for field in fields:
        if field["type"] in ("int", "decimal"):
            df[field["name"]] = pd.to_numeric(df[field["name"]], errors="coerce")
    return fields, df


def update_form_fields_and_data(form_id, fields_df, data_df):
    fields = _normalize_fields(fields_df)
    _validate_required_fields(form_id, fields)
    replace_form_fields(form_id, fields)
    stored_fields = get_form_fields(form_id)
    return replace_form_data(form_id, data_df, stored_fields)


def replace_form_data(form_id, data_df, fields=None):
    field_defs = fields or get_form_fields(form_id)
    rows = _normalize_rows_dynamic(data_df, field_defs)
    meta = get_form_meta(form_id)
    if meta and meta["form_type"] in ("delivery", "consumption"):
        _validate_bound_base_materials(rows, meta["bound_base_id"])
    cells = []
    field_id_map = {field["name"]: field["id"] for field in field_defs}
    for row_index, row in enumerate(rows):
        for field in field_defs:
            value = row.get(field["name"], "")
            cells.append((form_id, row_index, field_id_map[field["name"]], value))
    replace_form_cells(form_id, cells)
    return len(rows)


def get_base_material_options(base_id):
    if not base_id:
        return []
    _, df = get_form_data(base_id)
    if "material" not in df.columns:
        return []
    options = sorted({str(value).strip() for value in df["material"].dropna().tolist() if str(value).strip()})
    return options


def get_base_ledger(base_id):
    base_meta = get_form_meta(base_id)
    if not base_meta or base_meta["form_type"] != "base":
        columns = ["material", "基础数量", "送货增加", "消耗减少", "当前库存"]
        return pd.DataFrame(columns=columns), {}

    _, base_df = get_form_data(base_id)
    base_qty = _aggregate_qty_by_material(base_df, "基础数量")

    history = {}
    add_rows = []
    consume_rows = []

    for form_row in fetch_forms_by_base(base_id, "delivery"):
        form_id = form_row[0]
        form_name = form_row[2]
        created_at = form_row[5]
        _, df = get_form_data(form_id)
        records = _records_from_df(df)
        for rec in records:
            add_rows.append({"material": rec["material"], "qty": rec["qty"]})
            history.setdefault(rec["material"], []).append(
                {
                    "来源": "送货单",
                    "单据ID": form_id,
                    "单据名称": form_name,
                    "变动": rec["qty"],
                    "日期": rec.get("date", ""),
                    "_sort_time": _resolve_history_sort_time(rec.get("date", ""), created_at),
                }
            )

    for form_row in fetch_forms_by_base(base_id, "consumption"):
        form_id = form_row[0]
        form_name = form_row[2]
        created_at = form_row[5]
        _, df = get_form_data(form_id)
        records = _records_from_df(df)
        for rec in records:
            consume_rows.append({"material": rec["material"], "qty": rec["qty"]})
            history.setdefault(rec["material"], []).append(
                {
                    "来源": "消耗单",
                    "单据ID": form_id,
                    "单据名称": form_name,
                    "变动": -rec["qty"],
                    "日期": rec.get("date", ""),
                    "_sort_time": _resolve_history_sort_time(rec.get("date", ""), created_at),
                }
            )

    for material, records in history.items():
        records.sort(key=lambda rec: rec.get("_sort_time", datetime.min), reverse=True)
        for rec in records:
            rec.pop("_sort_time", None)

    add_df = _aggregate_qty_frame(add_rows, "送货增加")
    consume_df = _aggregate_qty_frame(consume_rows, "消耗减少")

    if base_qty.empty and add_df.empty and consume_df.empty:
        columns = ["material", "基础数量", "送货增加", "消耗减少", "当前库存"]
        return pd.DataFrame(columns=columns), history

    ledger_df = base_qty.merge(add_df, on="material", how="outer").merge(consume_df, on="material", how="outer")
    ledger_df["基础数量"] = ledger_df["基础数量"].fillna(0)
    ledger_df["送货增加"] = ledger_df["送货增加"].fillna(0)
    ledger_df["消耗减少"] = ledger_df["消耗减少"].fillna(0)
    ledger_df["当前库存"] = ledger_df["基础数量"] + ledger_df["送货增加"] - ledger_df["消耗减少"]
    ledger_df = ledger_df.sort_values("material").reset_index(drop=True)
    return ledger_df, history


def _validate_bound_base_materials(rows, bound_base_id):
    if not bound_base_id:
        raise ValueError("送货单/消耗单未绑定基础表。")
    base_meta = get_form_meta(bound_base_id)
    if not base_meta or base_meta.get("form_type") != "base":
        raise ValueError("绑定的基础表不存在。")


def _validate_required_fields(form_id, fields):
    meta = get_form_meta(form_id)
    if not meta:
        return
    if meta["form_type"] not in ("base", "delivery", "consumption"):
        return
    names = {field[0] for field in fields}
    required = {"material", "qty", "date"}
    if not required.issubset(names):
        raise ValueError("送货单/消耗单必须保留字段 material、qty、date。")


def _normalize_fields(fields_df):
    if fields_df.empty:
        raise ValueError("字段不能为空。")
    normalized = []
    seen = set()
    for index, row in enumerate(fields_df.to_dict(orient="records")):
        name = str(row.get("field_name") or "").strip()
        field_type = str(row.get("field_type") or "").strip().lower()
        if not name:
            raise ValueError("字段名称不能为空。")
        if name in seen:
            raise ValueError("字段名称不能重复。")
        if field_type not in FIELD_TYPES:
            raise ValueError("字段类型必须为 text/int/decimal/date。")
        seen.add(name)
        normalized.append((name, field_type, index))
    return normalized


def _normalize_rows_dynamic(df, fields):
    if df.empty:
        return []
    rows = []
    for row in df.to_dict(orient="records"):
        values = {}
        is_blank = True
        for field in fields:
            name = field["name"]
            field_type = field["type"]
            value = row.get(name)
            if value is None or (isinstance(value, float) and pd.isna(value)):
                value = ""
            if isinstance(value, str):
                value = value.strip()
            if value != "":
                is_blank = False
            values[name] = _normalize_value(value, field_type)
        if is_blank:
            continue
        rows.append(values)
    return rows


def _normalize_value(value, field_type):
    if value == "":
        return ""
    if field_type == "text" or field_type == "date":
        return str(value)
    if field_type == "int":
        try:
            return str(int(float(value)))
        except (TypeError, ValueError):
            raise ValueError(f"整数类型不合法：{value}")
    if field_type == "decimal":
        try:
            return str(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"小数类型不合法：{value}")
    raise ValueError(f"未知字段类型：{field_type}")


def _records_from_df(df):
    if df is None or df.empty or "material" not in df.columns or "qty" not in df.columns:
        return []
    rows = []
    for row in df.to_dict(orient="records"):
        material = str(row.get("material", "")).strip()
        if not material:
            continue
        qty = pd.to_numeric(row.get("qty"), errors="coerce")
        if pd.isna(qty):
            continue
        rows.append({"material": material, "qty": float(qty), "date": str(row.get("date", "")).strip()})
    return rows


def _aggregate_qty_frame(rows, column_name):
    if not rows:
        return pd.DataFrame(columns=["material", column_name])
    df = pd.DataFrame(rows)
    grouped = df.groupby("material", as_index=False)["qty"].sum()
    grouped.rename(columns={"qty": column_name}, inplace=True)
    return grouped


def _aggregate_qty_by_material(df, column_name):
    records = _records_from_df(df)
    return _aggregate_qty_frame(records, column_name)


def get_excel_sheet_names(file_obj):
    excel_input = _as_excel_input(file_obj)
    try:
        excel = pd.ExcelFile(excel_input)
    except Exception as exc:
        raise ValueError(f"无法读取 Excel：{exc}") from exc
    return list(excel.sheet_names)


def import_material_master_from_excel(file_obj, selected_sheets=None):
    excel_input = _as_excel_input(file_obj)
    try:
        excel = pd.ExcelFile(excel_input)
    except Exception as exc:
        raise ValueError(f"无法读取 Excel：{exc}") from exc

    rows = []
    target_sheets = _resolve_target_sheet_names(excel.sheet_names, selected_sheets)
    for sheet_name in target_sheets:
        sheet_df = pd.read_excel(excel, sheet_name=sheet_name, header=1)
        rows_from_sheet = _extract_master_rows(sheet_df, sheet_name)
        rows.extend(rows_from_sheet)

    if not rows:
        raise ValueError("所选 sheet 中未找到有效映射数据。")

    inserted = replace_material_mappings(rows)
    preview_df = pd.DataFrame(rows, columns=["material", "P/N", "description", "qty_ref", "source_sheet"])
    preview_df = preview_df.sort_values(["material", "P/N", "description"]).reset_index(drop=True)
    return inserted, preview_df


def import_excel_to_form(file_obj, form_id, write_mode="overwrite", selected_sheets=None):
    meta = get_form_meta(form_id)
    if not meta:
        raise ValueError("目标表单不存在。")

    excel_input = _as_excel_input(file_obj)
    try:
        excel = pd.ExcelFile(excel_input)
    except Exception as exc:
        raise ValueError(f"无法读取 Excel：{exc}") from exc

    rows = []
    target_sheets = _resolve_target_sheet_names(excel.sheet_names, selected_sheets)
    for sheet_name in target_sheets:
        sheet_df = pd.read_excel(excel, sheet_name=sheet_name, header=1)
        rows.extend(_extract_master_rows(sheet_df, sheet_name))

    if not rows:
        raise ValueError("所选 sheet 中未找到可导入数据。")

    form_type = meta.get("form_type")
    fields, existing_df = get_form_data(form_id)

    if form_type == "mapping":
        import_df = pd.DataFrame(rows, columns=["material", "P/N", "description", "qty_ref", "source_sheet"])[
            ["material", "P/N", "description"]
        ]
        replace_material_mappings(rows)
    elif form_type in ("base", "delivery", "consumption"):
        today = datetime.utcnow().strftime("%Y-%m-%d")
        records = []
        for material, pn, description, qty_ref, _ in rows:
            qty = qty_ref if qty_ref is not None else ""
            records.append(
                {
                    "P/N": pn,
                    "material": material,
                    "qty": qty,
                    "description": description,
                    "date": today,
                }
            )
        import_df = pd.DataFrame(records)
        import_df = enrich_rows_with_material_master(import_df)
    else:
        raise ValueError("当前表单类型不支持 Excel 导入。")

    if write_mode == "append":
        final_df = pd.concat([existing_df, import_df], ignore_index=True, sort=False)
    else:
        final_df = import_df

    updated = replace_form_data(form_id, final_df, fields)
    return updated, import_df


def save_material_master_from_df(df):
    if df is None or df.empty:
        raise ValueError("映射表为空，无法保存。")

    required = {"material", "P/N", "description"}
    if not required.issubset(set(df.columns)):
        raise ValueError("映射表必须包含 material、P/N、description 列。")

    rows = []
    for rec in df.to_dict(orient="records"):
        material = str(rec.get("material", "") or "").strip()
        if not material:
            continue
        if not pd.Series([material]).str.match(r"^\d{5,7}$").iloc[0]:
            raise ValueError(f"料号格式不正确：{material}")
        pn = _clean_text(rec.get("P/N", ""))
        description = _clean_text(rec.get("description", ""))
        qty_ref = _extract_left_number(rec.get("qty_ref", "")) if "qty_ref" in rec else None
        source_sheet = _clean_text(rec.get("source_sheet", "manual")) or "manual"
        rows.append((material, pn, description, qty_ref, source_sheet))

    if not rows:
        raise ValueError("没有可保存的映射行。")

    return replace_material_mappings(rows)


def enrich_rows_with_material_master(df):
    if df is None or df.empty or "material" not in df.columns:
        return df
    materials = sorted({str(v).strip() for v in df["material"].dropna().tolist() if str(v).strip()})
    master_rows = fetch_material_mappings_by_materials(materials)
    if not master_rows:
        return df

    mapping = {}
    for _, material, pn, description, _, _, _ in master_rows:
        if material not in mapping:
            mapping[material] = {"P/N": pn or "", "description": description or ""}
    result = df.copy()

    if "P/N" not in result.columns:
        result["P/N"] = ""
    if "description" not in result.columns:
        result["description"] = ""

    for idx, row in result.iterrows():
        material = str(row.get("material") or "").strip()
        if not material or material not in mapping:
            continue
        if not str(row.get("P/N") or "").strip():
            result.at[idx, "P/N"] = mapping[material]["P/N"]
        if not str(row.get("description") or "").strip():
            result.at[idx, "description"] = mapping[material]["description"]

    return result


def get_material_master_preview(limit=500):
    rows = fetch_material_mappings(limit=limit)
    if not rows:
        return pd.DataFrame(columns=["id", "material", "P/N", "description", "qty_ref", "source_sheet", "updated_at"])
    return pd.DataFrame(rows, columns=["id", "material", "P/N", "description", "qty_ref", "source_sheet", "updated_at"])


def get_material_mapping_options(materials):
    normalized_materials = sorted({str(v or "").strip() for v in (materials or []) if str(v or "").strip()})
    if not normalized_materials:
        return {}

    rows = fetch_material_mappings_by_materials(normalized_materials)
    options_map = {material: [] for material in normalized_materials}
    for mapping_id, material, pn, description, qty_ref, source_sheet, _ in rows:
        options_map.setdefault(material, []).append(
            {
                "id": mapping_id,
                "pn": pn or "",
                "description": description or "",
                "qty_ref": qty_ref,
                "source_sheet": source_sheet or "",
            }
        )
    return options_map


def _extract_master_rows(df, sheet_name):
    normalized_columns = {_normalize_column_name(col): col for col in df.columns}
    required = {"pn", "partstype", "qty", "atsno"}
    if not required.issubset(normalized_columns.keys()):
        missing = ", ".join(sorted(required - set(normalized_columns.keys())))
        raise ValueError(f"工作表 {sheet_name} 缺少字段：{missing}")

    col_pn = normalized_columns["pn"]
    col_desc = normalized_columns["partstype"]
    col_qty = normalized_columns["qty"]
    col_material = normalized_columns["atsno"]

    rows = []
    for rec in df.to_dict(orient="records"):
        material = _normalize_material_code(rec.get(col_material, ""))
        pn = _clean_text(rec.get(col_pn, ""))
        description = _clean_text(rec.get(col_desc, ""))
        qty_raw = rec.get(col_qty, "")

        if not material:
            continue
        qty_ref = _extract_left_number(qty_raw)
        rows.append((material, pn, description, qty_ref, sheet_name))
    return rows


def _extract_left_number(value):
    text = str(value or "").strip()
    if not text:
        return None
    match = pd.Series([text]).str.extract(r"^\s*([+-]?\d+(?:\.\d+)?)").iloc[0, 0]
    if pd.isna(match):
        return None
    try:
        return float(match)
    except ValueError:
        return None


def _resolve_history_sort_time(date_text, created_at):
    return max(_parse_datetime_text(date_text), _parse_datetime_text(created_at))


def _parse_datetime_text(value):
    text = str(value or "").strip()
    if not text:
        return datetime.min
    for candidate in (text, text.replace("Z", "+00:00")):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime.min


def _normalize_sheet_name(name):
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def _as_excel_input(file_obj):
    if isinstance(file_obj, (bytes, bytearray)):
        return io.BytesIO(file_obj)
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
        return file_obj
    return file_obj


def _resolve_target_sheet_names(sheet_names, selected_sheets=None):
    all_sheet_names = list(sheet_names or [])
    if not all_sheet_names:
        raise ValueError("Excel 中没有可用 sheet。")

    if selected_sheets:
        normalized = []
        seen = set()
        for name in selected_sheets:
            target = str(name or "").strip()
            if not target or target in seen:
                continue
            if target not in all_sheet_names:
                raise ValueError(f"所选 sheet 不存在：{target}")
            normalized.append(target)
            seen.add(target)
        if not normalized:
            raise ValueError("请选择至少一个有效 sheet。")
        return normalized

    return _get_target_sheet_names(all_sheet_names)


def _get_target_sheet_names(sheet_names):
    candidates = []
    for sheet_name in sheet_names:
        normalized = _normalize_sheet_name(sheet_name)
        if "consignment" in normalized or "comsignment" in normalized:
            candidates.append(sheet_name)

    if candidates:
        return candidates

    if len(sheet_names) >= 4:
        return [sheet_names[2], sheet_names[3]]

    raise ValueError("未识别到可导入的 consignment sheet，请手动选择有效 sheet。")


def _normalize_column_name(name):
    normalized = "".join(ch for ch in str(name).lower() if ch.isalnum())
    aliases = {
        "pn": "pn",
        "partstype": "partstype",
        "qty": "qty",
        "qty.": "qty",
        "atsno": "atsno",
    }
    return aliases.get(normalized, normalized)


def _clean_text(value):
    text = str(value or "").strip()
    if not text or text.lower() in {"nan", "none"}:
        return ""
    return text


def _normalize_material_code(value):
    text = str(value or "").strip()
    if not text or text.lower() == "nan":
        return ""

    num = _extract_left_number(text)
    if num is not None:
        as_int = int(num)
        candidate = str(as_int)
        if pd.Series([candidate]).str.match(r"^\d{5,7}$").iloc[0]:
            return candidate

    match = pd.Series([text]).str.extract(r"(\d{5,7})").iloc[0, 0]
    if pd.isna(match):
        return ""
    return str(match)


__all__ = [
    "bind_form_to_base",
    "create_form",
    "fetch_forms",
    "get_base_ledger",
    "get_base_material_options",
    "get_excel_sheet_names",
    "get_form_data",
    "get_form_fields",
    "get_form_meta",
    "get_material_mapping_options",
    "get_material_master_preview",
    "import_excel_to_form",
    "import_material_master_from_excel",
    "enrich_rows_with_material_master",
    "save_material_master_from_df",
    "remove_form",
    "replace_form_data",
    "update_form_fields_and_data",
]
