from bisect import bisect_left
from datetime import date, datetime
from io import BytesIO
import math
import re
import unicodedata

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


COLUMN_ALIASES = {
    "date": ("дата", "дата звіту", "date", "reporting starts", "day", "день"),
    "budget": (
        "рекламний бюджет", "бюджет", "бюджета", "витрати", "сума витрат",
        "бюджет реклами", "рекламный бюджет", "расходы", "сумма расходов",
        "витрати на рекламу", "расходы на рекламу", "затраты", "amount spent", "spend", "budget",
    ),
    "impressions": (
        "покази", "показів", "кількість показів", "показы", "количество показов", "impressions",
    ),
    "frequency": ("частота", "частота показів", "частота показов", "frequency"),
    "clicks": (
        "кліки по посиланню", "кліки на посилання", "кліки за посиланням",
        "кількість кліків по посиланню", "кількість кліків за посиланням",
        "клики по ссылке", "клики на ссылку", "количество кликов по ссылке", "link clicks",
    ),
    "fb_leads": (
        "ліди fb", "кількість лідів fb", "лідів продажі fb", "ліди meta",
        "лиды fb", "лидов fb", "количество лидов fb", "лидов продажи fb",
        "fb leads", "leads fb", "meta leads",
    ),
    "actual_leads": (
        "фактичні ліди", "кількість фактичних лідів", "ліди факт", "ліди фактично",
        "фактичні заявки", "лиды факт", "лиды фактически", "фактические лиды", "actual leads",
    ),
    "sales": (
        "продажі", "кількість продажів", "фактичні продажі", "продажі фактично",
        "кількість оплат", "продажи", "продажи фактически", "количество продаж",
        "количество оплат", "sales count", "purchase count", "purchases",
    ),
    "revenue": (
        "оборот", "дохід", "виручка", "сума продажів", "сума оплат",
        "выручка", "доход", "сумма продаж", "сумма оплат", "revenue", "sales amount",
        "purchase conversion value",
    ),
}

OPTIONAL_SALES_METRICS = ("sales", "revenue")
SINGLE_COLUMN_METRICS = ("date", "impressions", "frequency", "clicks")
GENERAL_MATCH_KINDS = ("marked", "overall", "keyword")
TOTAL_WORDS = {
    "всього", "усього", "разом", "підсумок", "загальна", "загальний", "загалом",
    "итого", "всего", "общий", "общая", "total",
}
DERIVED_WORDS = {
    "cpm", "cpc", "cpl", "cpa", "ctr", "cpp", "cr", "roas", "roi", "romi",
    "конверсія", "конверсии", "конверсия", "conversion", "конверсії",
    "ціна", "ціни", "цена", "стоимость", "вартість", "середній", "середня",
    "средний", "средняя", "average", "окупність", "окупаемость",
    "cost", "price", "rate",
}
COMPONENT_WORDS = {
    "тариф", "тарифу", "тарифа", "пакет", "пакета", "продукт", "продукту",
    "tier", "plan", "package", "product", "tariff", "vip", "basic", "standard", "premium",
    "базовий", "стандарт", "преміум",
}
UNIT_WORDS = {"грн", "uah", "usd", "eur", "шт", "од", "units"}
CONTEXT_WORDS = {"реклама", "реклами", "facebook", "fb", "meta", "ads", "daily", "день"}
SALES_STAGES = {
    "primary": {
        "первинні", "первинних", "перші", "первичные", "первичных", "первые", "initial", "primary",
    },
    "renewal": {"продовження", "продовжень", "подовження", "продление", "продлений", "renewal", "renewals"},
    "additional": {
        "додаткові", "додаткових", "дополнительные", "дополнительных", "upsell", "upsells", "addon",
    },
}


def _column_words(name):
    name = unicodedata.normalize("NFKC", name).casefold()
    words = re.findall(r"[^\W_]+", name)
    return tuple("fb" if word in {"фб", "facebook", "фейсбук"} else word for word in words)


def _sales_stage(words):
    return frozenset(stage for stage, markers in SALES_STAGES.items() if markers.intersection(words))


def _base_column_name(column):
    return re.sub(r" \((?:[2-9]|[1-9]\d+)\)$", "", column)


def _column_match(column):
    # Суфікси повторюваних заголовків додає імпорт Excel
    words = _column_words(_base_column_name(column))
    if DERIVED_WORDS.intersection(words) and words != ("purchase", "conversion", "value"):
        return None

    marked_total = bool(TOTAL_WORDS.intersection(words))
    sales_stage = _sales_stage(words)
    core = tuple(word for word in words if word not in TOTAL_WORDS and word not in UNIT_WORDS)
    candidates = []
    for metric, names in COLUMN_ALIASES.items():
        if metric in OPTIONAL_SALES_METRICS and sales_stage:
            continue
        for alias in names:
            phrase = tuple(alias.split())
            if core == phrase:
                candidates.append((2, len(phrase), metric, "marked" if marked_total else "overall"))
                continue
            for start in range(len(core) - len(phrase) + 1):
                if core[start:start + len(phrase)] != phrase:
                    continue
                qualifiers = core[:start] + core[start + len(phrase):]
                tier_number = len(qualifiers) == 1 and re.fullmatch(r"[0-9]{1,2}", qualifiers[0])
                if not marked_total and (COMPONENT_WORDS.intersection(qualifiers) or tier_number):
                    candidates.append((1, len(phrase), metric, "component"))
                elif set(qualifiers) <= CONTEXT_WORDS:
                    candidates.append((1, len(phrase), metric, "marked" if marked_total else "keyword"))
    if not candidates:
        return None
    rank = max(candidate[:2] for candidate in candidates)
    matches = {(metric, kind) for priority, length, metric, kind in candidates if (priority, length) == rank}
    return matches.pop() if len(matches) == 1 else None


