// Tests for site/tools/release-formats.mjs (CRL-288): the home page may name only the source
// formats of the release its "Run it" section links to.
//
//   node --test site/tools/release-formats.test.mjs     (make site-check runs it first)
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  formatProblems,
  recordProblem,
  registryFormats,
  versionOf,
  workingTree,
} from "./release-formats.mjs";

const REGISTRY = `
def available_ingestors(
    ocr: OcrSettings | None = None, *, max_units: int = MAX_UNITS
) -> list[Ingestor]:
    ingestors: list[Ingestor] = [
        TextIngestor(),
        MarkdownIngestor(),
        PdfIngestor(ocr, max_units),
    ]
    return ingestors
`;
const MODULES = [
  'class TextIngestor:\n    format = "txt"\n    extensions = (".txt",)\n',
  'class MarkdownIngestor:\n    extensions = (".md", ".markdown")\n\n\nclass Other:\n    pass\n',
  'class Base:\n    extensions: tuple[str, ...]\n\n\nclass PdfIngestor(Base):\n    extensions = (".pdf",)\n',
];
const RTF = 'class RtfIngestor:\n    extensions = (".rtf",)\n';
const FORMATS = { TXT: [".txt"], Markdown: [".md", ".markdown"], PDF: [".pdf"] };
const manifest = (value = { version: "0.1.10", formats: FORMATS }) => JSON.stringify(value);
const page = (list) => `<p>Sources can be documents (${list}) or a\n  Coglossa export.</p>`;
const problems = (over = {}) =>
  formatProblems({
    html: page("TXT, Markdown,\n    PDF"),
    manifest: manifest(),
    version: "0.1.10",
    ...over,
  }).map((p) => `${p.where}: ${p.message}`);

describe("the home page's formats", () => {
  it("pass when they are the linked release's, in any order", () => {
    assert.deepEqual(problems(), []);
    assert.deepEqual(problems({ html: page("PDF, TXT, Markdown") }), []);
  });

  it("fail on a format missing from the manifest, although main's engine reads it", () => {
    const main = registryFormats({
      registry: REGISTRY.replace("TextIngestor(),", "TextIngestor(),\n        RtfIngestor(),"),
      modules: [...MODULES, RTF],
    });
    assert.deepEqual(main.RTF, [".rtf"]);
    const [problem, ...rest] = problems({ html: page("TXT, RTF, Markdown, PDF") });
    assert.match(problem, /^index\.html: .* names RTF, which release 0\.1\.10 does not read/);
    assert.deepEqual(rest, []);
  });

  it("fail when they miss one of the manifest's, or repeat one", () => {
    assert.match(problems({ html: page("TXT, PDF") }).join(), /misses Markdown, which release 0/);
    assert.match(problems({ html: page("TXT, TXT, Markdown, PDF") }).join(), /repeats TXT/);
  });

  it("fail when the page has no list", () => {
    assert.match(problems({ html: "<p>Sources.</p>" }).join(), /no "Sources can be documents/);
  });
});

describe("the manifest", () => {
  it("fails when it records another version than the one Run it names", () => {
    const [problem, ...rest] = problems({ version: "0.1.11" });
    assert.match(problem, /^release-formats\.json: records 0\.1\.10, .* names 0\.1\.11: /);
    assert.match(problem, /node site\/tools\/release-formats\.mjs/);
    assert.deepEqual(rest, []);
  });

  it("fails when it is missing or malformed, and nothing stands in for it", () => {
    assert.match(problems({ manifest: undefined }).join(), /^release-formats\.json: is missing/);
    for (const text of [
      "{",
      "null",
      "[]",
      manifest({ version: "0.1.10" }),
      manifest({ version: "0.1.10", formats: {} }),
      manifest({ version: "0.1.10", formats: ["TXT"] }),
      manifest({ version: "0.1.10", formats: { TXT: [] } }),
      manifest({ version: "0.1.10", formats: { TXT: ["txt"] } }),
      manifest({ version: 1, formats: FORMATS }),
    ])
      assert.match(problems({ manifest: text }).join(), /^release-formats\.json: is not/, text);
  });
});

describe("the recorder", () => {
  it("reads every accepted extension, each format named as the site names it", () => {
    assert.deepEqual(registryFormats({ registry: REGISTRY, modules: MODULES }), FORMATS);
  });

  it("refuses a registry it cannot read", () => {
    assert.throws(() => registryFormats({ registry: "", modules: MODULES }), /ingestor list/);
    assert.throws(
      () => registryFormats({ registry: REGISTRY, modules: MODULES.slice(1) }),
      /the extensions of TextIngestor/,
    );
    assert.throws(() => versionOf(""), /__version__/);
  });

  it("reads this checkout's engine", () => {
    const { version, formats } = workingTree();
    assert.match(version, /^\d+\.\d+\.\d+/);
    assert.deepEqual(formats.DOCX, [".docx"]);
    assert.deepEqual(formats.JPG, [".jpg", ".jpeg"]);
  });

  it("never changes the list of a version already recorded, unless told to before its tag", () => {
    const next = { version: "0.1.10", formats: { ...FORMATS, RTF: [".rtf"] } };
    const committed = manifest();
    assert.equal(recordProblem({ committed, next: { version: "0.1.10", formats: FORMATS } }), null);
    assert.equal(recordProblem({ committed, next: { ...next, version: "0.1.11" } }), null);
    assert.equal(recordProblem({ committed: undefined, next }), null);
    assert.match(recordProblem({ committed, next }), /0\.1\.10 is already recorded .*--replace/s);
    assert.equal(recordProblem({ committed, next, replace: true }), null);
    assert.match(
      recordProblem({ committed, next, replace: true, tagged: true }),
      /v0\.1\.10 is tagged/,
    );
  });

  it("never records a checkout as a tagged release, whatever the record holds", () => {
    const next = { version: "0.1.10", formats: { ...FORMATS, RTF: [".rtf"] } };
    const older = manifest({ version: "0.1.9", formats: FORMATS });
    for (const committed of [undefined, "<<<<<<<", older])
      assert.match(
        recordProblem({ committed, next, tagged: true }),
        /v0\.1\.10 is tagged, .*release-formats\.mjs v0\.1\.10/,
      );
  });
});
