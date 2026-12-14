"""Static, self-contained HTML report: inline CSS, SVG, script and data only."""

import json
from html import escape

_CSS = """
:root{color-scheme:light;--page:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;
--axis:#c2c2c2;--s1:#257de0;--s2:#f47230;--s3:#00b894;--good:#0aac23;--warn:#fbb315;--bad:#dc3c3d}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--surface:#191919;
--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--s1:#338ced;--s2:#e76624;--s3:#00a888}}
*{box-sizing:border-box}
body{margin:0 auto;max-width:1000px;padding:24px 20px 60px;background:var(--page);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
h1{font-size:26px;margin:0}h2{font-size:18px;margin:36px 0 10px}h3{font-size:15px;margin:0}
.sub,.muted{color:var(--ink2)}.muted{font-size:13px}
.banner{border:2px solid var(--warn);background:var(--surface);padding:12px 16px;margin:16px 0;
border-radius:6px;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:16px 0}
.card{background:var(--surface);border:1px solid var(--grid);border-radius:6px;padding:14px 16px;margin:0 0 12px}
.tiles .card{margin:0}.value{font-size:24px;font-weight:600}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;background:var(--surface)}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--grid);font-variant-numeric:tabular-nums}
th{font-size:13px;color:var(--ink2);font-weight:600}
.status{font-weight:600;white-space:nowrap}.dot{font-style:normal;margin-right:5px}
.good .dot{color:var(--good)}.warn .dot{color:var(--warn)}.bad .dot{color:var(--bad)}
.none .dot{color:var(--ink2)}
code,a{overflow-wrap:anywhere}a{color:inherit}ul{margin:6px 0 0;padding-left:20px}
svg{display:block;width:100%;height:auto}svg text{fill:var(--ink2);font-size:12px}
.plot{position:relative}.legend{display:flex;gap:16px;font-size:13px;color:var(--ink2);margin:4px 0}
.legend i{display:inline-block;width:14px;height:3px;margin-right:6px;vertical-align:middle}
.tip{position:absolute;top:8px;pointer-events:none;background:var(--surface);border:1px solid var(--axis);
border-radius:4px;padding:6px 9px;font-size:12px;white-space:pre;display:none}
"""

_JS = """
const data = JSON.parse(document.getElementById('run-data').textContent);
document.querySelectorAll('.plot').forEach(plot => {
  const chart = data.charts[plot.dataset.chart], svg = plot.querySelector('svg');
  const line = svg.querySelector('.cross'), tip = plot.querySelector('.tip');
  const xs = chart.x, lo = xs[0], hi = xs[xs.length - 1];
  svg.addEventListener('pointermove', e => {
    const box = svg.getBoundingClientRect(), px = (e.clientX - box.left) * 900 / box.width;
    const want = lo + (px - 60) / 820 * ((hi - lo) || 1);
    let i = 0;
    xs.forEach((x, n) => { if (Math.abs(x - want) < Math.abs(xs[i] - want)) i = n; });
    const at = 60 + 820 * (xs[i] - lo) / ((hi - lo) || 1);
    line.setAttribute('x1', at); line.setAttribute('x2', at); line.style.display = 'block';
    tip.textContent = [xs[i] + ' s  ' + chart.phase[i]].concat(chart.series.map(
      s => s.name + ': ' + (s.y[i] === null ? 'no data' : s.y[i] + ' ' + chart.unit))).join('\\n');
    tip.style.display = 'block';
    const left = at / 900 * box.width;
    tip.style.left = (left > box.width / 2 ? left - tip.offsetWidth - 12 : left + 12) + 'px';
  });
  svg.addEventListener('pointerleave', () => { line.style.display = tip.style.display = 'none'; });
});
"""

_STATUS = {
    "pass": ("good", "✓"), "ok": ("good", "✓"), "completed": ("good", "✓"),
    "recovered": ("good", "✓"), "fail": ("bad", "✗"), "failed": ("bad", "✗"),
    "not_recovered": ("bad", "✗"), "fired": ("bad", "●"), "inconclusive": ("warn", "▲"),
    "aborted": ("warn", "▲"), "not_executed": ("warn", "▲"),
}


