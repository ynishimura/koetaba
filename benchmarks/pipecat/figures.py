"""Draw the published figures from the raw recordings.

Run without arguments to update docs/assets. A unit test fails when a
committed figure no longer matches the recordings or this script.
"""

import json
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "docs/assets"
SOAK = Path(__file__).resolve().parent / "results/soak"
RUNS = {
    "stock": SOAK / "v0.1.2/stock-128.jsonl",
    "koetaba": SOAK / "v0.1.2/koetaba-128.jsonl",
    "double": SOAK / "v0.1.2/koetaba-256.jsonl",
}

# One file serves light and dark pages. The card keeps its own background, so
# text stays readable when a site's theme differs from the system setting.
STYLE = """
svg{--card:#fff;--ink:#191919;--soft:#666;--line:#e7e7e7;--axis:#c2c2c2;--rest:#a3a3a3;--fill:#f6f6f6;--a:#23805a;--b:#c47a12;--c:#7a62b3}
@media (prefers-color-scheme:dark){svg{--card:#191919;--ink:#efefef;--soft:#9c9c9c;--line:#303030;--axis:#474747;--rest:#7a7a7a;--fill:#242424;--a:#35a072;--b:#c98a1b;--c:#8f76cf}}
text{font-family:system-ui,-apple-system,"Segoe UI","Hiragino Sans","Noto Sans JP","Yu Gothic UI",sans-serif;font-size:15px;fill:var(--ink)}
.h{font-size:19px;font-weight:600}.s{font-size:14px;fill:var(--soft)}.b{font-weight:600}.m{text-anchor:middle}.e{text-anchor:end}
"""

TEXT = {
    "en": {
        "results": "Server cost of 128 calls for one hour",
        "results_note": "Same speech, four server processes, Linux ARM64. Shorter is better.",
        "stock": "Pipecat’s analyzer",
        "koetaba": "Koetaba",
        "cpu": "Average CPU use",
        "cores": "{:.1f} cores",
        "memory": "Peak memory",
        "mib": "{:,.0f} MiB",
        "reply": "Reply time, 99th percentile",
        "ms": "{:.1f} ms",
        "results_foot": "One run per engine on a shared host. Identical speech states.",
        "minutes": "Reply time in each minute, 99th percentile",
        "minutes_note": "Milliseconds, in three one-hour runs with four processes. Lower is better.",
        "calls": "{}, {} calls",
        "target": "20 ms target",
        "minute": "Minute",
        "each": "Pipecat’s analyzer",
        "each_note": "One model session per call",
        "shared": "Koetaba",
        "shared_note": "One session, separate state per call",
        "call": "Call {}",
        "session": "Session",
        "state": "state {}",
        "order": "How four waiting windows become two batches",
        "order_note": "A batch never holds two windows from the same call.",
        "queue": "Arrival order",
        "batch": "Batch {}",
        "order_foot": "A2 needs the state that A1 leaves behind, so it starts the next batch.",
    },
    "ja": {
        "results": "128 通話を 1 時間処理したときのサーバー負荷",
        "results_note": "同じ音声、サーバー 4 プロセス、Linux ARM64。短いほど良い",
        "stock": "Pipecat 標準",
        "koetaba": "Koetaba",
        "cpu": "平均 CPU 使用量",
        "cores": "{:.1f} コア",
        "memory": "ピークメモリ",
        "mib": "{:,.0f} MiB",
        "reply": "応答時間（99 パーセンタイル）",
        "ms": "{:.1f} ms",
        "results_foot": "共有ホストで各 1 回計測。発話状態の判定は一致",
        "each": "Pipecat 標準",
        "each_note": "通話ごとにモデルのセッションを作る",
        "shared": "Koetaba",
        "shared_note": "セッションは 1 つ、状態は通話ごと",
        "call": "通話 {}",
        "session": "セッション",
        "state": "状態 {}",
    },
}


def load(name):
    rows = [json.loads(line) for line in RUNS[name].read_text().splitlines()]
    if rows[-1]["event"] != "complete":
        raise ValueError(f"{RUNS[name]} is not a complete run")
    return rows


