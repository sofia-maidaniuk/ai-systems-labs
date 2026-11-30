APP_TITLE = "AI Marketing Analyst"

OLLAMA_API_URL = "http://localhost:11434/api/chat"
OLLAMA_MODEL = "qwen3:4b-instruct-2507-q8-8k"
OLLAMA_TIMEOUT_SECONDS = 300
OLLAMA_STREAM = False
AI_RESPONSE_TOKEN_RESERVE = 2048
OLLAMA_OPTIONS = {
    "num_ctx": 16384,
    "num_predict": AI_RESPONSE_TOKEN_RESERVE,
    "temperature": 0.2,
    "top_k": 20,
    "top_p": 0.8,
    "repeat_penalty": 1.0,
}
AI_CONTEXT_MAX_CHARS = 1200
AI_REVISION_MAX_CHARS = 1200
AI_REVISION_MODES = {
    "all": "Весь звіт",
    "conclusions": "Лише висновки",
    "planning": "Лише планування",
}

MAPPING_GROUPS = (
    ("Рекламні показники", (
        ("budget", "Рекламний бюджет"),
        ("impressions", "Кількість показів"),
        ("frequency", "Частота показів"),
        ("clicks", "Кількість кліків по посиланню"),
    )),
    ("Ліди", (
        ("fb_leads", "Кількість лідів FB"),
        ("actual_leads", "Кількість фактичних лідів"),
    )),
    ("Продажі (необов'язково)", (
        ("sales", "Кількість продажів"),
        ("revenue", "Сума продажів"),
    )),
)
METRIC_LABELS = {
    "date": "Дата",
    **{metric: label for _, metrics in MAPPING_GROUPS for metric, label in metrics},
}
KPI_LABELS = {
    "cpm": "CPM (вартість 1000 показів)",
    "ctr": "CTR (клікабельність реклами)",
    "cpc": "CPC (вартість кліку)",
    "cpl_fb": "CPL FB (вартість ліда за даними Facebook)",
    "cpl_actual": "CPL факт (вартість фактичного ліда)",
    "cr_fb": "CR FB (конверсія з кліку в лід FB)",
    "cr_actual": "CR факт (конверсія з кліку у фактичний лід)",
    "cr_sale": "CR у продаж (конверсія з ліда у продаж)",
    "cpa": "CPA (вартість залучення покупця)",
    "average_order": "Середній чек",
    "roas": "ROAS (окупність рекламних витрат)",
}
MONEY_METRICS = {"budget", "revenue", "cpm", "cpc", "cpl_fb", "cpl_actual", "cpa", "average_order"}
PERCENT_METRICS = {"ctr", "cr_fb", "cr_actual", "cr_sale", "roas"}
NEUTRAL_CHANGE_THRESHOLD = 5.0
HISTORICAL_MODERATE_THRESHOLD = 10.0
HISTORICAL_SIGNIFICANT_THRESHOLD = 25.0
HIGHER_IS_BETTER = {
    "clicks", "fb_leads", "actual_leads", "sales", "revenue", "ctr",
    "cr_fb", "cr_actual", "cr_sale", "average_order", "roas",
}
LOWER_IS_BETTER = {"cpm", "cpc", "cpl_fb", "cpl_actual", "cpa"}
