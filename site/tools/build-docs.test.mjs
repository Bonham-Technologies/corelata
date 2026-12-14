// Fixture tests for site/tools/build-docs.mjs (CRL-203): one per Markdown construct the operator
// guide uses, the ticket-key rule, cross-references, and the constructs it must refuse.
//
//   node --test site/tools/build-docs.test.mjs     (make site-check runs it first)
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  DocsError,
  buildDocs,
  parseBlocks,
  renderBlocks,
  renderInline,
  slugify,
  stripTicketKeys,
} from "./build-docs.mjs";

const render = (markdown, ctx = {}) => {
  let n = 0;
  return renderBlocks(parseBlocks(markdown.split("\n")), {
    regions: { code: 0, table: 0 },
    shift: 0,
    id: (name) => `${slugify(name)}-${++n}`,
    ...ctx,
  });
};

describe("blocks", () => {
  it("joins a wrapped paragraph and keeps paragraphs apart", () => {
    assert.equal(render("one\ntwo\n\nthree"), "<p>one two</p>\n<p>three</p>");
  });

  it("renders a heading with an id, shifted to its page level and without its section number", () => {
    assert.equal(render("### 3. Install", { shift: -1 }), '<h2 id="install-1">Install</h2>');
  });

  it("renders a fence with no language as a labelled, focusable scrolling region", () => {
    assert.equal(
      render("```\na  <b>\n```"),
      '<div class="code" role="region" aria-label="Example 1" tabindex="0"><pre><code>a  &lt;b&gt;</code></pre></div>',
    );
  });

  it("names shell and YAML fences", () => {
    const html = render("```sh\nls\n```\n\n```yaml\na: 1\n```");
    assert.match(html, /aria-label="Shell example 1"/);
    assert.match(html, /aria-label="Configuration example 2"/);
  });

  it("renders a pipe table in a labelled scrolling region, with code cells kept whole", () => {
    const html = render("| File | Use |\n| --- | --- |\n| `a|b` | it |");
    assert.match(
      html,
      /<div class="table" role="region" aria-label="Table 1: File, Use" tabindex="0">/,
    );
    assert.match(html, /<th scope="col">File<\/th><th scope="col">Use<\/th>/);
    assert.match(html, /<td><code>a\|b<\/code><\/td><td>it<\/td>/);
  });

  it("renders a tight bullet list with continuation lines", () => {
    assert.equal(render("- one\n  more\n- two"), "<ul>\n<li>one more</li>\n<li>two</li>\n</ul>");
  });

  it("renders nested bullets and an indented YAML block inside an item", () => {
    const html = render(
      "- **A rule** has:\n  - an `id`\n  - a title\n\n  ```yaml\n  a: 1\n  ```\n- next",
    );
    assert.equal(
      html,
      [
        "<ul>",
        "<li>",
        "<p><strong>A rule</strong> has:</p>",
        "<ul>",
        "<li>an <code>id</code></li>",
        "<li>a title</li>",
        "</ul>",
        '<div class="code" role="region" aria-label="Configuration example 1" tabindex="0"><pre><code>a: 1</code></pre></div>',
        "</li>",
        "<li>next</li>",
        "</ul>",
      ].join("\n"),
    );
  });

  it("renders an ordered list whose items hold indented fences and continuation paragraphs", () => {
    const md = "1. Check it:\n\n   ```sh\n   sha256sum -c x\n   ```\n\n   It checks.\n\n2. Run it.";
    assert.equal(
      render(md),
      [
        "<ol>",
        "<li>",
        "<p>Check it:</p>",
        '<div class="code" role="region" aria-label="Shell example 1" tabindex="0"><pre><code>sha256sum -c x</code></pre></div>',
        "<p>It checks.</p>",
        "</li>",
        "<li>Run it.</li>",
        "</ol>",
      ].join("\n"),
    );
  });

  it("keeps an ordered list's first number", () => {
    assert.match(render("3. three\n4. four"), /^<ol start="3">/);
  });

  for (const [what, md] of [
    ["an unclosed fence", "```sh\nls"],
    ["a blockquote", "> quoted"],
    ["a star bullet", "* item"],
    ["raw HTML", "<div>x</div>"],
    ["an indented code block", "    code"],
    ["a lazy list continuation", "- item\nlazy line"],
    ["a table without its separator", "| a |\n| b |"],
    ["a table row of the wrong width", "| a | b |\n| --- | --- |\n| c |"],
    ["a fence in an unnamed language", "```python\nx\n```"],
    ["an ordered list item with a parenthesis", "1) one"],
    ["a link reference definition", "[x]: https://example.com"],
    ["a heading with closing hashes", "## Head ##"],
    ["a setext heading underline", "Title\n---"],
    ["a hard line break of two spaces", "one  \ntwo"],
    ["a hard line break of a backslash", "one\\\ntwo"],
  ])
    it(`refuses ${what}`, () => assert.throws(() => render(md), DocsError));
});

