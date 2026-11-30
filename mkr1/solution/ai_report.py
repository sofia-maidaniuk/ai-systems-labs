from collections import Counter
from datetime import date
from http.client import HTTPException
import json
import math
import re
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import pandas as pd

from analytics import BASE_METRICS, KPI_FORMULAS, available_metrics, period_length, prepare_analytical_facts
from config import (
    AI_RESPONSE_TOKEN_RESERVE,
    AI_REVISION_MAX_CHARS,
    METRIC_LABELS,
    MONEY_METRICS,
    OLLAMA_API_URL,
    OLLAMA_MODEL,
    OLLAMA_OPTIONS,
    OLLAMA_STREAM,
    OLLAMA_TIMEOUT_SECONDS,
    PERCENT_METRICS,
)
from prompts import FEW_SHOT_EXAMPLES, REVISION_MODE_PROMPTS, REVISION_SYSTEM_PROMPT, SYSTEM_PROMPT, build_user_prompt


METRIC_IDS = tuple(
    metric for metric in (*BASE_METRICS, *KPI_FORMULAS)
    if metric not in {"fb_leads", "cpl_fb", "cr_fb"}
)
DECIMAL_METRICS = MONEY_METRICS | PERCENT_METRICS | {"frequency"}
TOKEN_GROUPS = re.compile(r'[A-Za-z]+|[Ѐ-ԯ]+|[0-9]+|[{}\[\]",:]+|[^\s]|\s+')
CHAT_TOKEN_OVERHEAD = 32
REPORT_METRIC_LABELS = {
    "budget": "Витрати",
    "actual_leads": METRIC_LABELS["actual_leads"],
    "cpl_actual": "Вартість фактичного ліда",
    "sales": METRIC_LABELS["sales"],
    "revenue": METRIC_LABELS["revenue"],
    "cpa": "Вартість залучення покупця",
    "roas": "ROAS",
}
SUMMARY_HEADING = "📌 Висновки:"
PLANNING_HEADING = "📌 Планування:"
REPORT_SECTION_HEADINGS = re.compile(
    rf"^[ \t]*(?:{re.escape(SUMMARY_HEADING)}|{re.escape(PLANNING_HEADING)})[ \t]*\r?$",
    re.MULTILINE,
)
REPORT_HEADING_PREFIXES = ("📌", "📝", "#", "Основні показники:", "Що було зроблено:")
REVISION_SECTIONS = {
    "all": (SUMMARY_HEADING, PLANNING_HEADING),
    "conclusions": (SUMMARY_HEADING,),
    "planning": (PLANNING_HEADING,),
}
ANALYSIS_CONTEXT_ADVICE = "Скоротіть контекст проєкту або вимкніть порівняння."
REVISION_CONTEXT_ADVICE = "Скоротіть поточний текст звіту або додаткові інструкції."


class ContextWindowError(ValueError):
    pass


def _rounded_number(value, metric):
    if pd.isna(value) or not math.isfinite(value):
        return None
    value = float(value)
    if metric in DECIMAL_METRICS or not value.is_integer():
        rounded = round(value, 2)
        return 0.0 if rounded == 0 else rounded
    return int(value)


def _period_payload(period, metrics, today):
    start, end = period["dates"]
    summary = period["metrics"]
    values = {metric: _rounded_number(summary[metric]["value"], metric) for metric in metrics}
    partial = {
        metric: value for metric, value in values.items()
        if value is not None and not summary[metric]["complete"]
    }
    for metric in partial:
        values[metric] = None
    counts = Counter(gap["reason"] for gap in period["gaps"])
    quality = {
        "days_without_data": counts["no_row"] + counts["no_advertising"],
        "incomplete_days": sum(
            gap["reason"] == "incomplete" and any(metric in values for metric in gap["metrics"])
            for gap in period["gaps"]
        ),
        "partial_metrics": partial,
        "today_may_be_incomplete": start <= today <= end,
    }
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "days": period_length(period["dates"]), "metrics": values,
        **{key: value for key, value in quality.items() if value},
    }


