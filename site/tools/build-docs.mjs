// Builds corelata.tech/docs/ from the operator guide (CRL-203), so the site and the bundle share
// one source: docs/operator-guide.md, which deploy/bundle.sh copies into every release bundle.
//
//   node site/tools/build-docs.mjs     (Node 22; no dependencies)
//
// site/docs.json names each page's guide sections by their heading line, never by line number.
// The output is committed under site/public/docs/ (Vercel has no build step), and site/check.mjs
// builds it again in memory and fails if the committed files differ. The renderer covers the
// Markdown the guide uses and throws on anything else, so a construct it cannot render
// faithfully stops the build instead of reaching the site.
import { mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
export const SITE = join(HERE, "..");
export const REPO_ROOT = join(SITE, "..");
export const MANIFEST = join(SITE, "docs.json");
export const OUT_DIR = join(SITE, "public", "docs");
export const ORIGIN = "https://corelata.tech";
export const REPO_URL = "https://github.com/Bonham-Technologies/corelata";

export class DocsError extends Error {}

const escapeText = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const escapeAttr = (s) => escapeText(s).replace(/"/g, "&quot;");

/** A heading's name: its text without the guide's section number ("3. Install" is "Install"). */
export const headingName = (text) => text.replace(/^\d+\.\s+/, "").trim();

/** The id a heading gets: lowercase words joined by hyphens. */
export function slugify(text) {
  return text
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .toLowerCase()
    .replace(/`/g, "")
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

// Ticket keys (CRL-123) and plan rulings (R-M18-27) are the repository's own bookkeeping; the
// site leaves them out by these rules, applied to prose outside code:
//   "(CRL-1)", "(CRL-1, CRL-2)"      the parenthesis goes, with the space before it;
//   "(text: CRL-1)"                  a pointer to later work: the parenthesis goes too;
//   "(CRL-1, text)", "(CRL-1; text)" the key and its separator go: "(text)";
//   "(text, CRL-1)", "(text; CRL-1)" likewise: "(text)";
//   a sentence that ended before a removed parenthesis keeps one full stop.
// The same rules apply to comments in fenced code. A key anywhere else is an error, so a new
// shape gets a rule instead of reaching the site.
const KEY = String.raw`(?:CRL-\d+|R-M\d+-\d+)`;
const HAS_KEY = new RegExp(KEY);
const ONLY_KEYS = new RegExp(`^${KEY}(?:, ${KEY})*$`);
const POINTER = new RegExp(`: ${KEY}$`);
const LEADING_KEY = new RegExp(`^${KEY}[,;] `);
const TRAILING_KEY = new RegExp(`[,;] ${KEY}$`);
const GONE = "\u0002";

export function stripTicketKeys(text) {
  const marked = text.replace(/( ?)\(([^()]*)\)/g, (whole, space, inner) => {
    if (!HAS_KEY.test(inner)) return whole;
    if (ONLY_KEYS.test(inner) || POINTER.test(inner)) return GONE;
    const rest = inner.replace(LEADING_KEY, "").replace(TRAILING_KEY, "");
    if (HAS_KEY.test(rest)) throw new DocsError(`no rule removes the ticket key in "(${inner})"`);
    return `${space}(${rest})`;
  });
  // A sentence that ended before the parenthesis keeps one full stop: `listed." (R-M18-27).`
  const out = marked.replace(/([.!?]["']?)\u0002\./g, "$1").replace(/\u0002/g, "");
  const left = out.match(new RegExp(`.{0,30}${KEY}.{0,30}`));
  if (left) throw new DocsError(`no rule removes the ticket key in "${left[0]}"`);
  return out;
}

// --- The guide: its headings, outside fenced code ---------------------------------------------

export function parseGuide(markdown) {
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const headings = [];
  let fence = false;
  lines.forEach((line, index) => {
    if (/^\s*```/.test(line)) fence = !fence;
    else if (!fence) {
      const m = line.match(/^(#{1,6}) (.+)$/);
      if (m) {
        const text = m[2].trim();
        const number = text.match(/^(\d+)\.\s/)?.[1];
        headings.push({
          line: line.trim(),
          index,
          level: m[1].length,
          text,
          name: headingName(text),
          number,
        });
      }
    }
  });
  if (fence) throw new DocsError("the guide has an unclosed code fence");
  return { lines, headings };
}

/** The lines under a heading, up to the next heading of its level or higher (or of any level). */
function slice(guide, spec) {
  const { heading, subsections = true } = typeof spec === "string" ? { heading: spec } : spec;
  const found = guide.headings.filter((h) => h.line === heading);
  if (found.length !== 1)
    throw new DocsError(`docs.json: the guide has ${found.length} headings "${heading}", not 1`);
  const h = found[0];
  const next = guide.headings.find(
    (o) => o.index > h.index && (!subsections || o.level <= h.level),
  );
  const end = next ? next.index : guide.lines.length;
  const inside = guide.headings.filter((o) => o.index > h.index && o.index < end);
  return { heading: h, body: guide.lines.slice(h.index + 1, end), inside };
}

// --- Blocks ----------------------------------------------------------------------------------

const BLANK = (line) => line.trim() === "";
const STARTS_BLOCK = /^(```|#{1,6} |\||- |\d+\. )/;

/** Parses lines (already relative to their block's indent) into blocks; throws on the unknown. */
export function parseBlocks(lines, where = "guide") {
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (BLANK(line)) {
      i++;
      continue;
    }
    if (/^\s/.test(line))
      throw new DocsError(`${where}: an indented line the renderer does not read: "${line}"`);
    if (/^(>|\* |\+ |<|!\[|={3,}|-{3,}\s*$|\d+\) |\[[^\]]+\]:)/.test(line))
      throw new DocsError(`${where}: Markdown the renderer does not read: "${line}"`);
    let m;
    if ((m = line.match(/^```(\S*)\s*$/))) {
      const end = lines.findIndex((l, j) => j > i && /^```\s*$/.test(l));
      if (end < 0) throw new DocsError(`${where}: a code fence that is not closed: "${line}"`);
      blocks.push({ type: "code", lang: m[1], text: lines.slice(i + 1, end).join("\n") });
      i = end + 1;
    } else if (/^```/.test(line)) {
      throw new DocsError(`${where}: a code fence the renderer does not read: "${line}"`);
    } else if ((m = line.match(/^(#{1,6}) (.+)$/))) {
      if (/\s#+\s*$/.test(m[2]))
        throw new DocsError(`${where}: a heading with closing hashes: "${line}"`);
      blocks.push({ type: "heading", level: m[1].length, text: m[2].trim() });
      i++;
    } else if (line.startsWith("|")) {
      const rows = [];
      while (i < lines.length && lines[i].startsWith("|")) rows.push(lines[i++]);
      blocks.push(parseTable(rows, where));
    } else if (/^(- |\d+\. )/.test(line)) {
      const list = parseList(lines, i, where);
      blocks.push(list.block);
      i = list.next;
    } else {
      const text = [];
      while (i < lines.length && !BLANK(lines[i])) {
        if (text.length && STARTS_BLOCK.test(lines[i])) break;
        if (text.length && /^\s/.test(lines[i]))
          throw new DocsError(`${where}: an indented line inside a paragraph: "${lines[i]}"`);
        if (text.length && /^(=+|-+)\s*$/.test(lines[i]))
          throw new DocsError(
            `${where}: a heading underline the renderer does not read: "${lines[i]}"`,
          );
        const next = lines[i + 1];
        if (
          /( {2}|\\)$/.test(lines[i]) &&
          next !== undefined &&
          !BLANK(next) &&
          !STARTS_BLOCK.test(next)
        )
          throw new DocsError(
            `${where}: a hard line break the renderer does not read: "${lines[i]}"`,
          );
        text.push(lines[i++].trim());
      }
      blocks.push({ type: "paragraph", text: text.join(" ") });
    }
  }
  return blocks;
}

function parseList(lines, start, where) {
  const ordered = /^\d+\. /.test(lines[start]);
  const marker = ordered ? /^(\d+)\. / : /^- /;
  const items = [];
  let first;
  let i = start;
  while (i < lines.length) {
    const m = lines[i].match(marker);
    if (!m) break;
    if (ordered && first === undefined) first = Number(m[1]);
    const width = m[0].length;
    const content = [lines[i].slice(width)];
    i++;
    while (i < lines.length) {
      const line = lines[i];
      if (BLANK(line)) content.push("");
      else if (line.startsWith(" ".repeat(width))) content.push(line.slice(width));
      else if (/^\s/.test(line))
        throw new DocsError(`${where}: a list line indented less than its item: "${line}"`);
      else if (content.at(-1) !== "" && !STARTS_BLOCK.test(line))
        throw new DocsError(`${where}: a list item continued without its indent: "${line}"`);
      else break;
      i++;
    }
    while (content.length && content.at(-1) === "") content.pop();
    items.push(parseBlocks(content, where));
    // The list goes on while the next line that is not blank starts another item of its kind.
    let j = i;
    while (j < lines.length && BLANK(lines[j])) j++;
    if (j < lines.length && marker.test(lines[j])) i = j;
    else break;
  }
  return { block: { type: "list", ordered, start: first, items }, next: i };
}

/** Splits a table row on the pipes outside code spans. */
function cells(row, where) {
  let body = row.trim();
  if (!body.startsWith("|") || !body.endsWith("|"))
    throw new DocsError(`${where}: a table row that does not start and end with a pipe: "${row}"`);
  body = body.slice(1, -1);
  const out = [];
  let cell = "";
  let code = false;
  for (const ch of body) {
    if (ch === "`") code = !code;
    if (ch === "|" && !code) {
      out.push(cell.trim());
      cell = "";
    } else cell += ch;
  }
  out.push(cell.trim());
  return out;
}

function parseTable(rows, where) {
  if (rows.length < 2 || !cells(rows[1], where).every((c) => /^:?-{3,}:?$/.test(c)))
    throw new DocsError(`${where}: a table without a header separator row: "${rows[0]}"`);
  const head = cells(rows[0], where);
  const body = rows.slice(2).map((r) => cells(r, where));
  for (const r of body)
    if (r.length !== head.length)
      throw new DocsError(`${where}: a table row with ${r.length} cells, not ${head.length}`);
  return { type: "table", head, body };
}

// --- Inline text -----------------------------------------------------------------------------

const REFERENCE =
  /\bsection (?<num>\d+), "(?<named>[^"]+)"|\bsection "(?<sname>[^"]+)"|"(?<quoted>[^"]+)"(?<suffix>,? \(?section \d+\b)?|\bsections \d+ (?:to|and) \d+|\bsection (?<single>\d+)\b/g;

// Inline Markdown that a Markdown reader would render but this one would show literally.
const UNREAD = [
  [/(^|[^\w])_(?=\S)(?:[^_]*\S)?_(?!\w)/, "underscore emphasis"],
  [/~~/, "strikethrough"],
  [/&(?:[a-z][a-z0-9]*|#\d+|#x[0-9a-f]+);/i, "an HTML entity"],
  [/\\[!-/:-@[-`{-~]/, "a backslash escape"],
  [/<!--/, "an HTML comment"],
];

/**
 * Renders a line of prose: code spans, bold, ticket keys left out, and the guide's prose
 * cross-references ("section 5", `section 7, "The PDF"`, "Applying changes") as links to the
 * docs page that holds the section, or as plain text when the site does not publish it.
 */
export function renderInline(raw, ctx = {}) {
  // The renderer's own placeholders are control characters, so the text may hold none.
  if (/[\u0000-\u0008\u000b-\u001f]/.test(raw))
    throw new DocsError(`a control character in "${JSON.stringify(raw)}"`);
  const codes = [];
  let text = raw.replace(/`([^`]+)`/g, (_, code) => {
    codes.push(code);
    return `\u0000${codes.length - 1}\u0000`;
  });
  if (text.includes("`")) throw new DocsError(`an unclosed code span in "${raw}"`);
  if (/\]\(|!\[|\]\[|^\[[ xX]\] /.test(text))
    throw new DocsError(`a link, image or task box the renderer does not read in "${raw}"`);
  for (const [pattern, what] of UNREAD)
    if (pattern.test(text)) throw new DocsError(`${what} the renderer does not read in "${raw}"`);
  text = stripTicketKeys(text);

  const links = [];
  const link = (label, target) => {
    links.push(`<a href="${escapeAttr(target)}">${escapeText(label)}</a>`);
    return `\u0001${links.length - 1}\u0001`;
  };
  const byName = (name) => {
    const target = ctx.names?.get(name);
    if (target === null) throw new DocsError(`"${name}" names two published sections in "${raw}"`);
    return target;
  };
  const byNumber = (number) => ctx.numbers?.get(number);
  // A quoted section name decides on its own; the section number beside it stays text.
  text = text.replace(REFERENCE, (...args) => {
    const whole = args[0];
    const g = args.at(-1);
    if (g.named !== undefined) {
      const target = byName(g.named);
      return target ? `section ${g.num}, "${link(g.named, target)}"` : whole;
    }
    if (g.sname !== undefined) {
      const target = byName(g.sname);
      return target ? `section "${link(g.sname, target)}"` : whole;
    }
    if (g.quoted !== undefined) {
      const target = byName(g.quoted);
      return target ? `"${link(g.quoted, target)}"${g.suffix ?? ""}` : whole;
    }
    if (g.single !== undefined) {
      const target = byNumber(g.single);
      return target ? link(whole, target) : whole;
    }
    return whole; // "sections 7 to 10": a range stays text
  });

  let html = escapeText(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  if (html.includes("*")) throw new DocsError(`emphasis the renderer does not read in "${raw}"`);
  html = html
    .replace(/\u0001(\d+)\u0001/g, (_, n) => links[Number(n)])
    .replace(/\u0000(\d+)\u0000/g, (_, n) => `<code>${escapeText(codes[Number(n)])}</code>`);
  return html;
}

// --- Rendering blocks ------------------------------------------------------------------------

const REGION_NAMES = { sh: "Shell example", yaml: "Configuration example", "": "Example" };

export function renderBlocks(blocks, ctx) {
  return blocks.map((b) => renderBlock(b, ctx)).join("\n");
}

function renderBlock(block, ctx) {
  switch (block.type) {
    case "paragraph":
      return `<p>${renderInline(block.text, ctx)}</p>`;
    case "heading": {
      const level = block.level + ctx.shift;
      if (level < 2 || level > 6)
        throw new DocsError(`a heading at level ${level}: "${block.text}"`);
      const name = headingName(block.text);
      return `<h${level} id="${ctx.id(name)}">${renderInline(name, ctx)}</h${level}>`;
    }
    case "code": {
      const what = REGION_NAMES[block.lang];
      if (!what)
        throw new DocsError(`a code fence in a language the renderer does not name: ${block.lang}`);
      const label = `${what} ${++ctx.regions.code}`;
      const text = block.text.split("\n").map(stripTicketKeys).join("\n");
      return `<div class="code" role="region" aria-label="${label}" tabindex="0"><pre><code>${escapeText(text)}</code></pre></div>`;
    }
    case "table": {
      const label = `Table ${++ctx.regions.table}: ${block.head.join(", ")}`;
      const head = block.head.map((c) => `<th scope="col">${renderInline(c, ctx)}</th>`).join("");
      const rows = block.body
        .map((r) => `<tr>${r.map((c) => `<td>${renderInline(c, ctx)}</td>`).join("")}</tr>`)
        .join("\n");
      return `<div class="table" role="region" aria-label="${escapeAttr(label)}" tabindex="0">\n<table>\n<thead><tr>${head}</tr></thead>\n<tbody>\n${rows}\n</tbody>\n</table>\n</div>`;
    }
    case "list": {
      const tag = block.ordered ? "ol" : "ul";
      const start = block.ordered && block.start !== 1 ? ` start="${block.start}"` : "";
      const items = block.items.map((item) => {
        const tight = item.length === 1 && item[0].type === "paragraph";
        return `<li>${tight ? renderInline(item[0].text, ctx) : `\n${renderBlocks(item, ctx)}\n`}</li>`;
      });
      return `<${tag}${start}>\n${items.join("\n")}\n</${tag}>`;
    }
    default:
      throw new DocsError(`an unknown block ${block.type}`);
  }
}

// --- Pages -----------------------------------------------------------------------------------

const pathOf = (page) => (page.slug ? `/docs/${page.slug}/` : "/docs/");

/** Every page's HTML, keyed by its path under site/public/ ("docs/install/index.html"). */
export function buildDocs({ guide: markdown, manifest }) {
  const guide = parseGuide(markdown);
  const index = { ...manifest.index, slug: "" };
  const pages = [index, ...manifest.pages];
  checkManifest(pages);

  // Where each published heading lands, so prose references can link to it.
  const names = new Map(); // a name two published headings share is ambiguous: null
  const numbers = new Map();
  const published = new Map(); // a published heading's guide line index: where it lands
  const plans = pages.map((page) => {
    const used = new Set(["main", "docs-title", "docs-nav-title"]);
    const id = (name) => {
      const base = slugify(name) || "section";
      let candidate = base;
      for (let n = 2; used.has(candidate); n++) candidate = `${base}-${n}`;
      used.add(candidate);
      return candidate;
    };
    const slices = page.sections.map((spec) => slice(guide, spec));
    const anchors = [];
    for (const s of slices) {
      for (const h of [s.heading, ...s.inside]) {
        const anchor = id(h.name);
        anchors.push(anchor);
        if (published.has(h.index))
          throw new DocsError(`the heading "${h.line}" is published twice`);
        published.set(h.index, `${pathOf(page)}#${anchor}`);
        names.set(h.name, names.has(h.name) ? null : `${pathOf(page)}#${anchor}`);
      }
    }
    return { page, slices, anchors };
  });
  // "section N" links only when all of section N is on the site (its heading and every heading
  // under it), so the link never lands on a page that lacks what the sentence points to. A
  // section published in part ("## 5. Configuration": only the model-server parts) stays text.
  for (const h of guide.headings) {
    if (h.level !== 2 || !h.number || !published.has(h.index)) continue;
    const end = guide.headings.find((o) => o.index > h.index && o.level <= 2)?.index ?? Infinity;
    const inside = guide.headings.filter((o) => o.index > h.index && o.index < end);
    if (inside.every((o) => published.has(o.index))) numbers.set(h.number, published.get(h.index));
  }

  const out = new Map();
  for (const { page, slices, anchors } of plans) {
    const here = pathOf(page);
    const local = (target) => (target.startsWith(here + "#") ? target.slice(here.length) : target);
    let next = 0;
    const ctx = {
      names: new Map([...names].map(([k, v]) => [k, v && local(v)])),
      numbers: new Map([...numbers].map(([k, v]) => [k, local(v)])),
      regions: { code: 0, table: 0 },
      id: () => anchors[next++],
      shift: 0,
    };
    const parts = slices.map((s) => {
      ctx.shift = 2 - s.heading.level;
      const where = `guide "${s.heading.line}"`;
      const heading = renderBlock(
        { type: "heading", level: s.heading.level, text: s.heading.text },
        ctx,
      );
      return `${heading}\n${renderBlocks(parseBlocks(s.body, where), ctx)}`;
    });
    if (next !== anchors.length)
      throw new DocsError(`${here}: headings and anchors went out of step`);
    const html =
      page.slug === "" ? indexPage(page, parts, manifest.pages) : docPage(page, parts, pages);
    if (HAS_KEY.test(html)) throw new DocsError(`${here}: a ticket key reached the page`);
    out.set(page.slug ? `docs/${page.slug}/index.html` : "docs/index.html", html);
  }
  return out;
}

function checkManifest(pages) {
  const seen = { slug: new Set(), title: new Set(), description: new Set() };
  for (const page of pages) {
    for (const key of ["label", "h1", "title", "description"])
      if (typeof page[key] !== "string" || !page[key].trim())
        throw new DocsError(`docs.json: ${pathOf(page)} has no ${key}`);
    if (page.slug !== "" && !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(page.slug ?? ""))
      throw new DocsError(`docs.json: "${page.slug}" is not a slug`);
    if (!Array.isArray(page.sections) || page.sections.length === 0)
      throw new DocsError(`docs.json: ${pathOf(page)} names no guide sections`);
    for (const key of ["slug", "title", "description"]) {
      if (seen[key].has(page[key]))
        throw new DocsError(`docs.json: two pages share the ${key} "${page[key]}"`);
      seen[key].add(page[key]);
    }
  }
}

const NOTE = `<div class="note">
<p>These pages are the user sections of the Corelata operator guide. The whole guide, <code>operator-guide.md</code>, ships in every release bundle, so it is on the host even where this site cannot be reached; a section named here without a link is in it. The guide's source is in the <a href="${REPO_URL}">Corelata repository</a>.</p>
</div>`;

function head(page) {
  const url = ORIGIN + pathOf(page);
  const title = escapeAttr(page.title);
  const description = escapeAttr(page.description);
  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>${escapeText(page.title)}</title>
    <meta name="description" content="${description}" />
    <meta name="theme-color" content="#f3f0e8" media="(prefers-color-scheme: light)" />
    <meta name="theme-color" content="#0f1113" media="(prefers-color-scheme: dark)" />
    <link rel="canonical" href="${url}" />
    <meta property="og:type" content="article" />
    <meta property="og:site_name" content="Corelata" />
    <meta property="og:url" content="${url}" />
    <meta property="og:title" content="${title}" />
    <meta property="og:description" content="${description}" />
    <meta property="og:image" content="${ORIGIN}/og.png" />
    <meta property="og:image:width" content="1200" />
    <meta property="og:image:height" content="630" />
    <meta name="twitter:card" content="summary_large_image" />
    <meta name="twitter:title" content="${title}" />
    <meta name="twitter:description" content="${description}" />
    <meta name="twitter:image" content="${ORIGIN}/og.png" />
    <link rel="icon" href="/favicon.ico" sizes="32x32" />
    <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
    <link rel="apple-touch-icon" href="/apple-touch-icon.png" />
    <link rel="manifest" href="/site.webmanifest" />
    <link rel="stylesheet" href="/assets/site.css" />
  </head>
  <body>
    <a class="skip-link" href="#main">Skip to content</a>
    <header class="site-header">
      <div class="wrap">
        <a class="logo" href="/">
          <img
            class="logo-mark"
            src="/favicon.svg"
            alt=""
            aria-hidden="true"
            width="14"
            height="14"
          />
          <b>CORELATA</b> <span>by Bonham Technologies</span>
        </a>
        <nav class="site-nav" aria-label="Main">
          <ul>
            <li><a href="/#how">How it works</a></li>
            <li><a href="/#demo">Demo</a></li>
            <li><a href="/sample/">Sample report</a></li>
            <li><a href="/#run">Run it</a></li>
            <li><a href="/docs/" aria-current="page">Docs</a></li>
            <li><a href="/#licence">Licence</a></li>
          </ul>
        </nav>
      </div>
    </header>
`;
}

const FOOT = `    <footer class="site-footer">
      <div class="wrap">
        <p>© 2026 <a href="https://bonham.tech/">Bonham Technologies, LLC</a></p>
        <p><a href="/">corelata.tech</a> · <a href="/docs/">Docs</a></p>
        <p class="site-footer-more">
          More from Bonham Technologies: <a href="https://unvarnish.tech/">Unvarnish</a> ·
          <a href="https://coglossa.tech/">Coglossa</a> ·
          <a href="https://escapesuite.tech/">ESCAPE Suite</a> ·
          <a href="https://bonham.tech/">bonham.tech</a>
        </p>
      </div>
    </footer>
  </body>
</html>
`;

function docsNav(current, pages) {
  const items = pages.map((p) => {
    const here = p === current ? ' aria-current="page"' : "";
    return `              <li><a href="${pathOf(p)}"${here}>${escapeText(p.label)}</a></li>`;
  });
  return `<nav class="docs-nav" aria-labelledby="docs-nav-title">
            <p class="label" id="docs-nav-title">Docs</p>
            <ul>
${items.join("\n")}
            </ul>
          </nav>`;
}

function shell(page, pages, article) {
  return `${head(page)}
    <main id="main" class="docs">
      <div class="wrap">
        <div class="docs-grid">
          <article class="doc prose" aria-labelledby="docs-title">
            <p class="eyebrow">${page.slug ? "Docs" : "Corelata"}</p>
            <h1 id="docs-title">${escapeText(page.h1)}</h1>
            <p class="lede">${escapeText(page.description)}</p>
${article}
          </article>
          ${docsNav(page, pages)}
        </div>
      </div>
    </main>
${FOOT}`;
}

function docPage(page, parts, pages) {
  return shell(page, pages, `${parts.join("\n")}\n${NOTE}`);
}

function indexPage(page, parts, docs) {
  const cards = docs
    .map(
      (p) =>
        `<li><a href="${pathOf(p)}">${escapeText(p.h1)}<span>${escapeText(p.description)}</span></a></li>`,
    )
    .join("\n");
  const list = `<h2 id="pages">The pages</h2>\n<ul class="doc-cards">\n${cards}\n</ul>`;
  return shell(page, [page, ...docs], `${parts.join("\n")}\n${list}\n${NOTE}`);
}

// --- Command line ----------------------------------------------------------------------------

export function readInputs() {
  const manifest = JSON.parse(readFileSync(MANIFEST, "utf-8"));
  const guide = readFileSync(join(REPO_ROOT, manifest.guide), "utf-8");
  return { guide, manifest };
}

/** Every file under site/public/docs/, keyed as buildDocs keys them. */
export function committedDocs() {
  const out = new Map();
  const walk = (dir, rel) => {
    let entries = [];
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const e of entries) {
      if (e.isDirectory()) walk(join(dir, e.name), `${rel}/${e.name}`);
      else out.set(`${rel}/${e.name}`, readFileSync(join(dir, e.name), "utf-8"));
    }
  };
  walk(OUT_DIR, "docs");
  return out;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const pages = buildDocs(readInputs());
  rmSync(OUT_DIR, { recursive: true, force: true });
  for (const [path, html] of pages) {
    const file = join(SITE, "public", path);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, html);
  }
  console.log(`build-docs: wrote ${pages.size} pages under site/public/docs/`);
}
