// @ts-check
// A small Markdown renderer for text the Admin app shows but did not write (a skill's README).
// It is safe by construction: every piece of text is escaped before any markup is added, raw HTML in
// the source is shown as text, images are never loaded (their alt text is shown), and a link is made
// only for http(s) addresses. It covers what READMEs use: headings, paragraphs, bold, italic,
// inline code, fenced code, lists (nested by indent), block quotes, tables, rules and links.
import { esc } from "./util.js";

/** @param {string} url @returns {string} the address if it is safe to link to, else "" */
function safeUrl(url) {
  const u = url.trim().replace(/&amp;/g, "&");
  return /^https?:\/\/[^\s<>"']+$/i.test(u) ? esc(u) : "";
}

/**
 * Inline markup of one already-trimmed line of source.
 * @param {string} source
 */
export function inline(source) {
  /** @type {Array<string>} */
  const held = [];
  /** @param {string} html */
  const hold = (html) => `\u0000${held.push(html) - 1}\u0000`;
  let t = source.replace(/`+([^`]+?)`+/g, (_, code) =>
    hold(`<code>${esc(code)}</code>`),
  );
  t = esc(t);
  // images: never loaded, the alt text stands in
  t = t.replace(/!\[([^\]]*)\]\([^)]*\)/g, (_, alt) => (alt ? `[${alt}]` : ""));
  t = t.replace(
    /\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^)]*&quot;)?\)/g,
    (m, text, url) => {
      const safe = safeUrl(url);
      return safe
        ? hold(
            `<a href="${safe}" target="_blank" rel="noopener noreferrer">${text}</a>`,
          )
        : text;
    },
  );
  t = t.replace(/&lt;(https?:\/\/[^\s&]+)&gt;/g, (m, url) => {
    const safe = safeUrl(url);
    return safe
      ? hold(
          `<a href="${safe}" target="_blank" rel="noopener noreferrer">${safe}</a>`,
        )
      : m;
  });
  t = t.replace(/\*\*(.+?)\*\*|__(.+?)__/g, (_, a, b) => `<b>${a ?? b}</b>`);
  t = t.replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=$|[\s).,;:!?])/g, "$1<i>$2</i>");
  t = t.replace(/(^|[\s(])_([^_\s][^_]*?)_(?=$|[\s).,;:!?])/g, "$1<i>$2</i>");
  t = t.replace(/~~(.+?)~~/g, "<s>$1</s>");
  // eslint-disable-next-line no-control-regex
  return t.replace(/\u0000(\d+)\u0000/g, (_, i) => held[Number(i)] ?? "");
}

/** @param {string} line @returns {Array<string>} the cells of a table row */
const cells = (line) =>
  line
    .trim()
    .replace(/^\||\|$/g, "")
    .split("|")
    .map((c) => c.trim());

const LIST = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;

/**
 * Markdown to HTML.
 * @param {string} text
 * @returns {string}
 */
export function renderMarkdown(text) {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  /** @type {Array<string>} */
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const fence = line.match(/^\s*(```+|~~~+)\s*([\w+-]*)/);
    if (fence) {
      const mark = fence[1] ?? "```";
      /** @type {Array<string>} */
      const code = [];
      i++;
      while (i < lines.length && !(lines[i] ?? "").trim().startsWith(mark))
        code.push(lines[i++] ?? "");
      i++;
      out.push(
        `<pre class="md-code"><code>${esc(code.join("\n"))}</code></pre>`,
      );
      continue;
    }
    if (!line.trim()) {
      i++;
      continue;
    }
    const head = line.match(/^(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (head) {
      const level = Math.min((head[1] ?? "#").length + 2, 6); // keep them below the window's title
      out.push(`<h${level}>${inline(head[2] ?? "")}</h${level}>`);
      i++;
      continue;
    }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      out.push("<hr>");
      i++;
      continue;
    }
    if (/^\s*>/.test(line)) {
      /** @type {Array<string>} */
      const quoted = [];
      while (i < lines.length && /^\s*>/.test(lines[i] ?? ""))
        quoted.push((lines[i++] ?? "").replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${renderMarkdown(quoted.join("\n"))}</blockquote>`);
      continue;
    }
    if (
      line.includes("|") &&
      /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(
        lines[i + 1] ?? "",
      )
    ) {
      const header = cells(line);
      i += 2;
      /** @type {Array<Array<string>>} */
      const rows = [];
      while (
        i < lines.length &&
        (lines[i] ?? "").includes("|") &&
        (lines[i] ?? "").trim()
      )
        rows.push(cells(lines[i++] ?? ""));
      out.push(
        `<table class="t"><tr>${header.map((c) => `<th>${inline(c)}</th>`).join("")}</tr>${rows
          .map(
            (r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`,
          )
          .join("")}</table>`,
      );
      continue;
    }
    if (LIST.test(line)) {
      /** @type {Array<string>} */
      const html = [];
      /** @type {Array<{ tag: string, indent: number }>} */
      const stack = [];
      while (i < lines.length) {
        const m = (lines[i] ?? "").match(LIST);
        if (!m) break;
        const indent = (m[1] ?? "").replace(/\t/g, "    ").length;
        const tag = /\d/.test(m[2] ?? "") ? "ol" : "ul";
        while (
          stack.length &&
          indent < (stack[stack.length - 1]?.indent ?? 0)
        ) {
          html.push(`</li></${stack.pop()?.tag}>`);
        }
        const top = stack[stack.length - 1];
        if (!top || indent > top.indent) {
          html.push(`<${tag}><li>`);
          stack.push({ tag, indent });
        } else html.push("</li><li>");
        html.push(inline(m[3] ?? ""));
        i++;
        // a wrapped continuation line belongs to the item
        while (
          i < lines.length &&
          (lines[i] ?? "").trim() &&
          /^\s+\S/.test(lines[i] ?? "") &&
          !LIST.test(lines[i] ?? "")
        )
          html.push(" " + inline((lines[i++] ?? "").trim()));
      }
      while (stack.length) html.push(`</li></${stack.pop()?.tag}>`);
      out.push(html.join(""));
      continue;
    }
    /** @type {Array<string>} */
    const para = [];
    while (
      i < lines.length &&
      (lines[i] ?? "").trim() &&
      !/^\s*(```|~~~|#{1,6}\s|>)/.test(lines[i] ?? "") &&
      !LIST.test(lines[i] ?? "")
    )
      para.push((lines[i++] ?? "").trim());
    out.push(`<p>${inline(para.join(" "))}</p>`);
  }
  return out.join("\n");
}