describe("inline", () => {
  it("escapes literal angle brackets, ampersands and template braces in prose and code", () => {
    assert.equal(
      renderInline("a `<think>...</think>` block, <version> & {{ x }}"),
      "a <code>&lt;think&gt;...&lt;/think&gt;</code> block, &lt;version&gt; &amp; {{ x }}",
    );
  });

  it("reads a code span that a wrapped line split", () => {
    assert.equal(
      renderInline("`roles.verifier: { model: <key> }`"),
      "<code>roles.verifier: { model: &lt;key&gt; }</code>",
    );
  });

  it("renders bold run-in headings and leaves code untouched", () => {
    assert.equal(
      renderInline("**The PDF.** Run `a**b`"),
      "<strong>The PDF.</strong> Run <code>a**b</code>",
    );
  });

  it("refuses emphasis, links and images it does not render", () => {
    for (const text of ["*one*", "see [x](y)", "![x](y)", "a `b"])
      assert.throws(() => renderInline(text), DocsError, text);
  });

  it("refuses inline Markdown it would otherwise show literally", () => {
    for (const text of [
      "_one_",
      "a _two words_ b",
      "see [x][y]",
      "[ ] a task",
      "~~gone~~",
      "&amp; an entity",
      "&#169; a number",
      "a \\_ escape",
      "a <!-- comment -->",
      "a \u0001 control character",
    ])
      assert.throws(() => renderInline(text), DocsError, text);
  });

  it("keeps snake_case words, ampersands and a trailing space that ends a paragraph", () => {
    assert.equal(renderInline("ocr_languages & max_units"), "ocr_languages &amp; max_units");
    assert.equal(render("one  \n\ntwo"), "<p>one</p>\n<p>two</p>");
  });
});

