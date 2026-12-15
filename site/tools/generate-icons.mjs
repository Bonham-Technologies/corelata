// Generates every icon of corelata.tech from the one drawing of the mark, site/brand/corelata-mark.svg
// (CRL-249), and records what it wrote in site/brand/icons.json so site/check.mjs can tell when an
// icon is out of date with the source.
//
//   node site/tools/generate-icons.mjs     (Node 22; uses Playwright's Chromium from web/node_modules)
//
// Writes into site/public: favicon.svg (the mark), favicon.ico (16, 32 and 48 px PNG entries),
// apple-touch-icon.png (180 px), icon-192.png, icon-512.png, icon-maskable-512.png (the glyph
// scaled to 80% about the centre, inside the maskable safe zone) and site.webmanifest.
// Dev-only: nothing here runs when the site is served. Set CHROMIUM_PATH to use another Chromium;
// the default is /opt/pw-browsers/chromium when it exists, otherwise Playwright's own browser.
import { createHash } from "node:crypto";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SITE = join(HERE, "..");
const PUBLIC = join(SITE, "public");
const SOURCE = join(SITE, "brand", "corelata-mark.svg");
const RECORD = join(SITE, "brand", "icons.json");

export const THEME_COLOR = "#6b3f86";
// The Daylight page ground (--bg-ground in public/assets/site.css).
export const BACKGROUND_COLOR = "#f3f0e8";

export const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");

/** The mark as served: the source drawing without its comment line. */
export function markSvg(source) {
  return source.replace(/^[ \t]*<!--[\s\S]*?-->[ \t]*\n/m, "");
}

/** The mark with its glyph scaled by `scale` about the centre, on the same full ground. */
function scaledSvg(source, scale) {
  const svg = markSvg(source);
  const glyph = svg.match(/^[ \t]*<path id="glyph"[^>]*\/>\n/m)?.[0];
  if (!glyph) throw new Error('corelata-mark.svg has no <path id="glyph" .../>');
  const wrapped =
    `  <g transform="translate(256 256) scale(${scale}) translate(-256 -256)">\n` +
    `  ${glyph}  </g>\n`;
  return svg.replace(glyph, wrapped);
}

/** An ICO file holding the PNGs as they are (PNG-in-ICO), smallest first. */
export function ico(pngs) {
  const header = Buffer.alloc(6 + 16 * pngs.length);
  header.writeUInt16LE(0, 0); // reserved
  header.writeUInt16LE(1, 2); // type: icon
  header.writeUInt16LE(pngs.length, 4);
  let offset = header.length;
  pngs.forEach(({ size, png }, i) => {
    const at = 6 + 16 * i;
    header.writeUInt8(size >= 256 ? 0 : size, at); // width
    header.writeUInt8(size >= 256 ? 0 : size, at + 1); // height
    header.writeUInt8(0, at + 2); // colours in the palette: none
    header.writeUInt8(0, at + 3); // reserved
    header.writeUInt16LE(1, at + 4); // colour planes
    header.writeUInt16LE(32, at + 6); // bits per pixel
    header.writeUInt32LE(png.length, at + 8);
    header.writeUInt32LE(offset, at + 12);
    offset += png.length;
  });
  return Buffer.concat([header, ...pngs.map(({ png }) => png)]);
}

export function manifest() {
  return (
    JSON.stringify(
      {
        name: "Corelata",
        short_name: "Corelata",
        start_url: "/",
        display: "browser",
        theme_color: THEME_COLOR,
        background_color: BACKGROUND_COLOR,
        icons: [
          { src: "/icon-192.png", sizes: "192x192", type: "image/png", purpose: "any" },
          { src: "/icon-512.png", sizes: "512x512", type: "image/png", purpose: "any" },
          {
            src: "/icon-maskable-512.png",
            sizes: "512x512",
            type: "image/png",
            purpose: "maskable",
          },
        ],
      },
      null,
      2,
    ) + "\n"
  );
}

async function render(browser, svg, size) {
  const page = await browser.newPage({ viewport: { width: size, height: size } });
  const sized = svg.replace(/ width="512" height="512"/, ` width="${size}" height="${size}"`);
  await page.setContent(
    `<!doctype html><html><body style="margin:0;background:${THEME_COLOR}">${sized}</body></html>`,
  );
  const png = await page.screenshot({ clip: { x: 0, y: 0, width: size, height: size } });
  await page.close();
  return png;
}

async function main() {
  const require = createRequire(join(SITE, "..", "web", "package.json"));
  const { chromium } = require("@playwright/test");
  const executablePath =
    process.env.CHROMIUM_PATH ??
    (existsSync("/opt/pw-browsers/chromium") ? "/opt/pw-browsers/chromium" : undefined);

  const sourceBytes = readFileSync(SOURCE);
  const source = sourceBytes.toString("utf-8");
  const mark = markSvg(source);
  const maskable = scaledSvg(source, 0.8);

  const browser = await chromium.launch({ executablePath });
  const outputs = {};
  const write = (name, bytes, sizes) => {
    writeFileSync(join(PUBLIC, name), bytes);
    outputs[name] = { sha256: sha256(bytes), ...(sizes ? { sizes } : {}) };
    console.log(`wrote site/public/${name}${sizes ? ` (${sizes.join(", ")})` : ""}`);
  };
  try {
    write("favicon.svg", Buffer.from(mark));
    const entries = [];
    for (const size of [16, 32, 48]) entries.push({ size, png: await render(browser, mark, size) });
    write(
      "favicon.ico",
      ico(entries),
      entries.map(({ size }) => `${size}x${size}`),
    );
    write("apple-touch-icon.png", await render(browser, mark, 180), ["180x180"]);
    write("icon-192.png", await render(browser, mark, 192), ["192x192"]);
    write("icon-512.png", await render(browser, mark, 512), ["512x512"]);
    write("icon-maskable-512.png", await render(browser, maskable, 512), ["512x512"]);
    write("site.webmanifest", Buffer.from(manifest()));
  } finally {
    await browser.close();
  }
  const record = {
    comment: "Written by site/tools/generate-icons.mjs; site/check.mjs fails when it is stale.",
    source: { path: "brand/corelata-mark.svg", sha256: sha256(sourceBytes) },
    outputs,
  };
  // Arrays of strings on one line, as prettier writes them.
  const json = JSON.stringify(record, null, 2).replace(
    /\[\s*("[^"\]]*"(?:,\s*"[^"\]]*")*)\s*\]/g,
    (_, items) => `[${items.split(/,\s*/).join(", ")}]`,
  );
  writeFileSync(RECORD, json + "\n");
  console.log("wrote site/brand/icons.json");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) await main();
