// The source formats of the release the home page links to (CRL-288), recorded in
// site/release-formats.json. main can read a format before a release does, so the page's list is
// held to this record, never to main's engine.
//
//   node site/tools/release-formats.mjs            the release pull request, after the version bump:
//                                                  record this checkout's engine
//   node site/tools/release-formats.mjs --replace  the same pull request, when its formats changed
//                                                  after the first time
//   node site/tools/release-formats.mjs v0.1.10    record a published release, from its tag
//
// The first two rely on the tag going on the release pull request's own merge commit, and refuse a
// version that is already tagged, here or in the published repository (so they need the network).
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const INGEST = "engine/corelata/ingest";
const ENGINE_INIT = "engine/corelata/__init__.py";
export const MANIFEST = "release-formats.json";
const MANIFEST_PATH = join(REPO, "site", MANIFEST);
const COMMAND = "node site/tools/release-formats.mjs";
const REPO_URL = "https://github.com/Bonham-Technologies/corelata";

// A format's name on the site: its first extension in capitals, or the name given here.
const FORMAT_NAMES = { ".md": "Markdown" };

/** `__version__`, as deploy/check-release-tag.sh reads it. */
export function versionOf(init) {
  const version = init.match(/^__version__ = "(.*)"$/m)?.[1];
  if (!version) throw new Error(`could not read __version__ = "…" in ${ENGINE_INIT}`);
  return version;
}

/** Every format that available_ingestors() in registry.py returns: its name and extensions. */
export function registryFormats({ registry, modules }) {
  const list = registry.match(
    /def available_ingestors\([\s\S]*?ingestors: list\[Ingestor\] = \[([^\]]*)\]/,
  );
  const classes = [...(list?.[1] ?? "").matchAll(/(\w+Ingestor)\(/g)].map((m) => m[1]);
  if (classes.length === 0)
    throw new Error(`could not read the ingestor list in ${INGEST}/registry.py`);
  const formats = {};
  for (const cls of classes) {
    const start = new RegExp(`^class ${cls}\\b`, "m");
    const source = modules.find((text) => start.test(text)) ?? "";
    const rest = source.slice(source.search(start) + 1);
    const end = rest.search(/^class /m);
    const body = end < 0 ? rest : rest.slice(0, end);
    const tuple = body.match(/^\s+extensions = \(([^)]*)\)/m)?.[1] ?? "";
    const extensions = [...tuple.matchAll(/"(\.[a-z0-9]+)"/g)].map((m) => m[1]);
    if (extensions.length === 0) throw new Error(`could not read the extensions of ${cls}`);
    formats[FORMAT_NAMES[extensions[0]] ?? extensions[0].slice(1).toUpperCase()] = extensions;
  }
  return formats;
}

function engineAt(names, read) {
  return {
    version: versionOf(read(ENGINE_INIT)),
    formats: registryFormats({
      registry: read(`${INGEST}/registry.py`),
      modules: names.filter((name) => name.endsWith(".py")).map((name) => read(name)),
    }),
  };
}

/** This checkout's engine: its version and formats. */
export function workingTree() {
  const names = readdirSync(join(REPO, INGEST)).map((name) => `${INGEST}/${name}`);
  return engineAt(names, (name) => readFileSync(join(REPO, name), "utf-8"));
}

const git = (...args) => execFileSync("git", args, { cwd: REPO, encoding: "utf-8" });

function taggedRelease(tag) {
  const ref = `refs/tags/${tag}`;
  const names = git("ls-tree", "--name-only", ref, `${INGEST}/`).split("\n");
  const release = engineAt(names, (name) => git("show", `${ref}:${name}`));
  if (`v${release.version}` !== tag)
    throw new Error(`tag ${tag} holds engine version ${release.version}`);
  return release;
}

/** Whether the version is tagged: in this clone or, as a clone can lack the tag, as published. */
function isTagged(version) {
  const ref = `refs/tags/v${version}`;
  if (git("tag", "--list", `v${version}`).trim()) return true;
  try {
    return git("ls-remote", "--tags", REPO_URL, ref).trim() !== "";
  } catch {
    throw new Error(`could not ask ${REPO_URL} whether v${version} is released; nothing recorded`);
  }
}

/** The committed manifest's text, or undefined when there is none. */
export const committedManifest = () =>
  existsSync(MANIFEST_PATH) ? readFileSync(MANIFEST_PATH, "utf-8") : undefined;