def text(x, y, value, css=""):
    return f'<text x="{x:g}" y="{y:g}" class="{css}">{escape(value)}</text>'


def svg(width, height, title, body):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img">\n'
        f"<title>{escape(title)}</title>\n<style>{STYLE}</style>\n"
        f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="10" '
        'fill="var(--card)" stroke="var(--line)"/>\n' + "\n".join(body) + "\n</svg>\n"
    )


def bar(x, y, width, color):
    return (
        f'<path d="M{x} {y}h{width - 4:.1f}q4 0 4 4v12q0 4 -4 4h-{width - 4:.1f}z" '
        f'fill="var({color})"/>'
    )


def results(lang):
    t = TEXT[lang]
    ends = {name: load(name) for name in ("stock", "koetaba")}
    metrics = [
        ("cpu", "cores", lambda r: r[-1]["cpu_ns"] / 1e9 / r[0]["seconds"]),
        ("memory", "mib", lambda r: r[-1]["peak_sampled_rss_bytes"] / 2**20),
        ("reply", "ms", lambda r: r[-1]["p99_ms"]),
    ]
    body = [text(24, 36, t["results"], "h"), text(24, 59, t["results_note"], "s")]
    y = 92
    said = []
    for key, unit, read in metrics:
        body.append(text(24, y, t[key], "b"))
        values = {name: read(rows) for name, rows in ends.items()}
        for i, (name, color) in enumerate((("stock", "--rest"), ("koetaba", "--a"))):
            top = y + 12 + i * 27
            width = 330 * values[name] / max(values.values())
            shown = t[unit].format(values[name])
            said.append(f"{t[key]}, {t[name]}: {shown}")
            body += [
                text(24, top + 15, t[name], "s"),
                bar(176, top, width, color),
                text(176 + width + 9, top + 15, shown, "b" if i else ""),
            ]
        y += 96
    body.append(text(24, y - 4, t["results_foot"], "s"))
    return svg(640, y + 18, f"{t['results']}. {'. '.join(said)}.", body)


def minutes(lang):
    t = TEXT[lang]
    left, right, top, bottom, high = 56, 616, 112, 306, 30
    series = [
        ("stock", "stock", "--rest"),
        ("koetaba", "koetaba", "--a"),
        ("double", "koetaba", "--b"),
    ]
    body = [text(24, 36, t["minutes"], "h"), text(24, 59, t["minutes_note"], "s")]

    def at(minute, ms):
        x = left + (right - left) * (minute - 1) / 59
        return f"{x:.1f} {bottom - (bottom - top) * ms / high:.1f}"

    for ms in (0, 10, 20, 30):
        y = bottom - (bottom - top) * ms / high
        color = "--axis" if ms in (0, 20) else "--line"
        body += [
            f'<path d="M{left} {y:g}H{right}" stroke="var({color})"/>',
            text(left - 10, y + 5, str(ms), "s e"),
        ]
    body.append(text(right, top + (bottom - top) / 3 - 7, t["target"], "s e"))
    for minute in (1, 15, 30, 45, 60):
        x = left + (right - left) * (minute - 1) / 59
        body.append(text(x, bottom + 22, str(minute), "s m"))
    body.append(text((left + right) / 2, bottom + 44, t["minute"], "s m"))
    said = []
    x = 24
    for name, label, color in series:
        rows = load(name)
        points = [r["p99_ms"] for r in rows if r["event"] == "interval"]
        if max(points) > high:
            raise ValueError(f"{name} leaves the chart at {max(points)} ms")
        key = t["calls"].format(t[label], rows[0]["calls"])
        said.append(f"{key}: worst minute {max(points):.1f} ms")
        path = "L".join(at(i, p) for i, p in enumerate(points, 1))
        body += [
            link(f"M{x} 84h18", color),
            text(x + 26, 89, key, "s"),
            link(f"M{path}", color),
        ]
        x += 52 + 6.8 * len(key)
    return svg(640, 366, f"{t['minutes']}. {'. '.join(said)}.", body)


