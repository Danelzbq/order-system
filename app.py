import pandas as pd
import streamlit as st
import hashlib
import os
import io

from db.database import init_db
from models.form_constants import FORM_TYPES
from services.form_service import (
    bind_form_to_base,
    create_form,
    enrich_rows_with_material_master,
    fetch_forms,
    get_base_ledger,
    get_base_material_options,
    get_excel_sheet_names,
    get_form_data,
    get_form_meta,
    get_material_mapping_options,
    import_excel_to_form,
    remove_form,
    replace_form_data,
    update_form_fields_and_data,
)
from utils.pdf_parser import PARSER_VERSION, parse_pdf_rows, rows_to_dataframe
from utils.kimi_validator import compare_ocr_kimi, parse_with_kimi


FORM_TYPE_LABELS = {value: key for key, value in FORM_TYPES.items()}
FIELD_TYPE_OPTIONS = ["text", "int", "decimal", "date"]
FIELD_TYPE_LABELS = {
    "text": "文本",
    "int": "整数",
    "decimal": "小数",
    "date": "日期",
}
EMPTY_PLACEHOLDER = "暂无"


def _with_display_index(df: pd.DataFrame) -> pd.DataFrame:
    display_df = df.copy()
    display_df.index = range(1, len(display_df) + 1)
    display_df.index.name = "序号"
    return display_df


def _schema_signature(fields):
    return "|".join([f"{field['name']}:{field['type']}" for field in fields])


def _to_display_placeholder(df: pd.DataFrame, columns) -> pd.DataFrame:
    result = df.copy()
    for col in columns:
        if col not in result.columns:
            result[col] = ""
        result[col] = result[col].apply(lambda v: "" if pd.isna(v) else str(v).strip())
        result[col] = result[col].replace({"nan": "", "None": "", "none": ""})
        result[col] = result[col].apply(lambda v: EMPTY_PLACEHOLDER if not v else v)
    return result


def _from_display_placeholder(df: pd.DataFrame, columns) -> pd.DataFrame:
    result = df.copy()
    for col in columns:
        if col not in result.columns:
            continue
        result[col] = result[col].apply(lambda v: "" if pd.isna(v) else str(v).strip())
        result[col] = result[col].replace({EMPTY_PLACEHOLDER: "", "nan": "", "None": "", "none": ""})
    return result


def _apply_pdf_mapping_selection(form_id: int, edited_df: pd.DataFrame) -> pd.DataFrame:
    if edited_df is None or edited_df.empty or "material" not in edited_df.columns:
        return edited_df

    result_df = edited_df.copy()
    if "P/N" not in result_df.columns:
        result_df["P/N"] = ""
    if "description" not in result_df.columns:
        result_df["description"] = ""
    result_df = _from_display_placeholder(result_df, ["P/N", "description"])

    materials = [str(v).strip() for v in result_df["material"].dropna().tolist() if str(v).strip()]
    options_map = get_material_mapping_options(materials)
    multi_rows = []
    for row_index, row_series in result_df.iterrows():
        rec = row_series.to_dict()
        material = str(rec.get("material") or "").strip()
        options = options_map.get(material, [])
        if len(options) > 1:
            try:
                display_idx = int(row_index)
            except (TypeError, ValueError):
                display_idx = len(multi_rows) + 1
            multi_rows.append((row_index, display_idx, material, options, rec))

    if not multi_rows:
        return result_df

    st.subheader("映射选择")
    st.caption("以下行存在多个 P/N + description 候选，请选择后再写入。")

    for row_index, display_idx, material, options, rec in multi_rows:
        labels = [f"{opt['pn']} | {opt['description']}" for opt in options]
        current_label = f"{str(rec.get('P/N') or '').strip()} | {str(rec.get('description') or '').strip()}"
        default_index = 0
        if current_label in labels:
            default_index = labels.index(current_label)
        selected_label = st.selectbox(
            f"第{display_idx}行（material={material}）",
            options=labels,
            index=default_index,
            key=f"pdf_map_select_{form_id}_{row_index}_{material}",
        )
        selected = options[labels.index(selected_label)]
        result_df.at[row_index, "P/N"] = selected["pn"]
        result_df.at[row_index, "description"] = selected["description"]

    return result_df


