// Checks the static site in site/public: links and asset references, page metadata, the
// sitemap, the home page's JSON-LD, the docs built from the operator guide, the icons generated
// from the mark, the Vercel config, sizes, and axe (WCAG 2.0 A/AA, 2.1 AA) at 1280 px and 360 px.
// It serves site/public on a free local port with the headers vercel.json sets, so a
// Content-Security-Policy violation or any request that leaves the site fails the check.
//
//   node site/check.mjs            (Node 22; uses Playwright and axe from web/node_modules)
//
// Set CHROMIUM_PATH to use another Chromium; the default is /opt/pw-browsers/chromium when it
// exists, otherwise Playwright's own browser.
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { dirname, extname, join, normalize, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { buildDocs, committedDocs, readInputs } from "./tools/build-docs.mjs";
import { manifest, markSvg, sha256 } from "./tools/generate-icons.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = join(HERE, "public");
const ORIGIN = "https://corelata.tech";
const REPO_URL = "https://github.com/Bonham-Technologies/corelata";
const MAX_BYTES = 6 * 1024 * 1024;
// Product exports copied verbatim from a run: link-checked and audited, but they are not site
// pages, so they carry no description or canonical of their own.
const EXPORTS = new Set(["sample/files/report.html"]);
const WIDTHS = [1280, 360];
const AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"];

const require = createRequire(join(HERE, "..", "web", "package.json"));
const { chromium } = require("@playwright/test");
const { AxeBuilder } = require("@axe-core/playwright");

const failures = [];
const fail = (where, message) => failures.push(`${where}: ${message}`);
const log = (message) => console.log(message);

const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json",
  ".md": "text/markdown; charset=utf-8",
  ".txt": "text/plain; charset=utf-8",
  ".xml": "application/xml",
  ".vtt": "text/vtt; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
  ".webmanifest": "application/manifest+json",
  ".webm": "video/webm",
  ".woff2": "font/woff2",
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
};

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? walk(path) : [path];
  });
}

const files = walk(ROOT).map((path) => relative(ROOT, path).split(sep).join("/"));
const pages = files.filter((file) => file.endsWith(".html"));

/** The file a URL path names, as Vercel would serve it (a directory serves its index.html). */
function fileFor(pathname) {
  let path = decodeURIComponent(pathname).replace(/^\/+/, "");
  if (path === "" || path.endsWith("/")) path += "index.html";
  const full = normalize(join(ROOT, path));
  if (!full.startsWith(ROOT + sep)) return null;
  if (existsSync(full) && statSync(full).isFile()) return full;
  const index = join(full, "index.html");
  return existsSync(index) ? index : null;
}

// vercel.json: the headers it sets, the rules a deploy depends on
const vercel = JSON.parse(readFileSync(join(HERE, "vercel.json"), "utf-8"));
const headerRules = vercel.headers.map((rule) => ({
  pattern: new RegExp(`^${rule.source}$`),
  headers: rule.headers,
}));

// Everything under it is a run's export: not indexed, and not in the sitemap (CRL-198).
const NOINDEX_DIR = "sample/files/";

const isNoindex = (pathname) => /noindex/i.test(headersFor(pathname)["X-Robots-Tag"] ?? "");

function headersFor(pathname) {
  const out = {};
  for (const rule of headerRules) {
    if (rule.pattern.test(pathname)) for (const h of rule.headers) out[h.key] = h.value;
  }
  return out;
}

// Slashless paths (CRL-199): with trailingSlash, Vercel answers a path whose last segment has no
// file extension and no trailing slash with a 308 to the slash form, whether or not a page is
// there, so /sample and /sample/ are never two URLs for one page. Paths with an extension
// (/404.html, /assets/site.css) are served as they are.
const redirectsToSlash = (pathname) =>
  vercel.trailingSlash === true &&
  !pathname.endsWith("/") &&
  !pathname.split("/").pop().includes(".");

// The error page names no URL of its own and is never indexed (CRL-199).
const NOT_FOUND = "404.html";

function checkVercel() {
  const where = "vercel.json";
  if (vercel.trailingSlash !== true)
    fail(where, "trailingSlash is not true, so a slashless path serves a duplicate page");
  // A run's exports, copied verbatim, would compete with the sample page in search (CRL-198).
  for (const file of files.filter((f) => f.startsWith(NOINDEX_DIR))) {
    if (!isNoindex("/" + file)) fail(where, `/${file}: no X-Robots-Tag: noindex`);
  }
  if (vercel.outputDirectory !== "public") fail(where, "outputDirectory is not public");
  if (!/git diff --quiet HEAD\^ HEAD -- \./.test(vercel.ignoreCommand ?? ""))
    fail(where, "ignoreCommand does not skip deploys when site/ is unchanged");
  if (vercel.env || vercel.build?.env) fail(where, "sets environment variables");
  for (const page of pages) {
    const pathname = "/" + page;
    const h = headersFor(pathname);
    const csp = h["Content-Security-Policy"] ?? "";
    if (!/frame-ancestors 'none'/.test(csp)) fail(where, `${pathname}: no frame-ancestors 'none'`);
    if (/'unsafe-inline'|'unsafe-eval'/.test(csp)) fail(where, `${pathname}: unsafe CSP source`);
    if (!EXPORTS.has(page) && !/default-src 'self'/.test(csp))
      fail(where, `${pathname}: CSP default-src is not 'self'`);
    if (!page.startsWith(NOINDEX_DIR) && h["X-Robots-Tag"])
      fail(where, `${pathname}: sends X-Robots-Tag, so it would not be indexed`);
    for (const key of [
      "Strict-Transport-Security",
      "X-Content-Type-Options",
      "Referrer-Policy",
      "Permissions-Policy",
    ]) {
      if (!h[key]) fail(where, `${pathname}: no ${key}`);
    }
  }
}