DATE_TEXT = re.compile(
    r"(?:\d{1,2}[./-]\d{1,2}(?:[./-](?:\d{4}|\d{2}))?|\d{4}-\d{2}-\d{2})"
)


def _date_parts(value):
    if isinstance(value, date):
        return (value.year, value.month, value.day) if pd.notna(value) else None
    if not isinstance(value, str) or not DATE_TEXT.fullmatch(value.strip()):
        return None
    parts = re.split(r"[./-]", value.strip())
    if len(parts[0]) == 4:
        year, month, day = map(int, parts)
    else:
        day, month = map(int, parts[:2])
        year = int(parts[2]) if len(parts) == 3 else None
        if len(parts) == 3 and len(parts[2]) == 2:
            year += 2000
    try:
        date(2000 if year is None else year, month, day)
    except ValueError:
        return None
    return year, month, day


def _looks_like_date(value):
    return _date_parts(value) is not None


def _normalize_dates(values):
    parts = [_date_parts(value) for value in values]
    anchors = [index for index, item in enumerate(parts) if item and item[0] is not None]
    default_year = date.today().year
    normalized = []
    for index, item in enumerate(parts):
        if item is None:
            normalized.append(None)
            continue
        year, month, day = item
        if year is None:
            year = default_year
            if anchors:
                # Для дат без року беремо рік найближчого рядка з повною датою
                position = bisect_left(anchors, index)
                nearby = anchors[max(0, position - 1):position + 1]
                year = parts[min(nearby, key=lambda anchor: abs(anchor - index))][0]
        try:
            normalized.append(datetime(year, month, day))
        except ValueError:
            normalized.append(None)
    return pd.Series(normalized, index=values.index, dtype="datetime64[us]")


def suggest_column_mapping(table):
    matches = {
        metric: {kind: [] for kind in (*GENERAL_MATCH_KINDS, "component")}
        for metric in COLUMN_ALIASES
    }
    for column in table.columns:
        match = _column_match(column)
        if match is not None:
            metric, kind = match
            matches[metric][kind].append(column)

    mapping = {}
    for metric, groups in matches.items():
        general_matches = next((groups[kind] for kind in GENERAL_MATCH_KINDS if groups[kind]), [])
        components = groups["component"]
        if general_matches or metric in SINGLE_COLUMN_METRICS:
            candidates = general_matches or components
            mapping[metric] = candidates if len(candidates) == 1 else []
        else:
            names = {_column_words(_base_column_name(column)) for column in components}
            mapping[metric] = components if len(names) == len(components) else []

    if not mapping["date"]:
        candidates = []
        assigned = {column for columns in mapping.values() for column in columns}
        for column in matches["date"]["marked"] or matches["date"]["overall"] or table.columns:
            if column in assigned:
                continue
            values = [value for value in table[column].head(50) if _has_value(value)]
            if values and sum(map(_looks_like_date, values)) / len(values) >= 0.8:
                candidates.append(column)
        if len(candidates) == 1:
            mapping["date"] = candidates
    return mapping


def mapping_conflicts(mapping):
    conflicts = {}
    for metric, columns in mapping.items():
        if metric in SINGLE_COLUMN_METRICS or len(columns) < 2:
            continue
        names = [_column_words(column) for column in columns]
        if any(TOTAL_WORDS.intersection(name) for name in names) or any(
            match and match[0] == metric and match[1] in GENERAL_MATCH_KINDS
            for match in map(_column_match, columns)
        ):
            conflicts[metric] = "Виберіть загальний стовпець або його складові, щоб уникнути дублювання."
        if metric in OPTIONAL_SALES_METRICS:
            stages = {_sales_stage(name) for name in names}
            if len(stages) > 1 or any(len(stage) > 1 for stage in stages):
                conflicts[metric] = "Виберіть стовпці одного етапу продажів."
    return conflicts


MONEY_METRICS = {"budget", "revenue"}
MONEY_TEXT_LABEL = re.compile(
    r"(?:US|CA|AU|C|A)\$|(?<![^\W\d_])"
    r"(?:UAH|USD|EUR|GBP|PLN|CHF|CAD|AUD|NZD|JPY|CNY|RUB|CZK|SEK|NOK|DKK|TRY|"
    r"HUF|RON|ILS|INR|AED|SAR|KRW|BRL|MXN|SGD|HKD|ZAR|KZT|GEL|грн\.?|руб\.?|zł)"
    r"(?![^\W\d_])",
    re.IGNORECASE,
)
NUMBER_TEXT = re.compile(
    r"(?:[0-9]+|[0-9]{1,3}(?:[ '][0-9]{3})+)(?:[.,][0-9]+)?"
    r"|[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]+"
    r"|[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]+"
    r"|[0-9]{1,3}(?:,[0-9]{3}){2,}|[0-9]{1,3}(?:\.[0-9]{3}){2,}"
)


