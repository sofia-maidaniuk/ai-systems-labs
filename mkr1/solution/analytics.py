from datetime import timedelta
import math

import pandas as pd

from config import (
    HIGHER_IS_BETTER,
    HISTORICAL_MODERATE_THRESHOLD,
    HISTORICAL_SIGNIFICANT_THRESHOLD,
    LOWER_IS_BETTER,
    NEUTRAL_CHANGE_THRESHOLD,
)


CUSTOM_PERIOD = "Власний період"
DEFAULT_PERIOD = "Минулий тиждень"
REPORT_PERIODS = (
    "Сьогодні", "Вчора", "Цей тиждень", DEFAULT_PERIOD,
    "Цей місяць", "Минулий місяць", CUSTOM_PERIOD,
)
ADVERTISING_METRICS = ("budget", "impressions", "frequency", "clicks")
BASE_METRICS = (*ADVERTISING_METRICS, "fb_leads", "actual_leads", "sales", "revenue")
KPI_FORMULAS = {
    "cpm": ("budget", "impressions", 1000),
    "ctr": ("clicks", "impressions", 100),
    "cpc": ("budget", "clicks", 1),
    "cpl_fb": ("budget", "fb_leads", 1),
    "cpl_actual": ("budget", "actual_leads", 1),
    "cr_fb": ("fb_leads", "clicks", 100),
    "cr_actual": ("actual_leads", "clicks", 100),
    "cr_sale": ("sales", "actual_leads", 100),
    "cpa": ("budget", "sales", 1),
    "average_order": ("revenue", "sales", 1),
    "roas": ("revenue", "budget", 100),
}
ONE_DAY = timedelta(days=1)
HISTORICAL_KPIS = ("frequency", *(metric for metric in KPI_FORMULAS if metric not in {"cpl_fb", "cr_fb"}))
HISTORICAL_PRIORITY = ("cpl_actual", "cr_actual", "cr_sale", "cpa", "ctr")


def preset_dates(preset, today):
    yesterday = today - ONE_DAY
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    previous_month_end = month_start - ONE_DAY
    return {
        "Сьогодні": (today, today),
        "Вчора": (yesterday, yesterday),
        "Цей тиждень": (week_start, today),
        DEFAULT_PERIOD: (week_start - timedelta(days=7), week_start - ONE_DAY),
        "Цей місяць": (month_start, today),
        "Минулий місяць": (previous_month_end.replace(day=1), previous_month_end),
    }[preset]


def period_length(dates):
    start, end = dates
    return (end - start).days + 1


def valid_period(dates, today):
    return bool(dates) and len(dates) == 2 and dates[0] <= dates[1] <= today


def previous_period(dates):
    start, _ = dates
    length = period_length(dates)
    if start.toordinal() <= length:
        return None
    return start - timedelta(days=length), start - ONE_DAY


def filter_period(table, dates):
    start, end = dates
    matching = table["date"].between(pd.Timestamp(start), pd.Timestamp(end))
    return table.loc[matching].copy()


def _period_coverage(table, dates, selected_metrics):
    calendar = pd.date_range(*dates, unit="us", name="date")
    dates_in_table = table["date"]
    known_values = table[list(selected_metrics)].notna()
    complete = known_values.groupby(dates_in_table).all().reindex(calendar, fill_value=False)
    ad_values = table[list(ADVERTISING_METRICS)].notna().any(axis=1)
    has_advertising = ad_values.groupby(dates_in_table).any().reindex(calendar, fill_value=False)
    dates_present = pd.Series(calendar.isin(dates_in_table), index=calendar)
    gaps = []
    for day in calendar[~has_advertising | ~complete.all(axis=1)]:
        if not dates_present.loc[day]:
            reason = "no_row"
        elif not has_advertising.loc[day]:
            reason = "no_advertising"
        else:
            reason = "incomplete"
        missing = complete.columns[~complete.loc[day]].tolist()
        gaps.append({"date": day.date(), "reason": reason, "metrics": missing})
    return complete, gaps, bool(has_advertising.any())


def _finite_number(value):
    return float(value) if pd.notna(value) and math.isfinite(value) else None


def safe_divide(numerator, denominator, scale=1):
    numerator = _finite_number(numerator)
    denominator = _finite_number(denominator)
    if numerator is None or denominator is None or denominator == 0:
        return None
    return _finite_number(numerator / denominator * scale)


def _aggregate_metrics(table, completeness):
    metrics = {}
    for metric in BASE_METRICS:
        value = None
        if metric in completeness:
            if metric == "frequency":
                # Кожна дата має однакову вагу, навіть якщо в аркуші є кілька рядків за день
                value = table.groupby("date")[metric].mean().mean()
            else:
                value = table[metric].sum(min_count=1)
        value = _finite_number(value)
        metrics[metric] = {
            "value": value,
            "complete": value is not None and bool(completeness[metric]),
        }
    return metrics


