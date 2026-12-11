"""Export one chart from a bundle's report.html as a standalone SVG (light theme).

    python3 scripts/report-svg.py BUNDLE/report.html throughput out.svg

The SVG is the report's own chart, unchanged except that CSS variables are replaced by the
report's light-theme colours and a title and background are added, so it renders on GitHub.
"""

import re
import sys
from html import unescape

COLOURS = {"page": "#f9f9f9", "surface": "#fff", "ink": "#191919", "ink2": "#666",
           "grid": "#e7e7e7", "axis": "#c2c2c2", "s1": "#257de0", "s2": "#f47230",
           "s3": "#00b894"}


def main(report, key, out):
    html = open(report, encoding="utf-8").read()
    card = re.search(r'<h3>([^<]*)</h3>(?:<div class="legend">.*?</div>)?'
                     rf'<div class="plot" data-chart="{re.escape(key)}"><svg (.*?)</svg>',
                     html, re.S)
    if not card:
        sys.exit(f"no chart {key!r} in {report}")
    title, body = unescape(card.group(1)), card.group(2)
    body = re.sub(r"var\(--(\w+)\)", lambda m: COLOURS[m.group(1)], body)
    body = body.replace('viewBox="0 0 900 232"', "")
    body = re.sub(r'<line class="cross"[^>]*/>', "", body)
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 -28 900 260" '
           'font-family="system-ui,sans-serif" font-size="12">'
           '<rect x="0" y="-28" width="900" height="260" fill="#fff"/>'
           f'<text x="60" y="-8" font-size="15" font-weight="600" fill="#191919">'
           f'{title.replace("&", "&amp;").replace("<", "&lt;")}</text>'
           f'<g fill="#666">{body.split(">", 1)[1]}</g></svg>\n')
    open(out, "w", encoding="utf-8").write(svg)


if __name__ == "__main__":
    main(*sys.argv[1:])
