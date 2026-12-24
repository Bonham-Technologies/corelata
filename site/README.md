# corelata.tech

The public site for Corelata (CRL-81): one static page with a writeup and a recorded walkthrough,
a sample report page, the docs under `/docs/` (CRL-203, below), and a 404 page. Plain HTML and CSS on the Bonham Technologies design system (below), with no
build step, no script and no third-party requests at run time. The fonts (Archivo and IBM Plex
Mono, latin subsets) are self-hosted under the SIL Open Font License; their licences are next to
them in `public/assets/fonts/`.

| Path                           | What it is                                                                                                                                 |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `public/`                      | everything Vercel serves: `index.html`, `sample/index.html`, `404.html`, `robots.txt`, `sitemap.xml`, the icon set and `og.png` (1200x630) |
| `public/assets/site.css`       | the one stylesheet                                                                                                                         |
| `public/assets/walkthrough/`   | the screenshots (WebP at 1280 and 720 px), `walkthrough.webm`, its poster and captions (`walkthrough.vtt`)                                 |
| `public/sample/files/`         | a run's exports, copied verbatim: `report.html`, `report.md`, `report.docx`, `trace.json`                                                  |
| `public/docs/`                 | the docs pages, generated from `docs/operator-guide.md` by `tools/build-docs.mjs` and committed: never edit them by hand                   |
| `docs.json`                    | the docs manifest: each page's slug, nav label, `<h1>`, title, meta description and the guide sections it holds                            |
| `vercel.json`                  | the Vercel project config: headers, CSP, `trailingSlash`, `ignoreCommand`                                                                  |
| `check.mjs`                    | the site check (below)                                                                                                                     |
| `tools/record-walkthrough.mjs` | records the walkthrough against a local dev stack                                                                                          |
| `tools/og.html`                | the Open Graph card that `public/og.png` is rendered from                                                                                  |
| `release-formats.json`         | the source formats of the release "Run it" links to, written by `tools/release-formats.mjs` (below)                                        |
| `tools/build-docs.mjs`         | builds `public/docs/` from the operator guide; `tools/build-docs.test.mjs` is its fixture tests                                            |
| `brand/corelata-mark.svg`      | the mark: the one drawing every icon is generated from (not served)                                                                        |
| `brand/icons.json`             | what `tools/generate-icons.mjs` wrote: the hash of the mark and of each icon, with its sizes                                               |
| `tools/generate-icons.mjs`     | generates the icons and `site.webmanifest` from the mark (below)                                                                           |

Every change under `site/` is merged by the owner (`ap-owner-merge`), and `.github/CODEOWNERS`
names the owner for `site/`.

The repository went public on 2026-11-18 (CRL-80). The Licence section links it, and the only
GitHub links the check allows are the repository (`REPO_URL` in `check.mjs`) and, on the home page
only, its latest release (`RELEASE_URL`, CRL-196), which the "Run it" section links; the check holds
that link's text, and the structured data's `softwareVersion` (CRL-201), to the engine version in
`engine/corelata/__init__.py`.

## Design

The site is built on the Bonham Technologies design system (the parent brand at bonham.tech): warm
paper and ink tokens with a Daylight (default) and a Night theme that follows the reader's system,
Archivo for text, IBM Plex Mono for technical content only (step numbers, figures, code), square
corners, hairlines, no shadows or gradients. Safety orange (`--signal-fill`) is the action colour:
one primary button per view, and nothing else is orange.

Corelata's own identity inside that system (owner, 2026-11-17):

- **Accent: plum** (`--product-accent`, `#6b3f86` Daylight, `#c9a3e6` Night). Its Daylight value is the
  mark's ground; it colours eyebrows, link underlines and the threads. It never styles a button.
- **Motif: source threads.** Several sources tied by thin lines to the one statement they support:
  the drawing in the hero (`.threads`, an inline SVG coloured from `site.css`, because the CSP
  allows no inline style), the rule under the headline's key word, and the short rule before each
  point.