def _complete_value(metric):
    return metric["value"] if metric["complete"] else None


def _calculate_metrics(table, completeness):
    metrics = _aggregate_metrics(table, completeness)
    for metric, (numerator, denominator, scale) in KPI_FORMULAS.items():
        value = safe_divide(_complete_value(metrics[numerator]), _complete_value(metrics[denominator]), scale)
        metrics[metric] = {"value": value, "complete": value is not None}
    return metrics


def analyze_period(table, dates, selected_metrics):
    filtered = filter_period(table, dates)
    complete, gaps, ready = _period_coverage(filtered, dates, selected_metrics)
    metrics = _calculate_metrics(filtered, complete.all())
    return {"dates": dates, "data": filtered, "ready": ready, "gaps": gaps, "metrics": metrics}


def available_metrics(selected_metrics):
    selected = set(selected_metrics)
    return selected | {
        metric for metric, (numerator, denominator, _) in KPI_FORMULAS.items()
        if {numerator, denominator} <= selected
    }


def daily_metrics(table, dates, selected_metrics):
    daily = {}
    columns = list(selected_metrics)
    for day, rows in table.groupby("date"):
        completeness = rows[columns].notna().all()
        metrics = _calculate_metrics(rows, completeness)
        daily[day] = {metric: _complete_value(result) for metric, result in metrics.items()}

    # Дні без рядків залишають розриви на графіках
    calendar = pd.date_range(*dates, unit="us", name="date")
    return pd.DataFrame.from_dict(daily, orient="index").reindex(
        index=calendar, columns=[*BASE_METRICS, *KPI_FORMULAS],
    )


def compare_metrics(current, previous):
    changes = {}
    for metric, result in current.items():
        value = _complete_value(result)
        baseline = _complete_value(previous[metric])
        absolute = _finite_number(value - baseline) if value is not None and baseline is not None else None
        changes[metric] = {"absolute": absolute, "relative": safe_divide(absolute, baseline, 100)}
    return changes


def _change_facts(current, previous, changes, metrics, equal_length):
    facts = {}
    for metric in metrics:
        change = changes.get(metric, {})
        absolute = change.get("absolute")
        value = _complete_value(current[metric])
        baseline = _complete_value(previous[metric])
        if absolute is None or value is None or baseline is None:
            continue

        direction = "up" if absolute > 0 else "down" if absolute < 0 else "unchanged"
        relative = change.get("relative")
        significant = direction != "unchanged" and (
            relative is None or abs(relative) > NEUTRAL_CHANGE_THRESHOLD
        )
        preference = None
        if metric in HIGHER_IS_BETTER:
            preference = "up"
        elif metric in LOWER_IS_BETTER:
            preference = "down"
        desirability = "neutral"
        comparable = equal_length or metric not in BASE_METRICS or metric == "frequency"
        if significant and preference and comparable:
            desirability = "desirable" if direction == preference else "undesirable"
        facts[metric] = {
            "current": value, "previous": baseline, "absolute": absolute,
            "direction": direction, "significant": significant, "desirability": desirability,
        }
    return facts


