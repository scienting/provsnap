# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-contained, offline HTML explorer renderer for `provsnap inspect`.

Renders an `InspectReport` into a standalone HTML5 page containing:

- An inline SVG pipeline data-flow diagram (zero CDN dependencies) plus Mermaid
  `flowchart LR` source.
- Transformation delta tables showing row and column changes per step.
- Visual annotation-parsing and binding-affinity audit cards with progress bars.
- Column completeness profiles for every inspected record set.
- A searchable, filterable side-by-side raw-versus-transformed record explorer.
- An upstream HTTP artifact provenance table.

All upstream strings are escaped via `html.escape`, and embedded JSON escapes
`</` to prevent script-tag breakout. This module lives in the pure core
(ADR 0105).
"""

import html
import json
from collections.abc import Sequence
from typing import Final

from provsnap._core.inspecting import (
    InspectReport,
    render_mermaid_flow,
    report_to_json,
)

__all__ = [
    "render_html_report",
    "render_svg_flow",
]

_BOX_W: Final = 250
_BOX_H: Final = 54
_COL_GAP: Final = 76
_ROW_GAP: Final = 18
_PAD_X: Final = 24
_PAD_Y: Final = 24

_STYLE_CSS: Final = """\
:root {
  --bg: #f8fafc; --card: #ffffff; --ink: #0f172a; --muted: #475569;
  --border: #e2e8f0; --accent: #2563eb; --ok: #15803d; --warn: #b45309;
  --bad: #b91c1c; --code-bg: #f1f5f9;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: system-ui, -apple-system, sans-serif;
  background: var(--bg); color: var(--ink); line-height: 1.5;
}
header {
  background: #0f172a; color: #f8fafc; padding: 20px 28px;
  border-bottom: 3px solid var(--accent);
}
header h1 { margin: 0 0 6px; font-size: 1.35rem; }
.meta { display: flex; flex-wrap: wrap; gap: 14px; font-size: 0.88rem; color: #cbd5e1; }
.badge {
  display: inline-block; padding: 2px 9px; border-radius: 999px;
  font-size: 0.78rem; font-weight: 600; background: #1e293b; color: #e2e8f0;
}
.badge.ok { background: #dcfce7; color: var(--ok); }
.badge.warn { background: #fef3c7; color: var(--warn); }
.badge.bad { background: #fee2e2; color: var(--bad); }
main { max-width: 1280px; margin: 0 auto; padding: 20px 24px 48px; }
nav.tabs {
  display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px;
  border-bottom: 1px solid var(--border); padding-bottom: 10px;
}
nav.tabs button {
  border: 1px solid var(--border); background: var(--card); color: var(--ink);
  padding: 7px 14px; border-radius: 6px; cursor: pointer; font-weight: 600;
}
nav.tabs button.active {
  background: var(--accent); color: #ffffff; border-color: var(--accent);
}
section.panel { display: none; }
section.panel.active { display: block; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 16px 18px; margin-bottom: 18px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.card h2 { margin: 0 0 10px; font-size: 1.05rem; }
.svg-wrap { overflow-x: auto; padding: 6px 0; }
table { width: 100%; border-collapse: collapse; font-size: 0.87rem; }
th, td {
  text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th { background: var(--code-bg); font-weight: 600; }
code, pre {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.82rem;
}
pre {
  background: var(--code-bg); padding: 10px 12px; border-radius: 6px;
  overflow-x: auto; white-space: pre-wrap; word-break: break-word; margin: 6px 0;
}
.bar-bg {
  width: 110px; height: 8px; background: #e2e8f0; border-radius: 4px;
  display: inline-block; vertical-align: middle; margin-right: 6px;
}
.bar-fg { height: 100%; background: var(--accent); border-radius: 4px; }
.controls { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
.controls input, .controls select {
  padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px;
  font-size: 0.88rem; background: var(--card); color: var(--ink);
}
.controls input { flex: 1 1 260px; }
.trace-card {
  border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px;
  margin-bottom: 12px; background: var(--card);
}
.trace-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 12px; margin-top: 8px;
}
.trace-head {
  display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  justify-content: space-between;
}
.muted { color: var(--muted); font-size: 0.84rem; }
"""

_SCRIPT_JS: Final = """\
(function() {
  const dataEl = document.getElementById("provsnap-report-data");
  const report = JSON.parse(dataEl.textContent);

  document.querySelectorAll("nav.tabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("nav.tabs button").forEach((b) =>
        b.classList.remove("active")
      );
      document.querySelectorAll("section.panel").forEach((p) =>
        p.classList.remove("active")
      );
      btn.classList.add("active");
      const target = document.getElementById(btn.dataset.tab);
      if (target) target.classList.add("active");
    });
  });

  const searchInput = document.getElementById("trace-search");
  const ruleSelect = document.getElementById("trace-rule");
  const licSelect = document.getElementById("trace-license");
  const listEl = document.getElementById("trace-list");
  const countEl = document.getElementById("trace-count");

  function esc(val) {
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderTraces() {
    if (!listEl) return;
    const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
    const r = ruleSelect ? ruleSelect.value : "";
    const l = licSelect ? licSelect.value : "";
    const matched = report.traces.filter((t) => {
      if (r && (t.parser_rule || "") !== r) return false;
      if (l && t.license !== l) return false;
      if (!q) return true;
      const hay = JSON.stringify(t).toLowerCase();
      return hay.includes(q);
    });
    if (countEl) {
      countEl.textContent =
        "Showing " + matched.length + " of " + report.traces.length +
        " traced rows (" + report.total_matching_rows + " total matching)";
    }
    listEl.innerHTML = matched.map((t) => {
      const urlHtml = t.raw_url
        ? '<div class="muted">Upstream URL: <code>' + esc(t.raw_url) + "</code></div>"
        : "";
      const prevHtml = t.raw_artifact_preview
        ? "<div><strong>Raw HTTP Payload Preview</strong><pre>" +
          esc(t.raw_artifact_preview) + "</pre></div>"
        : "";
      const txHtml = Object.keys(t.transformed_fields || {}).length
        ? "<div><strong>Transformed Output</strong><pre>" +
          esc(JSON.stringify(t.transformed_fields, null, 2)) + "</pre></div>"
        : "";
      return (
        '<div class="trace-card">' +
          '<div class="trace-head">' +
            "<code>" + esc(t.record_id) + "</code>" +
            '<span class="badge">' + esc(t.license) + "</span>" +
          "</div>" +
          urlHtml +
          '<div class="trace-grid">' +
            "<div><strong>Raw Input Record</strong><pre>" +
              esc(JSON.stringify(t.raw_fields, null, 2)) +
            "</pre></div>" +
            txHtml +
          "</div>" +
          prevHtml +
        "</div>"
      );
    }).join("");
  }

  if (searchInput) searchInput.addEventListener("input", renderTraces);
  if (ruleSelect) ruleSelect.addEventListener("change", renderTraces);
  if (licSelect) licSelect.addEventListener("change", renderTraces);
  renderTraces();
})();
"""


def _esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def _trim(text: str, limit: int = 34) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _verdict_class(verdict: str) -> str:
    if verdict == "ok":
        return "ok"
    if verdict == "blocked":
        return "bad"
    return "warn"


def _svg_columns(
    report: InspectReport,
) -> list[list[tuple[str, str, str, str]]]:
    columns: list[list[tuple[str, str, str, str]]] = []
    for node in report.lineage:
        if node.sources and not node.parents:
            columns.append(
                [
                    (
                        f"src:{node.snapshot_id}",
                        f"Upstream: {', '.join(node.sources)}",
                        f"{node.retrieval_count} HTTP blob(s)",
                        "#e0f2fe",
                    )
                ]
            )
        rs_col = [
            (
                f"{node.snapshot_id}|{rs.name}",
                rs.name,
                f"{rs.records} rows, {len(rs.columns)} cols [{rs.tier}]",
                "#dcfce7" if node.parents else "#f1f5f9",
            )
            for rs in node.record_sets
        ]
        if rs_col:
            columns.append(rs_col)
    return columns


def _svg_edges(
    report: InspectReport,
    node_pos: dict[tuple[str, str], tuple[int, int]],
) -> list[str]:
    edges: list[str] = []
    for node in report.lineage:
        if node.sources and not node.parents:
            src_xy = node_pos.get(("node", f"src:{node.snapshot_id}"))
            if src_xy is not None:
                for rs in node.record_sets:
                    dst_xy = node_pos.get(("node", f"{node.snapshot_id}|{rs.name}"))
                    if dst_xy is not None:
                        edges.append(_svg_edge(src_xy, dst_xy))
    for delta in report.deltas:
        dst_xy = node_pos.get(
            ("node", f"{delta.child_snapshot_id}|{delta.child_record_set}")
        )
        if dst_xy is None:
            continue
        for parent_rs in delta.parent_record_sets:
            src_xy = node_pos.get(("node", f"{delta.parent_snapshot_id}|{parent_rs}"))
            if src_xy is not None:
                edges.append(_svg_edge(src_xy, dst_xy))
    return edges


def render_svg_flow(report: InspectReport) -> str:
    """Render an offline inline SVG data-flow diagram of lineage and transforms."""
    columns = _svg_columns(report)
    node_pos: dict[tuple[str, str], tuple[int, int]] = {}
    max_rows = max((len(col) for col in columns), default=1)
    width = (
        2 * _PAD_X + max(len(columns), 1) * _BOX_W + max(len(columns) - 1, 0) * _COL_GAP
    )
    height = 2 * _PAD_Y + max_rows * _BOX_H + max(max_rows - 1, 0) * _ROW_GAP

    svg: list[str] = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}"'
            f' height="{height}" viewBox="0 0 {width} {height}"'
            ' role="img" aria-label="Provsnap data flow diagram">'
        ),
        (
            '<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5"'
            ' markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker></defs>'
        ),
    ]

    for c_idx, col in enumerate(columns):
        x = _PAD_X + c_idx * (_BOX_W + _COL_GAP)
        col_h = len(col) * _BOX_H + max(len(col) - 1, 0) * _ROW_GAP
        y_start = (height - col_h) // 2
        for r_idx, (key, title, subtitle, fill) in enumerate(col):
            y = y_start + r_idx * (_BOX_H + _ROW_GAP)
            node_pos[("node", key)] = (x, y)
            svg.append(
                f"<g><title>{_esc(title)}</title>"
                f'<rect x="{x}" y="{y}" width="{_BOX_W}" height="{_BOX_H}"'
                f' rx="8" fill="{fill}" stroke="#94a3b8" stroke-width="1.2"/>'
                f'<text x="{x + 10}" y="{y + 22}" font-size="12"'
                f' font-weight="600" fill="#0f172a">{_esc(_trim(title, 30))}</text>'
                f'<text x="{x + 10}" y="{y + 40}" font-size="11"'
                f' fill="#475569">{_esc(_trim(subtitle, 34))}</text></g>'
            )

    svg.extend(_svg_edges(report, node_pos))
    svg.append("</svg>")
    return "\n".join(svg)


def _svg_edge(src_xy: tuple[int, int], dst_xy: tuple[int, int]) -> str:
    x1 = src_xy[0] + _BOX_W
    y1 = src_xy[1] + _BOX_H // 2
    x2 = dst_xy[0]
    y2 = dst_xy[1] + _BOX_H // 2
    cx = (x1 + x2) // 2
    return (
        f'<path d="M {x1} {y1} C {cx} {y1}, {cx} {y2}, {x2} {y2}"'
        ' fill="none" stroke="#64748b" stroke-width="1.5"'
        ' marker-end="url(#arr)"/>'
    )


def _render_deltas_html(report: InspectReport) -> str:
    if not report.deltas:
        return (
            '<div class="card"><p class="muted">'
            "Root snapshot (no derivations).</p></div>"
        )
    rows: list[str] = []
    for d in report.deltas:
        added = ", ".join(d.columns_added) or "none"
        removed = ", ".join(d.columns_removed) or "none"
        rows.append(
            "<tr>"
            f"<td><code>{_esc(', '.join(d.parent_record_sets))}</code></td>"
            f"<td><code>{_esc(d.transform_id)}</code> v{d.transform_version}</td>"
            f"<td><code>{_esc(d.child_record_set)}</code></td>"
            f"<td>{d.input_rows} &rarr; {d.output_rows} ({d.row_delta:+d})</td>"
            f"<td><code>{_esc(added)}</code></td>"
            f"<td><code>{_esc(removed)}</code></td>"
            "</tr>"
        )
    return (
        '<div class="card"><h2>Transformation Deltas</h2>'
        "<table><thead><tr><th>Input Record Sets</th><th>Transform</th>"
        "<th>Output Record Set</th><th>Rows</th><th>Columns Added</th>"
        "<th>Columns Removed</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div>"
    )


def _render_audits_html(report: InspectReport) -> str:
    parts: list[str] = []
    for pa_a in report.parse_audits:
        h_rows = "".join(
            "<tr>"
            f"<td>{_esc(h.heading)}</td>"
            f"<td>{h.total}</td><td>{h.parsed}</td><td>{h.unparsed}</td>"
            f'<td><span class="bar-bg"><span class="bar-fg"'
            f' style="width:{h.parse_rate * 100:.1f}%"></span></span>'
            f"{h.parse_rate * 100:.1f}%</td>"
            "</tr>"
            for h in pa_a.by_heading
        )
        parts.append(
            f'<div class="card"><h2>Annotation Parsing Audit:'
            f" <code>{_esc(pa_a.record_set)}</code></h2>"
            f"<p>Parsed <strong>{pa_a.parsed_rows}/{pa_a.total_rows}</strong>"
            f" ({pa_a.parse_rate * 100:.1f}%), unparsed: {pa_a.unparsed_rows},"
            f" pointers: {pa_a.pointer_rows}</p>"
            "<table><thead><tr><th>Heading</th><th>Total</th><th>Parsed</th>"
            "<th>Unparsed</th><th>Hit Rate</th></tr></thead><tbody>"
            + h_rows
            + "</tbody></table></div>"
        )
    for ba_a in report.bioaffinity_audits:
        res_rows = "".join(
            f"<tr><td><code>{_esc(res)}</code></td><td>{cnt}</td></tr>"
            for res, cnt in ba_a.by_target_resolution
        )
        type_rows = "".join(
            f"<tr><td><code>{_esc(tp)}</code></td><td>{cnt}</td></tr>"
            for tp, cnt in ba_a.by_activity_type
        )
        parts.append(
            f'<div class="card"><h2>Binding-Affinity Audit:'
            f" <code>{_esc(ba_a.record_set)}</code></h2>"
            f"<p>Rows: <strong>{ba_a.total_rows}</strong>, with"
            f" <code>p_activity</code>: <strong>{ba_a.with_p_activity}</strong>"
            f" (min={ba_a.p_activity_min}, median={ba_a.p_activity_median},"
            f" max={ba_a.p_activity_max}), PMIDs: {ba_a.with_pmid},"
            f" PDB IDs: {ba_a.with_pdb_id},"
            f" ChEMBL duplicates: {ba_a.chembl_duplicates}</p>"
            '<div class="trace-grid">'
            "<div><table><thead><tr><th>Target Resolution</th><th>Rows</th>"
            "</tr></thead><tbody>" + res_rows + "</tbody></table></div>"
            "<div><table><thead><tr><th>Activity Type</th><th>Rows</th>"
            "</tr></thead><tbody>" + type_rows + "</tbody></table></div>"
            "</div></div>"
        )
    if not parts:
        return (
            '<div class="card"><p class="muted">'
            "No PubChem parsing or binding-affinity audit tables for this record set."
            "</p></div>"
        )
    return "".join(parts)


def _render_profiles_html(report: InspectReport) -> str:
    parts: list[str] = []
    for rs_name, profiles in sorted(report.column_profiles.items()):
        rows = "".join(
            "<tr>"
            f"<td><code>{_esc(p.name)}</code></td>"
            f"<td>{p.non_null}</td><td>{p.null_count}</td>"
            f'<td><span class="bar-bg"><span class="bar-fg"'
            f' style="width:{(1.0 - p.null_rate) * 100:.1f}%"></span></span>'
            f"{(1.0 - p.null_rate) * 100:.1f}%</td>"
            f"<td>{p.distinct_count}</td>"
            f"<td><code>{_esc(', '.join(p.sample_values))}</code></td>"
            "</tr>"
            for p in profiles
        )
        parts.append(
            f'<div class="card"><h2>Columns: <code>{_esc(rs_name)}</code></h2>'
            "<table><thead><tr><th>Column</th><th>Non-Null</th><th>Null</th>"
            "<th>Completeness</th><th>Distinct</th><th>Sample Values</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table></div>"
        )
    return "".join(parts)


def _render_artifacts_html(report: InspectReport) -> str:
    if not report.artifacts:
        return (
            '<div class="card"><p class="muted">No HTTP artifacts recorded.</p></div>'
        )
    rows = "".join(
        "<tr>"
        f"<td><code>{_esc(a.url)}</code></td>"
        f"<td><code>{_esc(a.raw_sha256[:24])}...</code></td>"
        f"<td>{a.status if a.status is not None else '-'}</td>"
        f"<td>{a.size_bytes if a.size_bytes is not None else '-'}</td>"
        "</tr>"
        for a in report.artifacts
    )
    return (
        '<div class="card"><h2>Upstream HTTP Artifacts</h2>'
        "<table><thead><tr><th>URL</th><th>Raw SHA-256</th><th>Status</th>"
        "<th>Bytes</th></tr></thead><tbody>" + rows + "</tbody></table></div>"
    )


def _options_html(values: Sequence[str], placeholder: str) -> str:
    opts = [f'<option value="">{_esc(placeholder)}</option>']
    opts.extend(
        f'<option value="{_esc(v)}">{_esc(v)}</option>' for v in sorted(set(values))
    )
    return "".join(opts)


def render_html_report(report: InspectReport) -> str:
    """Render a self-contained, interactive HTML5 pipeline explorer page."""
    mermaid_src = render_mermaid_flow(report)
    svg_src = render_svg_flow(report)
    embedded_json = json.dumps(report_to_json(report), ensure_ascii=True).replace(
        "</", "<\\/"
    )
    rules = [t.parser_rule for t in report.traces if t.parser_rule is not None]
    licenses = [t.license_id for t in report.traces if t.license_id]
    v_cls = _verdict_class(report.verdict)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>Provsnap Inspect: {_esc(report.name)}</title>\n"
        f"<style>\n{_STYLE_CSS}</style>\n"
        "</head>\n<body>\n"
        "<header>\n"
        f"  <h1>Provsnap Pipeline Inspector: {_esc(report.name)}</h1>\n"
        '  <div class="meta">\n'
        f"    <span>Snapshot: <code>{_esc(report.snapshot_id)}</code></span>\n"
        f'    <span class="badge {v_cls}">verdict: {_esc(report.verdict)}</span>\n'
        f"    <span>Lineage: {len(report.lineage)} snapshot(s)</span>\n"
        f"    <span>Matching rows: {report.total_matching_rows}</span>\n"
        "  </div>\n"
        "</header>\n"
        "<main>\n"
        '<nav class="tabs" role="tablist">\n'
        '  <button class="active" data-tab="tab-flow">Data Flow &amp; Deltas</button>\n'
        '  <button data-tab="tab-traces">Record Explorer</button>\n'
        '  <button data-tab="tab-audits">Quality Audits</button>\n'
        '  <button data-tab="tab-columns">Column Profiles</button>\n'
        '  <button data-tab="tab-artifacts">Upstream Artifacts</button>\n'
        "</nav>\n"
        '<section id="tab-flow" class="panel active">\n'
        '  <div class="card"><h2>Interactive Lineage Diagram</h2>'
        f'<div class="svg-wrap">{svg_src}</div></div>\n'
        f"  {_render_deltas_html(report)}\n"
        '  <div class="card"><h2>Mermaid Source</h2>'
        f"<pre>{_esc(mermaid_src)}</pre></div>\n"
        "</section>\n"
        '<section id="tab-traces" class="panel">\n'
        '  <div class="card">\n'
        "    <h2>Before-and-After Record Explorer</h2>\n"
        '    <div class="controls">\n'
        '      <input id="trace-search" type="search"'
        ' placeholder="Search CID, AID, SMILES, raw JSON, target, unit...">\n'
        '      <select id="trace-rule">'
        f"{_options_html(rules, 'All parser rules')}</select>\n"
        '      <select id="trace-license">'
        f"{_options_html(licenses, 'All licenses')}</select>\n"
        "    </div>\n"
        '    <p id="trace-count" class="muted"></p>\n'
        '    <div id="trace-list"></div>\n'
        "  </div>\n"
        "</section>\n"
        '<section id="tab-audits" class="panel">'
        f"{_render_audits_html(report)}</section>\n"
        '<section id="tab-columns" class="panel">'
        f"{_render_profiles_html(report)}</section>\n"
        '<section id="tab-artifacts" class="panel">'
        f"{_render_artifacts_html(report)}</section>\n"
        "</main>\n"
        '<script id="provsnap-report-data" type="application/json">'
        f"{embedded_json}</script>\n"
        f"<script>\n{_SCRIPT_JS}</script>\n"
        "</body>\n</html>\n"
    )
