"""Assert what keeps CI safe once the repository is public (CRL-105).

- Every actions/checkout in ci.yml and hosted.yml sets `persist-credentials: false`, so no later
  step can reuse the job's token from .git/config.
- A job on the self-hosted runner (`vars.RUNS_ON`) falls back to the hosted runner when the pull
  request comes from a fork, so a fork's code never runs on the org's own machine.
- Every job has a `timeout-minutes`, so a hung job cannot hold a runner for six hours (CRL-115).
- release.yml reads only by default; the `publish` job alone may write, it checks out nothing,
  and the `build` job runs the tag gate `deploy/check-release-tag.sh` (CRL-115) and checks the
  tagged commit's ci-status (CRL-163): the latest `ci-status` run from the GitHub Actions app,
  so a later failed re-run or another app's check of that name cannot pass it (CRL-191).
- The release SBOM describes the tagged commit (CRL-189): the build job makes it from the
  checkout's lockfiles with a syft release pinned by version and sha256, checks it lists packages
  that ship, and puts it in its SHA256SUMS; nothing reads the dependency graph, which describes
  the default branch, and the notes say what the SBOM covers.
- Every Postgres service image in ci.yml is bundle.sh's digest-pinned POSTGRES_IMAGE (CRL-115).
- bundle.sh runs the syft image for the bundle's SBOMs pinned by sha256 digest, at the version
  release.yml's SYFT_VERSION pins, so one release's SBOMs all come from one syft (CRL-242).
- Every `playwright install --with-deps` retries once after refreshing the apt index, so a mirror
  caught mid-sync (a 404 on a package the index still lists) does not fail the job (CRL-144).
- The engine job runs `make pdf-validate`, and the Makefile's veraPDF image is pinned by digest,
  so the PDF/A-2a and PDF/UA-1 check always runs the same validator (CRL-172).
- Every ci.yml job that renders PDFs in its tests (engine, api, e2e) installs Pango and HarfBuzz's
  font subsetter, since under CI the PDF tests fail rather than skip without them (CRL-224).
- Every ci.yml job that uses apt (`apt-get`, or `playwright install --with-deps`) first drops the
  runner image's packages.microsoft.com source, so an error from that repository, which none of
  these jobs installs from, cannot fail `apt-get update` (CRL-244).
- The operator guide's section 3 names exactly the assets release.yml publishes, so an operator
  checking a download before carrying it into an air gap knows every file (CRL-188).
- The hosted demo's docs (deploy/hosted/README.md and hosted.yml's comments) name no required
  reviewer and no wait for the owner's approval, since deploys run unattended; the README gives
  the demo's address, its `CORELATA_SITE_URL` variable and the Modal proxy-token step (CRL-241).
- The airgap job installs the bundle under Docker, then the same bundle under Podman (CRL-215),
  and an empty bundle path fails that step instead of letting the Podman test build its own.
- No test script under deploy/tests that sets `pipefail` pipes into `grep -q`: grep stops reading
  at its first match, the writer can then die of SIGPIPE, and pipefail turns that match into a
  failure on long output. Such a check greps a file or a here-string instead (CRL-257).
- Every syft run, in the workflows, the Makefile and the deploy scripts, turns off syft's update
  check (`SYFT_CHECK_FOR_APP_UPDATE=false`), so the bundle never calls out from a sealed network
  and CI logs carry no update notice (CRL-259).
- The FIPS test's image starts from the app image's Python base (CRL-281).

Reads the workflow files as text, so it needs nothing beyond Python's standard library."""