- **Mark:** the source threads as a glyph, white on a plum tile (CRL-249). The one drawing is
  `brand/corelata-mark.svg`; the tile keeps its plum ground in both themes, with a 1 px Night
  accent outline on the dark ground.
- **Lockup:** the mark at 14 px (the name's cap height is 12 px), `CORELATA`, "by Bonham
  Technologies". The mark is `aria-hidden`, so the link's accessible name is the text alone.
- The parent's terrain imagery (mountains, ridgeline, contours) and forest green stay on
  bonham.tech and are not used here.

`og.png` is `tools/og.html` rendered in Chromium at 1200 × 630.

### Icons

Every icon comes from the mark, `brand/corelata-mark.svg`, and nothing is drawn twice. To change
one, edit the mark, then run

    node site/tools/generate-icons.mjs   # Node 22; Playwright's Chromium from web/node_modules

and commit the result. It renders the mark in Chromium and writes into `public/`: `favicon.svg`
(the mark), `favicon.ico` (16, 32 and 48 px PNG entries), `apple-touch-icon.png` (180 px, opaque),
`icon-192.png`, `icon-512.png`, `icon-maskable-512.png` (the glyph at 80% about the centre, inside
the maskable safe zone, on the full plum ground) and `site.webmanifest` (theme colour plum, the
Daylight ground as background), and records every hash in `brand/icons.json`. The output is the
same bytes on every run with the same Chromium. Every page carries the same four lines in its
`<head>`, which the check compares byte for byte:

    <link rel="icon" href="/favicon.ico" sizes="32x32" />
    <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
    <link rel="apple-touch-icon" href="/apple-touch-icon.png" />
    <link rel="manifest" href="/site.webmanifest" />

## Docs

`/docs/` publishes the user sections of the operator guide, `docs/operator-guide.md`, so there is
one source: `deploy/bundle.sh` copies the same file into every release bundle, and an air-gapped
host that cannot reach the site still has it. To change a docs page, edit the guide (or
`docs.json`), then run

    node site/tools/build-docs.mjs      # Node 22, no dependencies; rewrites public/docs/

and commit the result with the change. Vercel has no build step, so the generated HTML is
committed, and `check.mjs` builds it again in memory and fails when the committed pages differ.

- **The manifest.** `docs.json` names each page's guide sections by their heading line, exactly as
  the guide writes it (`"## 2. Requirements"`, `"### Model servers"`), never by line number. A
  section takes everything under its heading up to the next heading of its level or higher;
  `{"heading": "## 3. Install", "subsections": false}` stops at the next heading of any level. A
  heading the guide lacks or has twice, or a section two pages publish, stops the build. Each
  page's top heading becomes an `<h2>` (the guide's section number is dropped) and the headings
  under it shift with it. Each page has a title under 60 characters that names Corelata and a
  meta description of 150 to 160 characters, both its own.
- **What is published.** Requirements, install, the air gap, backups, restore and upgrades, model
  servers and roles, the demo and a first report, source formats, standards packs,
  troubleshooting, and the guide's "Common questions". Settings for the hosted demo, the reverse
  proxy and Content-Security-Policy internals, "What is inside" and anything else
  operator-internal stay in the guide only. Every page ends with a note that the whole guide
  ships in every bundle and links the repository (`REPO_URL`).
- **Cross-references.** The guide refers to sections in prose. A quoted heading name
  (`"Applying changes"`, `section 5, "Scanned PDFs"`) links to the page that publishes that
  heading, and `section N` to the page holding `## N.` when the site publishes all of section N
  (every heading under it too); a reference to a section the site does not publish or publishes
  only in part (section 5), a range (`sections 7 to 10`) and anything inside code stay plain
  text. Repository paths stay code, never links.
- **Ticket keys.** `CRL-123` and `R-M18-27` are left out of the published text by declared rules
  (`stripTicketKeys`): a parenthesis holding only keys, or a pointer such as `(more: CRL-1)`,
  goes with the space before it; a key with its separator at either end of a parenthesis goes
  and the rest stays; one full stop survives where a sentence ended before the parenthesis. A key
  in any other shape stops the build.
