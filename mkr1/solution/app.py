from collections import Counter
from contextlib import closing
from datetime import date
from hashlib import sha256
from pathlib import Path

import streamlit as st

from ai_report import ReportGenerationError, generate_report, prepare_analysis_data, revise_report
from analytics import (
    BASE_METRICS,
    CUSTOM_PERIOD,
    DEFAULT_PERIOD,
    REPORT_PERIODS,
    analyze_history,
    analyze_period,
    available_metrics,
    compare_metrics,
    daily_metrics,
    period_length,
    preset_dates,
    previous_period,
    valid_period,
)
from config import (
    AI_CONTEXT_MAX_CHARS,
    AI_REVISION_MAX_CHARS,
    AI_REVISION_MODES,
    APP_TITLE,
    KPI_LABELS,
    MAPPING_GROUPS,
    METRIC_LABELS,
    MONEY_METRICS,
    PERCENT_METRICS,
)
from data_loader import (
    ExcelLoadError,
    OPTIONAL_SALES_METRICS,
    SINGLE_COLUMN_METRICS,
    mapping_conflicts,
    open_excel,
    read_sheet,
    sheet_names,
    standardize_table,
    suggest_column_mapping,
    suggest_header_row,
    table_with_headers,
)
from visualization import TREND_METRICS, build_chart, delta_color


PREVIOUS_PERIOD = "Попередній аналогічний період"
SALES_CARD_ROWS = (
    ("budget", "actual_leads", "sales", "revenue"),
    ("cpl_actual", "cpa", "cr_sale", "roas"),
)
LEAD_CARD_ROWS = (
    ("budget", "impressions", "clicks", "fb_leads"),
    ("actual_leads", "ctr", "cpl_fb", "cpl_actual"),
)
GAP_REASONS = {
    "no_row": "Немає рядка за цю дату",
    "no_advertising": "Рекламні показники не заповнено",
    "incomplete": "Відсутні значення окремих показників",
}
STATISTIC_GROUPS = (
    ("Основні показники", {**{metric: METRIC_LABELS[metric] for metric in BASE_METRICS},
                         "frequency": "Середня денна частота показів"}, True),
    ("Розраховані рекламні показники", KPI_LABELS, False),
)
KPI_CARD_LABELS = METRIC_LABELS | KPI_LABELS
REPORT_STATE_KEYS = (
    "ai_report_result", "ai_report_inputs", "ai_report_text",
    "ai_revision_instructions", "ai_revision_applied", "ai_revision_mode",
)
ANALYSIS_STATE_KEYS = (
    "confirmed_mapping", "standardized_table", "period_results", "period_analysis", "period_changes",
    "ai_analysis_data", "report_preset", "report_custom_dates", "report_last_dates", "report_dates",
    "compare_periods", "comparison_preset", "comparison_dates",
)


def show_intro():
    st.html("""
        <div class="analyst-topline">
            <span class="analyst-wordmark"><span class="analyst-symbol" aria-hidden="true">✦</span>AI / MARKETING ANALYST</span>
            <span>LOCAL ANALYTICS · V1</span>
        </div>
        <div class="analyst-hero">
            <div class="analyst-orbit" aria-hidden="true"><span></span></div>
            <div class="analyst-hero-copy">
                <p class="analyst-eyebrow">МАРКЕТИНГОВА АНАЛІТИКА</p>
                <h1>Від рекламних даних <em>до обґрунтованих рішень.</em></h1>
                <p class="analyst-description">Аналізуйте ефективність реклами та формуйте маркетингові звіти за допомогою локальної мовної моделі.</p>
                <p class="analyst-local">Працює локально на вашому пристрої</p>
            </div>
        </div>
    """)


def section_heading(number, label):
    st.html(f'<h2 class="analyst-section"><span>{number}</span>{label}</h2>')


def show_preview(table):
    # Для перегляду зводимо змішані типи до тексту, зберігаючи порожні клітинки
    preview = table.head(5).map(str, na_action="ignore")
    st.dataframe(preview, width="stretch")