import re
import sys
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CHECKED = ("ci.yml", "hosted.yml", "release.yml")
BUNDLE = Path(__file__).resolve().parents[1] / "bundle.sh"
MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"
TEST_SCRIPTS = Path(__file__).resolve().parent
APP_DOCKERFILE = Path(__file__).resolve().parents[1] / "docker" / "app.Dockerfile"
FIPS_DOCKERFILE = TEST_SCRIPTS / "fips.Dockerfile"
# A pipe (`|` or `|&`, not `||`) into grep, with the option words that follow it.
PIPE_INTO_GREP = re.compile(r"(?<!\|)\|(?!\|)&?\s*grep((?:\s+-\S+)*)")
# Quoted strings and comments, blanked before looking for a pipe, so a die message or a
# comment that names `| grep -q` is not one.
SHELL_STRING_OR_COMMENT = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"|(?:^|(?<=\s))#.*")
SETS_PIPEFAIL = re.compile(r"\s*set\s[^#]*-\w*o\s+pipefail\b")
GUIDE = Path(__file__).resolve().parents[2] / "docs" / "operator-guide.md"
HOSTED_README = Path(__file__).resolve().parents[1] / "hosted" / "README.md"
# What the hosted docs must not claim, and what the README must name (CRL-241).
HOSTED_STALE = ("required reviewer", "waits for the owner's approval")
HOSTED_NAMED = (
    "https://demo.corelata.tech",
    "CORELATA_SITE_URL",
    "modal workspace proxy-tokens allow",
)
VERAPDF_PIN = r"^VERAPDF_IMAGE := verapdf/cli@sha256:[0-9a-f]{64}$"
SYFT_PIN = re.compile(r"^anchore/syft:v(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}$")
# A command that runs syft: the binary's scan (or older packages) subcommand or a bare scan of a
# source scheme, its image by tag, digest or no tag (not a github.com/anchore/syft URL), the
# SYFT_IMAGE variable in shell or Make form, anchore/sbom-action, or bundle.sh's syft command
# array (CRL-259).
SYFT_RUN = re.compile(
    r'\bsyft"?\s+(?:scan|packages|attest\b|'
    r"(?:dir|file|registry|docker|podman|docker-archive|oci-archive|oci-dir|singularity):)"
    r"|\$[{(]?SYFT_IMAGE\b|anchore/syft(?=[:@\s\"']|$)|anchore/sbom-action@|\$\{syft\[@\]\}"
)
# The image's own assignment, in shell or Make form, which runs nothing.
SYFT_IMAGE_ASSIGN = re.compile(r"""\s*(?:export\s+)?SYFT_IMAGE\s*[:?+]?=\s*["']?[^\s"']+["']?\s*$""")
SYFT_NO_UPDATE = "SYFT_CHECK_FOR_APP_UPDATE"
SYFT_NO_UPDATE_ENV = re.compile(r"""^\s+SYFT_CHECK_FOR_APP_UPDATE:\s*["']?false["']?\s*$""")
SYFT_NO_UPDATE_SHELL = re.compile(
    r"""(?:^|\s)(?:-e\s+|--env[ =])?["']?SYFT_CHECK_FOR_APP_UPDATE=["']?false\b"""
)
SHELL_FILES = (MAKEFILE, *sorted(BUNDLE.parent.glob("*.sh")), *sorted(TEST_SCRIPTS.glob("*.sh")))
# The release gate's query and its pick of the newest GitHub Actions ci-status run (CRL-191).
CI_STATUS_QUERY = "check-runs?check_name=ci-status&app_id=15368&filter=all&per_page=100"
CI_STATUS_PICK = (
    '[.check_runs[] | select(.app.slug == "github-actions")] | sort_by(.id) | last'
    ' | (.conclusion // .status // "missing")'
)
# What the release notes say the SBOM covers (CRL-189); docs/operator-guide.md section 3 says it too.
SBOM_COVERS = "lists every package locked in api/uv.lock and web/pnpm-lock.yaml at the tagged commit"
SBOM_PURLS = ("pkg:pypi/fastapi@", "pkg:npm/react@")
PDF_JOBS = ("engine", "api", "e2e")
PDF_PACKAGES = ("libpango-1.0-0", "libpangoft2-1.0-0", "libharfbuzz-subset0")
# Deletes every apt source file that names Microsoft's repository, printing each one (CRL-244).
DROP_MICROSOFT_SOURCE = (
    "sudo find /etc/apt/sources.list.d -type f"
    " -exec grep -q packages.microsoft.com {} ';' -print -delete"
)
APT_USE = re.compile(r"apt-get|playwright install --with-deps")
FORK_GUARD = "!github.event.pull_request.head.repo.fork"
# The install, then once more after a pause and a fresh apt index if it failed.
PLAYWRIGHT_RETRY = (
    r"playwright install --with-deps (\S+) \|\| \(sleep \d+ && sudo apt-get update"
    r" && pnpm exec playwright install --with-deps \1\)"
)


def indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def checkout_steps(lines: list[str]) -> list[tuple[int, list[str]]]:
    """Each checkout step's first line number and its lines, up to the next step or job."""
    steps = []
    for i, line in enumerate(lines):
        if not re.search(r"uses:\s*[\"']?actions/checkout@", line):
            continue
        # The step starts at the nearest line at or above it that opens a list item.
        start = i
        while not lines[start].lstrip().startswith("- "):
            start -= 1
        dash = indent(lines[start])
        end = start + 1
        while end < len(lines) and (not lines[end].strip() or indent(lines[end]) > dash):
            end += 1
        steps.append((start + 1, lines[start:end]))
    return steps


def jobs(lines: list[str]) -> dict[str, list[str]]:
    """Each job's lines under `jobs:` (two-space keys), by name."""
    found: dict[str, list[str]] = {}
    current = None
    inside = False
    for line in lines:
        if re.fullmatch(r"jobs:\s*", line):
            inside = True
            continue
        if not inside:
            continue
        if line.strip() and indent(line) == 0:
            break
        m = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if m:
            current = m.group(1)
            found[current] = []
        elif current is not None:
            found[current].append(line)
    return found


def top_level(lines: list[str], key: str) -> list[str]:
    """The lines of a top-level mapping such as `permissions:`."""
    out: list[str] = []
    for i, line in enumerate(lines):
        if re.fullmatch(rf"{key}:\s*(\S.*)?", line):
            out.append(line)
            for following in lines[i + 1 :]:
                if following.strip() and indent(following) == 0:
                    break
                out.append(following)
    return out


def postgres_pin() -> str:
    text = BUNDLE.read_text()
    tag = re.search(r"^POSTGRES_TAG=(\S+)$", text, re.M)
    digest = re.search(r"^POSTGRES_IMAGE=\$POSTGRES_TAG@(sha256:[0-9a-f]{64})$", text, re.M)
    return f"{tag.group(1)}@{digest.group(1)}" if tag and digest else "(no pin in bundle.sh)"


def check_syft_pin(lines: list[str]) -> list[str]:
    """bundle.sh's syft image is pinned by digest at release.yml's SYFT_VERSION (CRL-242)."""
    pins = re.findall(r"^SYFT_IMAGE=(.*)$", BUNDLE.read_text(), re.M)
    if len(pins) != 1:
        return [f"bundle.sh: expected one SYFT_IMAGE= line, found {len(pins)} (CRL-242)"]
    errors = []
    if not SYFT_PIN.match(pins[0]):
        errors.append(
            f"bundle.sh: SYFT_IMAGE={pins[0]} is not anchore/syft:v<x.y.z>@sha256:<64 hex>,"
            " pinned by digest (CRL-242)"
        )
    tagged = re.match(r"anchore/syft:v(\d+\.\d+\.\d+)(?=@|$)", pins[0])
    release = re.search(r"^\s+SYFT_VERSION:\s*(\d+\.\d+\.\d+)\s*$", "\n".join(lines), re.M)
    if tagged and release and tagged.group(1) != release.group(1):
        errors.append(
            f"bundle.sh: SYFT_IMAGE is syft {tagged.group(1)}, but release.yml's SYFT_VERSION is"
            f" {release.group(1)}; the two pins move together (CRL-242)"
        )
    return errors


def step_lines(lines: list[str], at: int) -> list[str]:
    """The lines of the workflow step that holds line `at`, from its `- ` line to the next step."""
    start = at
    while start > 0 and not lines[start].lstrip().startswith("- "):
        start -= 1
    dash = indent(lines[start])
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or indent(lines[end]) > dash):
        end += 1
    return lines[start:end]


