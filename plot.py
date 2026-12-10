"""Idősor-grafikon PNG-ként (TERV.md 5.1 és 7. pont: `plot` eszköz, `/grafikon` parancs).

Egy vagy több szenzor egy ábrán; eltérő mértékegységnél kettős y-tengely (legfeljebb két
mértékegység). Az időtengely helyi idő szerinti. Képernyő nélkül fut (Agg backend).
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

COLORS = ["#1f77b4", "#d62728", "#2ca02c", "#ff7f0e", "#9467bd", "#8c564b"]


@dataclass
class Series:
    label: str
    unit: str
    times: list[datetime]
    values: list[float]
    step: bool = False            # állapot (0/1): lépcsős rajz


def render(series: list[Series], title: str, tz: tzinfo, start: datetime, end: datetime) -> bytes:
    """A grafikon PNG-bájtjai. Kettőnél több mértékegység esetén ValueError."""
    units = list(dict.fromkeys(s.unit for s in series))
    if len(units) > 2:
        raise ValueError("egy grafikonon legfeljebb két mértékegység lehet "
                         f"(most: {', '.join(u or 'állapot' for u in units)})")
    fig, ax1 = plt.subplots(figsize=(9, 4.5), dpi=100)
    axes = {units[0]: ax1}
    if len(units) == 2:
        axes[units[1]] = ax1.twinx()
    for i, s in enumerate(series):
        ax = axes[s.unit]
        color = COLORS[i % len(COLORS)]
        times = [t.astimezone(tz) for t in s.times]
        label = f"{s.label} ({s.unit})" if s.unit else s.label
        if s.step:
            ax.step(times, s.values, where="post", color=color, label=label, linewidth=1.6)
        else:
            ax.plot(times, s.values, color=color, label=label, linewidth=1.6)
    for unit, ax in axes.items():
        ax.set_ylabel(unit or "állapot (0/1)")
    ax1.grid(True, alpha=0.3)
    ax1.set_xlim(start.astimezone(tz), end.astimezone(tz))
    span = end - start
    if span <= timedelta(days=1):
        fmt = "%H:%M"
    elif span <= timedelta(days=60):
        fmt = "%m-%d\n%H:%M" if span <= timedelta(days=3) else "%m-%d"
    else:
        fmt = "%Y-%m"
    ax1.xaxis.set_major_formatter(mdates.DateFormatter(fmt, tz=tz))
    ax1.xaxis.set_major_locator(mdates.AutoDateLocator(tz=tz, maxticks=10))
    handles, labels = [], []
    for ax in axes.values():
        h, lab = ax.get_legend_handles_labels()
        handles += h
        labels += lab
    ax1.legend(handles, labels, loc="upper left", fontsize=9, framealpha=0.8)
    ax1.set_title(title, fontsize=11)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()