def _history_payload(history):
    start, end = history["dates"]
    kpis = {}
    limitations = []
    for metric, benchmark in history["benchmarks"].items():
        monthly = benchmark["monthly"]
        months_used = benchmark["months_used"]
        kpis[metric] = {
            "overall": _rounded_number(benchmark["overall"], metric),
            "range": [_rounded_number(benchmark[key], metric) for key in ("min", "max")],
            "months_used": len(months_used),
            "monthly": {month: _rounded_number(value, metric) for month, value in monthly.items()},
        }
        if len(monthly) != len(months_used):
            kpis[metric]["months_with_monthly_value"] = len(monthly)
    if any(len(benchmark["monthly"]) == 1 for benchmark in history["benchmarks"].values()):
        limitations.append("Для частини KPI доступний лише один місячний орієнтир. Це обмежена історія.")
    if any(result["months_used"] < history["candidate_month_count"] for result in kpis.values()):
        limitations.append("Місяці без повного набору потрібних даних виключено окремо для кожного KPI.")
    if any("months_with_monthly_value" in result for result in kpis.values()):
        limitations.append("Місяці з повними вихідними даними й нульовим знаменником враховано лише в сукупному KPI.")
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "months": history["months"], "kpis": kpis, "facts": history["facts"],
        **({"limitations": limitations} if limitations else {}),
    }


def prepare_analysis_data(
    project_context, report, selected_metrics, today, *,
    comparison_enabled=False, comparison=None, changes=None, history=None,
):
    applicable = available_metrics(selected_metrics)
    metrics = [metric for metric in METRIC_IDS if metric in applicable]
    comparison = comparison if comparison_enabled else None
    facts = prepare_analytical_facts(report, comparison, changes or {}, metrics)
    payload = {
        "context": project_context.strip() or None,
        "currency": "USD",
        "percent_metrics": [metric for metric in metrics if metric in PERCENT_METRICS],
        "sales_applicable": "sales" in applicable or "revenue" in applicable,
        "comparison_available": comparison is not None,
        "report": _period_payload(report, metrics, today),
        "facts": {
            "relationships": facts["relationships"],
            "attention_stages": facts["attention_stages"],
        },
    }
    if comparison is not None:
        payload["comparison"] = _period_payload(comparison, metrics, today)
        if payload["report"]["days"] != payload["comparison"]["days"]:
            payload["different_period_lengths"] = True
        payload["facts"]["changes"] = {
            metric: {
                "abs": _rounded_number(change["absolute"], metric),
                "direction": change["direction"],
                "significant": change["significant"],
                "desirability": change["desirability"],
            }
            for metric, change in facts["changes"].items()
        }
        payload["rate_abs_unit"] = "percentage_points"
    if history:
        payload["history"] = _history_payload(history)
    return payload