def check_syft_update_check_workflow(name: str, lines: list[str]) -> list[str]:
    """Each workflow step that runs syft sets SYFT_CHECK_FOR_APP_UPDATE: "false" (CRL-259)."""
    errors = []
    for job, body in jobs(lines).items():
        code = [re.sub(r"(^|\s)#.*", "", line) for line in body]
        # job-level env: the lines of `env:` at the job's own key indent, before `steps:`
        head = code[: next((i for i, line in enumerate(code) if re.match(r"\s{4}steps:", line)), 0)]
        job_env = any(SYFT_NO_UPDATE_ENV.match(line) for line in head)
        for i, line in enumerate(code):
            if not SYFT_RUN.search(line) or re.match(r"\s+SYFT_\w+:", line):
                continue
            step = step_lines(code, i)
            if not (job_env or any(SYFT_NO_UPDATE_ENV.match(s) for s in step)):
                errors.append(
                    f"{name}: job {job} runs syft without {SYFT_NO_UPDATE}: \"false\" in its env (CRL-259)"
                )
                break
    return errors


def joined_commands(lines: list[str]) -> list[tuple[int, str]]:
    """Each shell command's first line number and its text, comments dropped, a line continued
    with a trailing backslash or inside an open `( ... )` array joined to the next."""
    out: list[tuple[int, str]] = []
    current, start, depth = "", 0, 0
    for number, raw in enumerate(lines, 1):
        code = re.sub(r"(^|\s)#.*", "", raw)
        if not current:
            start = number
        if re.match(r"\s*\w+=\(", current + code):
            depth += code.count("(") - code.count(")")
        if code.rstrip().endswith("\\") or depth > 0:
            current += code.rstrip().rstrip("\\") + " "
            continue
        out.append((start, current + code))
        current, depth = "", 0
    if current:
        out.append((start, current))
    return out


def check_syft_update_check_scripts(files: tuple[Path, ...] = SHELL_FILES) -> list[str]:
    """Each syft run in the Makefile and the deploy scripts turns its update check off (CRL-259).

    A command continued with a trailing backslash counts as one line. bundle.sh runs syft through
    its `syft=(docker run ...)` array, so a run through "${syft[@]}" needs the setting there."""
    errors = []
    root = MAKEFILE.parent
    for path in files:
        commands = joined_commands(path.read_text().splitlines())
        array = next((c for _, c in commands if re.match(r"\s*syft=\(", c)), "")
        array_ok = bool(SYFT_NO_UPDATE_SHELL.search(array))
        for number, line in commands:
            if not SYFT_RUN.search(line) or SYFT_IMAGE_ASSIGN.match(line):
                continue
            if SYFT_NO_UPDATE_SHELL.search(line):
                continue
            if "${syft[@]}" in line and array_ok:
                continue
            if re.match(r"\s*syft=\(", line) and array_ok:
                continue
            errors.append(
                f"{path.relative_to(root)}:{number} runs syft without "
                f"{SYFT_NO_UPDATE}=false (CRL-259)"
            )
    return errors


def check_release(lines: list[str]) -> list[str]:
    errors = []
    perms = "\n".join(top_level(lines, "permissions"))
    if not re.search(r"^permissions:\s*$\n\s+contents:\s*read\s*$", perms, re.M) or "write" in perms:
        errors.append("release.yml: top-level permissions must be exactly contents: read")
    found = jobs(lines)
    for job, body in found.items():
        writes = any(re.search(r":\s*write\b", line) for line in body)
        if writes and job != "publish":
            errors.append(f"release.yml: job {job} asks for write permission; only publish may")
        if job == "publish" and any("actions/checkout@" in line for line in body):
            errors.append("release.yml: publish checks out the repository; it must run no repo code")
    if "publish" not in found:
        errors.append("release.yml: no publish job")
    if not any("deploy/check-release-tag.sh" in line for line in found.get("build", [])):
        errors.append("release.yml: the build job does not run deploy/check-release-tag.sh")
    build = [re.sub(r"(^|\s)#.*", "", line) for line in found.get("build", [])]
    if not any("check_name=ci-status" in line for line in build):
        errors.append("release.yml: the build job does not gate the tag on ci-status (CRL-163)")
    if not any(CI_STATUS_QUERY in line for line in build):
        errors.append(f"release.yml: the ci-status gate does not query {CI_STATUS_QUERY} (CRL-191)")
    if not any(CI_STATUS_PICK in line for line in build):
        errors.append("release.yml: the ci-status gate does not take the newest Actions run (CRL-191)")
    if any('index("success")' in line for line in build):
        errors.append("release.yml: the ci-status gate passes on any past success (CRL-191)")
    # the test and its failure branch, a command continued with a trailing backslash joined
    gate = re.sub(r"\\\n\s*", " ", "\n".join(build))
    if not re.search(r'\[ "\$ci" = success \]\s*\|\|\s*\{[^}]*exit 1; \}', gate):
        errors.append("release.yml: the ci-status gate does not require success (CRL-191)")
    errors += check_release_sbom(lines, found)
    return errors