def _strip_money_labels(text):
    text = MONEY_TEXT_LABEL.sub(" ", text)
    return "".join(" " if unicodedata.category(char) == "Sc" else char for char in text)


def _numeric_value(value, monetary=False):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if not isinstance(value, str):
        return None

    value = unicodedata.normalize("NFKC", value).replace("−", "-").replace("’", "'")
    if monetary:
        digits = re.search(r"[0-9].*[0-9]", value)
        if digits and _strip_money_labels(digits.group()) != digits.group():
            return None
        value = _strip_money_labels(value)
    value = re.sub(r"\s+", " ", value)
    value = value.strip()
    factor = 1
    if value.startswith("(") and value.endswith(")"):
        factor, value = -1, value[1:-1].strip()
    elif value.startswith(("-", "+")):
        factor, value = (-1 if value[0] == "-" else 1), value[1:].strip()
    if not NUMBER_TEXT.fullmatch(value):
        return None
    value = value.replace(" ", "").replace("'", "")
    if "," in value and "." in value:
        decimal = "," if value.rfind(",") > value.rfind(".") else "."
        value = value.replace("." if decimal == "," else ",", "")
    elif value.count(",") > 1 or value.count(".") > 1:
        value = value.replace(",", "").replace(".", "")
    number = factor * float(value.replace(",", "."))
    return number if math.isfinite(number) else None


def standardize_table(table, mapping):
    dates = _normalize_dates(table[mapping["date"]]).dropna()
    table = table.loc[dates.index]
    result = pd.DataFrame({"date": dates})
    for metric, selection in mapping.items():
        if metric == "date":
            continue
        if not selection:
            result[metric] = pd.Series(pd.NA, index=table.index, dtype="Float64")
            continue
        columns = [selection] if metric in SINGLE_COLUMN_METRICS else selection
        monetary = metric in MONEY_METRICS
        values = table[columns].map(lambda value: _numeric_value(value, monetary)).astype("Float64")
        totals = values.sum(axis=1, min_count=len(columns)).astype("Float64")
        result[metric] = totals.replace([math.inf, -math.inf], pd.NA)
    return result


class ExcelLoadError(ValueError):
    pass


def open_excel(content):
    # Книгу закриває викликач
    if not content:
        raise ExcelLoadError("Файл порожній. Завантажте інший файл .xlsx.")
    try:
        return load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as error:
        raise ExcelLoadError(
            "Не вдалося відкрити файл. Перевірте, чи це справна книга Excel (.xlsx)."
        ) from error


def sheet_names(workbook):
    return [sheet.title for sheet in workbook.worksheets]


def read_sheet(workbook, sheet_name):
    try:
        rows = list(workbook[sheet_name].iter_rows(values_only=True))
    except Exception as error:
        raise ExcelLoadError("Не вдалося зчитати обраний аркуш.") from error

    table = pd.DataFrame(rows, dtype=object)
    table.index = pd.RangeIndex(1, len(table) + 1, name="Рядок Excel")
    table.columns = [get_column_letter(index) for index in range(1, table.shape[1] + 1)]
    return table


def _has_value(value):
    return pd.notna(value) and (not isinstance(value, str) or bool(value.strip()))


def suggest_header_row(table, scan_limit=30):
    rows = [
        (row_number, values)
        for row_number, *values in table.head(scan_limit).itertuples(index=True, name=None)
        if any(_has_value(value) for value in values)
    ]
    best_row = None
    best_score = None

    for position, (row_number, values) in enumerate(rows):
        filled = [value for value in values if _has_value(value)]
        labels = [value.strip().casefold() for value in filled if isinstance(value, str)]
        next_values = rows[position + 1][1] if position + 1 < len(rows) else ()
        # Текст над числом або датою часто є назвою стовпця
        type_changes = sum(
            isinstance(label, str) and bool(label.strip())
            and pd.notna(value) and not isinstance(value, str)
            for label, value in zip(values, next_values)
        )
        non_text_count = len(filled) - len(labels)
        score = (len(labels) - non_text_count + type_changes, len(labels), len(set(labels)))
        if best_score is None or score > best_score:
            best_row, best_score = row_number, score

    return best_row


def table_with_headers(table, header_row):
    names = []
    used_names = set()
    for column, value in table.loc[header_row].items():
        label = str(value).strip() if pd.notna(value) else ""
        base_name = label or f"Стовпець {column}"
        name = base_name
        suffix = 2
        while name in used_names:
            name = f"{base_name} ({suffix})"
            suffix += 1
        used_names.add(name)
        names.append(name)

    result = table.iloc[header_row:].copy()
    result.columns = names
    return result