def show_upload():
    section_heading("01", "Завантаження даних")
    uploaded_file = st.file_uploader("Виберіть файл Excel", type=["xlsx"])
    if uploaded_file is None:
        return

    # Streamlit скорочує довгі назви у віджеті
    if len(uploaded_file.name) > 20:
        st.text(uploaded_file.name, width="stretch")
    content = uploaded_file.getvalue()
    # Ключ за вмістом скидає вибір навіть після заміни файлу з тією самою назвою
    file_key = sha256(content).hexdigest()
    details = st.container(gap="xsmall")
    sheet_column, header_column = details.columns((3, 2))
    sheet_fields = sheet_column.container(gap="xsmall")
    header_fields = header_column.container(gap="xsmall")
    try:
        with closing(open_excel(content)) as workbook:
            sheets = sheet_names(workbook)
            if not sheets:
                st.warning("У книзі немає табличних аркушів.")
                return
            sheet = sheet_fields.selectbox("Аркуш", sheets, key=f"sheet:{file_key}")
            raw_table = read_sheet(workbook, sheet)
    except ExcelLoadError as error:
        st.error(str(error))
        return

    if not raw_table.notna().any().any():
        st.warning("Обраний аркуш порожній. Виберіть інший аркуш або файл.")
        return

    suggested_row = suggest_header_row(raw_table)
    header_row = header_fields.number_input(
        "Рядок заголовків",
        min_value=1,
        max_value=len(raw_table),
        value=suggested_row or 1,
        step=1,
        key=f"header:{file_key}:{sheet}",
    )
    if suggested_row is None:
        header_fields.caption("Виберіть рядок заголовків вручну за його номером в Excel.")
    else:
        header_fields.caption(f"Запропонований рядок заголовків: {suggested_row}")

    table = table_with_headers(raw_table, header_row)
    sheet_fields.caption(f"Рядків: {table.shape[0]} · Стовпців: {table.shape[1]}")
    with details.expander("Початкові рядки аркуша", expanded=False):
        show_preview(raw_table)
    with details.expander("Попередній перегляд таблиці", expanded=False):
        show_preview(table)
    column_labels = dict(zip(raw_table.columns, table.columns))
    return table, column_labels, (file_key, sheet, header_row)


def clear_ai_report():
    for key in REPORT_STATE_KEYS:
        st.session_state.pop(key, None)


def clear_confirmation():
    for key in ANALYSIS_STATE_KEYS:
        st.session_state.pop(key, None)
    clear_ai_report()


def confirm_mapping(table, column_labels, source, selection, column_usage):
    required_metrics = [metric for metric in selection if metric not in OPTIONAL_SALES_METRICS]
    matched_count = sum(bool(selection[metric]) for metric in required_metrics)
    st.caption(f"Зіставлено обов’язкових показників: {matched_count} з {len(required_metrics)}")

    mapping = {}
    for metric, column_ids in selection.items():
        labels = [column_labels[column_id] for column_id in column_ids]
        mapping[metric] = next(iter(labels), None) if metric in SINGLE_COLUMN_METRICS else labels

    conflicts = mapping_conflicts(mapping)
    for metric, message in conflicts.items():
        st.warning(f"«{METRIC_LABELS[metric]}». {message}")
    reused = [column_labels[column_id] for column_id, count in column_usage.items() if count > 1]
    if reused:
        st.warning(f"Стовпці вибрано повторно: {', '.join(reused)}.")

    current = (source, {metric: tuple(column_ids) for metric, column_ids in selection.items()})
    can_confirm = matched_count == len(required_metrics) and not (conflicts or reused)
    if not can_confirm or st.session_state.get("confirmed_mapping") != current:
        clear_confirmation()
    if st.button("Підтвердити зіставлення", disabled=not can_confirm):
        st.session_state["standardized_table"] = standardize_table(table, mapping)
        st.session_state["confirmed_mapping"] = current
    if "confirmed_mapping" in st.session_state:
        st.success("Зіставлення підтверджено")


def show_mapping(table, column_labels, source):
    section_heading("02", "Зіставлення показників")
    if st.session_state.get("mapping_source") != source:
        ids_by_label = {label: column_id for column_id, label in column_labels.items()}
        st.session_state["mapping_source"] = source
        st.session_state["mapping_selection"] = {
            metric: [ids_by_label[label] for label in labels]
            for metric, labels in suggest_column_mapping(table).items()
        }
    selection = st.session_state["mapping_selection"]
    column_usage = Counter(column_id for column_ids in selection.values() for column_id in column_ids)

    def update_selection(metric, widget_key):
        value = st.session_state[widget_key]
        if metric in SINGLE_COLUMN_METRICS:
            value = [] if value is None else [value]
        selection[metric] = value

    def show_field(metric, label):
        selected_ids = selection[metric]
        options = [
            column_id for column_id in column_labels
            if not column_usage[column_id] or column_id in selected_ids
        ]
        key = f"mapping:{source}:{metric}"
        # Окремий стан зберігає вибір, коли змінюється список доступних стовпців
        widget_options = {
            "format_func": column_labels.__getitem__,
            "key": key,
            "on_change": update_selection,
            "args": (metric, key),
        }
        if metric in SINGLE_COLUMN_METRICS:
            st.session_state[key] = next(iter(selected_ids), None)
            st.selectbox(label, options, index=None, placeholder="Виберіть стовпець", **widget_options)
        else:
            st.session_state[key] = selected_ids
            st.multiselect(label, options, placeholder="Виберіть стовпці", **widget_options)

    date_column, *_ = st.columns(3)
    with date_column:
        show_field("date", METRIC_LABELS["date"])
    for group, (title, metrics) in zip(st.columns(3), MAPPING_GROUPS):
        with group:
            st.markdown(f"**{title}**")
            for metric, label in metrics:
                show_field(metric, label)

    confirm_mapping(table, column_labels, source, selection, column_usage)


