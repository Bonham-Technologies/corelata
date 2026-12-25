"""A cited passage in its source (CRL-315): the passages stored before and after it, as the
Claims tab opens them in place. Built from the run's stored source units alone, so a check run and
a run from before CRL-315 have it too."""

from pydantic import BaseModel, Field

from corelata.schema.document import BlockKind


class PassageHeader(BaseModel):
    """The first row's cell above a table cell."""

    text: str = Field(description="The heading's text, as ingested")
    suspect: bool = Field(description="It reads as an instruction to an AI system (CRL-137)")


class ContextPassage(BaseModel):
    """A passage as it stands in its source."""

    ref: str = Field(description="The passage, `<source_id>/<unit_id>`")
    locator: str = Field(
        description="Where it is in its source; a transcript cue's is its time. Empty for a hidden "
        "passage, whose locator can name a hidden worksheet"
    )
    kind: BlockKind
    text: str = Field(description="Its text, as ingested; empty for a hidden passage")
    hidden: bool = Field(
        description="The document hides this passage from its reader (CRL-137): it keeps its "
        "place, and neither its text nor its locator is sent"
    )
    suspect: bool = Field(description="It reads as an instruction to an AI system (CRL-137)")
    ocr: bool = Field(description="OCR read it from an image or a scanned page (CRL-95)")
    headers: list[PassageHeader] = Field(
        description="A Word table cell's column heading: the first row's cell in its column. "
        "Empty for a cell in the first row, for one whose heading is missing or hidden, and for "
        "every other passage (a spreadsheet or PDF table row carries its headings in its text)"
    )


class PassageContext(BaseModel):
    """`GET /api/runs/{run_id}/sources/{source_id}/passages/{unit_id}/context`: passages around
    one passage of a source, in document order. The passage itself is among them when both
    `before` and `after` were asked for, and left out when only one was."""

    source_id: str
    items: list[ContextPassage]
    more_before: bool = Field(description="The source has passages before these")
    more_after: bool = Field(description="The source has passages after these")