def check_release_sbom(lines: list[str], found: dict[str, list[str]]) -> list[str]:
    errors = []
    if any("dependency-graph/sbom" in line for line in lines):
        errors.append("release.yml: reads the dependency graph's SBOM, which describes main (CRL-189)")
    build = [re.sub(r"(^|\s)#.*", "", line) for line in found.get("build", [])]
    text = "\n".join(build)
    if not re.search(r"^\s+SYFT_VERSION:\s*\d+\.\d+\.\d+\s*$", text, re.M):
        errors.append("release.yml: the build job does not pin SYFT_VERSION (CRL-189)")
    if not re.search(r"^\s+SYFT_SHA256:\s*[0-9a-f]{64}\s*$", text, re.M):
        errors.append("release.yml: the build job does not pin syft's SYFT_SHA256 (CRL-189)")
    check = re.search(r'echo "\$SYFT_SHA256  \$asset" \| sha256sum -c\s*$', text, re.M)
    untar = re.search(r'tar -xzf "\$asset"', text)
    scan = re.search(r'syft"? scan "dir:\$src"', text)
    if not (check and untar and scan and check.start() < untar.start() < scan.start()):
        errors.append("release.yml: syft is not checked against SYFT_SHA256 before it runs (CRL-189)")
    if not re.search(r'^\s+asset=syft_\$\{SYFT_VERSION\}_linux_amd64\.tar\.gz\s*$', text, re.M):
        errors.append("release.yml: the checked syft asset is not syft_<version>_linux_amd64 (CRL-189)")
    if not re.search(r'-o "spdx-json=dist/corelata-\$v\.spdx\.json"', text):
        errors.append("release.yml: the build job does not write dist/corelata-$v.spdx.json (CRL-189)")
    for purl in SBOM_PURLS:
        if purl not in text:
            errors.append(f"release.yml: the build job does not check the SBOM lists {purl} (CRL-189)")
    # a command continued with a trailing backslash counts as one line
    commands = re.sub(r"\\\n\s*", " ", text).splitlines()
    sums = [line for line in commands if ">SHA256SUMS" in line and "dist" in line]
    if not any('"corelata-$v.spdx.json"' in line for line in sums):
        errors.append("release.yml: the build job's SHA256SUMS does not cover the SBOM (CRL-189)")
    publish = [re.sub(r"(^|\s)#.*", "", line) for line in found.get("publish", [])]
    if not any(re.search(r"sha256sum -c SHA256SUMS\b", line) for line in publish):
        errors.append("release.yml: publish does not verify the build job's SHA256SUMS (CRL-189)")
    if any("syft" in line for line in found.get("publish", [])):
        errors.append("release.yml: the publish job runs syft; only the build job may (CRL-189)")
    if not any(SBOM_COVERS in line for line in build):
        errors.append("release.yml: the release notes do not say what the SBOM covers (CRL-189)")
    if SBOM_COVERS.replace("api/uv.lock", "`api/uv.lock`").replace(
        "web/pnpm-lock.yaml", "`web/pnpm-lock.yaml`"
    ) not in " ".join(guide_section(3).split()):
        errors.append("docs/operator-guide.md: section 3 does not say what the SBOM covers (CRL-189)")
    return errors


