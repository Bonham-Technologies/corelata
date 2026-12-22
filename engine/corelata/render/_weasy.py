"""The WeasyPrint side of the PDF render (CRL-172), imported only by `render.pdf` and only when a
PDF is rendered: importing WeasyPrint loads Pango and HarfBuzz, which a host may lack.

WeasyPrint 70 is pinned (`>=70,<71`) because four things here lean on its internals, each covered
by `tests/render/test_pdf.py` and the CI's veraPDF check:

- `Metadata` adds `pdfuaid:part="1"` to the XMP packet WeasyPrint writes for PDF/A-2a, with the
  PDF/A extension schema that declares that property (PDF/A-2 6.6.2.3).
- `mark_pagination_artifacts`, a `write_pdf` finisher, turns the page margin boxes' content (the
  repeated handling marking and "page N of M") into pagination artifacts. WeasyPrint tags it as
  ordinary content but leaves its structure elements out of the tree, since PDF 1.7 cannot hold
  an artifact there; PDF/UA-1 wants running heads and feet marked as artifacts.
- `Fetcher` hands WeasyPrint the vendored fonts and refuses every other URL, so a render reads
  nothing from the network or the host.
- `pydyf.md5` is replaced by one marked as not for security (CRL-281): pydyf hashes the file for
  its `/ID` with a plain `md5()`, which Python refuses when its OpenSSL runs in FIPS mode. The
  bytes are the same."""

from functools import partial
from hashlib import md5
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname
from xml.etree.ElementTree import SubElement, fromstring, register_namespace, tostring

import pydyf
from weasyprint import CSS, HTML
from weasyprint.pdf.metadata import NS, DocumentMetadata
from weasyprint.pdf.stream import Stream
from weasyprint.text.ffi import harfbuzz_subset
from weasyprint.text.fonts import FontConfiguration
from weasyprint.urls import FatalURLFetchingError, URLFetcher, URLFetcherResponse

__all__ = [
    "CSS",
    "HAS_HARFBUZZ_SUBSET",
    "HTML",
    "FatalURLFetchingError",
    "Fetcher",
    "FontConfiguration",
    "Metadata",
    "mark_pagination_artifacts",
]

# Without HarfBuzz's subsetter WeasyPrint subsets fonts with fontTools, which stamps each subset
# with the current time: the same report would not give the same bytes.
HAS_HARFBUZZ_SUBSET = harfbuzz_subset is not None

pydyf.md5 = partial(md5, usedforsecurity=False)

_EXT = {
    "pdfaExtension": "http://www.aiim.org/pdfa/ns/extension/",
    "pdfaSchema": "http://www.aiim.org/pdfa/ns/schema#",
    "pdfaProperty": "http://www.aiim.org/pdfa/ns/property#",
}
for _prefix, _uri in _EXT.items():
    register_namespace(_prefix, _uri)
_RDF = NS["rdf"]


def _el(parent, ns: str, name: str, text: str | None = None, **attrs: str):
    element = SubElement(parent, f"{{{ns}}}{name}", attrs)
    if text is not None:
        element.text = text
    return element


class Metadata(DocumentMetadata):
    """WeasyPrint's PDF/A-2a XMP packet, also declaring PDF/UA-1."""

    def generate_rdf_metadata(self, variant, version, conformance):  # noqa: ANN001 - WeasyPrint's
        rdf = fromstring(super().generate_rdf_metadata(variant, version, conformance))
        rdf[0].set(f"{{{NS['pdfuaid']}}}part", "1")  # beside pdfaid:part and conformance
        about = {f"{{{_RDF}}}about": ""}
        resource = {f"{{{_RDF}}}parseType": "Resource"}
        description = _el(rdf, _RDF, "Description", **about)
        schemas = _el(_el(description, _EXT["pdfaExtension"], "schemas"), _RDF, "Bag")
        schema = _el(schemas, _RDF, "li", **resource)
        _el(schema, _EXT["pdfaSchema"], "schema", "PDF/UA Universal Accessibility Schema")
        _el(schema, _EXT["pdfaSchema"], "namespaceURI", NS["pdfuaid"])
        _el(schema, _EXT["pdfaSchema"], "prefix", "pdfuaid")
        properties = _el(_el(schema, _EXT["pdfaSchema"], "property"), _RDF, "Seq")
        part = _el(properties, _RDF, "li", **resource)
        _el(part, _EXT["pdfaProperty"], "name", "part")
        _el(part, _EXT["pdfaProperty"], "valueType", "Integer")
        _el(part, _EXT["pdfaProperty"], "category", "internal")
        _el(
            part,
            _EXT["pdfaProperty"],
            "description",
            "Indicates, which part of ISO 14289 standard is followed",
        )
        return tostring(rdf, encoding="utf-8")