function checkStatic() {
  const sitemap = readFileSync(join(ROOT, "sitemap.xml"), "utf-8");
  // well formed: one urlset in the sitemaps namespace, each <url> holding exactly one <loc>
  const body = sitemap.replace(/^<\?xml [^>]*\?>\s*/, "").trim();
  const urlset = body.match(
    /^<urlset xmlns="http:\/\/www\.sitemaps\.org\/schemas\/sitemap\/0\.9">([\s\S]*)<\/urlset>$/,
  );
  if (!urlset) fail("sitemap.xml", "is not one <urlset> in the sitemaps 0.9 namespace");
  else if (
    urlset[1]
      .replace(/<url>\s*<loc>(?:[^<&]|&(?:amp|lt|gt|quot|apos);)+<\/loc>\s*<\/url>/g, "")
      .trim()
  )
    fail("sitemap.xml", "holds something other than <url><loc>…</loc></url> entries");
  const locs = [...sitemap.matchAll(/<loc>([^<]+)<\/loc>/g)].map((m) => m[1]);
  if (locs.length === 0) fail("sitemap.xml", "no <loc> entries");
  for (const loc of locs) {
    if (!loc.startsWith(ORIGIN + "/")) fail("sitemap.xml", `${loc} is not on ${ORIGIN}`);
    else if (!fileFor(new URL(loc).pathname)) fail("sitemap.xml", `${loc} has no page`);
    else if (isNoindex(new URL(loc).pathname))
      fail("sitemap.xml", `${loc} is noindex, so it does not belong in the sitemap`);
  }
  // There is no build step to stamp a date, and a hand-kept one goes stale (CRL-198).
  if (/<lastmod>/.test(sitemap))
    fail("sitemap.xml", "has <lastmod>: nothing keeps it current, so leave it out");
  const robots = readFileSync(join(ROOT, "robots.txt"), "utf-8");
  if (!robots.includes(`Sitemap: ${ORIGIN}/sitemap.xml`)) fail("robots.txt", "no Sitemap line");
  if (/^\s*Disallow:\s*\/\s*$/im.test(robots)) fail("robots.txt", "disallows the whole site");
  for (const name of ["404.html", ...ICON_FILES, "og.png"]) {
    if (!files.includes(name)) fail(name, "missing");
  }
  const og = readFileSync(join(ROOT, "og.png"));
  const [w, h] = [og.readUInt32BE(16), og.readUInt32BE(20)];
  if (w !== 1200 || h !== 630) fail("og.png", `is ${w}x${h}, not 1200x630`);
  const total = files.reduce((sum, file) => sum + statSync(join(ROOT, file)).size, 0);
  log(`site/public: ${files.length} files, ${(total / 1024 / 1024).toFixed(2)} MB`);
  if (total > MAX_BYTES) fail("site/public", `is ${total} bytes, over ${MAX_BYTES}`);
}

// The icons (CRL-249): every one is generated from the one drawing of the mark,
// brand/corelata-mark.svg, by tools/generate-icons.mjs, which records the hash of the source and
// of each icon it wrote in brand/icons.json. Every page links them with the same four lines, and
// the header lockup shows the mark beside the name, hidden from assistive technology.
const ICON_FILES = [
  "favicon.svg",
  "favicon.ico",
  "apple-touch-icon.png",
  "icon-192.png",
  "icon-512.png",
  "icon-maskable-512.png",
  "site.webmanifest",
];
const ICON_SIZES = {
  "favicon.ico": ["16x16", "32x32", "48x48"],
  "apple-touch-icon.png": ["180x180"],
  "icon-192.png": ["192x192"],
  "icon-512.png": ["512x512"],
  "icon-maskable-512.png": ["512x512"],
};
const ICON_LINKS = [
  '<link rel="icon" href="/favicon.ico" sizes="32x32" />',
  '<link rel="icon" href="/favicon.svg" type="image/svg+xml" />',
  '<link rel="apple-touch-icon" href="/apple-touch-icon.png" />',
  '<link rel="manifest" href="/site.webmanifest" />',
];
const MARK = "brand/corelata-mark.svg";
const LOGO_TEXT = "CORELATA by Bonham Technologies";

/** A PNG's "WxH" from its IHDR chunk, or null when the bytes are not a PNG. */
function pngSize(bytes) {
  if (bytes.length < 24 || bytes.toString("latin1", 1, 4) !== "PNG") return null;
  if (bytes.toString("latin1", 12, 16) !== "IHDR") return null;
  return `${bytes.readUInt32BE(16)}x${bytes.readUInt32BE(20)}`;
}

/** An ICO's entries as "WxH", each checked against the PNG it holds; null when it is not an ICO. */
function icoSizes(bytes) {
  if (bytes.length < 6 || bytes.readUInt16LE(0) !== 0 || bytes.readUInt16LE(2) !== 1) return null;
  const sizes = [];
  for (let i = 0; i < bytes.readUInt16LE(4); i++) {
    const at = 6 + 16 * i;
    if (bytes.length < at + 16) return null;
    const side = (b) => bytes.readUInt8(b) || 256;
    const stated = `${side(at)}x${side(at + 1)}`;
    const [length, offset] = [bytes.readUInt32LE(at + 8), bytes.readUInt32LE(at + 12)];
    const inner = pngSize(bytes.subarray(offset, offset + length));
    sizes.push(inner === stated ? stated : `${stated} holding ${inner ?? "no PNG"}`);
  }
  return sizes;
}