def _build_field_rows_editor(form_id, fields):
    state_key = f"field_rows_{form_id}"
    if state_key not in st.session_state:
        st.session_state[state_key] = [
            {"field_name": field["name"], "field_type": field["type"]} for field in fields
        ]

    pending_delete_index = None
    for index, row in enumerate(st.session_state[state_key]):
        col_name, col_type, col_del = st.columns([5, 3, 1])
        name_key = f"{state_key}_name_{index}"
        type_key = f"{state_key}_type_{index}"

        current_name = st.session_state.get(name_key, row["field_name"])
        current_type = st.session_state.get(type_key, row["field_type"])

        with col_name:
            st.text_input("字段名称", value=current_name, key=name_key, label_visibility="collapsed")
        with col_type:
            type_labels = [FIELD_TYPE_LABELS[option] for option in FIELD_TYPE_OPTIONS]
            selected_index = FIELD_TYPE_OPTIONS.index(current_type) if current_type in FIELD_TYPE_OPTIONS else 0
            selected_label = st.selectbox(
                "字段类型",
                options=type_labels,
                index=selected_index,
                key=type_key,
                label_visibility="collapsed",
            )
        with col_del:
            if st.button("删除", key=f"{state_key}_del_{index}"):
                pending_delete_index = index

        st.session_state[state_key][index] = {
            "field_name": str(st.session_state.get(name_key, "")).strip(),
            "field_type": FIELD_TYPE_OPTIONS[type_labels.index(selected_label)],
        }

    if pending_delete_index is not None:
        st.session_state[state_key].pop(pending_delete_index)
        st.rerun()

    with st.form(key=f"{state_key}_add_form", clear_on_submit=True):
        add_col1, add_col2, add_col3 = st.columns([5, 3, 1])
        with add_col1:
            new_field_name = st.text_input("新字段名称", key=f"{state_key}_new_name")
        with add_col2:
            new_field_type_label = st.selectbox(
                "新字段类型",
                options=[FIELD_TYPE_LABELS[option] for option in FIELD_TYPE_OPTIONS],
                key=f"{state_key}_new_type",
            )
        with add_col3:
            submitted = st.form_submit_button("新增")

    if submitted:
        field_name = new_field_name.strip()
        if not field_name:
            st.error("新增字段名称不能为空。")
        else:
            st.session_state[state_key].append(
                {
                    "field_name": field_name,
                    "field_type": FIELD_TYPE_OPTIONS[
                        [FIELD_TYPE_LABELS[option] for option in FIELD_TYPE_OPTIONS].index(new_field_type_label)
                    ],
                }
            )
            st.rerun()

    return state_key


def page_create_form():
    st.header("创建表单")
    label = st.selectbox("表单类型", list(FORM_TYPES.keys()))
    selected_form_type = FORM_TYPES[label]
    form_name = st.text_input("表单名称")
    bound_base_id = None

    if selected_form_type in ("delivery", "consumption"):
        base_forms = fetch_forms("base")
        if not base_forms:
            st.warning("当前没有基础表，无法创建送货单/消耗单。请先创建并录入基础表。")
            return
        base_options = [f"#{row[0]} | {row[2]}" for row in base_forms]
        selected_base = st.selectbox("绑定基础表", base_options)
        bound_base_id = int(selected_base.split("|")[0].replace("#", "").strip())

    if st.button("创建"):
        if not form_name.strip():
            st.error("表单名称不能为空。")
            return
        try:
            form_id, created = create_form(selected_form_type, form_name.strip(), bound_base_id)
        except ValueError as exc:
            st.error(str(exc))
            return
        if created:
            st.success(f"表单已创建：#{form_id}")
        else:
            st.info(f"表单已存在，将使用：#{form_id}")