def _badge(status):
    style, icon = _STATUS.get(status, ("none", "–"))
    return (f'<span class="status {style}"><i class="dot" aria-hidden="true">{icon}</i>'
            f'{escape(status.replace("_", " ").upper())}</span>')


def _num(value, unit=""):
    if value is None:
        return "no data"
    text = f"{value:,.2f}" if isinstance(value, float) else f"{value:,}"
    return f"{text}{unit}"


def _table(headers, rows):
    # scope="col" + thead/tbody so assistive tech (and print) can tell the
    # header row from data rows; the CSS styles th/td either way.
    head = "".join(f'<th scope="col">{escape(h)}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return (f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
            f"<tbody>{body}</tbody></table></div>")


def _tile(label, value, note=""):
    return (f'<div class="card"><div class="muted">{escape(label)}</div>'
            f'<div class="value">{value}</div><div class="muted">{escape(note)}</div></div>')


def _nice_max(value):
    if value <= 0:
        return 1
    scale = 1.0
    while scale * 10 <= value:
        scale *= 10
    while scale > value:
        scale /= 10
    return next(m * scale for m in (1, 2, 4, 5, 8, 10) if m * scale >= value)


def _chart(key, title, chart):
    xs, phases, series = chart["x"], chart["phase"], chart["series"]
    values = [y for s in series for y in s["y"] if y is not None]
    if not values:
        return f'<div class="card"><h3>{escape(title)}</h3><p class="muted">No data.</p></div>'
    top, span = _nice_max(max(values)), (xs[-1] - xs[0]) or 1

    def px(x):
        return round(60 + 820 * (x - xs[0]) / span, 1)

    def py(y):
        return round(205 - 180 * y / top, 1)

    parts = []
    inside = [x for x, p in zip(xs, phases) if p == "perturb"]
    if inside:
        left = px(inside[0])
        width = max(2, px(min(inside[-1] + 1, xs[-1])) - left)
        parts.append(f'<rect x="{left}" y="25" width="{width}" height="180" fill="var(--ink2)" '
                     f'opacity=".13"/><text x="{left + 5}" y="18">fault window</text>')
    for step in range(5):
        y = top * step / 4
        parts.append(f'<line x1="60" x2="880" y1="{py(y)}" y2="{py(y)}" '
                     f'stroke="var(--{"grid" if step else "axis"})"/>'
                     f'<text x="52" y="{py(y) + 4}" text-anchor="end">{y:,.6g}</text>')
    for step in range(5):
        x = xs[0] + span * step / 4
        anchor = "start" if step == 0 else "end" if step == 4 else "middle"
        parts.append(f'<text x="{px(x)}" y="224" text-anchor="{anchor}">{x:.4g} s</text>')
    for n, s in enumerate(series, 1):
        path, pen = [], "M"
        for x, y in zip(xs, s["y"]):
            if y is None:
                pen = "M"  # show a gap, never an interpolated value
            else:
                path.append(f"{pen}{px(x)} {py(y)}")
                pen = "L"
        parts.append(f'<path d="{" ".join(path)}" fill="none" stroke="var(--s{n})" '
                     'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>')
    legend = ""
    if len(series) > 1:
        legend = '<div class="legend">' + "".join(
            f'<span><i style="background:var(--s{n})"></i>{escape(s["name"])}</span>'
            for n, s in enumerate(series, 1)) + "</div>"
    return (f'<div class="card"><h3>{escape(title)}</h3>{legend}<div class="plot" data-chart="{key}">'
            f'<svg viewBox="0 0 900 232" role="img" aria-label="{escape(title)}">{"".join(parts)}'
            '<line class="cross" y1="25" y2="205" stroke="var(--ink2)" style="display:none"/>'
            '<rect x="60" y="0" width="820" height="232" fill="transparent"/></svg>'
            '<div class="tip"></div></div></div>')