def _relationship_facts(changes, equal_length, cpa_above_order_value):
    facts = []

    def direction(metric):
        change = changes.get(metric)
        return (change["direction"] if change["significant"] else "stable") if change else None

    budget, leads, sales = (direction(metric) for metric in ("budget", "actual_leads", "sales"))
    cpm, ctr, cpc = (direction(metric) for metric in ("cpm", "ctr", "cpc"))
    cpl, lead_cr, sale_cr, cpa = (
        direction(metric) for metric in ("cpl_actual", "cr_actual", "cr_sale", "cpa")
    )

    if equal_length:
        if budget == "stable" and leads == "down" and cpl == "up":
            facts.append("За практично незмінного бюджету фактичних лідів стало менше, а їхня вартість зросла.")
        for count, cost, results, cost_label in (
            (leads, cpl, "фактичних лідів", "вартість фактичного ліда"),
            (sales, cpa, "продажів", "вартість залучення покупця"),
        ):
            if budget == "up" and count in ("stable", "down"):
                facts.append(f"Бюджет зріс, а кількість {results} суттєво не збільшилася.")
            elif budget == "up" and count == "up" and cost == "up":
                facts.append(f"Разом із бюджетом зросли кількість {results} та {cost_label}.")
            elif count == "up" and budget in ("stable", "down"):
                facts.append(f"Кількість {results} зросла без суттєвого збільшення бюджету.")

    if cpc == "up" and (cpm == "up" or ctr == "down"):
        components = []
        if cpm == "up":
            components.append("зростанням CPM")
        if ctr == "down":
            components.append("зниженням CTR")
        context = ", хоча CPM знизився" if cpm == "down" else ""
        facts.append(f"CPC зріс одночасно зі {' та '.join(components)}{context}.")
    elif ctr == "down" and cpm in ("up", "down"):
        facts.append(f"CPM {'зріс' if cpm == 'up' else 'знизився'}, а CTR знизився.")
    if ctr == "up" and lead_cr == "down":
        facts.append("CTR зріс, а конверсія з кліку у фактичний лід знизилася.")
    if direction("frequency") == "up" and ctr == "down":
        facts.append("Частота показів зросла одночасно зі зниженням CTR.")
    if cpl == "up" and (cpc == "up" or lead_cr == "down"):
        components = []
        if cpc == "up":
            components.append("зростанням CPC")
        if lead_cr == "down":
            components.append("зниженням конверсії з кліку у фактичний лід")
        facts.append(f"Вартість фактичного ліда зросла одночасно зі {' та '.join(components)}.")
    if equal_length and cpl == "down" and sales in ("stable", "down"):
        facts.append("Вартість фактичного ліда знизилася, але кількість продажів суттєво не зросла.")
    if equal_length and leads == sales == "down":
        facts.append("Кількість фактичних лідів і продажів зменшилася.")
    if equal_length and leads in ("stable", "up") and sale_cr == "down":
        facts.append("Фактичних лідів суттєво не поменшало, але конверсія в оплату знизилася.")
    if cpa == "up" and (cpl == "up" or sale_cr == "down"):
        components = []
        if cpl == "up":
            components.append("подорожчанням фактичних лідів")
        if sale_cr == "down":
            components.append("зниженням конверсії в оплату")
        facts.append(f"Зростання CPA супроводжується {' та '.join(components)}.")
    if equal_length and sales == "up" and direction("average_order") == "down":
        facts.append("Продажів стало більше, а середній чек знизився.")
    revenue = direction("revenue")
    if equal_length and sales == revenue == "down":
        facts.append("Сума продажів і кількість продажів зменшилися одночасно.")
    if cpa_above_order_value:
        facts.append("Вартість залучення покупця перевищує середній чек за звітний період.")
    if equal_length and direction("roas") == "down" and (budget == "up" or revenue == "down"):
        components = []
        if budget == "up":
            components.append("зростанням витрат")
        if revenue == "down":
            components.append("зменшенням доходу")
        facts.append(f"ROAS знизився одночасно зі {' та '.join(components)}.")
    return facts


def prepare_analytical_facts(report, comparison, changes, metrics):
    current = report["metrics"]
    equal_length = bool(comparison and period_length(report["dates"]) == period_length(comparison["dates"]))
    comparison_facts = (
        _change_facts(current, comparison["metrics"], changes, metrics, equal_length) if comparison else {}
    )
    cpa, average_order = (_complete_value(current[metric]) for metric in ("cpa", "average_order"))
    cpa_above_order_value = cpa is not None and average_order is not None and cpa > average_order
    relationships = _relationship_facts(comparison_facts, equal_length, cpa_above_order_value)

    stages = []
    for metric, stage in (
        ("cpm", "Ефективність показів реклами"),
        ("ctr", "Клікабельність реклами"),
        ("cr_actual", "Перехід від кліку до фактичного ліда"),
        ("cr_sale", "Перехід від фактичного ліда до оплати"),
        ("roas", "Співвідношення рекламних витрат і доходу"),
    ):
        if comparison_facts.get(metric, {}).get("desirability") == "undesirable":
            stages.append(stage)
    if cpa_above_order_value:
        stage = "Співвідношення рекламних витрат і доходу"
        if stage not in stages:
            stages.append(stage)
    return {"changes": comparison_facts, "relationships": relationships, "attention_stages": stages}


def _history_months(report_start):
    month_start = report_start.replace(day=1)
    months = []
    for _ in range(3):
        if month_start.toordinal() == 1:
            break
        end = month_start - ONE_DAY
        month_start = end.replace(day=1)
        months.append((month_start, end))
    return months[::-1]