function checkIcons() {
  const before = failures.length;
  const regen = "run node site/tools/generate-icons.mjs and commit the result";
  let record;
  try {
    record = JSON.parse(readFileSync(join(HERE, "brand", "icons.json"), "utf-8"));
  } catch (error) {
    return fail("brand/icons.json", `cannot be read: ${error.message}: ${regen}`);
  }
  // The source: unchanged since the icons were generated.
  if (record.source?.path !== MARK) fail("brand/icons.json", `does not record ${MARK}`);
  const source = existsSync(join(HERE, MARK)) ? readFileSync(join(HERE, MARK)) : null;
  if (!source) return fail(MARK, "missing");
  if (sha256(source) !== record.source?.sha256)
    fail(MARK, `changed since the icons were generated from it: ${regen}`);

  // Each icon: present, the bytes the generator wrote, and the right size.
  for (const name of ICON_FILES) {
    const where = `public/${name}`;
    const entry = record.outputs?.[name];
    if (!entry) fail("brand/icons.json", `does not record ${name}: ${regen}`);
    if (!files.includes(name)) {
      fail(where, `missing: ${regen}`);
      continue;
    }
    const bytes = readFileSync(join(ROOT, name));
    if (entry && sha256(bytes) !== entry.sha256)
      fail(where, `is not what the generator wrote, so it is out of date with ${MARK}: ${regen}`);
    const want = ICON_SIZES[name];
    if (!want) continue;
    const got = name.endsWith(".ico") ? icoSizes(bytes) : [pngSize(bytes)];
    if (!got || got.join(", ") !== want.join(", "))
      fail(where, `is ${got ? got.join(", ") : "not an icon"}, not ${want.join(", ")}`);
  }
  if (
    files.includes("favicon.svg") &&
    readFileSync(join(ROOT, "favicon.svg"), "utf-8") !== markSvg(source.toString("utf-8"))
  )
    fail("public/favicon.svg", `is not the mark in ${MARK}: ${regen}`);

  // The manifest: what the generator writes, and every icon it lists there at its size.
  if (files.includes("site.webmanifest")) {
    const text = readFileSync(join(ROOT, "site.webmanifest"), "utf-8");
    if (text !== manifest())
      fail("public/site.webmanifest", `is not what the generator writes: ${regen}`);
    let icons = [];
    try {
      icons = JSON.parse(text).icons ?? [];
    } catch (error) {
      fail("public/site.webmanifest", `does not parse: ${error.message}`);
    }
    if (icons.length === 0) fail("public/site.webmanifest", "lists no icons");
    for (const icon of icons) {
      const file = icon.src ? fileFor(new URL(icon.src, ORIGIN + "/").pathname) : null;
      if (!file) {
        fail("public/site.webmanifest", `icon ${icon.src} is missing`);
        continue;
      }
      const size = pngSize(readFileSync(file));
      if (size !== icon.sizes)
        fail(
          "public/site.webmanifest",
          `icon ${icon.src} is ${size ?? "not a PNG"}, not ${icon.sizes}`,
        );
    }
  }

  // Every page: the same four icon links, and the mark in the header lockup.
  for (const page of pages.filter((f) => !EXPORTS.has(f))) {
    const html = readFileSync(join(ROOT, page), "utf-8");
    const links = (
      html.match(/<link\b[^>]*\brel="(?:icon|shortcut icon|apple-touch-icon|manifest)"[^>]*>/g) ??
      []
    ).map((tag) => tag.trim());
    if (links.join("\n") !== ICON_LINKS.join("\n"))
      fail(
        page,
        `icon links are not exactly these, in this order:\n    ${ICON_LINKS.join("\n    ")}`,
      );
    const logo = html.match(/<a class="logo"[^>]*>([\s\S]*?)<\/a>/)?.[1];
    if (logo === undefined) continue;
    const imgs = logo.match(/<img\b[^>]*>/g) ?? [];
    const marks = imgs.filter(
      (img) =>
        /\bclass="logo-mark"/.test(img) &&
        /\baria-hidden="true"/.test(img) &&
        /\balt=""/.test(img) &&
        /\bsrc="\/favicon\.svg"/.test(img),
    );
    if (imgs.length !== 1 || marks.length !== 1)
      fail(
        page,
        'the header lockup has not exactly one <img class="logo-mark" src="/favicon.svg" alt="" aria-hidden="true">',
      );
    const text = logo
      .split(/<[^>]*>/)
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    if (text !== LOGO_TEXT) fail(page, `the header lockup reads "${text}", not "${LOGO_TEXT}"`);
  }
  if (failures.length === before)
    log(`ok   icons: ${ICON_FILES.length} files generated from ${MARK}, linked from every page`);
}

// Search copy (CRL-200, CRL-243): the home page's title and description fit in a result without
// being cut, and the title, description and the text right under the h1 name what buyers search
// for; the sample page's description fits too.
const SEARCH_DESCRIPTION_PAGES = ["index.html", "sample/index.html"];