def serialize_analysis_data(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _estimate_tokens(text):
    # Це приблизна оцінка з округленням угору для кожної групи літер
    tokens = 0
    for part in TOKEN_GROUPS.findall(text):
        if part.isalpha():
            tokens += math.ceil(len(part) / (4 if part.isascii() else 3))
        elif part[0] in '{}[]",:':
            tokens += math.ceil(len(part) / 2)
        elif part == " ":
            continue
        else:
            tokens += len(part.encode("utf-8"))
    return tokens


def estimate_chat_tokens(messages):
    # Запас враховує заниження оцінки, яке виявили під час фактичних генерацій
    return math.ceil(1.25 * sum(_estimate_tokens(message["content"]) for message in messages)) + CHAT_TOKEN_OVERHEAD


def _select_example(payload):
    metrics = payload["report"]["metrics"]
    if payload["comparison_available"]:
        if payload.get("different_period_lengths"):
            return None
        if not payload["sales_applicable"]:
            return "lead_comparison"
        if metrics.get("sales") is not None and payload["comparison"]["metrics"].get("sales") is not None:
            return "sales_comparison"
        return None
    cpa, average_order = metrics.get("cpa"), metrics.get("average_order")
    if cpa is not None and average_order is not None and cpa > average_order:
        return "single_sales"
    return None


def _prepare_chat(payload, use_example, context_window, response_reserve, *, revision=None, mode="all"):
    system_prompt = SYSTEM_PROMPT
    if revision is not None:
        system_prompt = "\n\n".join((REVISION_SYSTEM_PROMPT, *REVISION_MODE_PROMPTS[mode]))
    system = {"role": "system", "content": system_prompt}

    def user_message(data):
        analytics_json = serialize_analysis_data(data)
        if revision is None:
            content = build_user_prompt(analytics_json)
        else:
            content = (
                f"Актуальні аналітичні дані:\n{analytics_json}\n\n"
                f"Поточний текст та інструкції до коригування:\n{serialize_analysis_data(revision)}"
            )
        return {"role": "user", "content": content}

    current = user_message(payload)
    example_id = _select_example(payload) if use_example else None
    if example_id:
        example_input, example_output = FEW_SHOT_EXAMPLES[example_id]
        messages = [
            system,
            {"role": "user", "content": f"Демонстраційний приклад. Дані іншого проєкту:\n\n{example_input}"},
            {"role": "assistant", "content": example_output},
            current,
        ]
        if estimate_chat_tokens(messages) + response_reserve <= context_window:
            return messages, example_id

    messages = [system, current]
    history = payload.get("history")
    prompt_tokens = estimate_chat_tokens(messages)
    if prompt_tokens + response_reserve > context_window and history and any(
        "monthly" in benchmark for benchmark in history["kpis"].values()
    ):
        # Місячну деталізацію можна прибрати, зберігши діапазон і сукупний показник
        compact_history = {
            **history,
            "kpis": {
                metric: {key: value for key, value in benchmark.items() if key != "monthly"}
                for metric, benchmark in history["kpis"].items()
            },
            "limitations": [*history.get("limitations", []), "Місячні значення скорочено через обсяг запиту."],
        }
        messages = [system, user_message({**payload, "history": compact_history})]
        prompt_tokens = estimate_chat_tokens(messages)
    if prompt_tokens + response_reserve > context_window:
        advice = REVISION_CONTEXT_ADVICE if revision is not None else ANALYSIS_CONTEXT_ADVICE
        raise ContextWindowError(
            f"За приблизною оцінкою, запит перевищує контекстне вікно ({context_window} токенів) "
            f"з резервом для відповіді ({response_reserve} токенів). {advice}"
        )
    return messages, None


def build_chat_messages(
    payload, *, use_example=True, context_window=OLLAMA_OPTIONS["num_ctx"],
    response_reserve=AI_RESPONSE_TOKEN_RESERVE,
):
    messages, _ = _prepare_chat(payload, use_example, context_window, response_reserve)
    return messages


def _format_report_value(value, metric):
    if metric in MONEY_METRICS:
        return f"{value:.2f}".replace(".", ",") + "$"
    if metric in PERCENT_METRICS:
        return f"{value:.2f}".replace(".", ",") + "%"
    return str(value).replace(".", ",")


def build_report_header(report):
    start, end = (date.fromisoformat(report[key]) for key in ("start", "end"))
    date_format = "%d.%m" if start.year == end.year else "%d.%m.%Y"
    period = start.strftime(date_format)
    if start != end:
        period += f"–{end.strftime(date_format)}"
    lines = [f"📝 Звіт по проєкту за період {period}", "", "📌 Основні показники:", ""]
    metrics = report["metrics"]
    partial = report.get("partial_metrics", {})
    for metric, label in REPORT_METRIC_LABELS.items():
        if metric not in metrics:
            continue
        value = metrics[metric]
        if metric in partial:
            display = f"{_format_report_value(partial[metric], metric)} (неповні дані)"
        else:
            display = _format_report_value(value, metric) if value is not None else "дані недоступні"
        lines.append(f"• {label}: {display}")
    return "\n".join(lines)


def _has_report_sections(text):
    lines = text.strip().splitlines()
    headings = [
        index for index, line in enumerate(lines)
        if line.lstrip().startswith(REPORT_HEADING_PREFIXES)
    ]
    if len(headings) != 2 or headings[0] != 0:
        return False
    planning_index = headings[1]
    if lines[0].strip() != SUMMARY_HEADING or lines[planning_index].strip() != PLANNING_HEADING:
        return False
    return not (
        _section_error(SUMMARY_HEADING, lines[1:planning_index])
        or _section_error(PLANNING_HEADING, lines[planning_index + 1:])
    )


def _section_error(heading, lines):
    if any(line.lstrip().startswith(REPORT_HEADING_PREFIXES) for line in lines):
        return "В оновленому розділі є зайвий заголовок."
    if heading == SUMMARY_HEADING:
        summary = "\n".join(lines).strip()
        if not summary or len(re.split(r"\n[ \t]*\n+", summary)) > 5:
            return "Розділ «Висновки» має містити від одного до п’яти абзаців."
    else:
        actions = [line.strip() for line in lines if line.strip()]
        if any(not line.startswith("• ") or not line[2:].strip() for line in actions):
            return "Кожна рекомендація має бути окремим рядком із маркером «•»."
        if not 3 <= len(actions) <= 5:
            return f"Розділ «Планування» має містити від трьох до п’яти рекомендацій. Отримано {len(actions)}."
    return None


def _updated_sections(text, mode, current_sections):
    headings = list(REPORT_SECTION_HEADINGS.finditer(text))
    names = [heading[0].strip() for heading in headings]
    expected = REVISION_SECTIONS[mode]
    for heading in expected:
        if heading not in names:
            raise ReportGenerationError(f"У відповіді немає розділу із заголовком «{heading}».")
    if (
        text[:headings[0].start()].strip()
        or len(set(names)) != len(names)
        or (mode == "all" and tuple(names) != expected)
    ):
        raise ReportGenerationError("Розділи відповіді неможливо однозначно визначити. Перевірте формат і повторіть спробу.")

    sections = {}
    for index, heading in enumerate(headings):
        name = names[index]
        if name in expected:
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            section = text[heading.start():end]
            if error := _section_error(name, section.splitlines()[1:]):
                raise ReportGenerationError(error)
            sections[name] = section
    if mode == "all":
        return text

    current_planning = list(REPORT_SECTION_HEADINGS.finditer(current_sections))[1].start()
    if mode == "planning":
        return current_sections[:current_planning] + sections[PLANNING_HEADING].rstrip()
    separator = re.search(r"(?:\r?\n[ \t]*)+\Z", current_sections[:current_planning])[0]
    return sections[SUMMARY_HEADING].rstrip() + separator + current_sections[current_planning:]


class ReportGenerationError(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _api_error(detail, status=None):
    detail = detail.lower() if isinstance(detail, str) else ""
    if "model" in detail and ("not found" in detail or "does not exist" in detail):
        return ReportGenerationError(
            f"Модель {OLLAMA_MODEL} відсутня в Ollama. Перевірте її наявність командою ollama list."
        )
    if any(phrase in detail for phrase in ("context length", "context window", "prompt too long", "input too long")):
        return ReportGenerationError(
            "Запит перевищує контекстне вікно моделі. Скоротіть контекст проєкту або вимкніть порівняння."
        )
    if status in (408, 504):
        return _timeout_error()
    return ReportGenerationError("Ollama повернула помилку під час генерації. Перевірте стан локального сервісу.")


def _timeout_error():
    return ReportGenerationError(f"Ollama не відповіла протягом {OLLAMA_TIMEOUT_SECONDS} секунд.")


def _request_report(request):
    # Дані звіту передаємо лише локальному Ollama без проксі й перенаправлень
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=OLLAMA_TIMEOUT_SECONDS) as response:
            raw_response = response.read()
    except HTTPError as error:
        try:
            with error:
                body = json.load(error)
        except (ValueError, OSError, HTTPException):
            body = None
        raise _api_error(body.get("error") if isinstance(body, dict) else None, error.code) from None
    except (URLError, OSError, HTTPException) as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, TimeoutError):
            raise _timeout_error() from None
        if isinstance(reason, ConnectionRefusedError):
            raise ReportGenerationError("Ollama не запущено або локальний API не приймає з’єднання.") from None
        raise ReportGenerationError("Не вдалося підключитися до локального API Ollama.") from None

    if not raw_response.strip():
        raise ReportGenerationError("Ollama повернула порожню відповідь.")
    try:
        return json.loads(raw_response)
    except ValueError:
        raise ReportGenerationError("Ollama повернула відповідь у некоректному форматі.") from None