def show_calendar(label, key, today, dates, *, disabled=False, on_change=None, args=None):
    return st.date_input(
        label, value=dates, min_value=date.min, max_value=today,
        format="DD.MM.YYYY", key=key, disabled=disabled, on_change=on_change, args=args,
    )


def use_custom_period(calendar_key):
    st.session_state["report_custom_dates"] = st.session_state[calendar_key]
    st.session_state["report_preset"] = CUSTOM_PERIOD


def format_days(count, *, calendar=False):
    if count % 10 == 1 and count % 100 != 11:
        unit = "календарний день" if calendar else "день"
    elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        unit = "календарні дні" if calendar else "дні"
    else:
        unit = "календарних днів" if calendar else "днів"
    return f"{count} {unit}"


def show_period_result(label, dates, today, table, selected_metrics, previous):
    if not valid_period(dates, today):
        st.error(f"{label}. Оберіть повний діапазон дат до сьогодні включно.")
        return None

    days = period_length(dates)
    st.caption(format_days(days, calendar=True))
    result = previous if previous and previous["dates"] == dates else analyze_period(table, dates, selected_metrics)
    gaps = result["gaps"]
    if result["ready"]:
        incomplete = sum(gap["reason"] == "incomplete" for gap in gaps)
        missing = len(gaps) - incomplete
        notices = []
        if missing:
            notices.append(f"{format_days(missing)} без рекламних даних")
        if incomplete:
            notices.append(f"{format_days(incomplete)} з неповними даними")
        if notices:
            st.markdown(f":orange[⚠ {label}: {' і '.join(notices)}.]")
    else:
        st.error(f"{label}. За вибраний період немає рекламних даних.")
    if gaps:
        with st.expander("Детальніше про відсутні дані", expanded=False):
            st.dataframe(
                [
                    {
                        "Дата": gap["date"].strftime("%d.%m.%Y"),
                        "Причина": GAP_REASONS[gap["reason"]],
                        "Відсутні показники": ", ".join(METRIC_LABELS[metric] for metric in gap["metrics"]),
                    }
                    for gap in gaps
                ],
                hide_index=True,
            )
    if dates[1] == today:
        st.markdown(f":orange[⚠ {label}: дані за сьогодні можуть бути неповними.]")
    return result


def format_metric(value, metric):
    if value is None:
        return "—"
    if metric in MONEY_METRICS:
        return f"{'-' if value < 0 else ''}${abs(value):.2f}"
    if metric in PERCENT_METRICS:
        return f"{value:.2f}%"
    return f"{value:.0f}" if metric != "frequency" and value.is_integer() else f"{value:.2f}"


def display_metric(results, metric):
    if results is None:
        return "—"
    result = results["metrics"][metric]
    text = format_metric(result["value"], metric)
    return f"{text} (неповні дані)" if result["value"] is not None and not result["complete"] else text


def show_key_metrics(report, changes, available):
    st.subheader("Ключові показники")
    card_rows = SALES_CARD_ROWS if available.intersection(OPTIONAL_SALES_METRICS) else LEAD_CARD_ROWS
    with st.container(key="analysis-kpis"):
        for row in card_rows:
            metrics = [metric for metric in row if metric in available]
            for column, metric in zip(st.columns(4), metrics):
                relative = changes.get(metric, {}).get("relative")
                column.metric(
                    KPI_CARD_LABELS[metric], display_metric(report, metric),
                    delta=None if relative is None else f"{relative:+.2f}%",
                    delta_color=delta_color(metric, relative),
                    delta_arrow="off" if not relative else "up" if relative > 0 else "down",
                )


