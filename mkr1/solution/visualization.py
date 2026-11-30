from math import ceil

import pandas as pd
import plotly.graph_objects as go

from config import (
    HIGHER_IS_BETTER,
    KPI_LABELS,
    LOWER_IS_BETTER,
    METRIC_LABELS,
    MONEY_METRICS,
    NEUTRAL_CHANGE_THRESHOLD,
    PERCENT_METRICS,
)


TREND_METRICS = ("actual_leads", "sales", "revenue", "roas")
LABELS = METRIC_LABELS | KPI_LABELS


def delta_color(metric, change):
    if change is None or abs(change) <= NEUTRAL_CHANGE_THRESHOLD:
        return "gray"
    if metric in LOWER_IS_BETTER:
        return "inverse"
    if metric in HIGHER_IS_BETTER:
        return "normal"
    return "gray"


def build_chart(metric, report_daily, comparison_daily=None):
    chart = go.Figure()
    comparing = comparison_daily is not None
    prefix = "$" if metric in MONEY_METRICS else ""
    suffix = "%" if metric in PERCENT_METRICS else ""
    report_dates = report_daily.index.to_pydatetime().tolist()
    series = [("Звітний період", report_daily, "#FF3B30", "solid")]
    if comparing:
        series.append(("Період порівняння", comparison_daily, "#595650", "dash"))

    for name, daily, color, dash in series:
        dates = daily.index
        chart.add_scatter(
            x=list(range(1, len(dates) + 1)) if comparing else report_dates,
            y=[None if pd.isna(value) else value for value in daily[metric]],
            customdata=dates.strftime("%d.%m.%Y").tolist(),
            name=name,
            mode="lines+markers",
            connectgaps=False,
            line={"color": color, "dash": dash},
            hovertemplate=f"{name}<br>%{{customdata}}<br>{prefix}%{{y:.15~g}}{suffix}<extra></extra>",
        )

    if comparing:
        longest = max(len(report_daily), len(comparison_daily))
        axis = {
            "type": "linear", "tickprefix": "День ", "tick0": 1,
            "dtick": ceil(longest / 6), "range": [0.5, longest + 0.5],
        }
    else:
        first, last = report_dates[0], report_dates[-1]
        half_day = pd.Timedelta(hours=12)
        axis = {
            "type": "date",
            "tickformat": "%d.%m" if first.year == last.year else "%d.%m.%Y",
            "tick0": first,
            "dtick": ceil(len(report_dates) / 6) * 86_400_000,
            "range": [first - half_day, last + half_day],
        }
    chart.update_layout(
        template="plotly_white",
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
        font={"family": "system-ui, sans-serif", "color": "#191817", "size": 12},
        title={"text": LABELS[metric], "font_size": 15, "x": 0.035},
        height=300,
        margin={"l": 16, "r": 16, "t": 46, "b": 52 if comparing else 24},
        showlegend=comparing,
        legend={"orientation": "h", "y": -0.24},
        hovermode="x unified" if comparing else "closest",
        xaxis={**axis, "automargin": True, "showgrid": False, "linecolor": "#E4E1DC"},
        yaxis={"tickprefix": prefix, "ticksuffix": suffix, "automargin": True, "gridcolor": "#EDEBE7"},
    )
    return chart
