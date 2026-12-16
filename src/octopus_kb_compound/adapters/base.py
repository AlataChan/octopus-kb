from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from octopus_kb_compound.ckr.models import CanonicalPage, CanonicalRef, StorageRef
from octopus_kb_compound.ckr.operations import CanonicalOp


@dataclass(slots=True)
class WriteReceipt:
    """Adapter write result in path/storage terms for audit compatibility."""

    created: list[StorageRef] = field(default_factory=list)
    modified: list[StorageRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, list[dict[str, str]]]:
        return {
            "created": [ref.to_dict() for ref in self.created],
            "modified": [ref.to_dict() for ref in self.modified],
        }


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    """Single-read pre-image snapshot captured during ``prepare_ops``."""

    exists: bool
    raw_bytes: bytes | None
    before_sha256: str | None
    st_dev: int | None = None
    st_ino: int | None = None


@dataclass(slots=True)
class PreparedWrite:
    """Adapter write plan prepared before audit-first commit."""

    content_by_path: dict[str, str]
    created: list[StorageRef] = field(default_factory=list)
    modified: list[StorageRef] = field(default_factory=list)
    snapshots: dict[str, TargetSnapshot] = field(default_factory=dict)


class KnowledgeStore(Protocol):
    """Protocol implemented by endpoint adapters."""

    def list_pages(self) -> list[CanonicalPage]:
        ...

    def read_page(self, ref: CanonicalRef | StorageRef) -> CanonicalPage:
        ...

    def resolve_alias(self, term: str) -> CanonicalRef | None:
        ...

    def prepare_ops(self, ops: list[CanonicalOp]) -> PreparedWrite:
        ...

    def apply_ops(
        self,
        ops: list[CanonicalOp],
        *,
        prepared: PreparedWrite | None = None,
        staged_dir: Path | None = None,
    ) -> WriteReceipt:
        """Internal write primitive called by the transaction layer (``txn.py``).

        Direct callers of ``ObsidianStore.apply_ops`` bypass the transaction lock,
        audit ledger, and single-open-transaction gate, and are outside the D9
        crash-recovery guarantee.
        """
        ...