- **The renderer** reads what the guide uses: headings, paragraphs, bold run-ins, code spans,
  fenced code (no language, `sh`, `yaml`), bullet and ordered lists with nested lists, indented
  fences and continuation paragraphs, and pipe tables; it escapes everything else literally
  (`<version>`, `<think>`, `{{ }}`). Anything else (a link, emphasis, a blockquote, raw HTML, an
  indented code block, a list line without its indent, an entity, a backslash escape, a hard
  line break, a setext or closed heading) stops the build with the line, rather than reaching
  the site rendered wrongly. Code and tables sit in a labelled, focusable region
  that scrolls sideways (`.code`, `.table`), so a long line never widens the page at 360 px.
- **Design.** The pages use the site's own header, footer and tokens: the article with the list
  of docs pages beside it (below it under 960 px), hairline rules above each section, plum for
  links and eyebrows, and no script or inline style, so the CSP is unchanged.

## Check

    make site-check        # or: node site/check.mjs

Node 22, with Playwright and axe from `web/node_modules` (`cd web && pnpm install` first); no other
dependency. `make site-check` first runs the docs generator's fixture tests
and the release formats' tests (`node --test site/tools/*.test.mjs`). It serves `public/` on a free local port with the headers `vercel.json` sets and fails
on any of these:

- an internal link, fragment, image, `srcset` candidate, poster, track, video, stylesheet or font
  reference that does not resolve;
- a page without `lang`, `<title>`, a meta description, a canonical URL on https://corelata.tech/
  or exactly one `<h1>` (the verbatim export `sample/files/report.html` needs only `lang`, a
  title and a canonical tag, the one line added to the copy); `404.html` instead must have no
  canonical and keep `noindex`, because it answers every unknown path and has no URL of its own;
- an internal link to an extensionless path without its trailing slash (it would go through the
  redirect below), or a local server that does not answer `/sample` with exactly one 308 to
  `/sample/` (query string kept), `/no-such-page` with one 308 and then the 404 page, and
  `/sample/files/report.html` and `/404.html` with no redirect;
- a home page whose search copy would be cut or miss what buyers search for: a `<title>` of 60
  characters or more, or without "Corelata" and "ICD 203"; a meta description outside 150 to 160
  characters, or without "ICD 203" and "air-gapped"; or a first sentence under the `<h1>` without
  "ICD 203";
- a sample page (`sample/index.html`) whose meta description is outside 150 to 160 characters;
- a request that leaves the site, a Content-Security-Policy violation, a console error or an
  HTTP error;
- an axe violation (`wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa`) or sideways scrolling, on every
  page at 1280 px and at 360 px;
- a home page whose list of source formats ("Sources can be documents (...)") is not the set that
  `release-formats.json` records for the release "Run it" links to (the message names the format),
  or a `release-formats.json` that is missing, malformed or for another version than "Run it" names;
