"""How structured input is handed to agents: a marker line followed by pretty JSON."""

import json
from typing import Any

INPUT_MARKER = "INPUT_JSON:"
# The schema spelled out after the input for a server that does not enforce it (CRL-247)
SCHEMA_LEAD = "\n\nRespond with one JSON object that matches this JSON Schema:\n"


def render_input(payload: dict[str, Any]) -> str:
    return f"{INPUT_MARKER}\n{json.dumps(payload, ensure_ascii=False, indent=2)}"


def render_schema(schema: dict[str, Any]) -> str:
    """The text after the input that spells out `schema` (CRL-247)."""
    return SCHEMA_LEAD + json.dumps(schema, ensure_ascii=False)


def _spelled_schema(text: str) -> bool:
    if not text.startswith(SCHEMA_LEAD):
        return False
    try:
        return isinstance(json.loads(text[len(SCHEMA_LEAD) :]), dict)
    except ValueError:
        return False


def parse_input(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """The input of the first user message that has one. The JSON object after the marker may be
    followed by the schema spelled out for a `json_object` or `none` server (CRL-247) and nothing
    else: any other text after it is a ValueError, as a missing input is (CRL-261)."""
    for message in messages:
        content = message.get("content") or ""
        if message.get("role") == "user" and INPUT_MARKER in content:
            text = content.split(INPUT_MARKER, 1)[1].lstrip()
            payload, end = json.JSONDecoder().raw_decode(text)
            rest = text[end:]
            if rest.strip() and not _spelled_schema(rest):
                raise ValueError(f"text after the {INPUT_MARKER[:-1]} object: {rest[:60]!r}")
            return payload
    raise ValueError(f"no {INPUT_MARKER} block in messages")