def generate_report(payload, *, use_example=True):
    return _generate_report(payload, use_example=use_example)


def revise_report(payload, current_report, instructions, *, mode="all"):
    if mode not in REVISION_MODE_PROMPTS:
        raise ReportGenerationError("Оберіть доступний режим коригування.")
    if not instructions.strip():
        raise ReportGenerationError("Введіть додаткові інструкції до звіту.")
    if len(instructions) > AI_REVISION_MAX_CHARS:
        raise ReportGenerationError(f"Додаткові інструкції мають містити до {AI_REVISION_MAX_CHARS} символів.")

    headings = list(REPORT_SECTION_HEADINGS.finditer(current_report))
    if [heading[0].strip() for heading in headings] != [SUMMARY_HEADING, PLANNING_HEADING]:
        raise ReportGenerationError(
            "Не вдалося визначити межі поточного звіту. Залиште по одному заголовку "
            "«📌 Висновки:» та «📌 Планування:» у цьому порядку, кожен в окремому рядку."
        )
    # Початковий відступ і кінцеві пробіли можуть бути частиною ручної правки
    revision = {"current_sections": current_report[headings[0].start():], "instructions": instructions.strip()}
    return _generate_report(payload, use_example=False, revision=revision, mode=mode)


def _response_text(response):
    if isinstance(response, dict) and "error" in response:
        raise _api_error(response["error"])
    message = response.get("message") if isinstance(response, dict) else None
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str) or response.get("done", True) is not True:
        raise ReportGenerationError("Ollama повернула відповідь із некоректною структурою.")
    if not text.strip():
        if response.get("done_reason") == "length":
            raise ReportGenerationError("Досягнуто ліміту токенів до отримання тексту звіту.")
        raise ReportGenerationError("Ollama повернула порожній текст звіту.")

    return text, response.get("done_reason")