CALLS = (("A", "--a"), ("B", "--b"), ("C", "--c"))


def voice(x, y, color):
    """A small waveform that stands for one call's audio."""
    heights = (6, 14, 22, 12, 18, 8)
    return "".join(
        f'<path d="M{x + i * 6} {y - h / 2:g}v{h}" stroke="var({color})" '
        'stroke-width="3" stroke-linecap="round"/>'
        for i, h in enumerate(heights)
    )


def box(x, y, width, height, color="--axis", fill="--fill"):
    return (
        f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="7" '
        f'fill="var({fill})" stroke="var({color})" stroke-width="1.5"/>'
    )


def link(path, color="--axis"):
    return (
        f'<path d="{path}" fill="none" stroke="var({color})" stroke-width="2" '
        'stroke-linejoin="round" stroke-linecap="round"/>'
    )


def overview(lang):
    t = TEXT[lang]
    body = [
        text(24, 38, t["each"], "h"),
        text(24, 61, t["each_note"], "s"),
        text(388, 38, t["shared"], "h"),
        text(388, 61, t["shared_note"], "s"),
        '<path d="M364 22V262" stroke="var(--line)"/>',
    ]
    for i, (name, color) in enumerate(CALLS):
        y = 108 + i * 62
        body += [
            text(24, y + 5, t["call"].format(name)),
            voice(84, y, color),
            link(f"M126 {y}H152"),
            box(154, y - 23, 124, 46, color),
            text(216, y - 2, t["session"], "m b"),
            text(216, y + 15, t["state"].format(name), "m s"),
            link(f"M279 {y}H338", color),
            text(388, y + 5, t["call"].format(name)),
            voice(448, y, color),
            link(f"M490 {y}H506"),
            box(508, y - 15, 70, 30, color),
            text(543, y + 5, t["state"].format(name), "m s"),
            link(
                f"M579 {y}C598 {y} 594 {170 + (i - 1) * 14} 612 {170 + (i - 1) * 14}",
                color,
            ),
        ]
    body += [
        box(613, 132, 100, 76, "--ink"),
        text(663, 175, t["session"], "m b"),
    ]
    for i, (_, color) in enumerate(CALLS):
        y = 170 + (i - 1) * 14
        body.append(link(f"M714 {y}H742", color))
    return svg(
        766,
        284,
        f"{t['each']}: {t['each_note']}. {t['shared']}: {t['shared_note']}.",
        body,
    )


def order(lang):
    t = TEXT[lang]
    colors = dict(CALLS)

    def window(name, x, y):
        return [box(x, y, 52, 38, colors[name[0]]), text(x + 26, y + 24, name, "m b")]

    body = [
        text(24, 36, t["order"], "h"),
        text(24, 59, t["order_note"], "s"),
        text(24, 96, t["queue"], "s"),
    ]
    for i, name in enumerate(("A1", "B1", "A2", "C1")):
        body += window(name, 24 + i * 62, 108)
    body.append(link("M276 127H322M315 121l7 6l-7 6"))
    for i, names in enumerate((("A1", "B1"), ("A2", "C1"))):
        x = 340 + i * 146
        body += [
            text(x, 96, t["batch"].format(i + 1), "s"),
            box(x, 102, 130, 50, "--axis", "--card"),
        ]
        for j, name in enumerate(names):
            body += window(name, x + 8 + j * 62, 108)
    body.append(text(24, 186, t["order_foot"], "s"))
    return svg(640, 208, f"{t['order']}. {t['order_note']} {t['order_foot']}", body)


def figures():
    """Every published figure by file name."""
    return {
        "results.svg": results("en"),
        "results-ja.svg": results("ja"),
        "minutes.svg": minutes("en"),
        "overview.svg": overview("en"),
        "overview-ja.svg": overview("ja"),
        "batch-order.svg": order("en"),
    }


if __name__ == "__main__":
    ASSETS.mkdir(parents=True, exist_ok=True)
    for name, content in figures().items():
        (ASSETS / name).write_text(content, encoding="utf-8")
        print(ASSETS / name)
