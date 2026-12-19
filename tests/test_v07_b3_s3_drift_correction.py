"""RED-first regression tests for v0.7 batch 3 S3 item 1 (eval/drift.py S2 correction)."""

from __future__ import annotations

import hashlib
import json
import warnings
from pathlib import Path

from octopus_kb_compound.eval.drift import compute_stale_pages


def _write_audit(audit_dir: Path, name: str, payload: dict) -> None:
    (audit_dir / name).write_text(json.dumps(payload), encoding="utf-8")


def test_drift_skips_unhashable_and_non_string_statuses_with_warning_and_reads_later_audits(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    (vault / "raw").mkdir(parents=True)
    audit_dir = vault / ".octopus-kb" / "audit"
    audit_dir.mkdir(parents=True)

    raw_file = vault / "raw" / "source.md"
    raw_file.write_text("updated content\n", encoding="utf-8")
    old_sha = hashlib.sha256(b"original content\n").hexdigest()

    # Non-string / unhashable statuses ordered lexically BEFORE the real applied audit.
    malformed_cases = [
        ("01-list.json", ["applied"]),
        ("02-object.json", {"state": "applied"}),
        ("03-number.json", 42),
        ("04-null.json", None),
    ]
    for filename, bad_status in malformed_cases:
        _write_audit(
            audit_dir,
            filename,
            {
                "status": bad_status,
                "source": {"path": "raw/source.md", "sha256": old_sha},
                "applied_pages": [f"wiki/{filename}.md"],
            },
        )

    # Control: valid non-applied statuses should remain silent.
    for idx, non_applied in enumerate(("pending", "rolled_back", "rolled_back_with_conflicts"), start=5):
        _write_audit(
            audit_dir,
            f"0{idx}-{non_applied}.json",
            {
                "status": non_applied,
                "source": {"path": "raw/source.md", "sha256": old_sha},
                "applied_pages": [f"wiki/{non_applied}.md"],
            },
        )

    # Later valid applied audit that MUST still be read after the bad entries.
    _write_audit(
        audit_dir,
        "09-applied.json",
        {
            "status": "applied",
            "source": {"path": "raw/source.md", "sha256": old_sha},
            "applied_pages": ["wiki/RealStale.md"],
        },
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        stale = compute_stale_pages(vault)

    assert stale == ["wiki/RealStale.md"]
    msgs = [str(w.message) for w in caught]
    assert len(msgs) == len(malformed_cases), msgs
    for filename, _ in malformed_cases:
        assert any(
            "skipping audit entry with missing or unknown status" in m and filename in m
            for m in msgs
        ), msgs