def show_trends(report, report_daily, comparison_daily, available):
    st.subheader("Динаміка показників")
    if not report or not report["ready"]:
        return
    if period_length(report["dates"]) == 1:
        st.caption("Динаміка доступна для періодів тривалістю від двох днів.")
        return

    metrics = [metric for metric in TREND_METRICS if metric in available]
    for offset in range(0, len(metrics), 2):
        row = metrics[offset:offset + 2]
        for column, metric in zip(st.columns(len(row)), row):
            column.plotly_chart(
                build_chart(metric, report_daily, comparison_daily), width="stretch", height=300, theme=None,
                key=f"trend:{metric}", config={"displayModeBar": False},
            )


def show_statistics(report, comparison, compare, changes):
    st.subheader("Детальна статистика")
    for title, labels, show_absolute in STATISTIC_GROUPS:
        rows = []
        for metric, label in labels.items():
            row = {"Показник": label, "Звітний період": display_metric(report, metric)}
            if compare:
                change = changes.get(metric, {})
                relative = change.get("relative")
                row["Період порівняння"] = display_metric(comparison, metric)
                if show_absolute:
                    row["Абсолютна зміна"] = format_metric(change.get("absolute"), metric)
                row["Відносна зміна"] = "—" if relative is None else f"{relative:.2f}%"
            rows.append(row)
        with st.expander(title, expanded=False):
            st.dataframe(rows, height="content", hide_index=True)


def show_results(report, comparison, compare, changes, selected_metrics, report_daily, comparison_daily):
    if not any(period and period["ready"] for period in (report, comparison)):
        return
    section_heading("04", "Результати аналізу")
    available = available_metrics(selected_metrics)
    show_key_metrics(report, changes, available)
    show_trends(report, report_daily, comparison_daily, available)
    show_statistics(report, comparison, compare, changes)


def show_ai_report(payload, main, comparison, compare, project_context):
    inputs = (
        main["dates"] if main else None,
        comparison["dates"] if comparison else None,
        st.session_state.get("report_preset"),
        compare,
        st.session_state.get("comparison_preset") if compare else None,
        project_context,
    )
    ready = bool(payload and main and main["ready"] and (not compare or (comparison and comparison["ready"])))
    if not ready or st.session_state.get("ai_report_inputs") != inputs:
        clear_ai_report()

    if st.button("Сформувати звіт", disabled=not ready, type="primary"):
        clear_ai_report()
        try:
            with st.spinner("ШІ аналізує рекламні показники та формує звіт..."):
                report = generate_report(payload)
        except ReportGenerationError as error:
            st.error(str(error))
        else:
            st.session_state["ai_report_result"] = report
            st.session_state["ai_report_inputs"] = inputs
            st.session_state["ai_report_text"] = report["text"]

    result = st.session_state.get("ai_report_result")
    if result:
        if st.session_state.pop("ai_revision_applied", False):
            # Оновлюємо стан до створення текстових полів
            st.session_state["ai_report_text"] = result["text"]
            st.session_state["ai_revision_instructions"] = ""
        if result["done_reason"] == "length":
            st.warning("Досягнуто ліміту токенів. Звіт може бути неповним.")
        if not result["structure_valid"]:
            st.warning("Відповідь моделі не відповідає структурі «Висновки» та «Планування».")
        report_text = st.text_area("Маркетинговий звіт", value=None, height=420, key="ai_report_text")
        if result["structure_valid"] and result["done_reason"] != "length":
            with st.container(key="report-revision"):
                show_report_revision(payload, report_text)


def show_report_revision(payload, report_text):
    mode = st.radio(
        "Що потрібно скоригувати?",
        tuple(AI_REVISION_MODES),
        format_func=AI_REVISION_MODES.__getitem__,
        horizontal=True,
        key="ai_revision_mode",
    )
    instructions = st.text_area(
        "Додаткові інструкції до звіту",
        placeholder="Зазначте, що потрібно змінити у звіті...",
        height=80,
        max_chars=AI_REVISION_MAX_CHARS,
        key="ai_revision_instructions",
    )
    if st.button("Оновити звіт", disabled=not instructions.strip()):
        try:
            with st.spinner("Оновлюємо звіт..."):
                report = revise_report(payload, report_text or "", instructions, mode=mode)
        except ReportGenerationError as error:
            st.error(str(error))
        else:
            st.session_state["ai_report_result"] = report
            st.session_state["ai_revision_applied"] = True
            st.rerun()


