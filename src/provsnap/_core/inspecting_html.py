# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-contained, offline HTML explorer renderer for `provsnap inspect`.

Renders an `InspectReport` into a standalone HTML5 page containing:

- Executive summary cards for row counts, quality metrics, licensing, and lineage.
- An inline SVG pipeline diagram (zero CDN dependencies) with explicit transform
  nodes, muted unused sibling tables, and a collapsible Mermaid `flowchart LR`
  source block.
- Structured transformation delta cards showing per-input row counts and added,
  removed, and kept schema columns.
- Interactive annotation-parsing and binding-affinity audit tables whose rows jump
  straight to matching records.
- Searchable, horizontally safe column completeness profiles with an optional filter
  for internal metadata columns.
- A Before-and-After record explorer with both scannable Table View (with expandable
  comparison drawers) and Side-by-Side Cards, parsing PubChem `value_text` JSON into
  readable excerpts while keeping raw JSON one click away.
- A wrapped upstream HTTP artifact provenance table with human-readable byte sizes.

All upstream strings are escaped via `html.escape`, and embedded JSON escapes
`</` to prevent script-tag breakout. This module lives in the pure core
(ADR 0105).
"""

import html
import json
from collections.abc import Mapping, Sequence
from typing import Final

from provsnap._core.inspecting import (
    CodeRef,
    InspectReport,
    render_mermaid_flow,
    report_to_json,
)

__all__ = [
    "render_html_report",
    "render_svg_flow",
]

_BOX_W: Final = 296
_BOX_H: Final = 60
_TX_W: Final = 296
_COL_GAP: Final = 64
_ROW_GAP: Final = 16
_PAD_X: Final = 20
_PAD_Y: Final = 20

_KIB: Final = 1024
_MIB: Final = 1024 * 1024
_OK_RATE: Final = 0.9
_WARN_RATE: Final = 0.5

_STYLE_CSS: Final = """\
:root {
  --bg: #f8fafc; --card: #ffffff; --ink: #0f172a; --muted: #475569;
  --subtle: #64748b; --border: #e2e8f0; --accent: #2563eb;
  --accent-soft: #eff6ff; --ok: #15803d; --ok-soft: #dcfce7;
  --warn: #b45309; --warn-soft: #fef3c7; --bad: #b91c1c; --bad-soft: #fee2e2;
  --code-bg: #f1f5f9;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: system-ui, -apple-system, Segoe UI, sans-serif;
  background: var(--bg); color: var(--ink); line-height: 1.5;
  overflow-x: hidden;
}
header {
  background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
  color: #f8fafc; padding: 20px 28px;
  border-bottom: 3px solid var(--accent);
}
.header-inner { max-width: 1320px; margin: 0 auto; }
header h1 { margin: 0 0 8px; font-size: 1.35rem; font-weight: 700; }
.meta {
  display: flex; flex-wrap: wrap; gap: 10px 18px; align-items: center;
  font-size: 0.85rem; color: #cbd5e1;
}
.meta code {
  background: rgba(255, 255, 255, 0.1); color: #f8fafc;
  padding: 2px 6px; border-radius: 4px; word-break: break-all;
}
.badge {
  display: inline-flex; align-items: center; padding: 2px 9px;
  border-radius: 999px; font-size: 0.76rem; font-weight: 600;
  background: #e2e8f0; color: #1e293b; white-space: nowrap;
}
.badge.ok { background: var(--ok-soft); color: var(--ok); }
.badge.warn { background: var(--warn-soft); color: var(--warn); }
.badge.bad { background: var(--bad-soft); color: var(--bad); }
.badge.accent { background: var(--accent-soft); color: var(--accent); }
main { max-width: 1320px; margin: 0 auto; padding: 20px 24px 56px; }
.kpi-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 14px; margin-bottom: 20px;
}
.kpi {
  background: var(--card); border: 1px solid var(--border);
  border-radius: 10px; padding: 14px 16px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.kpi-label {
  font-size: 0.75rem; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.04em; color: var(--subtle); margin-bottom: 4px;
}
.kpi-value { font-size: 1.35rem; font-weight: 700; color: var(--ink); }
.kpi-sub { font-size: 0.82rem; color: var(--muted); margin-top: 4px; }
nav.tabs {
  display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px;
  border-bottom: 1px solid var(--border); padding-bottom: 10px;
}
nav.tabs button {
  border: 1px solid var(--border); background: var(--card); color: var(--ink);
  padding: 8px 14px; border-radius: 8px; cursor: pointer; font-weight: 600;
  font-size: 0.88rem; transition: background 0.12s, border-color 0.12s;
}
nav.tabs button:hover { border-color: #94a3b8; }
nav.tabs button.active {
  background: var(--accent); color: #ffffff; border-color: var(--accent);
}
section.panel { display: none; }
section.panel.active { display: block; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 18px 20px; margin-bottom: 18px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.card h2 { margin: 0 0 10px; font-size: 1.05rem; }
.card h3 { margin: 12px 0 8px; font-size: 0.92rem; color: var(--muted); }
.svg-wrap { overflow-x: auto; padding: 6px 0 4px; }
.svg-wrap svg { max-width: 100%; height: auto; display: block; }
.legend {
  display: flex; flex-wrap: wrap; gap: 14px; font-size: 0.8rem;
  color: var(--muted); margin-top: 6px;
}
.legend-dot {
  display: inline-block; width: 11px; height: 11px; border-radius: 3px;
  vertical-align: -1px; margin-right: 5px; border: 1px solid #94a3b8;
}
.table-wrap {
  width: 100%; overflow-x: auto; border: 1px solid var(--border);
  border-radius: 8px; margin-top: 10px;
}
table {
  width: 100%; border-collapse: collapse; font-size: 0.85rem;
  font-variant-numeric: tabular-nums;
}
th, td {
  text-align: left; padding: 9px 11px; border-bottom: 1px solid var(--border);
  vertical-align: top;
}
tbody tr:last-child td { border-bottom: none; }
th {
  background: var(--code-bg); font-weight: 600; color: #334155;
  white-space: nowrap;
}
tbody tr:hover { background: #f8fafc; }
.num { text-align: right; white-space: nowrap; }
.wrap-url { overflow-wrap: anywhere; word-break: break-word; min-width: 240px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
code, pre {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.8rem;
}
code { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; }
pre {
  background: var(--code-bg); padding: 10px 12px; border-radius: 6px;
  overflow-x: auto; white-space: pre-wrap; word-break: break-word; margin: 6px 0;
}
.bar-bg {
  width: 96px; height: 8px; background: #e2e8f0; border-radius: 4px;
  display: inline-block; vertical-align: middle; margin-right: 7px;
  overflow: hidden;
}
.bar-fg {
  display: block; height: 100%; background: var(--accent); border-radius: 4px;
}
.bar-fg.ok { background: var(--ok); }
.bar-fg.warn { background: var(--warn); }
.bar-fg.bad { background: var(--bad); }
.map-box {
  background: #ffffff; border: 1px solid #bfdbfe; border-radius: 8px;
  padding: 10px 12px; margin-bottom: 12px;
}
.map-box h4 {
  margin: 0 0 8px; font-size: 0.8rem; text-transform: uppercase;
  letter-spacing: 0.04em; color: var(--accent);
}
.hl-row { background: var(--ok-soft); font-weight: 600; }
a.code-link {
  display: inline-flex; align-items: center; gap: 3px;
  padding: 2px 7px; border-radius: 5px; font-size: 0.76rem;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--accent); background: var(--accent-soft);
  border: 1px solid #bfdbfe; text-decoration: none; white-space: nowrap;
}
a.code-link:hover { background: #dbeafe; text-decoration: underline; }
a.url-link {
  color: var(--accent); text-decoration: none; overflow-wrap: anywhere;
  word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.8rem;
}
a.url-link:hover { text-decoration: underline; }
.sha-cell {
  display: flex; align-items: center; gap: 6px; flex-wrap: nowrap;
}
.sha-full { display: none; word-break: break-all; }
.show-full-sha .sha-short { display: none; }
.show-full-sha .sha-full { display: inline; }
.btn-xs {
  border: 1px solid var(--border); background: var(--card); color: var(--ink);
  padding: 2px 7px; border-radius: 5px; cursor: pointer; font-size: 0.74rem;
  font-weight: 600; white-space: nowrap;
}
.btn-xs:hover { background: var(--code-bg); }
.header-copy {
  background: rgba(255, 255, 255, 0.12); color: #f8fafc;
  border-color: rgba(255, 255, 255, 0.25);
}
.header-copy:hover { background: rgba(255, 255, 255, 0.22); }
.pill-list { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.pill {
  display: inline-block; padding: 2px 8px; border-radius: 6px;
  font-size: 0.78rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: var(--code-bg); color: var(--ink); border: 1px solid var(--border);
  overflow-wrap: anywhere;
}
.pill.add { background: var(--ok-soft); color: var(--ok); border-color: #bbf7d0; }
.pill.rem { background: var(--bad-soft); color: var(--bad); border-color: #fecaca; }
.delta-flow {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  padding: 10px 12px; background: #f8fafc; border: 1px solid var(--border);
  border-radius: 8px; margin: 8px 0 12px; font-size: 0.85rem;
}
.delta-cols {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 14px; margin-top: 8px;
}
.split-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: 16px;
}
.controls {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
  margin-bottom: 12px;
}
.controls input[type="search"], .controls select {
  padding: 7px 10px; border: 1px solid var(--border); border-radius: 7px;
  font-size: 0.86rem; background: var(--card); color: var(--ink);
}
.controls input[type="search"] { flex: 1 1 240px; min-width: 200px; }
.controls label {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: 0.85rem; color: var(--muted); cursor: pointer;
}
.btn {
  border: 1px solid var(--border); background: var(--card); color: var(--ink);
  padding: 6px 11px; border-radius: 6px; cursor: pointer; font-size: 0.82rem;
  font-weight: 600;
}
.btn:hover { background: var(--code-bg); }
.btn.active {
  background: var(--accent); color: #ffffff; border-color: var(--accent);
}
.jump-row { cursor: pointer; }
.jump-row:hover { background: var(--accent-soft); }
.trace-card {
  border: 1px solid var(--border); border-radius: 9px; padding: 14px 16px;
  margin-bottom: 12px; background: var(--card);
}
.trace-head {
  display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  justify-content: space-between; padding-bottom: 8px;
  border-bottom: 1px solid var(--border); margin-bottom: 10px;
}
.trace-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 14px;
}
.sub-box {
  background: #f8fafc; border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 12px;
}
.sub-box h4 {
  margin: 0 0 8px; font-size: 0.82rem; text-transform: uppercase;
  letter-spacing: 0.03em; color: var(--subtle);
}
.kv-table { width: 100%; border-collapse: collapse; font-size: 0.82rem; }
.kv-table td {
  padding: 4px 6px; border-bottom: 1px solid #e2e8f0;
  overflow-wrap: anywhere;
}
.kv-table td:first-child {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--muted); width: 38%; white-space: nowrap;
}
.raw-bullets { margin: 0 0 8px; padding-left: 18px; font-size: 0.85rem; }
.raw-bullets li { margin-bottom: 4px; overflow-wrap: anywhere; }
.drawer-row td { background: #f8fafc; padding: 14px; }
.sample-chips { display: flex; flex-wrap: wrap; gap: 4px; max-width: 440px; }
.sample-chip {
  display: inline-block; padding: 1px 6px; border-radius: 4px;
  background: var(--code-bg); font-size: 0.77rem;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  overflow-wrap: anywhere; word-break: break-word;
}
details summary {
  cursor: pointer; font-weight: 600; font-size: 0.84rem; color: var(--accent);
  user-select: none;
}
.muted { color: var(--muted); font-size: 0.83rem; }
.empty-note { padding: 14px; color: var(--muted); font-size: 0.88rem; }
"""

_SCRIPT_JS: Final = """\
(function() {
  const dataEl = document.getElementById("provsnap-report-data");
  const report = JSON.parse(dataEl.textContent);

  function activateTab(tabId) {
    document.querySelectorAll("nav.tabs button").forEach((b) =>
      b.classList.toggle("active", b.dataset.tab === tabId)
    );
    document.querySelectorAll("section.panel").forEach((p) =>
      p.classList.toggle("active", p.id === tabId)
    );
  }

  document.querySelectorAll("nav.tabs button").forEach((btn) => {
    btn.addEventListener("click", () => activateTab(btn.dataset.tab));
  });

  function copyText(text, btn) {
    const done = () => {
      if (!btn) return;
      const orig = btn.dataset.origLabel || btn.textContent;
      btn.dataset.origLabel = orig;
      btn.textContent = "Copied!";
      setTimeout(() => { btn.textContent = orig; }, 1400);
    };
    const fallback = () => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); } catch (_e) {}
      document.body.removeChild(ta);
      done();
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  }

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      copyText(btn.dataset.copy || "", btn);
    });
  });

  const copyBtn = document.getElementById("copy-mermaid");
  if (copyBtn) {
    copyBtn.addEventListener("click", () => {
      const pre = document.getElementById("mermaid-code");
      if (pre) copyText(pre.textContent || "", copyBtn);
    });
  }

  const shaToggle = document.getElementById("toggle-full-sha");
  const artCard = document.getElementById("artifacts-card");
  if (shaToggle && artCard) {
    shaToggle.addEventListener("change", () => {
      artCard.classList.toggle("show-full-sha", shaToggle.checked);
    });
  }

  function esc(val) {
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function shortLic(lic) {
    if (lic === "LicenseRef-us-government-public-domain") return "US Gov PD";
    if (lic === "LicenseRef-provsnap-unverified") return "Unverified";
    return lic || "-";
  }

  function fmtNum(val) {
    if (typeof val !== "number" || !Number.isFinite(val)) return String(val);
    const abs = Math.abs(val);
    if (abs !== 0 && (abs < 1e-3 || abs >= 1e6)) {
      return val.toExponential();
    }
    return String(val);
  }

  function lookupRuleRef(rule) {
    const refs = report.code_refs || {};
    if (!rule) return null;
    if (refs["rule:" + rule]) return refs["rule:" + rule];
    const prefix = rule.split(".")[0];
    return refs["rule:" + prefix] || null;
  }

  function codeLinkHtml(ref, stopProp) {
    if (!ref || !ref.url) return '<span class="muted">-</span>';
    const onClk = stopProp ? ' onclick="event.stopPropagation()"' : "";
    const txt = ref.label + " (L" + ref.start_line + "-L" + ref.end_line + ")";
    return (
      '<a class="code-link" href="' + esc(ref.url)
      + '" target="_blank" rel="noopener noreferrer"' + onClk + ">"
      + esc(txt) + " &#8599;</a>"
    );
  }

  function extractPubchemTexts(rawFields) {
    const vt = rawFields && rawFields.value_text;
    if (typeof vt !== "string" || !vt.trim()) return [];
    try {
      const parsed = JSON.parse(vt);
      const out = [];
      const arr = Array.isArray(parsed) ? parsed : [parsed];
      for (const item of arr) {
        if (!item || typeof item !== "object") continue;
        if (Array.isArray(item.StringWithMarkup)) {
          for (const swm of item.StringWithMarkup) {
            if (swm && typeof swm.String === "string" && swm.String.trim()) {
              out.push(swm.String.trim());
            }
          }
        }
        if (Array.isArray(item.Number)) {
          const u = item.Unit ? " " + item.Unit : "";
          out.push(item.Number.join(", ") + u);
        }
        if (item.ExternalTableName) {
          const n = item.ExternalTableNumRows != null
            ? " (" + item.ExternalTableNumRows + " rows)" : "";
          out.push("External table: " + item.ExternalTableName + n);
        }
      }
      return out;
    } catch (_e) {
      return [vt];
    }
  }

  function summarizeResult(t) {
    const tx = t.transformed_fields || {};
    if (tx.parser_rule === "unparsed") {
      return '<span class="badge warn">unparsed</span>';
    }
    if (tx.parsed_value != null) {
      const rel = tx.parsed_relation && tx.parsed_relation !== "="
        ? tx.parsed_relation + " " : "";
      const hi = tx.parsed_value_high != null
        ? "-" + fmtNum(tx.parsed_value_high) : "";
      const unit = tx.parsed_unit ? " " + tx.parsed_unit : "";
      const temp = tx.temperature_c != null
        ? " @ " + fmtNum(tx.temperature_c) + " C" : "";
      const txt = rel + fmtNum(tx.parsed_value) + hi + unit + temp;
      return '<span class="badge ok">' + esc(txt) + "</span>";
    }
    if (tx.parsed_text) {
      return '<span class="badge ok">' + esc(tx.parsed_text) + "</span>";
    }
    if (tx.p_activity != null || tx.activity_value != null) {
      const tp = tx.activity_type || "Activity";
      const val = tx.activity_value != null
        ? tx.activity_value + (tx.activity_unit ? " " + tx.activity_unit : "") : "";
      const pa = tx.p_activity != null ? " (pAct " + tx.p_activity + ")" : "";
      return '<span class="badge ok">' + esc(tp + " " + val + pa) + "</span>";
    }
    if (tx.activity_outcome) {
      return '<span class="badge">' + esc(tx.activity_outcome) + "</span>";
    }
    return '<span class="muted">-</span>';
  }

  function parseJsonObj(val) {
    if (typeof val !== "string" || !val.trim()) return null;
    try {
      const p = JSON.parse(val);
      return p && typeof p === "object" && !Array.isArray(p) ? p : null;
    } catch (_e) {
      return null;
    }
  }

  function splitAssayReadouts(rawFields) {
    const rv = parseJsonObj(rawFields && rawFields.result_values);
    if (!rv) return null;
    const meta = parseJsonObj(rawFields && rawFields.result_metadata) || {};
    const summary = [];
    const curve = [];
    for (const [k, v] of Object.entries(rv)) {
      const m = meta[k] || {};
      const unit = m.unit ? " (" + m.unit + ")" : "";
      if (k.startsWith("Activity at ") || k.startsWith("Response at ")) {
        curve.push([k, String(v) + unit]);
      } else {
        summary.push([k, String(v), m.unit || ""]);
      }
    }
    return { summary, curve, meta };
  }

  function kvRows(obj, hlKey) {
    const keys = Object.keys(obj || {});
    if (!keys.length) return '<div class="muted">No fields</div>';
    return '<table class="kv-table"><tbody>' + keys.map((k) => {
      const v = obj[k];
      const txt = typeof v === "number"
        ? fmtNum(v)
        : (typeof v === "object" && v !== null ? JSON.stringify(v) : String(v));
      const cls = hlKey && k === hlKey ? ' class="hl-row"' : "";
      return "<tr" + cls + "><td>" + esc(k) + "</td><td>" + esc(txt) + "</td></tr>";
    }).join("") + "</tbody></table>";
  }

  function buildMappingBox(t, texts, assay) {
    const tx = t.transformed_fields || {};
    const raw = t.raw_fields || {};
    const refs = report.code_refs || {};
    const rows = [];
    if (assay) {
      const actType = tx.activity_type;
      if (actType) {
        const hit = assay.summary.find((x) => x[0] === actType);
        const rawSrc = hit
          ? 'result_values["' + actType + '"] = ' + hit[1]
            + (hit[2] ? " (" + hit[2] + ")" : "")
          : "pubchem.bioactivities";
        const val = tx.activity_value != null
          ? fmtNum(tx.activity_value)
            + (tx.activity_unit ? " " + tx.activity_unit : "")
          : "none";
        rows.push([
          "activity_type / value / unit",
          rawSrc,
          actType + " = " + val,
          refs["step:bio.activity"],
        ]);
      }
      if (tx.p_activity != null) {
        const um = tx.activity_value_um != null ? fmtNum(tx.activity_value_um) : "?";
        rows.push([
          "p_activity",
          "-log10(" + um + " uM * 1e-6)",
          fmtNum(tx.p_activity),
          refs["step:bio.p_activity"],
        ]);
      }
      if (tx.target_accession || tx.target_resolution) {
        const tgt = (tx.target_accession || "-")
          + (tx.target_name ? " (" + tx.target_name + ")" : "");
        rows.push([
          "target_accession / name",
          "pubchem.bioactivity_target_links (" + (tx.target_resolution || "") + ")",
          tgt,
          refs["step:bio.target"],
        ]);
      }
      if (t.cid) {
        const sid = raw.sid ? "SID " + raw.sid + " -> " : "";
        rows.push([
          "cid",
          "pubchem.bioactivity_compound_links (" + sid + "CID " + t.cid + ")",
          "CID " + t.cid,
          refs["step:bio.compound"],
        ]);
      }
    } else if (texts.length) {
      const srcStr = texts[0].length > 90 ? texts[0].slice(0, 87) + "..." : texts[0];
      const rule = tx.parser_rule || "unparsed";
      const out = tx.parsed_value != null
        ? fmtNum(tx.parsed_value)
          + (tx.parsed_unit ? " " + tx.parsed_unit : "")
          + (tx.temperature_c != null ? " @ " + fmtNum(tx.temperature_c) + " C" : "")
        : (tx.parsed_text || "unparsed");
      rows.push([
        "parsed value (" + rule + ")",
        'value_text: "' + srcStr + '"',
        out,
        lookupRuleRef(rule),
      ]);
      if (tx.smiles) {
        rows.push([
          "smiles / xlogp / tpsa",
          "pubchem.compounds (CID " + t.cid + ")",
          tx.smiles + " (XLogP " + tx.xlogp + ", TPSA " + tx.tpsa + ")",
          refs["step:ann.compound"],
        ]);
      }
    }
    if (!rows.length) return "";
    const trs = rows.map((r) =>
      "<tr><td><code>" + esc(r[0]) + "</code></td><td>" + esc(r[1])
      + "</td><td><strong>" + esc(r[2]) + "</strong></td><td>"
      + codeLinkHtml(r[3], false) + "</td></tr>"
    ).join("");
    return (
      '<div class="map-box"><h4>How Derived Fields Mapped From Raw Data</h4>'
      + '<div class="table-wrap" style="margin-top:0"><table><thead><tr>'
      + "<th>Derived Field</th><th>Came From (Raw Source)</th>"
      + "<th>Derived Value</th><th>Source Code</th>"
      + "</tr></thead><tbody>" + trs + "</tbody></table></div></div>"
    );
  }

  function renderRawPanel(t, texts, assay) {
    const tx = t.transformed_fields || {};
    const parts = [];
    if (assay) {
      const metaFields = {};
      for (const [k, v] of Object.entries(t.raw_fields || {})) {
        if (k !== "result_values" && k !== "result_metadata") metaFields[k] = v;
      }
      parts.push("<h4>Assay &amp; Sample Metadata</h4>" + kvRows(metaFields));
      if (assay.summary.length) {
        const sRows = assay.summary.map((item) => {
          const isMatch = tx.activity_type && item[0] === tx.activity_type;
          const cls = isMatch ? ' class="hl-row"' : "";
          const val = item[1] + (item[2] ? " (" + item[2] + ")" : "");
          return "<tr" + cls + "><td>" + esc(item[0]) + "</td><td>"
            + esc(val) + "</td></tr>";
        }).join("");
        parts.push(
          '<h4 style="margin-top:10px">Key Assay Readouts (from result_values)</h4>'
          + '<table class="kv-table"><tbody>' + sRows + "</tbody></table>"
        );
      }
      if (assay.curve.length) {
        const cRows = assay.curve.map((c) =>
          "<tr><td>" + esc(c[0]) + "</td><td>" + esc(c[1]) + "</td></tr>"
        ).join("");
        parts.push(
          '<details style="margin-top:8px"><summary>Dose-response titration points ('
          + assay.curve.length + ")</summary>"
          + '<div class="table-wrap" style="max-height:240px;overflow-y:auto">'
          + '<table class="kv-table"><tbody>' + cRows + "</tbody></table>"
          + "</div></details>"
        );
      }
    } else if (texts.length) {
      parts.push(
        "<h4>Raw Input (Extracted Text)</h4>"
        + '<ul class="raw-bullets">'
        + texts.map((s) => "<li>" + esc(s) + "</li>").join("") + "</ul>"
      );
      const metaRaw = {};
      for (const [k, v] of Object.entries(t.raw_fields || {})) {
        if (k !== "value_text") metaRaw[k] = v;
      }
      if (Object.keys(metaRaw).length) parts.push(kvRows(metaRaw));
    } else {
      parts.push("<h4>Raw Input</h4>" + kvRows(t.raw_fields));
    }
    if (t.raw_url) {
      const isHttp = t.raw_url.startsWith("https://")
        || t.raw_url.startsWith("http://");
      const urlNode = isHttp
        ? '<a class="url-link" href="' + esc(t.raw_url)
          + '" target="_blank" rel="noopener noreferrer">'
          + esc(t.raw_url) + " &#8599;</a>"
        : '<code class="wrap-url">' + esc(t.raw_url) + "</code>";
      parts.push(
        '<div class="muted" style="margin-top:6px">Upstream URL: '
        + urlNode + "</div>"
      );
    }
    parts.push(
      '<details style="margin-top:8px"><summary>Verbatim Raw Record JSON'
      + "</summary><pre>"
      + esc(JSON.stringify(t.raw_fields, null, 2)) + "</pre></details>"
    );
    if (t.raw_artifact_preview) {
      parts.push(
        '<details style="margin-top:8px"><summary>Raw HTTP Payload Preview'
        + "</summary><pre>" + esc(t.raw_artifact_preview) + "</pre></details>"
      );
    }
    return '<div class="sub-box">' + parts.join("") + "</div>";
  }

  function renderDetailInner(t) {
    const texts = extractPubchemTexts(t.raw_fields);
    const assay = splitAssayReadouts(t.raw_fields);
    const mapHtml = buildMappingBox(t, texts, assay);
    const rawHtml = renderRawPanel(t, texts, assay);
    const txHtml = Object.keys(t.transformed_fields || {}).length
      ? '<div class="sub-box"><h4>Derived / Parsed Output</h4>'
        + kvRows(t.transformed_fields) + "</div>"
      : "";
    return mapHtml + '<div class="trace-grid">' + rawHtml + txHtml + "</div>";
  }

  const searchInput = document.getElementById("trace-search");
  const headingSelect = document.getElementById("trace-heading");
  const ruleSelect = document.getElementById("trace-rule");
  const licSelect = document.getElementById("trace-license");
  const listEl = document.getElementById("trace-list");
  const countEl = document.getElementById("trace-count");
  const btnTable = document.getElementById("view-table");
  const btnCards = document.getElementById("view-cards");
  let viewMode = "table";

  function renderTraces() {
    if (!listEl) return;
    const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
    const h = headingSelect ? headingSelect.value : "";
    const r = ruleSelect ? ruleSelect.value : "";
    const l = licSelect ? licSelect.value : "";
    const matched = report.traces.filter((t) => {
      const topicVal = t.heading || (t.aid ? "AID " + t.aid : "");
      if (h && topicVal !== h) return false;
      if (r && (t.parser_rule || "") !== r) return false;
      if (l && t.license !== l) return false;
      if (!q) return true;
      return JSON.stringify(t).toLowerCase().includes(q);
    });
    if (countEl) {
      countEl.textContent =
        "Showing " + matched.length + " of " + report.traces.length
        + " traced rows (" + report.total_matching_rows + " total matching)";
    }
    if (!matched.length) {
      listEl.innerHTML =
        '<div class="empty-note">No rows match the current filter.</div>';
      return;
    }
    if (viewMode === "cards") {
      listEl.innerHTML = matched.map((t) => {
        const title = t.heading || (t.aid ? "AID " + t.aid : t.record_id);
        const sub = (t.cid ? "CID " + t.cid + " · " : "")
          + ((t.raw_fields && t.raw_fields.source_name) || "");
        const ruleBadge = t.parser_rule
          ? '<span class="badge accent">' + esc(t.parser_rule) + "</span>" : "";
        const licBadge = '<span class="badge" title="' + esc(t.license) + '">'
          + esc(shortLic(t.license)) + "</span>";
        return (
          '<div class="trace-card">'
          + '<div class="trace-head">'
          + "<div><strong>" + esc(title) + '</strong> <span class="muted">'
          + esc(sub) + "</span></div>"
          + '<div style="display:flex;gap:6px;flex-wrap:wrap">'
          + summarizeResult(t) + ruleBadge + licBadge
          + "</div></div>"
          + renderDetailInner(t)
          + "</div>"
        );
      }).join("");
      return;
    }
    const rowsHtml = matched.map((t, idx) => {
      const texts = extractPubchemTexts(t.raw_fields);
      const assay = splitAssayReadouts(t.raw_fields);
      let excerpt = t.raw_fields.activity_outcome || t.record_id;
      if (texts.length) {
        excerpt = texts[0];
      } else if (assay) {
        const actType = t.transformed_fields && t.transformed_fields.activity_type;
        const hit = assay.summary.find((x) => x[0] === actType) || assay.summary[0];
        const parts = [];
        if (hit) parts.push(hit[0] + ": " + hit[1] + (hit[2] ? " " + hit[2] : ""));
        if (t.raw_fields.activity_outcome) parts.push(t.raw_fields.activity_outcome);
        if (assay.curve.length) parts.push(assay.curve.length + " curve pts");
        excerpt = parts.join(" · ") || excerpt;
      }
      const clipped = excerpt.length > 90 ? excerpt.slice(0, 87) + "..." : excerpt;
      const idLabel = t.cid ? "CID " + t.cid : (t.aid ? "AID " + t.aid : t.record_id);
      const topic = t.heading || (t.aid ? "AID " + t.aid : t.record_set);
      const src = (t.raw_fields && t.raw_fields.source_name) || "-";
      const ruleOrTarget = t.parser_rule
        || (t.transformed_fields && t.transformed_fields.target_accession) || "-";
      const licBadge = '<span class="badge" title="' + esc(t.license) + '">'
        + esc(shortLic(t.license)) + "</span>";
      return (
        '<tr class="jump-row" data-drawer="dr-' + idx + '">'
        + '<td class="mono" style="white-space:nowrap">' + esc(idLabel) + "</td>"
        + "<td><strong>" + esc(topic) + "</strong></td>"
        + "<td>" + esc(src) + "</td>"
        + '<td style="max-width:340px">' + esc(clipped) + "</td>"
        + "<td>" + summarizeResult(t) + "</td>"
        + "<td><code>" + esc(ruleOrTarget) + "</code></td>"
        + "<td>" + licBadge + "</td>"
        + '<td><button class="btn" type="button">Inspect</button></td>'
        + "</tr>"
        + '<tr id="dr-' + idx + '" class="drawer-row" style="display:none">'
        + '<td colspan="8">' + renderDetailInner(t) + "</td></tr>"
      );
    }).join("");
    listEl.innerHTML =
      '<div class="table-wrap"><table><thead><tr>'
      + "<th>ID</th><th>Heading / Assay</th><th>Source</th><th>Raw Excerpt</th>"
      + "<th>Derived Result</th><th>Rule / Target</th><th>License</th><th></th>"
      + "</tr></thead><tbody>" + rowsHtml + "</tbody></table></div>";
    listEl.querySelectorAll("tr[data-drawer]").forEach((row) => {
      row.addEventListener("click", () => {
        const dr = document.getElementById(row.dataset.drawer);
        if (dr) dr.style.display = dr.style.display === "none" ? "table-row" : "none";
      });
    });
  }

  if (btnTable) btnTable.addEventListener("click", () => {
    viewMode = "table";
    btnTable.classList.add("active");
    if (btnCards) btnCards.classList.remove("active");
    renderTraces();
  });
  if (btnCards) btnCards.addEventListener("click", () => {
    viewMode = "cards";
    btnCards.classList.add("active");
    if (btnTable) btnTable.classList.remove("active");
    renderTraces();
  });
  if (searchInput) searchInput.addEventListener("input", renderTraces);
  if (headingSelect) headingSelect.addEventListener("change", renderTraces);
  if (ruleSelect) ruleSelect.addEventListener("change", renderTraces);
  if (licSelect) licSelect.addEventListener("change", renderTraces);

  document.querySelectorAll("[data-jump-heading]").forEach((el) => {
    el.addEventListener("click", () => {
      if (headingSelect) headingSelect.value = el.dataset.jumpHeading || "";
      if (ruleSelect) ruleSelect.value = "";
      activateTab("tab-traces");
      renderTraces();
    });
  });
  document.querySelectorAll("[data-jump-rule]").forEach((el) => {
    el.addEventListener("click", () => {
      if (ruleSelect) ruleSelect.value = el.dataset.jumpRule || "";
      if (headingSelect) headingSelect.value = "";
      activateTab("tab-traces");
      renderTraces();
    });
  });

  const colSearch = document.getElementById("col-search");
  const colHideInt = document.getElementById("col-hide-internal");
  function filterColumns() {
    const q = (colSearch ? colSearch.value : "").trim().toLowerCase();
    const hideInt = colHideInt ? colHideInt.checked : false;
    document.querySelectorAll("tr[data-col-name]").forEach((tr) => {
      const name = tr.dataset.colName || "";
      const isInt = name.startsWith("_");
      const show = (!hideInt || !isInt) && (!q || name.toLowerCase().includes(q));
      tr.style.display = show ? "" : "none";
    });
  }
  if (colSearch) colSearch.addEventListener("input", filterColumns);
  if (colHideInt) colHideInt.addEventListener("change", filterColumns);
  filterColumns();
  renderTraces();
})();
"""


def _esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def _trim(text: str, limit: int = 38) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _verdict_class(verdict: str) -> str:
    if verdict == "ok":
        return "ok"
    if verdict == "blocked":
        return "bad"
    return "warn"


def _rate_tone(rate: float) -> str:
    if rate >= _OK_RATE:
        return "ok"
    if rate >= _WARN_RATE:
        return "warn"
    return "bad"


def _short_license(lic: str) -> str:
    if lic == "LicenseRef-us-government-public-domain":
        return "US Gov Public Domain"
    if lic == "LicenseRef-provsnap-unverified":
        return "Unverified"
    return lic


def _format_bytes(size: int | None) -> str:
    if size is None:
        return "-"
    if size >= _MIB:
        return f"{size / _MIB:.2f} MiB"
    if size >= _KIB:
        return f"{size / _KIB:.1f} KiB"
    return f"{size} B"


def _used_parent_keys(report: InspectReport) -> frozenset[str]:
    return frozenset(
        f"{d.parent_snapshot_id}|{parent_rs}"
        for d in report.deltas
        for parent_rs in d.parent_record_sets
    )


def _svg_columns(
    report: InspectReport,
) -> list[list[tuple[str, str, str, str, str, int, bool]]]:
    """Build SVG layout columns: (key, title, subtitle, fill, stroke, width, muted)."""
    used_parents = _used_parent_keys(report)
    has_deltas = bool(report.deltas)
    columns: list[list[tuple[str, str, str, str, str, int, bool]]] = []
    for node in report.lineage:
        if node.sources and not node.parents:
            columns.append(
                [
                    (
                        f"src:{node.snapshot_id}",
                        f"Upstream: {', '.join(node.sources)}",
                        f"{node.retrieval_count} HTTP retrieval(s)",
                        "#e0f2fe",
                        "#0284c7",
                        220,
                        False,
                    )
                ]
            )
        if node.parents:
            tx_col = [
                (
                    f"tx:{d.child_snapshot_id}|{d.child_record_set}",
                    d.transform_id,
                    f"Transform v{d.transform_version}",
                    "#eff6ff",
                    "#2563eb",
                    _TX_W,
                    False,
                )
                for d in report.deltas
                if d.child_snapshot_id == node.snapshot_id
            ]
            if tx_col:
                columns.append(tx_col)
        rs_col: list[tuple[str, str, str, str, str, int, bool]] = []
        for rs in node.record_sets:
            key = f"{node.snapshot_id}|{rs.name}"
            if node.parents:
                fill, stroke, muted = "#dcfce7", "#16a34a", False
            elif has_deltas and key not in used_parents:
                fill, stroke, muted = "#f8fafc", "#cbd5e1", True
            else:
                fill, stroke, muted = "#f1f5f9", "#475569", False
            rs_col.append(
                (
                    key,
                    rs.name,
                    f"{rs.records} rows · {len(rs.columns)} cols · {rs.tier}",
                    fill,
                    stroke,
                    _BOX_W,
                    muted,
                )
            )
        if rs_col:
            columns.append(rs_col)
    return columns


def _svg_edge(
    src_xy: tuple[int, int, int],
    dst_xy: tuple[int, int, int],
    *,
    muted: bool = False,
) -> str:
    x1 = src_xy[0] + src_xy[2]
    y1 = src_xy[1] + _BOX_H // 2
    x2 = dst_xy[0]
    y2 = dst_xy[1] + _BOX_H // 2
    cx = (x1 + x2) // 2
    stroke = "#cbd5e1" if muted else "#475569"
    dash = ' stroke-dasharray="4 3"' if muted else ""
    return (
        f'<path d="M {x1} {y1} C {cx} {y1}, {cx} {y2}, {x2} {y2}"'
        f' fill="none" stroke="{stroke}" stroke-width="1.6"{dash}'
        ' marker-end="url(#arr)"/>'
    )


def _svg_edges(
    report: InspectReport,
    node_pos: Mapping[str, tuple[int, int, int]],
    used_parents: frozenset[str],
) -> list[str]:
    edges: list[str] = []
    has_deltas = bool(report.deltas)
    for node in report.lineage:
        if node.sources and not node.parents:
            src_xy = node_pos.get(f"src:{node.snapshot_id}")
            if src_xy is not None:
                for rs in node.record_sets:
                    key = f"{node.snapshot_id}|{rs.name}"
                    dst_xy = node_pos.get(key)
                    if dst_xy is not None:
                        edges.append(
                            _svg_edge(
                                src_xy,
                                dst_xy,
                                muted=has_deltas and key not in used_parents,
                            )
                        )
    for d in report.deltas:
        tx_xy = node_pos.get(f"tx:{d.child_snapshot_id}|{d.child_record_set}")
        dst_xy = node_pos.get(f"{d.child_snapshot_id}|{d.child_record_set}")
        if tx_xy is not None and dst_xy is not None:
            for parent_rs in d.parent_record_sets:
                src_xy = node_pos.get(f"{d.parent_snapshot_id}|{parent_rs}")
                if src_xy is not None:
                    edges.append(_svg_edge(src_xy, tx_xy))
            edges.append(_svg_edge(tx_xy, dst_xy))
    return edges


def _lookup_rule_ref(report: InspectReport, rule: str) -> CodeRef | None:
    exact = report.code_refs.get(f"rule:{rule}")
    if exact is not None:
        return exact
    prefix = rule.partition(".")[0]
    return report.code_refs.get(f"rule:{prefix}")


def _code_link_html(ref: CodeRef | None, *, stop_prop: bool = False) -> str:
    if ref is None:
        return '<span class="muted">-</span>'
    on_clk = ' onclick="event.stopPropagation()"' if stop_prop else ""
    label = f"{ref.label} (L{ref.start_line}-L{ref.end_line})"
    return (
        f'<a class="code-link" href="{_esc(ref.url)}"'
        f' target="_blank" rel="noopener noreferrer"{on_clk}>'
        f"{_esc(label)} &#8599;</a>"
    )


def render_svg_flow(report: InspectReport) -> str:
    """Render an offline inline SVG data-flow diagram of lineage and transforms."""
    columns = _svg_columns(report)
    used_parents = _used_parent_keys(report)
    col_widths = [max((item[5] for item in col), default=_BOX_W) for col in columns]
    max_rows = max((len(col) for col in columns), default=1)
    width = 2 * _PAD_X + sum(col_widths) + max(len(columns) - 1, 0) * _COL_GAP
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
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="#475569"/></marker></defs>'
        ),
    ]

    node_pos: dict[str, tuple[int, int, int]] = {}
    x_cursor = _PAD_X
    for col, col_w in zip(columns, col_widths, strict=True):
        col_h = len(col) * _BOX_H + max(len(col) - 1, 0) * _ROW_GAP
        y_start = (height - col_h) // 2
        for r_idx, (key, title, subtitle, fill, stroke, box_w, muted) in enumerate(col):
            y = y_start + r_idx * (_BOX_H + _ROW_GAP)
            node_pos[key] = (x_cursor, y, box_w)
            opacity = ' opacity="0.58"' if muted else ""
            dash = ' stroke-dasharray="5 3"' if muted else ""
            tx_ref = (
                report.code_refs.get(f"tx:{title}") if key.startswith("tx:") else None
            )
            sub_txt = (
                f"{subtitle} · L{tx_ref.start_line}-L{tx_ref.end_line} ↗"
                if tx_ref is not None
                else subtitle
            )
            box_svg = (
                f"<g{opacity}><title>{_esc(title)}</title>"
                f'<rect x="{x_cursor}" y="{y}" width="{box_w}" height="{_BOX_H}"'
                f' rx="9" fill="{fill}" stroke="{stroke}"'
                f' stroke-width="1.5"{dash}/>'
                f'<text x="{x_cursor + 12}" y="{y + 24}" font-size="12"'
                f' font-weight="600" fill="#0f172a">{_esc(_trim(title, 38))}</text>'
                f'<text x="{x_cursor + 12}" y="{y + 44}" font-size="11"'
                f' fill="#475569">{_esc(_trim(sub_txt, 42))}</text></g>'
            )
            if tx_ref is not None:
                box_svg = (
                    f'<a href="{_esc(tx_ref.url)}" target="_blank"'
                    f' rel="noopener noreferrer">{box_svg}</a>'
                )
            svg.append(box_svg)
        x_cursor += col_w + _COL_GAP

    svg.extend(_svg_edges(report, node_pos, used_parents))
    svg.append("</svg>")
    return "\n".join(svg)


def _render_kpi_strip(report: InspectReport) -> str:
    target_node = report.lineage[-1] if report.lineage else None
    target_rs = (
        target_node.record_sets[0] if target_node and target_node.record_sets else None
    )
    rows_val = f"{report.total_matching_rows:,} rows"
    rows_sub = (
        f"<code>{_esc(target_rs.name)}</code> ({len(target_rs.columns)} cols)"
        if target_rs is not None
        else "No record sets"
    )

    if report.parse_audits:
        pa_a = report.parse_audits[0]
        qual_label = "Annotation Parsing"
        qual_val = f"{pa_a.parse_rate * 100:.1f}% parsed"
        qual_sub = (
            f"{pa_a.parsed_rows} parsed · {pa_a.unparsed_rows} unparsed"
            f" · {pa_a.pointer_rows} pointers"
        )
    elif report.bioaffinity_audits:
        ba_a = report.bioaffinity_audits[0]
        qual_label = "Binding-Affinity Coverage"
        qual_val = f"{ba_a.with_p_activity}/{ba_a.total_rows} with pActivity"
        qual_sub = (
            f"median {ba_a.p_activity_median} "
            f"(range {ba_a.p_activity_min}..{ba_a.p_activity_max})"
        )
    else:
        qual_label = "Columns Profiled"
        total_cols = sum(len(v) for v in report.column_profiles.values())
        qual_val = f"{total_cols} columns"
        qual_sub = f"{len(report.column_profiles)} record set(s) inspected"

    lic_counts: dict[str, int] = {}
    if target_node is not None:
        for rs in target_node.record_sets:
            for lic, cnt in rs.licenses:
                lic_counts[lic] = lic_counts.get(lic, 0) + cnt
    lic_sub = (
        " · ".join(
            f"{_esc(_short_license(lic))}: {cnt}"
            for lic, cnt in sorted(lic_counts.items())
        )
        or "No license counts recorded"
    )
    v_cls = _verdict_class(report.verdict)

    return (
        '<div class="kpi-grid">'
        '<div class="kpi">'
        '<div class="kpi-label">Inspected Dataset</div>'
        f'<div class="kpi-value">{rows_val}</div>'
        f'<div class="kpi-sub">{rows_sub}</div>'
        "</div>"
        '<div class="kpi">'
        f'<div class="kpi-label">{_esc(qual_label)}</div>'
        f'<div class="kpi-value">{_esc(qual_val)}</div>'
        f'<div class="kpi-sub">{_esc(qual_sub)}</div>'
        "</div>"
        '<div class="kpi">'
        '<div class="kpi-label">License Verdict</div>'
        f'<div class="kpi-value"><span class="badge {v_cls}">'
        f"{_esc(report.verdict)}</span></div>"
        f'<div class="kpi-sub">{lic_sub}</div>'
        "</div>"
        '<div class="kpi">'
        '<div class="kpi-label">Lineage &amp; Provenance</div>'
        f'<div class="kpi-value">{len(report.lineage)} snapshot(s)</div>'
        f'<div class="kpi-sub">{len(report.deltas)} transformation(s) · '
        f"{len(report.artifacts)} upstream HTTP record(s)</div>"
        "</div>"
        "</div>"
    )


def _render_deltas_html(report: InspectReport) -> str:
    if not report.deltas:
        return (
            '<div class="card"><h2>Transformations</h2>'
            '<p class="muted">Root snapshot (no derivations applied).</p></div>'
        )
    rs_counts: dict[tuple[str, str], int] = {
        (node.snapshot_id, rs.name): rs.records
        for node in report.lineage
        for rs in node.record_sets
    }
    cards: list[str] = []
    for d in report.deltas:
        in_chips = " + ".join(
            f'<span class="pill">{_esc(p)}'
            f" ({rs_counts.get((d.parent_snapshot_id, p), '?')} rows)</span>"
            for p in d.parent_record_sets
        )
        out_label = (
            f"{d.output_rows} rows"
            if len(d.parent_record_sets) > 1
            else f"{d.input_rows} -> {d.output_rows} ({d.row_delta:+d})"
        )
        added_html = (
            "".join(
                f'<span class="pill add">+{_esc(c)}</span>' for c in d.columns_added
            )
            or '<span class="muted">None</span>'
        )
        removed_html = (
            "".join(
                f'<span class="pill rem">-{_esc(c)}</span>' for c in d.columns_removed
            )
            or '<span class="muted">None</span>'
        )
        kept_html = "".join(
            f'<span class="pill">{_esc(c)}</span>' for c in d.columns_kept
        )
        tx_ref = report.code_refs.get(f"tx:{d.transform_id}")
        tx_link = f" {_code_link_html(tx_ref)}" if tx_ref is not None else ""
        cards.append(
            '<div class="card">'
            f"<h2>Transformation: <code>{_esc(d.transform_id)}</code>"
            f' <span class="badge accent">v{d.transform_version}</span>'
            f"{tx_link}</h2>"
            '<div class="delta-flow">'
            f"<strong>Inputs:</strong> {in_chips} "
            "<strong>&rarr;</strong> "
            f'<span class="pill add">{_esc(d.child_record_set)}'
            f" ({out_label})</span>"
            "</div>"
            '<div class="delta-cols">'
            f"<div><h3>Columns Added ({len(d.columns_added)})</h3>"
            f'<div class="pill-list">{added_html}</div></div>'
            f"<div><h3>Columns Removed ({len(d.columns_removed)})</h3>"
            f'<div class="pill-list">{removed_html}</div></div>'
            "</div>"
            f'<details style="margin-top:12px"><summary>'
            f"Columns Kept ({len(d.columns_kept)})</summary>"
            f'<div class="pill-list">{kept_html}</div></details>'
            "</div>"
        )
    return "".join(cards)


def _render_audits_html(report: InspectReport) -> str:
    parts: list[str] = []
    for pa_a in report.parse_audits:
        h_rows = "".join(
            f'<tr class="jump-row" data-jump-heading="{_esc(h.heading)}">'
            f"<td><strong>{_esc(h.heading)}</strong></td>"
            f'<td class="num">{h.total}</td>'
            f'<td class="num">{h.parsed}</td>'
            f'<td class="num">{h.unparsed}</td>'
            f'<td><span class="bar-bg"><span class="bar-fg {_rate_tone(h.parse_rate)}"'
            f' style="width:{h.parse_rate * 100:.1f}%"></span></span>'
            f"{h.parse_rate * 100:.1f}%</td>"
            "</tr>"
            for h in pa_a.by_heading
        )
        r_rows = "".join(
            f'<tr class="jump-row" data-jump-rule="{_esc(rule)}">'
            f"<td><code>{_esc(rule)}</code></td>"
            f'<td class="num">{cnt}</td>'
            "<td>"
            f"{_code_link_html(_lookup_rule_ref(report, rule), stop_prop=True)}"
            "</td></tr>"
            for rule, cnt in pa_a.by_rule
        )
        parts.append(
            f'<div class="card"><h2>Annotation Parsing Audit:'
            f" <code>{_esc(pa_a.record_set)}</code></h2>"
            f'<p class="muted">Parsed <strong>{pa_a.parsed_rows}/{pa_a.total_rows}'
            f"</strong> ({pa_a.parse_rate * 100:.1f}%), unparsed: {pa_a.unparsed_rows},"
            f" pointers: {pa_a.pointer_rows}. Click any heading or rule row to open"
            " matching records.</p>"
            '<div class="split-grid">'
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Heading</th><th class="num">Total</th><th class="num">Parsed</th>'
            '<th class="num">Unparsed</th><th>Hit Rate</th>'
            "</tr></thead><tbody>" + h_rows + "</tbody></table></div>"
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Parser Rule</th><th class="num">Rows</th><th>Source Code</th>'
            "</tr></thead><tbody>" + r_rows + "</tbody></table></div>"
            "</div></div>"
        )
    for ba_a in report.bioaffinity_audits:
        res_rows = "".join(
            f'<tr><td><code>{_esc(res)}</code></td><td class="num">{cnt}</td></tr>'
            for res, cnt in ba_a.by_target_resolution
        )
        type_rows = "".join(
            f'<tr><td><code>{_esc(tp)}</code></td><td class="num">{cnt}</td></tr>'
            for tp, cnt in ba_a.by_activity_type
        )
        src_rows = "".join(
            f'<tr><td><code>{_esc(src)}</code></td><td class="num">{cnt}</td></tr>'
            for src, cnt in ba_a.by_source
        )
        parts.append(
            f'<div class="card"><h2>Binding-Affinity Audit:'
            f" <code>{_esc(ba_a.record_set)}</code></h2>"
            f'<p class="muted">Rows: <strong>{ba_a.total_rows}</strong> · with '
            f"<code>p_activity</code>: <strong>{ba_a.with_p_activity}</strong> "
            f"(min={ba_a.p_activity_min}, median={ba_a.p_activity_median}, "
            f"max={ba_a.p_activity_max}) · PMIDs: {ba_a.with_pmid} · "
            f"PDB IDs: {ba_a.with_pdb_id} · "
            f"ChEMBL duplicates: {ba_a.chembl_duplicates}</p>"
            '<div class="split-grid">'
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Target Resolution</th><th class="num">Rows</th>'
            "</tr></thead><tbody>" + res_rows + "</tbody></table></div>"
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Activity Type</th><th class="num">Rows</th>'
            "</tr></thead><tbody>" + type_rows + "</tbody></table></div>"
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Source</th><th class="num">Rows</th>'
            "</tr></thead><tbody>" + src_rows + "</tbody></table></div>"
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
    if not report.column_profiles:
        return '<div class="card"><p class="muted">No column profiles.</p></div>'
    controls = (
        '<div class="card"><div class="controls" style="margin-bottom:0">'
        '<input id="col-search" type="search" placeholder="Filter column names...">'
        '<label><input id="col-hide-internal" type="checkbox" checked>'
        " Hide internal <code>_*</code> provenance columns</label>"
        "</div></div>"
    )
    parts: list[str] = [controls]
    for rs_name, profiles in sorted(report.column_profiles.items()):
        rows: list[str] = []
        for p in profiles:
            comp = 1.0 - p.null_rate
            chips = (
                "".join(
                    f'<span class="sample-chip">{_esc(s)}</span>'
                    for s in p.sample_values
                )
                or '<span class="muted">all null</span>'
            )
            rows.append(
                f'<tr data-col-name="{_esc(p.name)}">'
                f"<td><code>{_esc(p.name)}</code></td>"
                f'<td class="num">{p.non_null}</td>'
                f'<td class="num">{p.null_count}</td>'
                f'<td><span class="bar-bg"><span class="bar-fg {_rate_tone(comp)}"'
                f' style="width:{comp * 100:.1f}%"></span></span>'
                f"{comp * 100:.1f}%</td>"
                f'<td class="num">{p.distinct_count}</td>'
                f'<td><div class="sample-chips">{chips}</div></td>'
                "</tr>"
            )
        parts.append(
            f'<div class="card"><h2>Columns: <code>{_esc(rs_name)}</code>'
            f' <span class="badge">{len(profiles)} cols</span></h2>'
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Column</th><th class="num">Non-Null</th><th class="num">Null</th>'
            '<th>Completeness</th><th class="num">Distinct</th><th>Sample Values</th>'
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></div>"
        )
    return "".join(parts)


def _artifact_url_html(url: str) -> str:
    is_http = url.startswith(("https://", "http://"))
    redacted_note = (
        ' <span class="badge warn">redacted query</span>' if "=REDACTED" in url else ""
    )
    if is_http:
        return (
            f'<a class="url-link" href="{_esc(url)}"'
            f' target="_blank" rel="noopener noreferrer">'
            f"{_esc(url)} &#8599;</a>{redacted_note}"
        )
    return f"<code>{_esc(url)}</code>{redacted_note}"


def _render_artifacts_html(report: InspectReport) -> str:
    if not report.artifacts:
        return (
            '<div class="card"><p class="muted">No HTTP artifacts recorded.</p></div>'
        )
    rows = "".join(
        "<tr>"
        f'<td class="wrap-url">{_artifact_url_html(a.url)}</td>'
        "<td>"
        '<div class="sha-cell">'
        f'<code class="sha-short" title="{_esc(a.raw_sha256)}">'
        f"{_esc(a.raw_sha256[:20])}...</code>"
        f'<code class="sha-full">{_esc(a.raw_sha256)}</code>'
        f'<button class="btn-xs" type="button" data-copy="{_esc(a.raw_sha256)}">'
        "Copy</button>"
        "</div></td>"
        f'<td class="num"><span class="badge ok">'
        f"{a.status if a.status is not None else '-'}</span></td>"
        f'<td class="num">{_format_bytes(a.size_bytes)}</td>'
        "</tr>"
        for a in report.artifacts
    )
    return (
        '<div id="artifacts-card" class="card"><h2>Upstream HTTP Artifacts'
        f' <span class="badge">{len(report.artifacts)}</span></h2>'
        '<div class="controls" style="margin-bottom:6px">'
        '<span class="muted">Recorded in the verified retrieval manifest. '
        "Click any URL to open upstream or Copy to copy the full SHA-256.</span>"
        '<label style="margin-left:auto"><input id="toggle-full-sha"'
        ' type="checkbox"> Show full SHA-256 digests</label>'
        "</div>"
        '<div class="table-wrap"><table><thead><tr>'
        '<th>URL</th><th>Raw SHA-256</th><th class="num">Status</th>'
        '<th class="num">Size</th>'
        "</tr></thead><tbody>" + rows + "</tbody></table></div></div>"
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
    topics = [
        t.heading if t.heading is not None else f"AID {t.aid}"
        for t in report.traces
        if t.heading is not None or t.aid is not None
    ]
    rules = [t.parser_rule for t in report.traces if t.parser_rule is not None]
    licenses = [t.license_id for t in report.traces if t.license_id]
    v_cls = _verdict_class(report.verdict)
    rule_select_html = (
        '      <select id="trace-rule">'
        f"{_options_html(rules, 'All parser rules')}</select>\n"
        if rules
        else ""
    )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>Provsnap Inspect: {_esc(report.name)}</title>\n"
        f"<style>\n{_STYLE_CSS}</style>\n"
        "</head>\n<body>\n"
        '<header><div class="header-inner">\n'
        f"  <h1>Provsnap Pipeline Inspector: {_esc(report.name)}</h1>\n"
        '  <div class="meta">\n'
        f"    <span>Snapshot: <code>{_esc(report.snapshot_id)}</code> "
        '<button class="btn-xs header-copy" type="button"'
        f' data-copy="{_esc(report.snapshot_id)}">Copy</button></span>\n'
        f'    <span class="badge {v_cls}">verdict: {_esc(report.verdict)}</span>\n'
        "  </div>\n"
        "</div></header>\n"
        "<main>\n"
        f"{_render_kpi_strip(report)}\n"
        '<nav class="tabs" role="tablist">\n'
        '  <button class="active" data-tab="tab-flow">Data Flow &amp; Deltas</button>\n'
        '  <button data-tab="tab-traces">'
        f"Record Explorer ({len(report.traces)})</button>\n"
        '  <button data-tab="tab-audits">Quality Audits</button>\n'
        '  <button data-tab="tab-columns">Column Profiles</button>\n'
        '  <button data-tab="tab-artifacts">'
        f"Upstream Artifacts ({len(report.artifacts)})</button>\n"
        "</nav>\n"
        '<section id="tab-flow" class="panel active">\n'
        '  <div class="card"><h2>Data-Flow Lineage Diagram</h2>'
        f'<div class="svg-wrap">{svg_src}</div>'
        '<div class="legend">'
        '<span><span class="legend-dot" style="background:#e0f2fe;'
        'border-color:#0284c7"></span>Upstream Source</span>'
        '<span><span class="legend-dot" style="background:#f1f5f9;'
        'border-color:#475569"></span>Used Input Table</span>'
        '<span><span class="legend-dot" style="background:#f8fafc;'
        'border-style:dashed"></span>Unused Sibling Table</span>'
        '<span><span class="legend-dot" style="background:#eff6ff;'
        'border-color:#2563eb"></span>Transformation</span>'
        '<span><span class="legend-dot" style="background:#dcfce7;'
        'border-color:#16a34a"></span>Derived Output</span>'
        "</div></div>\n"
        f"  {_render_deltas_html(report)}\n"
        '  <div class="card"><details><summary>Mermaid Flowchart Source</summary>'
        '<div style="margin-top:8px"><button id="copy-mermaid" class="btn"'
        ' type="button">Copy Mermaid</button></div>'
        f'<pre id="mermaid-code">{_esc(mermaid_src)}</pre></details></div>\n'
        "</section>\n"
        '<section id="tab-traces" class="panel">\n'
        '  <div class="card">\n'
        "    <h2>Before-and-After Record Explorer</h2>\n"
        '    <div class="controls">\n'
        '      <input id="trace-search" type="search"'
        ' placeholder="Search CID, AID, heading, source, SMILES, raw text...">\n'
        '      <select id="trace-heading">'
        f"{_options_html(topics, 'All headings / assays')}</select>\n"
        f"{rule_select_html}"
        '      <select id="trace-license">'
        f"{_options_html(licenses, 'All licenses')}</select>\n"
        '      <button id="view-table" class="btn active" type="button">'
        "Table View</button>\n"
        '      <button id="view-cards" class="btn" type="button">'
        "Card View</button>\n"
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