def page_edit_form_items():
    st.header("修改表单")
    forms = fetch_forms()
    if not forms:
        st.info("暂无表单，请先创建表单。")
        return
    form_labels = [f"#{row[0]} | {FORM_TYPE_LABELS.get(row[1], row[1])} | {row[2]}" for row in forms]
    selected = st.selectbox("选择表单", form_labels, key="edit_form_selector")
    form_id = int(selected.split("|")[0].replace("#", "").strip())
    form_meta = get_form_meta(form_id)

    if form_meta and form_meta["form_type"] in ("delivery", "consumption"):
        st.subheader("绑定基础表")
        base_forms = fetch_forms("base")
        if not base_forms:
            st.warning("没有可绑定的基础表，请先创建基础表。")
            return
        base_options = [f"#{row[0]} | {row[2]}" for row in base_forms]
        bound_base_id = form_meta.get("bound_base_id")
        default_index = 0
        for idx, row in enumerate(base_forms):
            if row[0] == bound_base_id:
                default_index = idx
                break
        selected_base = st.selectbox(
            "选择绑定基础表",
            base_options,
            index=default_index,
            key=f"bind_base_select_{form_id}",
        )
        new_base_id = int(selected_base.split("|")[0].replace("#", "").strip())
        if st.button("保存绑定", key=f"save_base_binding_{form_id}"):
            try:
                bind_form_to_base(form_id, new_base_id)
            except ValueError as exc:
                st.error(str(exc))
                return
            st.success("绑定已更新。")
            st.rerun()

    st.subheader("删除表单")
    st.caption("删除将清空该表单所有数据；若基础表已被送货单/消耗单绑定，则不能删除。")
    confirm_delete = st.checkbox("我确认要删除该表单", key=f"confirm_delete_{form_id}")
    if st.button("删除当前表单", type="secondary"):
        if not confirm_delete:
            st.warning("请先勾选确认。")
        else:
            try:
                remove_form(form_id)
            except ValueError as exc:
                st.error(str(exc))
                return
            st.success("表单已删除。")
            st.rerun()

    fields, data_df = get_form_data(form_id)
    data_editor_key = f"data_editor_{form_id}_{_schema_signature(fields)}"

    st.subheader("字段设置")
    st.caption("可新增、改名、改类型、删除列；保存字段后生效。")
    field_state_key = _build_field_rows_editor(form_id, fields)

    if st.button("保存字段"):
        try:
            field_rows = st.session_state.get(field_state_key, [])
            fields_edited = pd.DataFrame(field_rows, columns=["field_name", "field_type"])
            new_columns = [str(row.get("field_name") or "").strip() for row in field_rows]
            old_columns = list(data_df.columns)
            aligned_df = pd.DataFrame()
            for index, name in enumerate(new_columns):
                if index < len(old_columns):
                    aligned_df[name] = data_df[old_columns[index]]
                else:
                    aligned_df[name] = ""
            update_form_fields_and_data(form_id, fields_edited, aligned_df)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.success("字段已保存。")
        if field_state_key in st.session_state:
            del st.session_state[field_state_key]
        if data_editor_key in st.session_state:
            del st.session_state[data_editor_key]
        st.rerun()

    st.subheader("数据编辑")
    column_config = None
    if form_meta and form_meta["form_type"] in ("delivery", "consumption"):
        base_id = form_meta.get("bound_base_id")
        material_options = get_base_material_options(base_id)
        if material_options:
            st.caption(
                f"当前单据绑定基础表：#{base_id}，可用料号：{', '.join(material_options)}。"
            )
        else:
            st.caption(f"当前单据绑定基础表：#{base_id}，该基础表暂时没有可用料号。")
        st.caption("请直接输入料号；保存时会校验料号是否在基础表可用列表中。")
        column_config = {
            "material": st.column_config.TextColumn("material"),
        }

    data_edited = st.data_editor(
        _with_display_index(data_df),
        num_rows="dynamic",
        use_container_width=True,
        hide_index=False,
        key=data_editor_key,
        column_config=column_config,
    )

    confirm_data_save_key = f"confirm_data_save_{form_id}"
    if confirm_data_save_key not in st.session_state:
        st.session_state[confirm_data_save_key] = False

    if st.button("确定修改", key=f"confirm_data_btn_{form_id}"):
        st.session_state[confirm_data_save_key] = True
        st.success("已确认修改，请点击“保存数据”完成写入。")

    if st.button("保存数据"):
        if not st.session_state.get(confirm_data_save_key, False):
            st.warning("请先点击“确定修改”，再保存数据。")
            return
        try:
            updated = replace_form_data(form_id, data_edited, fields)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state[confirm_data_save_key] = False
        st.success(f"已保存 {updated} 行。")