function checkSearchCopy() {
  const text = (s) =>
    (s ?? "")
      .split(/<[^>]*>/)
      .join("")
      .replace(/&(?:#\d+|#x[0-9a-f]+|[a-z]+);/gi, "x")
      .replace(/\s+/g, " ")
      .trim();
  const descriptionOf = (html) =>
    text(html.match(/<meta\s+name="description"\s+content="([^"]*)"/)?.[1]);
  for (const page of SEARCH_DESCRIPTION_PAGES) {
    const description = descriptionOf(readFileSync(join(ROOT, page), "utf-8"));
    if (description.length < 150 || description.length > 160)
      fail(page, `meta description is ${description.length} characters, not 150 to 160`);
  }
  const where = "index.html";
  const html = readFileSync(join(ROOT, where), "utf-8");
  const title = text(html.match(/<title>([\s\S]*?)<\/title>/)?.[1]);
  const description = descriptionOf(html);
  const underH1 = text(html.match(/<\/h1>\s*<p[^>]*>([\s\S]*?)<\/p>/)?.[1]);
  if (title.length >= 60) fail(where, `title is ${title.length} characters, not under 60`);
  for (const term of ["Corelata", "ICD 203"])
    if (!title.includes(term)) fail(where, `title does not name ${term}`);
  for (const term of ["ICD 203", "air-gapped"])
    if (!description.includes(term)) fail(where, `meta description does not name ${term}`);
  const firstSentence = underH1.split(/(?<=\.)\s/)[0];
  if (!firstSentence.includes("ICD 203"))
    fail(where, "the first sentence under the h1 does not name ICD 203");
}

// The home page's structured data (CRL-98): one JSON-LD block naming the publisher and the product.
// The product node carries what Google's software rich results read (CRL-201): a free offer, the
// engine version, the latest release to download, the Open Graph card as its image and the
// repository as sameAs; the publisher's logo is the parent site's square 192 px icon, not its
// 1200x630 social card.
const ORG_URL = "https://bonham.tech/";
const ORG_LOGO = "https://bonham.tech/icon-192.png";
const APACHE = "https://www.apache.org/licenses/LICENSE-2.0";
const APP_IMAGE = `${ORIGIN}/og.png`;

function checkJsonLd() {
  const where = "index.html JSON-LD";
  const html = readFileSync(join(ROOT, "index.html"), "utf-8");
  // Any <script> whose type is application/ld+json, whatever its other attributes or quoting.
  const blocks = [
    ...html.matchAll(
      /<script\b[^>]*\btype\s*=\s*["']?application\/ld\+json["']?[^>]*>([\s\S]*?)<\/script\s*>/gi,
    ),
  ];
  if (blocks.length !== 1) return fail(where, `${blocks.length} application/ld+json blocks, not 1`);
  let data;
  try {
    data = JSON.parse(blocks[0][1]);
  } catch (error) {
    return fail(where, `does not parse: ${error.message}`);
  }
  if (typeof data !== "object" || data === null) return fail(where, "is not a JSON object");
  if (data["@context"] !== "https://schema.org") fail(where, "@context is not https://schema.org");
  const nodes = Array.isArray(data["@graph"]) ? data["@graph"] : [data];
  const ofType = (type) => nodes.filter((n) => n?.["@type"] === type);
  const isUrl = (value) => typeof value === "string" && /^https:\/\/\S+$/.test(value);
  const filled = (value) => typeof value === "string" && value.trim() !== "";

  const orgs = ofType("Organization");
  if (orgs.length !== 1) return fail(where, `${orgs.length} Organization nodes, not 1`);
  const org = orgs[0];
  if (!filled(org.name)) fail(where, "Organization has no name");
  if (org.url !== ORG_URL) fail(where, `Organization url is ${org.url}, not ${ORG_URL}`);
  if (org.logo !== ORG_LOGO)
    fail(where, `Organization logo is ${org.logo}, not the square ${ORG_LOGO}`);

  const apps = ofType("SoftwareApplication");
  if (apps.length !== 1) return fail(where, `${apps.length} SoftwareApplication nodes, not 1`);
  const app = apps[0];
  for (const key of ["name", "description", "applicationCategory", "operatingSystem"]) {
    if (!filled(app[key])) fail(where, `SoftwareApplication has no ${key}`);
  }
  if (app.url !== ORIGIN + "/")
    fail(where, `SoftwareApplication url is ${app.url}, not ${ORIGIN}/`);
  if (app.license !== APACHE)
    fail(where, `SoftwareApplication license is ${app.license}, not ${APACHE}`);
  const publisher = app.publisher ?? {};
  const named = org["@id"] && publisher["@id"] === org["@id"];
  if (!named && publisher.url !== ORG_URL)
    fail(where, "SoftwareApplication publisher is not the Organization");
  const offers = app.offers === undefined ? [] : [app.offers].flat();
  const free = (o) =>
    o?.["@type"] === "Offer" && String(o.price) === "0" && o.priceCurrency === "USD";
  if (offers.length === 0 || !offers.every(free))
    fail(
      where,
      'SoftwareApplication offers is not an Offer with price "0" and priceCurrency "USD"',
    );
  const version = engineVersion();
  if (version && app.softwareVersion !== version)
    fail(
      where,
      `SoftwareApplication softwareVersion is ${app.softwareVersion}, not the engine's ${version}`,
    );
  if (app.downloadUrl !== RELEASE_URL)
    fail(where, `SoftwareApplication downloadUrl is ${app.downloadUrl}, not ${RELEASE_URL}`);
  if (app.image !== APP_IMAGE)
    fail(where, `SoftwareApplication image is ${app.image}, not ${APP_IMAGE}`);
  else if (!existsSync(join(ROOT, new URL(APP_IMAGE).pathname)))
    fail(where, `SoftwareApplication image ${APP_IMAGE} is not a file under site/public`);
  const sameAs = app.sameAs === undefined ? [] : [app.sameAs].flat();
  if (!sameAs.some((url) => url === REPO_URL))
    fail(where, `SoftwareApplication sameAs does not name ${REPO_URL}`);
  log(`ok   JSON-LD: ${org.name}; ${app.name}`);
}

// The home page's list of source formats matches the formats the engine reads (CRL-190): every
// ingestor that available_ingestors() in engine/corelata/ingest/registry.py returns, named by its
// first extension. A new ingestor needs a word on the site, which is the point.
const INGEST = join(HERE, "..", "engine", "corelata", "ingest");
const FORMAT_NAMES = { ".md": "Markdown" };

function checkFormats() {
  const where = "index.html";
  const registry = readFileSync(join(INGEST, "registry.py"), "utf-8");
  const list = registry.match(
    /def available_ingestors\([\s\S]*?ingestors: list\[Ingestor\] = \[([^\]]*)\]/,
  );
  const classes = [...(list?.[1] ?? "").matchAll(/(\w+Ingestor)\(/g)].map((m) => m[1]);
  if (classes.length === 0) {
    fail("check.mjs", "could not read the ingestor list in engine/corelata/ingest/registry.py");
    return;
  }
  const sources = readdirSync(INGEST)
    .filter((name) => name.endsWith(".py"))
    .map((name) => readFileSync(join(INGEST, name), "utf-8"));
  const formats = [];
  for (const cls of classes) {
    let extension;
    for (const source of sources) {
      const start = source.search(new RegExp(`^class ${cls}\\b`, "m"));
      if (start < 0) continue;
      const rest = source.slice(start);
      const end = rest.slice(1).search(/^class /m);
      const body = end < 0 ? rest : rest.slice(0, end + 1);
      extension = body.match(/^\s+extensions = \(\s*"(\.[a-z0-9]+)"/m)?.[1];
      break;
    }
    if (!extension) fail("check.mjs", `could not read the extensions of ${cls}`);
    else formats.push(FORMAT_NAMES[extension] ?? extension.slice(1).toUpperCase());
  }
  const html = readFileSync(join(ROOT, "index.html"), "utf-8").replace(/\s+/g, " ");
  const shown = html.match(/Sources can be documents \(([^)]*)\)/)?.[1];
  if (!shown) {
    fail(where, 'no "Sources can be documents (…)" list of formats');
    return;
  }
  const named = shown.split(",").map((s) => s.trim());
  if (new Set(named).size !== named.length)
    fail(where, "the list of source formats repeats a format");
  const missing = formats.filter((f) => !named.includes(f));
  const extra = named.filter((f) => !formats.includes(f));
  if (missing.length)
    fail(
      where,
      `the list of source formats misses ${missing.join(", ")}: add them in site/public/index.html`,
    );
  if (extra.length)
    fail(
      where,
      `the list of source formats names ${extra.join(", ")}, which the engine does not read`,
    );
  if (!missing.length && !extra.length) log(`ok   source formats: ${formats.join(", ")}`);
}

// The home page links the public release (CRL-196): its "Run it" section links the repository's
// latest release, and that link's text names the engine version, read from
// engine/corelata/__init__.py as deploy/check-release-tag.sh reads it, so a version bump that
// leaves the site naming the old one fails here.
const RELEASE_URL = `${REPO_URL}/releases/latest`;
const ENGINE_INIT = join(HERE, "..", "engine", "corelata", "__init__.py");

function engineVersion() {
  const version = readFileSync(ENGINE_INIT, "utf-8").match(/^__version__ = "(.*)"$/m)?.[1];
  if (!version)
    fail("check.mjs", 'could not read __version__ = "…" in engine/corelata/__init__.py');
  return version;
}

function checkReleaseLink() {
  const where = "index.html";
  const version = engineVersion();
  if (!version) return;
  const html = readFileSync(join(ROOT, where), "utf-8");
  const links = [...html.matchAll(/<a\b[^>]*\shref="([^"]*)"[^>]*>([\s\S]*?)<\/a>/g)]
    .filter((m) => decode(m[1]).replace(/\/$/, "") === RELEASE_URL)
    .map((m) =>
      decode(m[2].split(/<[^>]*>/).join(""))
        .replace(/\s+/g, " ")
        .trim(),
    );
  if (links.length === 0) {
    fail(where, `no link to ${RELEASE_URL}`);
    return;
  }
  // The version as a whole word: 0.1.9 is not named by 0.1.90, 10.1.9 or 0.1.9-rc1.
  const escaped = version.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const named = new RegExp(`(?<![\\w.-])${escaped}(?![\\w-]|\\.\\w)`);
  const wrong = links.filter((text) => !named.test(text));
  for (const text of wrong)
    fail(where, `the link to ${RELEASE_URL} reads "${text}", which does not name ${version}`);
  if (!wrong.length) log(`ok   release link: names engine version ${version}`);
}

// The docs (CRL-203): built from docs/operator-guide.md by site/tools/build-docs.mjs, each page
// listed in docs.json with its own title, description, trailing-slash canonical and sitemap entry.
const DOCS = JSON.parse(readFileSync(join(HERE, "docs.json"), "utf-8"));
const DOC_PAGES = [{ ...DOCS.index, slug: "" }, ...DOCS.pages];
const docPath = (page) => (page.slug ? `/docs/${page.slug}/` : "/docs/");
const decode = (s) =>
  (s ?? "")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
const headOf = (html) => ({
  title: decode(html.match(/<title>([\s\S]*?)<\/title>/)?.[1]).trim(),
  description: decode(html.match(/<meta\s+name="description"\s+content="([^"]*)"/)?.[1]).trim(),
  canonical: html.match(/<link\s+rel="canonical"\s+href="([^"]*)"/)?.[1] ?? "",
});

function checkDocs() {
  // The committed pages are exactly what the guide and the manifest produce.
  let built;
  try {
    built = buildDocs(readInputs());
  } catch (error) {
    fail("site/tools/build-docs.mjs", error.message);
    built = new Map();
  }
  const committed = committedDocs();
  const rebuild = "run node site/tools/build-docs.mjs and commit the result";
  for (const [path, html] of built) {
    if (!committed.has(path)) fail(`public/${path}`, `missing: ${rebuild}`);
    else if (committed.get(path) !== html)
      fail(
        `public/${path}`,
        `is not what docs/operator-guide.md and docs.json produce: ${rebuild}`,
      );
  }
  for (const path of committed.keys())
    if (built.size && !built.has(path))
      fail(`public/${path}`, `docs.json builds no such page: ${rebuild}`);

  const sitemap = readFileSync(join(ROOT, "sitemap.xml"), "utf-8");
  for (const page of DOC_PAGES) {
    const path = docPath(page);
    const file = fileFor(path);
    if (!file) {
      fail(path, "no page: docs.json lists it");
      continue;
    }
    const { title, description, canonical } = headOf(readFileSync(file, "utf-8"));
    if (title !== page.title) fail(path, `title is "${title}", not docs.json's "${page.title}"`);
    if (title.length >= 60) fail(path, `title is ${title.length} characters, not under 60`);
    if (!title.includes("Corelata")) fail(path, "title does not name Corelata");
    if (description !== page.description) fail(path, "meta description is not docs.json's");
    if (description.length < 150 || description.length > 160)
      fail(path, `meta description is ${description.length} characters, not 150 to 160`);
    if (canonical !== ORIGIN + path)
      fail(path, `canonical is ${canonical || "missing"}, not ${ORIGIN + path}`);
    if (!sitemap.includes(`<loc>${ORIGIN + path}</loc>`))
      fail("sitemap.xml", `no entry for ${ORIGIN + path}`);
  }

  // Every page has its own title and description, and links to the docs from its nav and footer.
  const seen = { title: new Map(), description: new Map() };
  for (const file of pages.filter((f) => !EXPORTS.has(f))) {
    const html = readFileSync(join(ROOT, file), "utf-8");
    const meta = headOf(html);
    for (const key of ["title", "description"]) {
      const other = seen[key].get(meta[key]);
      if (meta[key] && other) fail(file, `same ${key} as ${other}`);
      seen[key].set(meta[key], file);
    }
    const nav = html.match(/<nav class="site-nav"[\s\S]*?<\/nav>/)?.[0] ?? "";
    const footer = html.match(/<footer[\s\S]*?<\/footer>/)?.[0] ?? "";
    if (!nav.includes('href="/docs/"')) fail(file, "the main nav has no link to /docs/");
    if (!footer.includes('href="/docs/"')) fail(file, "the footer has no link to /docs/");
  }
  if (DOC_PAGES.every((page) => fileFor(docPath(page))))
    log(`ok   docs: ${DOC_PAGES.length} pages built from docs/operator-guide.md`);
}

// The other Bonham Technologies sites, in the footer's "More from Bonham Technologies" row (CRL-202).
// The row is a one-off until the design-system footer (CRL-122) replaces it.
const SIBLINGS = [
  "https://unvarnish.tech/",
  "https://coglossa.tech/",
  "https://escapesuite.tech/",
  "https://bonham.tech/",
];
// The site never names or links Utah Neat.
// Run together, or split by spaces, a no-break space (raw or as an entity), %20, "-" or "_";
// not "Utah neatly" or "Utah neatness".
const UTAH_NEAT = /utah(?:[\s_-]|&nbsp;|&#160;|&#x0*a0;|%20)*neat(?!ly|ness)/i;

function checkSiblingLinks() {
  const before = failures.length;
  const hrefs = (html) => [...html.matchAll(/\shref="([^"]*)"/g)].map((m) => m[1]);
  for (const file of pages) {
    const html = readFileSync(join(ROOT, file), "utf-8");
    if (UTAH_NEAT.test(html)) fail(file, "names or links Utah Neat");
    if (EXPORTS.has(file)) continue;
    const footer = html.match(/<footer[\s\S]*?<\/footer>/)?.[0] ?? "";
    const row = footer.match(/<p class="site-footer-more">[\s\S]*?<\/p>/)?.[0];
    if (!row) {
      fail(file, 'the footer has no "More from Bonham Technologies" row');
      continue;
    }
    if (!row.includes("More from Bonham Technologies"))
      fail(file, 'the footer row does not read "More from Bonham Technologies"');
    const got = hrefs(row);
    if (got.join(" ") !== SIBLINGS.join(" "))
      fail(file, `the footer row links ${got.join(", ") || "nothing"}, not ${SIBLINGS.join(", ")}`);
    const offsite = new Set(hrefs(footer).filter((href) => /^https?:/.test(href)));
    if ([...offsite].sort().join(" ") !== [...SIBLINGS].sort().join(" "))
      fail(file, `the footer links ${[...offsite].join(", ")}, not exactly ${SIBLINGS.join(", ")}`);
  }
  // The home page's first mention of Coglossa is a link to it.
  const home = readFileSync(join(ROOT, "index.html"), "utf-8");
  const body = home.slice(home.indexOf("<body"));
  const at = body.indexOf("Coglossa");
  const open = body.lastIndexOf("<a ", at);
  const anchor =
    open > body.lastIndexOf("</a>", at) ? body.slice(open, body.indexOf(">", open)) : "";
  if (at < 0 || !anchor.includes('href="https://coglossa.tech/"'))
    fail("index.html", "the first mention of Coglossa does not link https://coglossa.tech/");
  if (failures.length === before)
    log(`ok   sibling links: ${SIBLINGS.length} in every page's footer, no Utah Neat`);
}

function serve() {
  const server = createServer((request, response) => {
    const { pathname, search } = new URL(request.url, "http://localhost");
    if (redirectsToSlash(pathname)) {
      response.writeHead(308, { Location: pathname + "/" + search, ...headersFor(pathname) });
      response.end();
      return;
    }
    const file = fileFor(pathname);
    const status = file ? 200 : 404;
    const body = readFileSync(file ?? join(ROOT, "404.html"));
    const served = file ? "/" + relative(ROOT, file).split(sep).join("/") : "/404.html";
    response.writeHead(status, {
      "Content-Type": TYPES[extname(file ?? "x.html")] ?? "application/octet-stream",
      ...headersFor(pathname.endsWith("/") ? served : pathname),
    });
    response.end(body);
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server)));
}

/** Every URL a page refers to, from the rendered DOM and its stylesheets. */
async function references(page) {
  return page.evaluate(() => {
    const refs = [];
    const add = (url, what) => url && refs.push({ url, what });
    for (const el of document.querySelectorAll("[href]:not(link[rel=canonical])"))
      add(el.getAttribute("href"), el.tagName);
    for (const el of document.querySelectorAll("[src]")) add(el.getAttribute("src"), el.tagName);
    for (const el of document.querySelectorAll("[poster]"))
      add(el.getAttribute("poster"), "poster");
    for (const el of document.querySelectorAll("[srcset]")) {
      for (const part of el.getAttribute("srcset").split(","))
        add(part.trim().split(/\s+/)[0], "srcset");
    }
    for (const sheet of document.styleSheets) {
      let rules = [];
      try {
        rules = [...sheet.cssRules];
      } catch {
        continue;
      }
      for (const rule of rules) {
        for (const m of rule.cssText.matchAll(/url\("?([^")]+)"?\)/g)) {
          add(new URL(m[1], sheet.href ?? document.baseURI).href, "css");
        }
      }
    }
    return refs;
  });
}

async function checkPage(browser, base, file) {
  const pathname =
    file === "index.html"
      ? "/"
      : file.endsWith("/index.html")
        ? "/" + file.slice(0, -10)
        : "/" + file;
  const isExport = EXPORTS.has(file);
  for (const width of WIDTHS) {
    const where = `${pathname} @${width}px`;
    const context = await browser.newContext({ viewport: { width, height: 900 } });
    const page = await context.newPage();
    const problems = [];
    page.on("console", (message) => {
      if (message.type() === "error" || /Content Security Policy/i.test(message.text()))
        problems.push(`console: ${message.text()}`);
    });
    page.on("pageerror", (error) => problems.push(`page error: ${error.message}`));
    page.on("request", (request) => {
      if (!request.url().startsWith(base) && !request.url().startsWith("data:"))
        problems.push(`request leaves the site: ${request.url()}`);
    });
    page.on("response", (response) => {
      if (response.status() >= 400) problems.push(`HTTP ${response.status()}: ${response.url()}`);
    });
    const response = await page.goto(base + pathname, { waitUntil: "load" });
    if (response.status() !== 200) problems.push(`HTTP ${response.status()}`);
    await page.evaluate(() => document.fonts.ready);
    // lazy images: load every one now, so each is checked too
    await page.evaluate(async () => {
      const imgs = [...document.images];
      for (const img of imgs) img.loading = "eager";
      await Promise.all(imgs.map((img) => img.decode().catch(() => {})));
    });
    await page.waitForLoadState("networkidle");
    const broken = await page.$$eval("img", (imgs) =>
      imgs
        .filter((img) => !(img.complete && img.naturalWidth > 0))
        .map((img) => img.currentSrc || img.src),
    );
    for (const src of broken) problems.push(`image did not load: ${src}`);

    if (width === WIDTHS[0]) {
      // metadata
      const meta = await page.evaluate(() => ({
        lang: document.documentElement.lang,
        title: document.title.trim(),
        description: document.querySelector('meta[name="description"]')?.content?.trim() ?? "",
        canonical: document.querySelector('link[rel="canonical"]')?.href ?? "",
        h1: document.querySelectorAll("h1").length,
        robots: document.querySelector('meta[name="robots"]')?.content ?? "",
        ids: [...document.querySelectorAll("[id]")].map((el) => el.id),
      }));
      if (!meta.lang) problems.push("no lang on <html>");
      if (!meta.title) problems.push("no <title>");
      if (file !== NOT_FOUND && /noindex|none/i.test(meta.robots))
        problems.push(`meta robots is ${meta.robots}`);
      // every page, the verbatim export too, names its own public URL (seo-check SEO-9), except
      // the 404 page: it is served at every unknown path, so it has no URL of its own (CRL-199)
      if (file === NOT_FOUND) {
        if (meta.canonical)
          problems.push(`has a canonical (${meta.canonical}); an error page has none`);
        if (!/noindex/i.test(meta.robots)) problems.push("is not noindex");
      } else if (!meta.canonical.startsWith(ORIGIN + "/"))
        problems.push(`canonical is ${meta.canonical || "missing"}`);
      if (!isExport) {
        if (!meta.description) problems.push("no meta description");
        if (meta.h1 !== 1) problems.push(`${meta.h1} <h1> elements`);
      }
      const seen = new Set();
      for (const id of meta.ids) {
        if (seen.has(id)) problems.push(`duplicate id ${id}`);
        seen.add(id);
      }
      // links and asset references
      for (const { url, what } of await references(page)) {
        if (/^(mailto:|tel:)/.test(url)) continue;
        const target = new URL(url, base + pathname);
        if (target.origin !== new URL(base).origin) {
          if (what !== "A") problems.push(`${what} loads from another origin: ${url}`);
          // The only GitHub links the site may carry are the public repository itself and, on the
          // home page alone, its latest release (CRL-196).
          const github = target.href.replace(/\/$/, "");
          if (
            target.hostname === "github.com" &&
            github !== REPO_URL &&
            !(pathname === "/" && github === RELEASE_URL)
          )
            problems.push(`links to GitHub other than the repository: ${url}`);
          continue;
        }
        if (redirectsToSlash(target.pathname)) {
          problems.push(`${what} ${url} goes through a redirect: link ${target.pathname}/`);
          continue;
        }
        const targetFile = fileFor(target.pathname);
        if (!targetFile) {
          problems.push(`${what} ${url} does not resolve`);
          continue;
        }
        if (target.hash && targetFile.endsWith(".html")) {
          const id = decodeURIComponent(target.hash.slice(1));
          const html = readFileSync(targetFile, "utf-8");
          if (!new RegExp(`id="${id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}"`).test(html))
            problems.push(`${url}: no element with id ${id}`);
        }
      }
    }

    // nothing wider than the viewport
    const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
    if (scrollWidth > width) problems.push(`scrolls sideways: ${scrollWidth}px wide`);

    const axe = await new AxeBuilder({ page }).withTags(AXE_TAGS).analyze();
    for (const v of axe.violations) {
      const targets = v.nodes
        .map((n) => n.target.join(" "))
        .slice(0, 3)
        .join("; ");
      problems.push(`axe ${v.id} (${v.impact}): ${v.help} [${targets}]`);
    }
    log(
      `${problems.length ? "FAIL" : "ok  "} ${where}: axe ${axe.passes.length} rules passed, ${axe.violations.length} violations`,
    );
    for (const p of problems) fail(where, p);
    await context.close();
  }
}

/** One request, redirects not followed: its status, Location and body. */
async function hop(base, path) {
  const response = await fetch(base + path, { redirect: "manual" });
  return {
    status: response.status,
    location: response.headers.get("location"),
    body: await response.text(),
  };
}

// Unknown paths get the branded 404 page; slashless paths take exactly one 308 to the slash form,
// unknown ones too; paths with an extension are never redirected (CRL-199).
async function checkNotFound(browser, base) {
  const before = failures.length;
  const redirect = async (path, to, then) => {
    const first = await hop(base, path);
    if (first.status !== 308 || first.location !== to)
      return fail(path, `HTTP ${first.status} to ${first.location ?? "nowhere"}, not 308 to ${to}`);
    const second = await hop(base, to);
    if (second.status !== then)
      fail(
        path,
        `${to} answers HTTP ${second.status}${second.location ? ` to ${second.location}` : ""}, not ${then}`,
      );
    else if (then === 404 && !/<title>Page not found\b/.test(second.body))
      fail(path, `${to} is not the 404 page`);
  };
  await redirect("/sample", "/sample/", 200);
  await redirect("/sample?from=check", "/sample/?from=check", 200);
  await redirect("/no-such-page", "/no-such-page/", 404);
  for (const path of ["/sample/files/report.html", "/404.html"]) {
    const { status, location } = await hop(base, path);
    if (status !== 200 || location)
      fail(path, `HTTP ${status}${location ? ` to ${location}` : ""}, not 200`);
  }
  const page = await browser.newPage();
  const response = await page.goto(base + "/no-such-page/");
  if (response.status() !== 404) fail("/no-such-page/", `HTTP ${response.status()}, not 404`);
  else if (!(await page.title()).includes("not found"))
    fail("/no-such-page/", "is not the 404 page");
  await page.close();
  if (failures.length === before)
    log(
      "ok   slashless paths 308 once to the slash form; unknown paths get 404.html with status 404",
    );
}

checkFormats();
checkVercel();
checkStatic();
checkIcons();
checkJsonLd();
checkSearchCopy();
checkDocs();
checkSiblingLinks();
checkReleaseLink();
const server = await serve();
const base = `http://127.0.0.1:${server.address().port}`;
log(`serving site/public at ${base}`);
const executablePath =
  process.env.CHROMIUM_PATH ??
  (existsSync("/opt/pw-browsers/chromium") ? "/opt/pw-browsers/chromium" : undefined);
const browser = await chromium.launch({ executablePath });
try {
  for (const file of pages) await checkPage(browser, base, file);
  await checkNotFound(browser, base);
} finally {
  await browser.close();
  server.close();
}

if (failures.length) {
  console.error(`\n${failures.length} problem(s):`);
  for (const f of failures) console.error(`  ${f}`);
  process.exit(1);
}
log(`\nall checks passed: ${pages.length} pages at ${WIDTHS.join(" and ")} px`);
