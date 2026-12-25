"""The operator guide keeps up with the settings and limits it documents (CRL-287)."""

from pathlib import Path

import pytest
from pydantic import BaseModel

from corelata.audit_log import QUEUE_SIZE, Outcome
from corelata.config import AuditConfig, AuthConfig, RetryConfig
from corelata.groups import MAX_GROUP_LENGTH, MAX_GROUPS

GUIDE = (Path(__file__).resolve().parents[2] / "docs" / "operator-guide.md").read_text(
    encoding="utf-8"
)


@pytest.mark.parametrize(
    ("section", "model"), [("auth", AuthConfig), ("audit", AuditConfig), ("retry", RetryConfig)]
)
def test_the_guide_names_every_key_of_the_section(section: str, model: type[BaseModel]):
    # read from the model, so a key added later fails here until the guide names it
    missing = [
        f"{section}.{field}" for field in model.model_fields if f"`{section}.{field}`" not in GUIDE
    ]
    assert not missing, f"docs/operator-guide.md does not name {', '.join(missing)}"


def test_the_guide_states_the_group_limits_and_the_audit_outcomes():
    assert f"at most {MAX_GROUPS} groups, each at most {MAX_GROUP_LENGTH} characters" in GUIDE
    assert f"{QUEUE_SIZE:,} events" in GUIDE
    assert not [o.value for o in Outcome if f"`{o.value}`" not in GUIDE]
