#!/usr/bin/env bash
# What the app image must provide (spec §12), checked with the image and no network; the
# bonham-keel version is read from the repository's uv.lock files with the host's python3 3.11+.
# Usage: deploy/tests/check-app-image.sh IMAGE
set -euo pipefail
image=${1:?usage: check-app-image.sh IMAGE}
die() { echo "error: $*" >&2; exit 1; }
run() { docker run --rm --network none --entrypoint "" "$image" "$@"; }

echo "Checking $image ..."
[ "$(run id -u):$(run id -g)" = "10001:10001" ] || die "the image must run as uid:gid 10001:10001"
version=$(run corelata --version) || die "corelata --version does not work"
grep -q '^corelata ' <<<"$version" || die "corelata --version does not work"
label=$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' "$image")
[ -n "$label" ] || die "the org.opencontainers.image.version label is empty"
grep -qF "$label" <<<"$version" || die "corelata --version does not carry the image version ($label)"
[ "$(run sh -c 'echo $CORELATA_BUILD_VERSION')" = "$label" ] || die "CORELATA_BUILD_VERSION must equal the image version label"
run corelata-api --help >/dev/null || die "corelata-api --help does not work"
# M19: the S3 client belongs to the hosted demo (the `s3` extra); the air-gapped image has none.
run python -c 'import importlib.util, sys; sys.exit(importlib.util.find_spec("boto3") is not None)' \
  || die "boto3 is in the image: the app image must not install the s3 extra"
# CRL-3: the shared package is the release both uv.lock files pin (R-CRL3-6); the image build's
# `uv sync --frozen` already refused any other file by its SHA-256.
here=$(cd "$(dirname "$0")" && pwd)
keel=$(python3 "$here/../keel_wheel.py" "$here/../..") || die "the bonham-keel wheel in the locks (see above)"
pinned=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["version"])' <<<"$keel")
installed=$(run python -c 'from importlib.metadata import version; print(version("bonham-keel"))') \
  || die "bonham-keel is not installed in the image"
[ "$installed" = "$pinned" ] || die "the image has bonham-keel $installed; the locks pin $pinned"
[ "$(run sh -c 'echo $CORELATA_CONFIG')" = /etc/corelata/corelata.yaml ] \
  || die "CORELATA_CONFIG must be /etc/corelata/corelata.yaml"
run test -f /opt/corelata/web/index.html || die "the web app is missing (/opt/corelata/web/index.html)"
run sh -c 'ls /opt/corelata/web/assets/*.js >/dev/null' || die "the web app's assets are missing"
# M18: the theme is set before the first paint by a file of its own (the page's policy allows no
# inline script), and the fonts are served from the image, never from the network.
run test -f /opt/corelata/web/theme-init.js || die "the web app's theme-init.js is missing"
run sh -c 'ls /opt/corelata/web/assets/noto-sans-latin-400-* >/dev/null 2>&1' \
  || die "the web app's fonts are missing (no noto-sans-latin-400 file under /opt/corelata/web/assets)"
# CRL-95: Tesseract and the label's language packs are in the image (ingest.ocr: auto), and a
# scanned page is read with no network.
run tesseract --version >/dev/null 2>&1 || die "tesseract is missing from the image (ingest.ocr)"
langs=$(run tesseract --list-langs 2>/dev/null)
for l in $(docker image inspect --format '{{ index .Config.Labels "org.corelata.ocr-languages" }}' "$image"); do
  grep -qx "$l" <<<"$langs" || die "the tesseract language pack '$l' is missing from the image"
done
run python -c '
from pathlib import Path
from corelata.ingest.ocr import OcrSettings
from corelata.ingest.units import make_source
from corelata.testing.pdf import Scan, make_pdf
path = Path("/tmp/scan.pdf")
path.write_bytes(make_pdf([Scan(("The port of Varna handled more containers.",))]))
unit = make_source("src1", path, ocr=OcrSettings()).units[0]
assert unit.meta["ocr"] and "Varna" in unit.text, unit
' || die "the image cannot read a scanned PDF page (ingest.ocr)"
# CRL-186: openpyxl and python-pptx are in the image, and an XLSX and a PPTX are read with no
# network, their hidden sheet and hidden slide marked hidden; CRL-258: and an Outlook message
# (olefile), its hidden text marked too; CRL-279: and a PDF's tables, row by row (pdfplumber).
docker run --rm -i --network none --entrypoint "" "$image" python - <"$here/office_smoke.py" \
  || die "the image cannot read an XLSX, PPTX or MSG file or a PDF's tables (openpyxl, python-pptx, olefile, pdfplumber)"
# CRL-172: the PDF export renders with no network, from the packaged fonts alone.
run python -c '
import io
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import resolve1
from corelata.render.pdf import render_pdf
from corelata.schema import Report, ReportMetadata
from corelata.standards.loader import load_pack
report = Report(
    title="Varna port", handling_marking="UNCLASSIFIED", key_judgments=[], scope_note="One source.",
    sources=[], analysis=[], alternatives=[], gaps_and_indicators=[], claims=[],
    metadata=ReportMetadata(pack_name="icd203-base", pack_hash="h"),
)
data = render_pdf(report, load_pack("icd203-base"), [])
catalog = PDFDocument(PDFParser(io.BytesIO(data))).catalog
assert b"pdfuaid:part=\"1\"" in resolve1(catalog["Metadata"]).get_data(), "no PDF/UA-1 claim"
' || die "the image cannot render a PDF (render.pdf: Pango, HarfBuzz subset, fonts)"
run test -f /opt/corelata/examples/varna-port.txt || die "the example source is missing"
run sh -c 'touch /data/files/.probe && rm /data/files/.probe' || die "/data/files is not writable by the app user"
site=$(run python -c 'import corelata, pathlib; print(pathlib.Path(corelata.__file__).parent)')
for f in store/migrations/versions/0002_corelata_schema.py store/migrations/versions/0001_procrastinate_3_10_0.sql \
  prompts/templates/gate/v1.j2 render/templates/report.html.j2 render/templates/report.css \
  render/templates/report-print.css render/fonts/NotoSerif-Regular.ttf render/fonts/OFL.txt \
  render/fonts/NotoSansSymbols2-Subset.ttf render/fonts/NotoSansMath-Subset.ttf \
  standards/packs/icd203-base/pack.yaml \
  ingest/vendor/coglossa-report-1.schema.json bench/scenarios/clean-single-source.yaml \
  bench/scenarios-real/corroborated-port-expansion.yaml; do
  run test -f "$site/$f" || die "package data is missing from the image: $f"
done
# The image's own command refuses to start without a config, with one clear line.
if out=$(docker run --rm --network none "$image" 2>&1); then
  die "corelata-api started without a config; it should refuse"
fi
grep -q 'config file not found: /etc/corelata/corelata.yaml' <<<"$out" \
  || die "the no-config failure should name the config path; got: $out"
echo "ok: $image"