class Fetcher(URLFetcher):
    """Serves the files in `allowed` (resolved paths) and refuses every other URL; with
    `fail_on_errors` a refusal stops the render instead of leaving the resource out."""

    def __init__(self, allowed: frozenset[Path]) -> None:
        super().__init__(fail_on_errors=True)
        self._allowed = allowed

    def fetch(self, url, headers=None):  # noqa: ANN001 - WeasyPrint's signature
        parts = urlsplit(url)
        path = Path(url2pathname(parts.path)).resolve() if parts.scheme == "file" else None
        if path is None or path not in self._allowed:
            raise ValueError(f"the PDF render fetches nothing but its fonts: refused {url}")
        return URLFetcherResponse(url, path.read_bytes(), {"Content-Type": "font/ttf"})


def _number(reference: object) -> int:
    return int(bytes(reference).split()[0])  # b"12 0 R"


def _reachable(objects: list, root: pydyf.Dictionary) -> set[int]:
    """The object numbers of the structure elements reachable from the structure tree root."""
    seen: set[int] = set()
    stack = [root]
    while stack:
        for kid in stack.pop().get("K", ()):
            if isinstance(kid, bytes) and (n := _number(kid)) not in seen:
                seen.add(n)
                if isinstance(objects[n], dict) and objects[n].get("Type") == "/StructElem":
                    stack.append(objects[n])
    return seen


def mark_pagination_artifacts(document, pdf: pydyf.PDF) -> None:  # noqa: ANN001 - a finisher
    """Every marked-content sequence whose structure element is not in the structure tree (the
    margin boxes') becomes `/Artifact <</Type /Pagination>>`, and its parent tree entry null.
    A source reference's link annotation gets "Source N" as its description."""
    objects = pdf.objects
    root = objects[_number(pdf.catalog["StructTreeRoot"])]
    reachable = _reachable(objects, root)
    nums = objects[_number(root["ParentTree"])]["Nums"]
    pages = [objects[n] for n in pdf.pages["Kids"][::3]]
    for key, value in zip(nums[::2], nums[1::2], strict=True):
        if not isinstance(value, pydyf.Array):
            continue  # an annotation's entry
        orphans = {mcid for mcid, ref in enumerate(value) if _number(ref) not in reachable}
        if not orphans:
            continue
        for mcid in orphans:
            value[mcid] = "null"
        # A page's content and its groups share the page's tag map, so they are found by it.
        tags = objects[_number(pages[key]["Contents"])]._tags
        for stream in objects:
            if isinstance(stream, Stream) and stream._tags is tags:
                _to_artifacts(stream.stream, orphans)
    for annotation in objects:
        if isinstance(annotation, dict) and annotation.get("Subtype") == "/Link":
            dest = getattr(annotation.get("Dest"), "string", "")
            if dest.startswith("source-"):
                annotation["Contents"] = pydyf.String(f"Source {dest.removeprefix('source-')}")


def _to_artifacts(operators: list, mcids: set[int]) -> None:
    """`/<tag> <</MCID n>> BDC` for n in `mcids` -> `/Artifact <</Type /Pagination>> BDC`."""
    for i in range(len(operators) - 2):
        props = operators[i + 1]
        if operators[i + 2] == b"BDC" and isinstance(props, dict) and props.get("MCID") in mcids:
            operators[i] = "/Artifact"
            operators[i + 1] = pydyf.Dictionary({"Type": "/Pagination"})