def _build_charts(data, host, word, noun):
    charts, html = {}, []

    def add(key, title, rows, unit, columns):
        charts[key] = {"x": [r["t"] for r in rows], "phase": [r["phase"] for r in rows],
                       "unit": unit, "series": [{"name": n, "y": [r.get(c) for r in rows]}
                                                for n, c in columns]}
        html.append(_chart(key, title, charts[key]))

    samples = data["samples"]
    if samples:
        add("latency", f"{noun} latency, ms ({word})", samples, "ms",
            [("p50", "p50_ms"), ("p95", "p95_ms"), ("p99", "p99_ms")])
        add("throughput", f"Throughput, successes per second ({word})", samples, "/s",
            [("throughput", "throughput")])
        add("errors", f"Errors per second ({word})", samples, "/s", [("errors", "errors")])
    if host["samples"]:
        add("cpu", "CPU used on the ClusterScope host, % (measured)", host["samples"], "%",
            [("CPU", "cpu_percent")])
        add("memory", "Memory available on the ClusterScope host, % (measured)",
            host["samples"], "%", [("available", "memory_available_percent")])
    return charts, "".join(html)


def _evidence(items):
    return "".join(
        f'<li><a href="{escape(e["file"])}">{escape(e["file"])}</a> '
        f'<code>{escape(e["pointer"])}</code> = {escape(json.dumps(e["value"]))}</li>'
        for e in items)


def _diagnosis(analysis):
    cards = []
    for rule in analysis["diagnosis"]["rules"]:
        confidence = f' <span class="muted">confidence {rule["confidence"]:.2f}</span>' \
            if rule["confidence"] is not None else ""
        items = f"<ul>{_evidence(rule['evidence'])}</ul>" if rule["evidence"] else ""
        cards.append(f'<div class="card"><h3>{escape(rule["title"])} &nbsp;{_badge(rule["status"])}'
                     f'{confidence}</h3>{escape(rule["rationale"])}{items}</div>')
    return "".join(cards)


def _snapshots(data):
    rows = []
    for when in ("before", "during", "after"):
        snapshot = data["snapshots"].get(when)
        for node in (snapshot or {}).get("nodes", []):
            alive = {True: "yes", False: "no", None: "unknown"}[node["alive"]]
            rows.append([when, escape(str(node["name"])), alive] + [
                escape(_num(node[k])) if isinstance(node[k], (int, float)) else "no data"
                for k in ("cpu_percent", "memory_used_percent", "fsync_avg_ms",
                          "tablet_leaders", "ops_per_sec")])
    if not rows:
        return '<p class="muted">No cluster snapshot data was available.</p>'
    return _table(["When", "Node", "Alive", "CPU %", "Memory %", "fsync ms", "Leaders", "Ops/s"], rows)


def _fault(record):
    if not record:
        return "<p>No fault was declared.</p>"
    measured = {k: v for k, v in record["measurements"].items() if k != "fsync"}
    if record["measurements"].get("fsync"):
        rows = record["measurements"]["fsync"]
        measured["fsync_count"] = sum(r["count"] for r in rows)
        measured["fsync_max_ms"] = max(r["max_ms"] for r in rows)
    rows = [["Type", escape(record["type"])], ["Outcome", _badge(record["status"])],
            ["Cleaned up", "yes" if record["cleaned_up"] else "<strong>NO</strong>"],
            ["Acted on", escape(record["scope"])],
            ["Target node", escape(f"node-{record['target_node']}")],
            ["Detail", escape(record["detail"] or "none")]]
    rows += [[escape(k.replace("_", " ")), escape(_num(v))] for k, v in measured.items()]
    return _table(["Field", "Value"], rows)


