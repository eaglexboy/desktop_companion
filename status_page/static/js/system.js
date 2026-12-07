// A machine's totals on the Overview, above its process tiles: CPU per core, overall CPU, model,
// temperatures, recent CPU use and memory. Data is `resource_system` of /api/overview.
import { esc, fmtClock } from "./util.js";
import { GIGABYTE, MEGABYTE, percent } from "./units.js";

const RADIUS = 42;
const AROUND = 2 * Math.PI * RADIUS;
const SEGMENT_GAP = 2;
const MAX_NAMED = 16; // beyond this many columns, only every few are numbered
const RECENT_W = 300;
const RECENT_H = 96;

// memory parts: [field, label, color]. Free is the unfilled ring, so it takes the neutral line color.
const MEMORY = [
  ["mem_used_mb", "Used", "var(--s1)"],
  ["mem_zfs_mb", "ZFS cache", "var(--s3)"],
  ["mem_cache_mb", "File cache", "var(--s2)"],
  ["mem_free_mb", "Free", "var(--line)"],
];

const gib = (mb) => `${(mb / (GIGABYTE / MEGABYTE)).toFixed(1)} GiB`;

// A ring of [value, color, title] segments out of `total`, drawn clockwise from the top.
function donut(segments, total, value, label, name) {
  const gap = segments.length > 1 ? SEGMENT_GAP : 0;
  let at = 0;
  const arcs = segments
    .map(([v, color, title]) => {
      const length = (Math.max(0, v) / total) * AROUND;
      const arc = `<circle cx="50" cy="50" r="${RADIUS}" stroke="${color}" stroke-dasharray="${Math.max(0, length - gap)} ${AROUND}" stroke-dashoffset="${-at}" transform="rotate(-90 50 50)"><title>${esc(title)}</title></circle>`;
      at += length;
      return arc;
    })
    .join("");
  const text = value
    ? `<text class="value" x="50" y="${label ? 52 : 57}">${esc(value)}</text><text class="label" x="50" y="66">${esc(label)}</text>`
    : "";
  return `<svg class="donut" viewBox="0 0 100 100" role="img" aria-label="${esc(name)}">${arcs}${text}</svg>`;
}

// One column per item on a 0-100 scale; items are [name, value, title].
function columns(items, kind) {
  const every = Math.ceil(items.length / MAX_NAMED);
  const bars = items
    .map(
      ([, v, title]) =>
        `<span class="col" title="${esc(title)}"><i style="height:${Math.max(0, Math.min(100, v))}%"></i></span>`,
    )
    .join("");
  const names = items
    .map(([n], i) => `<span>${i % every ? "" : esc(n)}</span>`)
    .join("");
  return `<div class="cols ${kind}"><div class="scale"><span>100</span><span>50</span><span>0</span></div><div class="plot">${bars}</div><div class="names">${names}</div></div>`;
}

const card = (title, body, cls = "") =>
  `<div class="sys-card ${cls}"><h4>${esc(title)}</h4>${body}</div>`;
const none = (text) =>
  `<div class="center"><span class="muted">${esc(text)}</span></div>`;

function recentCard(points, now) {
  if (points.length < 2)
    return card("CPU recent usage", none("collecting"), "sys-recent");
  const t0 = points[0][0];
  const span = now - t0 || 1;
  const line = points
    .map(
      ([t, v]) =>
        `${(((t - t0) / span) * RECENT_W).toFixed(1)},${(RECENT_H - (v / 100) * RECENT_H).toFixed(1)}`,
    )
    .join(" ");
  const grid = [0, RECENT_H / 2, RECENT_H]
    .map((y) => `<line x1="0" x2="${RECENT_W}" y1="${y}" y2="${y}"/>`)
    .join("");
  const hours = span / 3_600;
  const peak = percent(Math.max(...points.map((p) => p[1])));
  return card(
    "CPU recent usage",
    `<div class="cols"><div class="scale"><span>100</span><span>50</span><span>0</span></div><svg viewBox="0 0 ${RECENT_W} ${RECENT_H}" preserveAspectRatio="none" role="img" aria-label="CPU use since ${esc(fmtClock(t0, hours))}, peak ${peak}">${grid}<polyline points="${line}"><title>peak ${peak}</title></polyline></svg></div><div class="sys-axis"><span>${esc(fmtClock(t0, hours))}</span><span>peak ${peak}</span><span>${esc(fmtClock(now, hours))}</span></div>`,
    "sys-recent",
  );
}

function memoryCard(s) {
  const total = s.mem_total_mb;
  if (!total) return card("Memory", none("not reported"), "sys-mem");
  const parts = MEMORY.filter(([field]) => s[field] != null);
  const ring = donut(
    parts.map(([field, label, color]) => [
      s[field],
      color,
      `${label}: ${gib(s[field])}`,
    ]),
    total,
    "",
    "",
    "Memory by use",
  );
  const legend = parts
    .map(
      ([field, label, color]) =>
        `<li><span class="sw" style="background:${color}"></span>${esc(label)}: <b>${esc(gib(s[field]))}</b></li>`,
    )
    .join("");
  return card(
    "Memory",
    `<div class="center"><div class="total"><b>${esc(gib(total))}</b><span class="muted">total</span><ul>${legend}</ul></div>${ring}</div>`,
    "sys-mem",
  );
}

/**
 * The panel for one source: `s` its totals (or undefined), `source` its pull status.
 * @returns {string} HTML
 */
export function systemPanel(host, s, now, source) {
  if (!s) {
    // reachable but without totals: its sidecar predates them
    return source && source.ok
      ? `<p class="muted">no system totals from ${esc(host)}: update its resource sidecar</p>`
      : "";
  }
  const cores = s.core_pct || [];
  const temps = s.temps || [];
  const usage =
    s.cpu_pct == null
      ? none("collecting")
      : `<div class="center">${donut(
          [
            [s.cpu_pct, "var(--s1)", `busy: ${percent(s.cpu_pct)}`],
            [100 - s.cpu_pct, "var(--line)", `idle`],
          ],
          100,
          percent(s.cpu_pct),
          "avg usage",
          `CPU ${percent(s.cpu_pct)} busy`,
        )}</div>`;
  const cards = [
    card(
      "CPU usage per core",
      cores.length
        ? columns(
            cores.map((v, i) => [i + 1, v, `core ${i + 1}: ${percent(v)}`]),
            "",
          )
        : none("collecting"),
    ),
    card("CPU usage", usage),
    card(
      "CPU model",
      `<div class="center"><span>${esc(s.cpu_model || "not reported")}${s.cpu_count ? `<br><span class="muted">${s.cpu_count} logical CPUs</span>` : ""}</span></div>`,
    ),
    card(
      "CPU temperature (°C)",
      temps.length
        ? columns(
            temps.map((t) => [
              t.label.replace(/^Core /, ""),
              t.c,
              `${t.label}: ${t.c} °C`,
            ]),
            "temp",
          )
        : none("not reported"),
    ),
    recentCard(s.recent || [], now),
    memoryCard(s), // placed beside the others by .sys-mem on a wide screen
  ];
  return `<div class="sys-grid">${cards.join("")}</div>`;
}