- a home page without exactly one `application/ld+json` block that parses and holds an
  `Organization` (name, `url` https://bonham.tech/, an https `logo`) and a `SoftwareApplication`
  (name, `url` https://corelata.tech/, description, category, operating system, the Apache-2.0
  `license` URL and the Organization as `publisher`; an `offers`, if present, needs a price and a
  currency);
- anything that keeps the site out of search results: an `X-Robots-Tag` header in `vercel.json`
  on any path outside `sample/files/`, a `robots.txt` that disallows `/`, or a `noindex` meta tag
  on any page but `404.html`;
- a file under `sample/files/` (a run's exports, copied verbatim) that `vercel.json` does not
  send with `X-Robots-Tag: noindex`, so the exports never compete with the sample page in search;
- docs pages that are not what `docs/operator-guide.md` and `docs.json` produce (run
  `node site/tools/build-docs.mjs`), a file under `public/docs/` the manifest does not build, or a
  page `docs.json` lists without its file; a docs page whose title is not the manifest's, is 60
  characters or more or does not name Corelata, whose meta description is not the manifest's or
  is outside 150 to 160 characters, whose canonical is not its own URL with the trailing slash,
  or that the sitemap does not list;
- two pages with the same title or the same meta description, or a page whose main nav or
  footer does not link to `/docs/`;
- a page whose footer has no "More from Bonham Technologies" row linking exactly
  https://unvarnish.tech/, https://coglossa.tech/, https://escapesuite.tech/ and
  https://bonham.tech/ in that order (`SIBLINGS`; the footer links no other off-site address), a
  home page whose first "Coglossa" is not a link to https://coglossa.tech/, or any page, the
  verbatim export included, that names or links Utah Neat;
- a sitemap that is not one `<urlset>` of `<url><loc>` entries, an entry without a page or for a
  `noindex` path, or a `<lastmod>` (there is no build step to keep one current);
- an icon out of date with the mark (the mark's or an icon's hash differs from
  `brand/icons.json`), an icon missing or the wrong size (the PNGs' own sizes, the ICO's 16, 32
  and 48 px entries, every icon `site.webmanifest` lists), a page without exactly the four icon
  links, or a header lockup without exactly one `aria-hidden` mark or whose text is not
  "CORELATA by Bonham Technologies";
- `robots.txt` without the sitemap, an `og.png` that is not 1200x630, `public/` over 6 MB, or a
  `vercel.json` without the security headers, a `frame-ancestors 'none'` CSP on every page,
  `trailingSlash: true` or the `ignoreCommand`.

It uses `/opt/pw-browsers/chromium` when it exists (cloud sessions), otherwise `CHROMIUM_PATH` or
Playwright's own browser. CI runs it as the `site` job on every pull request and every push to
`main`, and `ci-status` requires it.

### Source formats and releases

`main` reads a new format before a release does, so the home page names only what the linked release
reads (CRL-288). `release-formats.json` records that release's version and accepted extensions, each
format under the name the page uses: its first extension in capitals, or Markdown.

- A pull request that adds a format to the engine leaves the page and the record alone. The check
  logs the format as one for the next release.
- The release pull request, after its version bump, runs `node site/tools/release-formats.mjs` and
  adds the new names to the page; until it does, the check fails. If a merge from `main` then brings
  in another format, run it again with `--replace`. The record is right because the release's tag
  goes on that pull request's merge commit: a format merged between the two needs a new record.
  The tool asks GitHub for the version's tag and refuses to record a checkout as a version that is
  already released, `--replace` included.
- `node site/tools/release-formats.mjs v0.1.10` records a published release from its tag (fetch the
  tag first), which is also how to check the committed file: it should then show no diff.

## Deploy

The Vercel project's root directory is `site/`. There is no build: `vercel.json` sets an empty
build and install command and serves `public/`. `ignoreCommand` is
`git diff --quiet HEAD^ HEAD -- .`, run in `site/`, so a push to `main` that does not change
`site/` skips the deploy (exit 0 skips, exit 1 builds; a first deploy with no parent commit
builds). The project needs no environment variables and no secrets.

`trailingSlash: true` (CRL-199) answers every path whose last segment has no file extension and
no trailing slash (`/sample`, `/docs/install`, an unknown `/x`) with a 308 to the slash form, so
each page has one URL: the one its canonical and the sitemap name. Paths with an extension
(`/404.html`, `/assets/site.css`, the exports) are served as they are. The check's local server
applies the same rule before it looks for a file.

Headers on every response: HSTS (two years, subdomains), `nosniff`, a strict referrer policy, a
Permissions-Policy that turns off every device API (fullscreen stays allowed for the video),
`X-Frame-Options: DENY`, COOP and CORP `same-origin`. The pages' CSP is
`default-src 'self'; script-src 'none'; style-src 'self'; ...; frame-ancestors 'none'`; the
verbatim `sample/files/report.html` gets `default-src 'none'` with its inline stylesheet allowed
by its SHA-256 hash (the engine's `report.css`). If that export is replaced by one rendered with a
changed `report.css`, update the hash in `vercel.json`; `check.mjs` reports the CSP violation.

## Owner steps

1. Create the Vercel project for this repository with **Root Directory `site/`**, framework
   preset "Other", and **production branch `main` only**. Do not add environment variables.
2. Keep **Git Fork Protection** on (Project Settings → Git), so a pull request from a fork never
   deploys without approval.
3. Add **corelata.tech** to the project, and **www.corelata.tech**, **corelata.com** and
   **www.corelata.com** as redirects (308) to corelata.tech.
4. DNS is at **Porkbun**: add the records Vercel shows for the apex and `www`.
5. Turn on the **registrar lock** (transfer lock) for corelata.tech and corelata.com at Porkbun.
6. Use **passkeys or 2FA** on the GitHub, Vercel and Porkbun accounts that control the site.
7. Confirm whether the Vercel team needs **Pro** for a commercial site (Hobby is for
   non-commercial use).
8. In the repository's Actions settings, require **approval before running workflows for outside
   contributors**.

## How the demo and the sample were made

Both are real product output from Corelata 0.1.9 running locally against real language models
through OpenRouter, recorded on 2026-12-09 during the release rehearsal: `openai/gpt-4.1-mini` for the gate, the writer and
the conveyor, and `google/gemini-3.5-flash-lite` for the auditor. These are the hosted demo's
models (`deploy/hosted/corelata.hosted.yaml`), except the auditor: OpenRouter no longer serves
`google/gemini-2.5-flash`. The pages name the models and say it was a real run. Earlier versions
of both were made with the synthetic test model (`corelata fake-openai`).

1. Start a throwaway stack on a free port with the models, a worker and the API serving the
   built web app (after `cd web && pnpm build`). `api/devstack.py` starts the synthetic model
   instead; the rehearsal used a copy of it that writes the OpenRouter `backends`, `models` and
   `roles` into the stack's config and starts no model server, with `pipeline.evidence_quotes:
   required` as devstack sets it and the key in `CORELATA_OPENROUTER_KEY` (never in the repository).
2. Record the walkthrough with the hosted demo's seed (the source `docs/examples/varna-port.txt`
   and the statement in `deploy/hosted/modal/settings.py`):
   `node site/tools/record-walkthrough.mjs http://127.0.0.1:<port> <out> docs/examples/varna-port.txt "<statement>"`.
   Set `CHROMIUM_PATH` to a Chromium when Playwright's own revision is not installed. The script
   prints each step's time. Writing took about 90 seconds (one revision), so the WebM shows the
   writing stretch at eight times speed and the captions in `walkthrough.vtt` follow the printed
   times mapped onto the cut (step 3).
3. Convert: `cwebp -q 82 -m 6 <png> -o <name>-1280.webp` and
   `cwebp -q 80 -m 6 -resize 720 0 <png> -o <name>-720.webp`; the poster is `04-claims` at
   960x750. The video keeps the steps before and after writing at normal speed:
   `ffmpeg -i walkthrough-raw.webm -filter_complex "[0:v]trim=0:23.7,setpts=PTS-STARTPTS[a];[0:v]trim=23.7:106.7,setpts=(PTS-STARTPTS)/8[b];[0:v]trim=start=106.7,setpts=PTS-STARTPTS[c];[a][b][c]concat=n=3:v=1:a=0,scale=960:750:flags=lanczos[v]" -map "[v]" -c:v libvpx-vp9 -b:v 0 -crf 34 -an walkthrough.webm`
   (the cut points come from the printed `write` and `ready` times).
4. The sample run, on a stack whose config adds `audit: {store_llm_io: false}` so the trace
   carries no prompts or model replies (the samples are published): a second project with
   `varna-port.txt` and a one-line `trade-note.txt` (a trade newsletter repeating an unsourced
   forecast), started through the API with the same statement. Its exports come from
   `GET /api/runs/{id}/exports/{name}` (`report.html` gets the canonical tag, its one added
   line), the findings from `GET /api/runs/{id}/findings` (iteration 0, verdict `fail`), and the
   printed trace from `corelata trace <dir>` and `corelata trace <dir> --claim c5` on the exported
   directory. The Process screenshot (`07-process`) is that run's review screen. A real model
   decides what the first draft gets wrong, so the page describes what this run's findings were;
   a new recording needs its prose checked against the new findings.