function parseManifest(text) {
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    return null;
  }
  const formats = value?.formats;
  const valid =
    typeof value?.version === "string" &&
    typeof formats === "object" &&
    formats !== null &&
    !Array.isArray(formats) &&
    Object.keys(formats).length > 0 &&
    Object.values(formats).every(
      (list) =>
        Array.isArray(list) &&
        list.length > 0 &&
        list.every((ext) => typeof ext === "string" && /^\.[a-z0-9]+$/.test(ext)),
    );
  return valid ? value : null;
}

/**
 * What is wrong with the home page's list of source formats: `manifest` is the text of
 * site/release-formats.json (undefined when missing) and `version` the version "Run it" names.
 */
export function formatProblems({ html, manifest, version }) {
  const ofManifest = (message) => [{ where: MANIFEST, message }];
  if (manifest === undefined)
    return ofManifest(`is missing: record the release with \`${COMMAND} v${version}\``);
  const release = parseManifest(manifest);
  if (!release)
    return ofManifest(
      `is not {"version": "…", "formats": {"DOCX": [".docx"], …}}: ` +
        `record the release with \`${COMMAND} v${version}\``,
    );
  if (release.version !== version)
    return ofManifest(
      `records ${release.version}, but the home page's "Run it" names ${version}: ` +
        `run \`${COMMAND}\` in the release pull request`,
    );
  const ofPage = (message) => ({ where: "index.html", message });
  const shown = html.replace(/\s+/g, " ").match(/Sources can be documents \(([^)]*)\)/)?.[1];
  if (!shown) return [ofPage('no "Sources can be documents (…)" list of formats')];
  const named = shown.split(",").map((name) => name.trim());
  const formats = Object.keys(release.formats);
  const list = "the list of source formats";
  const problems = [];
  const repeated = [...new Set(named.filter((name, i) => named.indexOf(name) !== i))];
  if (repeated.length) problems.push(ofPage(`${list} repeats ${repeated.join(", ")}`));
  const extra = named.filter((name) => !formats.includes(name));
  if (extra.length)
    problems.push(
      ofPage(
        `${list} names ${extra.join(", ")}, which release ${version} does not read: ` +
          "a new format goes on the page with the release that ships it",
      ),
    );
  const missing = formats.filter((name) => !named.includes(name));
  if (missing.length)
    problems.push(ofPage(`${list} misses ${missing.join(", ")}, which release ${version} reads`));
  return problems;
}

/** Why `next` may not be recorded over the committed manifest, or null. */
export function recordProblem({ committed, next, replace = false, tagged = false }) {
  const before = committed === undefined ? null : parseManifest(committed);
  const same = before?.version === next.version;
  if (same && JSON.stringify(before.formats) === JSON.stringify(next.formats)) return null;
  // Whatever the record holds, and even when it is missing or malformed: this checkout may read
  // formats the tagged release does not.
  if (tagged)
    return (
      `v${next.version} is tagged, and a release's formats never change: bump the version first, ` +
      `or record the release from its tag with \`${COMMAND} v${next.version}\``
    );
  if (!same || replace) return null;
  return (
    `${next.version} is already recorded with other formats. A new format is recorded by the ` +
    "release pull request that ships it, after its version bump; in that pull request, " +
    `run \`${COMMAND} --replace\``
  );
}

function main(args) {
  const tag = args.find((arg) => !arg.startsWith("--"));
  const next = tag ? taggedRelease(tag) : workingTree();
  if (!tag) {
    const problem = recordProblem({
      committed: committedManifest(),
      next,
      replace: args.includes("--replace"),
      tagged: isTagged(next.version),
    });
    if (problem) throw new Error(problem);
  }
  const formats = Object.entries(next.formats)
    .map(
      ([name, extensions]) =>
        `    ${JSON.stringify(name)}: [${extensions.map((e) => JSON.stringify(e)).join(", ")}]`,
    )
    .join(",\n");
  writeFileSync(
    MANIFEST_PATH,
    `{\n  "version": ${JSON.stringify(next.version)},\n  "formats": {\n${formats}\n  }\n}\n`,
  );
  console.log(`release-formats: recorded ${next.version}: ${Object.keys(next.formats).join(", ")}`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(`release-formats: ${error.message}`);
    process.exit(1);
  }
}