def page_view_data():
    st.header("查看数据")
    type_label = st.selectbox("表单类型", ["全部"] + list(FORM_TYPES.keys()))
    selected_type = None if type_label == "全部" else FORM_TYPES[type_label]
    forms = fetch_forms(selected_type)
    if not forms:
        st.info("当前筛选条件下无表单。")
        return
    form_labels = [f"#{row[0]} | {FORM_TYPE_LABELS.get(row[1], row[1])} | {row[2]}" for row in forms]
    selected = st.selectbox("选择表单", form_labels)
    form_id = int(selected.split("|")[0].replace("#", "").strip())
    form_meta = get_form_meta(form_id)
    _, data_df = get_form_data(form_id)
    if form_meta and form_meta["form_type"] == "base":
        st.subheader("基础表库存变化视图")
        ledger_df, history = get_base_ledger(form_id)
        if ledger_df.empty:
            st.info("当前基础表暂无可结算数据（需要 material 和 qty)。")
            return

        current_view_df = ledger_df.copy()
        current_view_df["qty"] = current_view_df["当前库存"]
        current_view_df = current_view_df[["material", "qty", "基础数量", "送货增加", "消耗减少", "当前库存"]]
        st.dataframe(_with_display_index(current_view_df), use_container_width=True)

        with st.expander("查看基础表原始记录", expanded=False):
            if data_df.empty:
                st.caption("基础表原始记录为空")
            else:
                st.dataframe(_with_display_index(data_df), use_container_width=True)

        st.subheader("变动历史（按料号）")
        material_keyword = st.text_input("搜索料号", key=f"history_material_search_{form_id}").strip()
        material_list = ledger_df["material"].astype(str).tolist()
        if material_keyword:
            material_list = [m for m in material_list if material_keyword in m]

        material_list.sort(
            key=lambda m: history.get(m, [{}])[0].get("日期", "") if history.get(m) else "",
            reverse=True,
        )

        if not material_list:
            st.info("没有匹配的料号历史。")
            return

        for material in material_list:
            records = history.get(material, [])
            with st.expander(f"{material}({len(records)} 条)", expanded=False):
                if not records:
                    st.caption("暂无变动记录")
                    continue
                history_df = pd.DataFrame(records)
                st.dataframe(_with_display_index(history_df), use_container_width=True)
    else:
        if data_df.empty:
            st.info("该表单没有数据。")
        else:
            st.dataframe(_with_display_index(data_df), use_container_width=True)


