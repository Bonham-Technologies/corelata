"""CRL-3: modules that moved to bonham-keel keep their old import paths (R-CRL3-13), Corelata's
`Product` names what Corelata already uses, and the installed wheel is the pinned one."""

import re
import tomllib
from importlib.metadata import version
from pathlib import Path

import bonham_keel
import pytest
from bonham_keel import logs as shared_logs
from bonham_keel import records, text

import corelata.schema
from corelata import logs
from corelata import text as corelata_text
from corelata.product import PRODUCT
from corelata.schema import common, doctor

PIN = re.compile(
    r"bonham-keel\[[a-z,]+\] @ https://github\.com/Bonham-Technologies/bonham-keel/releases/"
    r"download/v(?P<version>\d+\.\d+\.\d+)/bonham_keel-(?P=version)-py3-none-any\.whl"
)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (common.LLMCallRecord, records.LLMCallRecord),
        (common.Usage, records.Usage),
        (corelata.schema.LLMCallRecord, records.LLMCallRecord),
        (corelata.schema.Usage, records.Usage),
        (doctor.CheckStatus, records.CheckStatus),
        (doctor.DoctorCheck, records.DoctorCheck),
        (doctor.DoctorReport, records.DoctorReport),
        (corelata.schema.DoctorReport, records.DoctorReport),
        (corelata_text.clean_text, text.clean_text),
        (logs.JsonFormatter, shared_logs.JsonFormatter),
        (logs.remove_json_logging, shared_logs.remove_json_logging),
    ],
)
def test_old_import_paths_name_the_shared_objects(old, new):
    assert old is new


def test_the_product_names_what_corelata_already_uses():
    from corelata.worker.app import QUEUE

    assert PRODUCT.name == "corelata" and PRODUCT.display_name == "Corelata"
    assert PRODUCT.env("CONFIG") == "CORELATA_CONFIG"
    assert PRODUCT.backends_group == "corelata.backends"
    assert PRODUCT.ingestors_group == "corelata.ingestors"
    assert PRODUCT.queue_name == QUEUE
    assert PRODUCT.logger_name == "corelata"
    assert PRODUCT.header("Proxy-Secret") == "X-Corelata-Proxy-Secret"


def pinned_version(pyproject: Path) -> str:
    deps = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
    [pin] = [d for d in deps if d.startswith("bonham-keel")]
    found = PIN.fullmatch(pin)
    assert found, f"{pyproject}: {pin!r} is not a bonham-keel release wheel (R-CRL3-6)"
    return found["version"]


def test_the_installed_bonham_keel_is_the_pinned_release():
    pinned = pinned_version(Path(__file__).resolve().parents[1] / "pyproject.toml")
    assert version("bonham-keel") == bonham_keel.__version__ == pinned