def render(manifest, analysis, data, host):
    simulated = manifest["simulated"]
    source = manifest.get("data_source")
    word = ("SIMULATED" if simulated else "real SQL" if source == "ysql"
            else "measured TCP connects, not SQL")
    noun = "Client" if simulated else "SQL" if source == "ysql" else "TCP connect"
    overall, recovery = analysis["metrics"]["overall"] or {}, analysis["metrics"]["recovery"]
    charts, chart_html = _build_charts(data, host, word, noun)
    metrics = "simulated" if simulated else "real SQL" if source == "ysql" else "TCP probe"
    thresholds = _table(
        ["Threshold", "Limit", f"Actual ({metrics})", "Result", "Note"],
        [[escape(c["name"]), _num(c["limit"]), _num(c["actual"]), _badge(c["status"]),
          escape(c["reason"])] for c in analysis["thresholds"]],
    ) if analysis["thresholds"] else "<p>No thresholds were declared, so there is no pass or fail.</p>"
    phases = _table(
        ["Phase", "Seconds", "Throughput/s", "Error %", "p50 ms", "p95 ms", "p99 ms"],
        [[escape(n)] + [_num(p[k]) for k in ("seconds", "throughput", "error_rate_percent",
                                             "p50_ms", "p95_ms", "p99_ms")]
         for n, p in analysis["metrics"]["phases"].items()])
    if data.get("errors"):
        phases += "<h3>Errors seen by the client</h3>" + _table(
            ["SQLSTATE", "Message", "Count"],
            [[escape(e["sqlstate"] or "–"), escape(e["message"]), _num(e["count"])]
             for e in data["errors"]])
    timeline = _table(["Phase", "Started", "Ended"],
                      [[escape(p["name"]), escape(p["started_at"]), escape(p["ended_at"])]
                       for p in manifest["phases"]])
    raw = _table(["t", "Phase", "Success/s", "Errors", "p50 ms", "p95 ms", "p99 ms"],
                 [[s["t"], escape(s["phase"]), s["throughput"], s["errors"], _num(s["p50_ms"]),
                   _num(s["p95_ms"]), _num(s["p99_ms"])] for s in data["samples"]])
    # "<" is escaped so that no value can close the script element.
    embedded = json.dumps({"simulated": simulated, "notice": manifest["notice"], "charts": charts,
                           "analysis": analysis}, allow_nan=False).replace("<", "\\u003c")
    error = f'<div class="banner">Run error: {escape(manifest["error"])}</div>' if manifest["error"] else ""
    caveat = ("<p class='muted'>The rules ran on modelled signals, so this demonstrates the "
              "diagnosis and is not a finding about a real cluster.</p>" if simulated else "")
    seconds = recovery["seconds"]
    title = f"{manifest['scenario']['scenario']}{' (SIMULATED)' if simulated else ''}"
    work = manifest["scenario"]["workload"]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>ClusterScope: {escape(title)}</title><style>{_CSS}</style></head><body>
<h1>{escape(title)}</h1>
<div class="sub">ClusterScope run {escape(manifest["run_id"])} · {escape(work["type"])},
{work["connections"]} connections · run {_badge(manifest["status"])}</div>
<div class="banner">{escape(manifest["notice"])}</div>{error}
<div class="tiles">
{_tile("Verdict", _badge(analysis["verdict"]), "against declared thresholds")}
{_tile(f"p99 latency ({metrics})", _num(overall.get("p99_ms"), " ms"), "whole run, excluding ramp")}
{_tile(f"Throughput ({metrics})", _num(overall.get("throughput"), "/s"), "whole run, excluding ramp")}
{_tile(f"Error rate ({metrics})", _num(overall.get("error_rate_percent"), "%"), "whole run, excluding ramp")}
{_tile(f"Recovery ({metrics})", _badge(recovery["status"]) if seconds is None else f"{seconds} s",
       "until p99 is within 1.25x baseline")}
</div>
<h2>Diagnosis</h2><p><strong>{escape(analysis["diagnosis"]["summary"])}</strong></p>{caveat}
<h2>Thresholds</h2>{thresholds}
<h2>Timeline</h2>{chart_html}
<h2>Phases</h2>{phases}
<h2>Rules and evidence</h2>{_diagnosis(analysis)}
<h2>Fault</h2>{_fault(manifest["fault"])}
<h2>Cluster snapshots{" (SIMULATED)" if simulated else ""}</h2>{_snapshots(data)}
<h2>Lifecycle</h2>{timeline}
<h2>Data</h2><p><a href="evidence/evidence.sqlite">evidence/evidence.sqlite</a> ·
<a href="evidence/DBEAVER.md">DBeaver instructions</a> ·
<a href="evidence/queries.sql">example SQL</a> ·
<a href="manifest.json">manifest.json</a></p>
<details><summary>Per-second client samples ({escape(word)})</summary>{raw}</details>
<script type="application/json" id="run-data">{embedded}</script>
<script>{_JS}</script>
</body></html>
"""