def _generate_report(payload, *, use_example, revision=None, mode="all"):
    try:
        messages, example_id = _prepare_chat(
            payload, use_example, OLLAMA_OPTIONS["num_ctx"], AI_RESPONSE_TOKEN_RESERVE,
            revision=revision, mode=mode,
        )
    except ContextWindowError as error:
        raise ReportGenerationError(str(error)) from None

    body = {"model": OLLAMA_MODEL, "messages": messages, "options": OLLAMA_OPTIONS, "stream": OLLAMA_STREAM}
    request = Request(
        OLLAMA_API_URL, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    started = monotonic()
    response = _request_report(request)
    elapsed_seconds = monotonic() - started
    text, done_reason = _response_text(response)
    if revision is None:
        structure_valid = _has_report_sections(text)
    else:
        if response.get("done") is not True or done_reason != "stop":
            raise ReportGenerationError("Ollama не завершила оновлення звіту. Спробуйте ще раз.")
        text = _updated_sections(text, mode, revision["current_sections"])
        structure_valid = True

    metrics = {
        key: response[key]
        for key in ("total_duration", "load_duration", "prompt_eval_count", "eval_count")
        if type(response.get(key)) is int and response[key] >= 0
    }
    if metrics.get("prompt_eval_count", 0) + AI_RESPONSE_TOKEN_RESERVE > OLLAMA_OPTIONS["num_ctx"]:
        advice = REVISION_CONTEXT_ADVICE if revision is not None else ANALYSIS_CONTEXT_ADVICE
        raise ReportGenerationError(
            f"Запит залишив недостатньо контексту для повного звіту. {advice}"
        )
    metrics["estimated_prompt_tokens"] = estimate_chat_tokens(messages)
    metrics["elapsed_seconds"] = elapsed_seconds
    return {
        "text": f"{build_report_header(payload['report'])}\n\n{text}",
        "done_reason": done_reason if isinstance(done_reason, str) else None,
        "metrics": metrics,
        "example": example_id,
        "structure_valid": structure_valid,
    }