describe("ticket keys", () => {
  const cases = [
    ["the cap (CRL-170). Set it", "the cap. Set it"],
    ["windows (CRL-1, CRL-2) apply", "windows apply"],
    ["`stream: true` (CRL-148; default off) reads", "`stream: true` (default off) reads"],
    ["`verifier` (CRL-145, optional, off by default)", "`verifier` (optional, off by default)"],
    ["(in any unit; CRL-184), and", "(in any unit), and"],
    ["(shown again, CRL-112) and", "(shown again) and"],
    ["unaffected (wider script coverage: CRL-209). The", "unaffected. The"],
    ['listed under Standards." (R-M18-27). **Settings**', 'listed under Standards." **Settings**'],
    ["**The PDF (CRL-172).** It", "**The PDF.** It"],
  ];
  for (const [input, output] of cases)
    it(`"${input}"`, () => assert.equal(stripTicketKeys(input), output));

  it("leaves no double space and no empty parenthesis", () => {
    for (const [input] of cases) {
      const out = stripTicketKeys(input);
      assert.doesNotMatch(out, / {2}|\(\)|\( | \)/, out);
    }
  });

  it("refuses a key no rule covers", () => {
    for (const text of ["see CRL-12 for it", "(one CRL-1 two)", "(CRL-1 and more)"])
      assert.throws(() => stripTicketKeys(text), DocsError, text);
  });

  it("strips keys from comments in fenced code", () => {
    assert.match(render("```yaml\na: 1   # and a line (CRL-146)\n```"), /# and a line<\/code>/);
  });
});

describe("cross-references", () => {
  const ctx = {
    names: new Map([
      ["Applying changes", "/docs/model-servers/#applying-changes"],
      ["Scanned PDFs", "#scanned-pdfs"],
    ]),
    numbers: new Map([["3", "/docs/install/#install"]]),
  };

  it("links a quoted section name and leaves the number beside it as text", () => {
    assert.equal(
      renderInline('Apply it as in "Applying changes" (section 5).', ctx),
      'Apply it as in "<a href="/docs/model-servers/#applying-changes">Applying changes</a>" (section 5).',
    );
    assert.equal(
      renderInline('(section 5, "Scanned PDFs")', ctx),
      '(section 5, "<a href="#scanned-pdfs">Scanned PDFs</a>")',
    );
  });

  it("links a published section number", () => {
    assert.equal(
      renderInline("(section 3, step 1)", ctx),
      '(<a href="/docs/install/#install">section 3</a>, step 1)',
    );
  });

  it("leaves unpublished sections, ranges and other quotes as plain text", () => {
    for (const text of [
      'section 7, "The PDF"',
      '("Checking an existing report", section 7)',
      "sections 7 to 10 apply",
      "section 6",
      'the line "works after one repair turn"',
    ])
      assert.equal(renderInline(text, ctx), text.replace(/&/g, "&amp;"));
  });

  it("never links inside code", () => {
    assert.equal(
      renderInline('`"Applying changes" section 3`', ctx),
      '<code>"Applying changes" section 3</code>',
    );
  });
});

describe("pages", () => {
  const guide = [
    "# Guide",
    "## 1. What it is",
    'Intro (CRL-9). See section 2 and "Inside".',
    "### Hidden",
    "Not published; see section 1.",
    "## 2. Setup",
    'Read "Hidden" (section 1).',
    "### Inside",
    "```sh",
    "# not a heading",
    "```",
    "## 3. Later",
    "Text.",
  ].join("\n");
  const page = (extra) => ({
    label: "L",
    h1: "H",
    title: "T Corelata",
    description: "D",
    ...extra,
  });
  const manifest = {
    index: page({
      title: "Index Corelata",
      description: "Index",
      sections: [{ heading: "## 1. What it is", subsections: false }],
    }),
    pages: [page({ slug: "setup", sections: ["## 2. Setup"] })],
  };

  it("slices by heading, links across pages and keeps unpublished references as text", () => {
    const out = buildDocs({ guide, manifest });
    assert.deepEqual([...out.keys()], ["docs/index.html", "docs/setup/index.html"]);
    const index = out.get("docs/index.html");
    assert.match(
      index,
      /<h2 id="what-it-is">What it is<\/h2>\n<p>Intro\. See <a href="\/docs\/setup\/#setup">section 2<\/a> and "<a href="\/docs\/setup\/#inside">Inside<\/a>"\.<\/p>/,
    );
    assert.doesNotMatch(index, /Not published/);
    const setup = out.get("docs/setup/index.html");
    assert.match(
      setup,
      /<h2 id="setup">Setup<\/h2>\n<p>Read "Hidden" \(section 1\)\.<\/p>\n<h3 id="inside">Inside<\/h3>/,
    );
    assert.match(setup, /# not a heading/);
    assert.doesNotMatch(setup, /Later/);
    assert.match(setup, /<link rel="canonical" href="https:\/\/corelata\.tech\/docs\/setup\/" \/>/);
    assert.match(setup, /<a href="\/docs\/" aria-current="page">Docs<\/a>/);
    assert.match(setup, /<a href="https:\/\/github\.com\/Bonham-Technologies\/corelata">/);
    assert.doesNotMatch(setup, /<script|style=/);
  });

  it("links a section number only when the whole section is published", () => {
    const g = [
      "## 1. Whole",
      "See section 2 and section 3.",
      "### Part",
      "x",
      "## 2. Split",
      "y",
      "### Shown",
      "z",
      "### Not shown",
      "w",
      "## 3. Across",
      "### Here",
      "### There",
    ].join("\n");
    const m = {
      index: page({ title: "I Corelata", description: "I", sections: ["## 1. Whole"] }),
      pages: [
        page({
          slug: "a",
          title: "A Corelata",
          description: "A",
          sections: [{ heading: "## 2. Split", subsections: false }, "### Shown"],
        }),
        page({
          slug: "b",
          title: "B Corelata",
          description: "B",
          sections: [{ heading: "## 3. Across", subsections: false }, "### Here"],
        }),
        page({ slug: "c", title: "C Corelata", description: "C", sections: ["### There"] }),
      ],
    };
    const html = buildDocs({ guide: g, manifest: m }).get("docs/index.html");
    assert.match(html, /See section 2 and <a href="\/docs\/b\/#across">section 3<\/a>\./);
  });

  it("refuses a heading the guide does not have, or has twice, and a heading published twice", () => {
    const missing = { ...manifest, pages: [page({ slug: "x", sections: ["## 9. Nowhere"] })] };
    assert.throws(() => buildDocs({ guide, manifest: missing }), DocsError);
    const twice = {
      ...manifest,
      pages: [page({ slug: "x", sections: ["## 2. Setup", "### Inside"] })],
    };
    assert.throws(() => buildDocs({ guide, manifest: twice }), DocsError);
    assert.throws(() => buildDocs({ guide: `${guide}\n## 2. Setup\n`, manifest }), DocsError);
  });

  it("refuses two pages with one title or one description", () => {
    const same = {
      ...manifest,
      pages: [page({ slug: "a", title: "Index Corelata", sections: ["## 2. Setup"] })],
    };
    assert.throws(() => buildDocs({ guide, manifest: same }), DocsError);
  });

  it("gives each heading on a page its own id", () => {
    const g = "## 1. A\n### Notes\nx\n## 2. B\n### Notes\ny\n";
    const m = {
      index: page({ title: "I Corelata", description: "I", sections: ["## 1. A", "## 2. B"] }),
      pages: [],
    };
    const html = buildDocs({ guide: g, manifest: m }).get("docs/index.html");
    assert.match(html, /id="notes"/);
    assert.match(html, /id="notes-2"/);
  });
});