def check(name: str) -> list[str]:
    lines = (WORKFLOWS / name).read_text().splitlines()
    errors = []
    steps = checkout_steps(lines)
    if not steps:
        errors.append(f"{name}: no actions/checkout step found")
    for lineno, step in steps:
        if not any(re.fullmatch(r"\s*persist-credentials:\s*false\s*", s) for s in step):
            errors.append(f"{name}:{lineno}: checkout without persist-credentials: false")
    # Any line that reads vars.RUNS_ON (a runs-on, folded or not) carries the guard outside a comment.
    for lineno, line in enumerate(lines, 1):
        code = re.sub(r"(^|\s)#.*", "", line)
        if "vars.RUNS_ON" in code and FORK_GUARD not in code:
            errors.append(f"{name}:{lineno}: vars.RUNS_ON without {FORK_GUARD}")
    for job, body in jobs(lines).items():
        if not any(re.match(r"\s{4}timeout-minutes:\s*\d+", line) for line in body):
            errors.append(f"{name}: job {job} has no timeout-minutes")
    for lineno, line in enumerate(lines, 1):
        m = re.search(r"image:\s*(postgres:\S+)", line)
        if m and m.group(1) != postgres_pin():
            errors.append(f"{name}:{lineno}: postgres image {m.group(1)} is not {postgres_pin()}")
    for lineno, line in enumerate(lines, 1):
        code = re.sub(r"(^|\s)#.*", "", line)
        if "playwright install --with-deps" in code and not re.search(PLAYWRIGHT_RETRY, code):
            errors.append(f"{name}:{lineno}: playwright install --with-deps without the apt retry")
    errors += check_syft_update_check_workflow(name, lines)
    if name == "release.yml":
        errors += check_release(lines)
        errors += check_release_docs(lines)
        errors += check_syft_pin(lines)
    if name == "hosted.yml":
        errors += check_hosted_docs(lines)
    if name == "ci.yml":
        errors += check_pdf_validation(lines)
        errors += check_pdf_libraries(lines)
        errors += check_apt_sources(lines)
        errors += check_airgap_engines(lines)
    return errors


def check_airgap_engines(lines: list[str]) -> list[str]:
    code = [re.sub(r"(^|\s)#.*", "", line) for line in jobs(lines).get("airgap", [])]
    docker = next((i for i, line in enumerate(code) if re.search(r"make airgap-test\b", line)), None)
    podman = next((i for i, line in enumerate(code) if "make airgap-podman-test" in line), None)
    if docker is None or podman is None or podman < docker:
        return ["ci.yml: the airgap job must run `make airgap-test`, then `make airgap-podman-test` (CRL-215)"]
    if "AIRGAP_KEEP_BUNDLE=" not in code[docker] or "BUNDLE=" not in code[podman]:
        return ["ci.yml: the Podman air-gap test must reuse the bundle airgap-test kept (CRL-215)"]
    if not any('test -n "$BUNDLE"' in line for line in code[docker + 1 : podman]):
        return ['ci.yml: the Podman air-gap step must fail on an empty bundle path (`test -n "$BUNDLE"`) (CRL-215)']
    return []


def python_bases(dockerfile: Path) -> set[str]:
    return set(re.findall(r"^FROM (python:\S+)", dockerfile.read_text(), re.M))


def check_fips_base() -> list[str]:
    """The FIPS test runs on the app image's own base, or it says nothing about the image."""
    app, fips = python_bases(APP_DOCKERFILE), python_bases(FIPS_DOCKERFILE)
    if app and app == fips:
        return []
    return [f"fips.Dockerfile: base {sorted(fips)} is not app.Dockerfile's {sorted(app)} (CRL-281)"]


def check_pdf_validation(lines: list[str]) -> list[str]:
    errors = []
    engine = jobs(lines).get("engine", [])
    if not any(re.search(r"run:\s*make -C \.\. pdf-validate\s*$", line) for line in engine):
        errors.append("ci.yml: the engine job does not run `make -C .. pdf-validate` (CRL-172)")
    if not re.search(VERAPDF_PIN, MAKEFILE.read_text(), re.M):
        errors.append("Makefile: VERAPDF_IMAGE is not verapdf/cli pinned by its sha256 digest")
    return errors


def check_pdf_libraries(lines: list[str]) -> list[str]:
    errors = []
    found = jobs(lines)
    for job in PDF_JOBS:
        installs = [
            line
            for line in found.get(job, [])
            if "apt-get install" in re.sub(r"(^|\s)#.*", "", line)
        ]
        for package in PDF_PACKAGES:
            if not any(re.search(rf"(?<!\S){re.escape(package)}(?!\S)", line) for line in installs):
                errors.append(f"ci.yml: job {job} does not apt-get install {package} (CRL-224)")
    return errors


