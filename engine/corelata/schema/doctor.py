"""`corelata doctor` results (spec §10.1 GET /system/doctor, §10.2). The records live in
bonham-keel (CRL-3): change them there, not here."""

from bonham_keel.records import CheckStatus, DoctorCheck, DoctorReport

__all__ = ["CheckStatus", "DoctorCheck", "DoctorReport"]