def page_import_pdf():
    st.header("PDF导入")
    st.caption("先解析为草稿，再人工确认后写入表单（覆盖保存）。")
    st.caption(f"解析器版本：{PARSER_VERSION}")

    forms = fetch_forms()
    if not forms:
        st.info("暂无表单，请先创建表单。")
        return

    form_labels = [f"#{row[0]} | {FORM_TYPE_LABELS.get(row[1], row[1])} | {row[2]}" for row in forms]
    selected = st.selectbox("目标表单", form_labels, key="pdf_target_form")
    form_id = int(selected.split("|")[0].replace("#", "").strip())
    target_meta = get_form_meta(form_id)
    target_form_type = target_meta.get("form_type") if target_meta else None
    is_mapping_form = target_form_type == "mapping"

    parse_mode_label = st.selectbox("解析模式", ["自动", "文字型PDF", "图片型PDF"], key="pdf_mode")
    parse_mode = {"自动": "auto", "文字型PDF": "text", "图片型PDF": "image"}[parse_mode_label]

    uploaded = st.file_uploader("上传PDF", type=["pdf"])
    if not uploaded:
        return

    file_bytes = uploaded.getvalue()
    file_fingerprint = hashlib.md5(file_bytes + parse_mode.encode("utf-8")).hexdigest()
    previous_fingerprint = st.session_state.get("pdf_last_fingerprint")
    if previous_fingerprint != file_fingerprint:
        st.session_state["pdf_last_fingerprint"] = file_fingerprint
        st.session_state.pop("pdf_draft_df", None)
        st.session_state.pop("pdf_target_form_id", None)
        st.session_state.pop("pdf_parser_used", None)
        st.session_state.pop("pdf_total_consumption_count", None)
        st.session_state.pop("kimi_df", None)
        st.session_state.pop("kimi_compare", None)

    if st.button("解析PDF", key="parse_pdf_btn"):
        try:
            result = parse_pdf_rows(file_bytes, mode=parse_mode)
        except ValueError as exc:
            st.error(str(exc))
            return

        draft_df = rows_to_dataframe(result.rows)
        if not is_mapping_form:
            draft_df = enrich_rows_with_material_master(draft_df)
        st.session_state["pdf_draft_df"] = draft_df
        st.session_state["pdf_parser_used"] = result.parser_used
        st.session_state["pdf_target_form_id"] = form_id
        total_count = result.raw_text.lower().count("total consumption")
        st.session_state["pdf_total_consumption_count"] = total_count
        st.success(
            f"解析完成，使用管道：{result.parser_used}，命中 {len(draft_df)} 行。"
            f" OCR统计到 Total consumption {total_count} 条。"
        )

    draft_df = st.session_state.get("pdf_draft_df")
    draft_form_id = st.session_state.get("pdf_target_form_id")
    if draft_df is None:
        return

    parser_used = st.session_state.get("pdf_parser_used", "")
    total_count = st.session_state.get("pdf_total_consumption_count")
    if parser_used:
        if total_count is not None:
            st.info(f"当前草稿来源：{parser_used} 管道:Total consumption 计数：{total_count}")
        else:
            st.info(f"当前草稿来源：{parser_used} 管道")

    if draft_form_id != form_id:
        st.info("你已切换目标表单,请重新点击“解析PDF”。")
        return

    write_mode = st.selectbox("写入方式", ["覆盖", "追加到末尾"], index=1, key=f"pdf_write_mode_{form_id}")

    editor_df = _to_display_placeholder(draft_df, ["P/N", "description"]) if not is_mapping_form else draft_df
    edited = st.data_editor(
        _with_display_index(editor_df),
        num_rows="dynamic",
        use_container_width=True,
        hide_index=False,
        key=f"pdf_draft_editor_{form_id}",
    )
    if not is_mapping_form:
        edited = _apply_pdf_mapping_selection(form_id, edited)

    st.subheader("Kimi复核(可选)")
    st.caption("默认不调用 Kimi,只有点击按钮才会进行复核对比。")
    default_kimi_key = os.environ.get("KIMI_API_KEY", "")
    kimi_key = st.text_input("Kimi API Key", value=default_kimi_key, type="password", key="kimi_api_key_input")
    if st.button("使用Kimi复核并对比", key="run_kimi_compare"):
        try:
            kimi_df = parse_with_kimi(file_bytes, api_key=kimi_key)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state["kimi_df"] = kimi_df
            st.session_state["kimi_compare"] = compare_ocr_kimi(edited, kimi_df)

    kimi_df = st.session_state.get("kimi_df")
    compare_result = st.session_state.get("kimi_compare")
    if kimi_df is not None and compare_result is not None:
        st.caption(
            f"OCR行数:{compare_result['ocr_count']} | Kimi行数:{compare_result['kimi_count']} | "
            f"匹配：{compare_result['match_count']}"
        )
        st.dataframe(_with_display_index(kimi_df), use_container_width=True)

        missing = compare_result["missing_in_ocr"]
        extra = compare_result["extra_in_ocr"]
        if missing:
            st.warning(f"OCR缺失(Kimi有):{missing}")
        if extra:
            st.info(f"OCR多出(Kimi无):{extra}")
        if not missing and not extra:
            st.success("OCR 与 Kimi 结果一致。")

    if st.button("写入表单", key="import_pdf_save"):
        fields, existing_df = get_form_data(form_id)
        form_meta = get_form_meta(form_id)
        final_df = _from_display_placeholder(edited, ["P/N", "description"]) if not is_mapping_form else edited
        if form_meta and form_meta.get("form_type") in ("delivery", "consumption"):
            missing_material_rows = []
            missing_qty_rows = []
            for index, row in enumerate(final_df.to_dict(orient="records"), start=1):
                material = str(row.get("material") or "").strip()
                qty = str(row.get("qty") or "").strip()
                pn = str(row.get("P/N") or "").strip()
                description = str(row.get("description") or "").strip()
                row_date = str(row.get("date") or "").strip()
                has_other_values = any([qty, pn, description, row_date])

                if has_other_values and not material:
                    missing_material_rows.append(index)
                elif material and not qty:
                    missing_qty_rows.append(index)

            if missing_material_rows:
                st.error(f"存在缺少 material 的行，请先补齐后再写入：第 {missing_material_rows} 行")
                return
            if missing_qty_rows:
                st.error(f"存在缺少 qty 的行，请先补齐后再写入：第 {missing_qty_rows} 行")
                return

        if write_mode == "追加到末尾":
            final_df = pd.concat([existing_df, final_df], ignore_index=True, sort=False)
        try:
            updated = replace_form_data(form_id, final_df, fields)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.success(f"导入完成，当前表单共 {updated} 行。")