def select_report_dates(today):
    default_index = None if "report_preset" in st.session_state else REPORT_PERIODS.index(DEFAULT_PERIOD)
    preset_column, calendar_column = st.columns(2)
    preset = preset_column.selectbox(
        "Період", REPORT_PERIODS, index=default_index, key="report_preset",
    )
    if preset == CUSTOM_PERIOD:
        initial_dates = st.session_state.get("report_custom_dates", st.session_state.get("report_last_dates", ()))
        calendar_key = "report_dates"
    else:
        initial_dates = preset_dates(preset, today)
        calendar_key = f"report_dates:{preset}:{today}"
    with calendar_column:
        main_dates = show_calendar(
            "Дати звітного періоду", calendar_key, today, initial_dates,
            on_change=use_custom_period, args=(calendar_key,),
        )
    st.session_state["report_last_dates"] = main_dates
    return main_dates


def select_comparison_dates(today, main):
    preset_column, calendar_column = st.columns(2)
    preset = preset_column.selectbox(
        "Період порівняння", (PREVIOUS_PERIOD, CUSTOM_PERIOD), key="comparison_preset",
    )
    previous_dates = previous_period(main["dates"]) if main else None
    automatic = preset == PREVIOUS_PERIOD
    calendar_key = f"comparison_dates:{previous_dates}" if automatic else "comparison_dates"
    with calendar_column:
        return show_calendar(
            "Дати періоду порівняння", calendar_key, today, previous_dates or (), disabled=automatic,
        )


def period_analysis(table, selected_metrics, main, comparison, previous):
    # Підтверджене зіставлення скидає кеш при зміні джерела або стовпців
    cached = st.session_state.get("period_analysis")
    if cached is not None and main is previous.get("report") and comparison is previous.get("comparison"):
        return cached

    changes = compare_metrics(main["metrics"], comparison["metrics"]) if main and comparison else {}
    report_daily, comparison_daily = (
        daily_metrics(period["data"], period["dates"], selected_metrics) if period else None
        for period in (main, comparison)
    )
    history = analyze_history(table, main, selected_metrics, comparison, changes) if main else None
    analysis = changes, report_daily, comparison_daily, history
    st.session_state["period_analysis"] = analysis
    return analysis


def show_periods(table, selected_metrics):
    today = date.today()
    previous = st.session_state.get("period_results", {})
    with st.container(key="analysis-periods", border=True):
        section_heading("03", "Період аналізу")
        main_dates = select_report_dates(today)
        main = show_period_result(
            "Звітний період", main_dates, today, table, selected_metrics, previous.get("report"),
        )
        comparison = None
        compare = st.checkbox("Порівняти з іншим періодом", key="compare_periods")
        if compare:
            comparison_dates = select_comparison_dates(today, main)
            comparison = show_period_result(
                "Період порівняння", comparison_dates, today, table, selected_metrics, previous.get("comparison"),
            )
            if main and comparison and period_length(main_dates) != period_length(comparison_dates):
                st.markdown(":orange[⚠ Періоди мають різну тривалість.]")

    changes, report_daily, comparison_daily, history = period_analysis(
        table, selected_metrics, main, comparison, previous,
    )
    st.session_state["period_results"] = {"report": main, "comparison": comparison}
    st.session_state["period_changes"] = changes
    show_results(main, comparison, compare, changes, selected_metrics, report_daily, comparison_daily)

    with st.container(key="analysis-report", border=True):
        section_heading("05", "AI-звіт")
        project_context = st.text_area(
            "Контекст проєкту (необов'язково)",
            placeholder="Опишіть продукт, мету реклами, особливості періоду та цільові CTR, CPL, CPA або конверсію...",
            height=80,
            max_chars=AI_CONTEXT_MAX_CHARS,
            key="ai_project_context",
            persist_state="session",
        )
        payload = None
        if main:
            payload = prepare_analysis_data(
                project_context, main, selected_metrics, today,
                comparison_enabled=compare, comparison=comparison, changes=changes, history=history,
            )
            st.session_state["ai_analysis_data"] = payload
        else:
            st.session_state.pop("ai_analysis_data", None)
        show_ai_report(payload, main, comparison, compare, project_context)


st.set_page_config(page_title=APP_TITLE, layout="wide")
st.html(Path(__file__).with_name("style.css"))

show_intro()
with st.container(key="analysis-upload", border=True):
    uploaded_table = show_upload()
if uploaded_table is None:
    clear_confirmation()
    st.session_state.pop("mapping_source", None)
    st.session_state.pop("mapping_selection", None)
else:
    with st.container(key="analysis-mapping", border=True):
        show_mapping(*uploaded_table)
    if "confirmed_mapping" in st.session_state:
        _, confirmed_selection = st.session_state["confirmed_mapping"]
        selected_metrics = [metric for metric, columns in confirmed_selection.items() if columns and metric != "date"]
        show_periods(st.session_state["standardized_table"], selected_metrics)
