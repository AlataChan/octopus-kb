"""Read-only drift detection helpers for eval runs."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import warnings
from pathlib import Path
from typing import Any

from octopus_kb_compound.resolver import VaultRootError, contained_leaf

_NON_APPLIED_STATUSES = frozenset({"pending", "rolled_back", "rolled_back_with_conflicts"})


def compute_stale_pages(vault: Path | str) -> list[str]:
    """Return pages whose recorded raw-source SHA no longer matches the vault."""

    root = Path(vault).resolve()
    managed_dir = root / ".octopus-kb"
    audit_dir = managed_dir / "audit"
    for check_dir in (managed_dir, audit_dir):
        try:
            dir_st = os.lstat(check_dir)
        except FileNotFoundError:
            return []
        except OSError as exc:
            warnings.warn(f"skipping unreadable audit directory {check_dir}: {exc}")
            return []
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            warnings.warn(f"skipping linked or non-directory audit path: {check_dir}")
            return []

    try:
        with os.scandir(audit_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        warnings.warn(f"skipping unreadable audit directory {audit_dir}: {exc}")
        return []

    stale: set[str] = set()
    for dir_entry in entries:
        if not dir_entry.name.endswith(".json"):
            continue
        entry_path = audit_dir / dir_entry.name
        try:
            est = os.lstat(entry_path)
        except OSError as exc:
            warnings.warn(f"skipping unreadable audit entry {entry_path}: {exc}")
            continue
        if stat.S_ISLNK(est.st_mode) or not stat.S_ISREG(est.st_mode):
            warnings.warn(f"skipping linked or non-regular audit entry: {entry_path}")
            continue

        entry = _load_audit_entry(entry_path, expected_ident=(est.st_dev, est.st_ino))
        if entry is None:
            continue

        status = entry.get("status")
        if isinstance(status, str) and status in _NON_APPLIED_STATUSES:
            continue
        if not isinstance(status, str) or status != "applied":
            warnings.warn(
                f"skipping audit entry with missing or unknown status ({status!r}): {entry_path}"
            )
            continue

        source = entry.get("source")
        applied_pages = entry.get("applied_pages")
        if not isinstance(source, dict) or not isinstance(applied_pages, list):
            warnings.warn(f"skipping audit entry with missing source/applied_pages: {entry_path}")
            continue

        source_path = source.get("path")
        recorded_sha = source.get("sha256")
        if not isinstance(source_path, str) or not isinstance(recorded_sha, str):
            warnings.warn(f"skipping audit entry with invalid source fields: {entry_path}")
            continue

        candidate = Path(source_path)
        try:
            raw_path = contained_leaf(root, candidate if candidate.is_absolute() else root / candidate)
        except VaultRootError as exc:
            if exc.reason != "not_found":
                warnings.warn(f"skipping audit entry with source path outside vault: {entry_path}")
            continue
        if not raw_path.is_file():
            continue

        current_sha = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        if current_sha != recorded_sha:
            stale.update(str(path) for path in applied_pages)

    return sorted(stale)


def _load_audit_entry(
    path: Path,
    *,
    expected_ident: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        warnings.warn(f"skipping unreadable or linked audit entry {path}: {exc}")
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (
            expected_ident is not None and (fst.st_dev, fst.st_ino) != expected_ident
        ):
            warnings.warn(f"skipping linked or non-regular audit entry: {path}")
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw_text = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        warnings.warn(f"skipping unreadable audit entry {path}: {exc}")
        return None
    finally:
        os.close(fd)

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        warnings.warn(f"skipping unreadable audit entry {path}: {exc}")
        return None
    if not isinstance(data, dict):
        warnings.warn(f"skipping non-object audit entry: {path}")
        return None
    return data