def page_import_excel():
    st.header("Excel导入")
    st.caption("上传后可选择一个或多个 sheet 导入到映射表/基础表/送货单/消耗单。")

    uploaded = st.file_uploader("上传Excel", type=["xlsx", "xls"], key="excel_import_upload")
    excel_bytes = uploaded.getvalue() if uploaded else None

    sheet_names = []
    selected_sheets = []
    if excel_bytes:
        try:
            sheet_names = get_excel_sheet_names(io.BytesIO(excel_bytes))
        except ValueError as exc:
            st.error(str(exc))
            return
        default_sheet = [sheet_names[0]] if sheet_names else []
        selected_sheets = st.multiselect(
            "选择导入sheet",
            options=sheet_names,
            default=default_sheet,
            key="excel_selected_sheets",
            help="可多选。仅导入所选sheet的数据。",
        )

    import_target_label = st.selectbox("导入目标类型", ["映射表", "基础表", "送货单", "消耗单"], key="excel_target_type")
    target_form_type = FORM_TYPES[import_target_label]

    target_mode = st.radio("目标表单", ["导入到现有表单", "新建表单后导入"], horizontal=True, key="excel_target_mode")

    target_form_id = None
    if target_mode == "导入到现有表单":
        target_forms = fetch_forms(target_form_type)
        if not target_forms:
            st.warning(f"当前没有{import_target_label}，请切换到“新建表单后导入”。")
        else:
            options = [f"#{row[0]} | {row[2]}" for row in target_forms]
            selected_target = st.selectbox("选择目标表单", options, key="excel_target_existing")
            target_form_id = int(selected_target.split("|")[0].replace("#", "").strip())
    else:
        new_form_name = st.text_input("新表单名称", key="excel_new_form_name")
        new_bound_base_id = None
        if target_form_type in ("delivery", "consumption"):
            base_forms = fetch_forms("base")
            if not base_forms:
                st.warning("创建送货单/消耗单需要先有基础表。")
            else:
                base_options = [f"#{row[0]} | {row[2]}" for row in base_forms]
                selected_base = st.selectbox("绑定基础表", base_options, key="excel_new_bind_base")
                new_bound_base_id = int(selected_base.split("|")[0].replace("#", "").strip())

    write_mode = st.selectbox("写入方式", ["覆盖", "追加到末尾"], key="excel_write_mode")

    if st.button("执行Excel导入", key="run_excel_import"):
        if not uploaded:
            st.error("请先上传 Excel 文件。")
            return
        if not selected_sheets:
            st.error("请至少选择一个 sheet。")
            return

        try:
            if target_mode == "新建表单后导入":
                if not new_form_name.strip():
                    st.error("新表单名称不能为空。")
                    return
                target_form_id, created = create_form(
                    target_form_type,
                    new_form_name.strip(),
                    new_bound_base_id if target_form_type in ("delivery", "consumption") else None,
                )
                if created:
                    st.success(f"已创建目标表单：#{target_form_id}")
                else:
                    st.info(f"目标表单已存在，使用：#{target_form_id}")
            else:
                if not target_form_id:
                    st.error("请先选择目标表单。")
                    return

            updated, preview_df = import_excel_to_form(
                io.BytesIO(excel_bytes),
                target_form_id,
                write_mode="append" if write_mode == "追加到末尾" else "overwrite",
                selected_sheets=selected_sheets,
            )
        except ValueError as exc:
            st.error(str(exc))
            return

        st.success(f"导入完成，目标表单 #{target_form_id} 当前共 {updated} 行。")
        if preview_df is not None and not preview_df.empty:
            display_preview = _to_display_placeholder(preview_df.copy(), ["P/N", "description"])
            st.dataframe(_with_display_index(display_preview), use_container_width=True)


def main():
    st.set_page_config(page_title="Order System", layout="wide")
    init_db()
    page = st.sidebar.radio("页面", ["创建表单", "修改表单", "查看数据", "PDF导入", "Excel导入"])
    if page == "创建表单":
        page_create_form()
    elif page == "修改表单":
        page_edit_form_items()
    elif page == "PDF导入":
        page_import_pdf()
    elif page == "Excel导入":
        page_import_excel()
    else:
        page_view_data()


if __name__ == "__main__":
    main()