def check_apt_sources(lines: list[str]) -> list[str]:
    errors = []
    for job, body in jobs(lines).items():
        code = [re.sub(r"(^|\s)#.*", "", line) for line in body]
        first_apt = next((i for i, line in enumerate(code) if APT_USE.search(line)), None)
        if first_apt is None:
            continue
        drop = next((i for i, line in enumerate(code) if DROP_MICROSOFT_SOURCE in line), None)
        if drop is None or drop > first_apt:
            errors.append(
                f"ci.yml: job {job} uses apt before dropping the packages.microsoft.com source"
                " (CRL-244)"
            )
    return errors


def release_assets(lines: list[str]) -> set[str]:
    """The asset names `gh release create` publishes, with `$v` written as `<version>`."""
    text = "\n".join(lines)
    m = re.search(r'gh release create "\$GITHUB_REF_NAME" \\\n(.*?)--verify-tag', text, re.S)
    if m is None:
        return set()
    paths = re.findall(r'"?release/([^"\s]+)"?', m.group(1))
    return {path.replace("$v", "<version>") for path in paths}


def guide_section(number: int) -> str:
    """The text of the guide's `## <number>.` section, up to the next `## ` heading."""
    m = re.search(rf"^## {number}\. .*?(?=^## )", GUIDE.read_text(), re.S | re.M)
    return m.group(0) if m else ""


def check_release_docs(lines: list[str]) -> list[str]:
    errors = []
    published = release_assets(lines)
    if not published:
        return ["release.yml: no `gh release create` asset list found"]
    install = guide_section(3)
    named = set(re.findall(r"`((?:corelata-<version>[^`\s]*)|SHA256SUMS)`", install))
    where = "docs/operator-guide.md: section 3"
    for asset in sorted(published - named):
        errors.append(f"{where} does not name the release asset `{asset}`")
    for asset in sorted(named - published):
        errors.append(f"{where} names `{asset}`, which release.yml does not publish")
    return errors


def check_hosted_docs(lines: list[str]) -> list[str]:
    """Deploys need no approval: the docs must not say they wait for one (CRL-241)."""
    errors = []
    readme = HOSTED_README.read_text()
    # Whitespace collapsed, so a phrase that wraps across lines still matches.
    texts = {
        "deploy/hosted/README.md": " ".join(readme.split()),
        "hosted.yml": " ".join(" ".join(lines).split()),
    }
    for where, text in texts.items():
        for phrase in HOSTED_STALE:
            if phrase in text:
                errors.append(f"{where}: still says {phrase!r}; hosted deploys need no approval")
    for phrase in HOSTED_NAMED:
        if phrase not in readme:
            errors.append(f"deploy/hosted/README.md: does not name {phrase!r}")
    return errors


def pipes_into_quiet_grep(line: str) -> bool:
    """Whether a shell line pipes into `grep -q`, `-iq`, `-i -q` or `--quiet`/`--silent`."""
    code = SHELL_STRING_OR_COMMENT.sub("''", line)
    for match in PIPE_INTO_GREP.finditer(code):
        for word in match.group(1).split():
            if word in ("--quiet", "--silent") or (word[1:2] != "-" and "q" in word[1:]):
                return True
    return False


def check_script_pipes(scripts: list[Path]) -> list[str]:
    """Name each line of a `pipefail` script that pipes into `grep -q` (CRL-257)."""
    errors = []
    for script in scripts:
        lines = script.read_text().splitlines()
        if not any(SETS_PIPEFAIL.match(line) for line in lines):
            continue
        for number, line in enumerate(lines, 1):
            if pipes_into_quiet_grep(line):
                errors.append(
                    f"deploy/tests/{script.name}:{number} pipes into grep -q under pipefail; "
                    "grep a file or a here-string instead"
                )
    return errors


def main() -> None:
    errors = [e for name in CHECKED for e in check(name)]
    errors += check_script_pipes(sorted(TEST_SCRIPTS.glob("*.sh")))
    errors += check_syft_update_check_scripts()
    errors += check_fips_base()
    for e in errors:
        print(f"check_workflows: {e}", file=sys.stderr)
    if errors:
        sys.exit(1)
    print(f"check_workflows: {', '.join(CHECKED)} ok")


if __name__ == "__main__":
    main()