def _historical_benchmarks(months, selected_metrics):
    applicable = available_metrics(selected_metrics)
    totals_by_months = {}
    benchmarks = {}
    for metric in (key for key in HISTORICAL_KPIS if key in applicable):
        inputs = ("frequency",) if metric == "frequency" else KPI_FORMULAS[metric][:2]
        eligible = tuple(
            index for index, month in enumerate(months)
            if all(month["metrics"][key]["complete"] for key in inputs)
        )
        if not eligible:
            continue
        if eligible not in totals_by_months:
            periods = [months[index] for index in eligible]
            # Загальний KPI рахуємо з вихідних даних, навіть якщо в окремому місяці знаменник нульовий
            completeness = {
                key: all(period["metrics"][key]["complete"] for period in periods)
                for key in selected_metrics
            }
            data = pd.concat([period["data"] for period in periods], ignore_index=True)
            totals_by_months[eligible] = _calculate_metrics(data, completeness)

        overall = _complete_value(totals_by_months[eligible][metric])
        monthly = {}
        for index in eligible:
            month = months[index]
            value = _complete_value(month["metrics"][metric])
            if value is not None:
                monthly[month["dates"][0].strftime("%Y-%m")] = value
        if overall is None or not monthly:
            continue

        benchmarks[metric] = {
            "overall": overall, "min": min(monthly.values()), "max": max(monthly.values()),
            "months_used": [months[index]["dates"][0].strftime("%Y-%m") for index in eligible],
            "monthly": monthly,
        }
    return benchmarks


def _history_deviation(value, benchmark, metric):
    overall = benchmark["overall"]
    relative = safe_divide(value - overall, overall, 100)
    if relative is None:
        level = "unavailable"
    elif abs(relative) <= HISTORICAL_MODERATE_THRESHOLD or math.isclose(abs(relative), HISTORICAL_MODERATE_THRESHOLD):
        level = "near"
    elif abs(relative) <= HISTORICAL_SIGNIFICANT_THRESHOLD or math.isclose(abs(relative), HISTORICAL_SIGNIFICANT_THRESHOLD):
        level = "moderate"
    else:
        level = "significant"

    direction = "above" if value > overall else "below" if value < overall else "equal"
    position = (
        "below" if value < benchmark["min"] and not math.isclose(value, benchmark["min"])
        else "above" if value > benchmark["max"] and not math.isclose(value, benchmark["max"])
        else "within"
    )
    favorable = (direction == "above" and metric in HIGHER_IS_BETTER) or (
        direction == "below" and metric in LOWER_IS_BETTER
    )
    directional = metric in HIGHER_IS_BETTER or metric in LOWER_IS_BETTER
    desirability = "neutral"
    if directional and level in ("moderate", "significant"):
        desirability = "favorable" if favorable else "unfavorable"
    return {
        "metric": metric, "direction": direction, "level": level,
        "range_position": position, "desirability": desirability,
    }


def _historical_facts(report, benchmarks, changes):
    current = report["metrics"]
    priority = {metric: index for index, metric in enumerate(HISTORICAL_PRIORITY)}
    severity = {"significant": 0, "moderate": 1, "near": 2, "unavailable": 3}
    facts = []
    for metric, benchmark in benchmarks.items():
        value = _complete_value(current[metric])
        if value is None:
            continue
        fact = _history_deviation(value, benchmark, metric)
        if metric == "cpa" and len(benchmark["monthly"]) >= 2 and fact["range_position"] == "within":
            fact["interpretation"] = (
                "CPA у межах місячних результатів проєкту. Якщо він вищий за середній чек, "
                "це описує лише економіку першого продажу й не доводить погіршення реклами."
            )
        change = changes.get(metric, {})
        if change.get("significant"):
            direction_agrees = (change["direction"], fact["direction"]) in {("up", "above"), ("down", "below")}
            if not direction_agrees or fact["range_position"] == "within":
                fact["comparison_direction"] = change["direction"]
        if metric not in priority and fact["level"] in ("near", "unavailable"):
            continue
        facts.append(fact)
    facts.sort(key=lambda fact: (
        severity[fact["level"]],
        fact["range_position"] == "within",
        priority.get(fact["metric"], len(priority)),
    ))
    if not any(fact["metric"] == "cpa" for fact in facts[:5]):
        cpa = next((fact for fact in facts if fact["metric"] == "cpa"), None)
        if cpa and (cpa["range_position"] == "within" or cpa["level"] == "significant"):
            return [*facts[:4], cpa]
    return facts[:5]


def analyze_history(table, report, selected_metrics, comparison=None, changes=None):
    candidates = _history_months(report["dates"][0])
    months = [
        analyze_period(table, dates, selected_metrics)
        for dates in candidates
    ]
    benchmarks = _historical_benchmarks(months, selected_metrics)
    if not benchmarks:
        return None
    used_months = {month for benchmark in benchmarks.values() for month in benchmark["months_used"]}
    comparison_facts = (
        _change_facts(
            report["metrics"], comparison["metrics"], changes or {}, benchmarks,
            period_length(report["dates"]) == period_length(comparison["dates"]),
        )
        if comparison else {}
    )
    return {
        "dates": (candidates[0][0], candidates[-1][1]),
        "months": sorted(used_months),
        "candidate_month_count": len(candidates),
        "benchmarks": benchmarks,
        "facts": _historical_facts(report, benchmarks, comparison_facts),
    }
