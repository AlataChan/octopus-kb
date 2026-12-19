from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import errno
from fnmatch import fnmatch
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Iterable

from octopus_kb_compound.frontmatter import (
    FrontmatterError,
    has_frontmatter_delimiter,
    parse_document,
    render_frontmatter,
)
from octopus_kb_compound.models import PageMeta, VaultProfile
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.txn import guarded_replace, guarded_unlink


REQUIRED_FILES = ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md")
SUMMARY_MAX_CHARS = 160
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_THEMATIC_BREAK_RE = re.compile(r"([-*_])(?:\s*\1){2,}")
_TABLE_SEP_RE = re.compile(r"[\|\s:-]+")
_FENCE_OPEN_RE = re.compile(r"^([`~]{3,})")


class MigrationBoundaryError(ValueError):
    """Raised when migration encounters an unsafe output ancestor or target."""


class MigrationConflictError(RuntimeError):
    """Raised when a file changed concurrently during in-place migration or rollback."""

    def __init__(
        self,
        conflicts: list[str],
        message: str | None = None,
        *,
        backup_dir: str | None = None,
    ) -> None:
        self.conflicts = list(conflicts)
        self.backup_dir = backup_dir
        if message is None:
            joined = ", ".join(self.conflicts)
            suffix = f" (backups preserved in {backup_dir})" if backup_dir else ""
            message = f"migration_conflict: {joined}{suffix}"
        super().__init__(message)


@dataclass(slots=True)
class MigrationReport:
    missing_files: list[str] = field(default_factory=list)
    pages_missing_frontmatter: list[str] = field(default_factory=list)
    parse_failures: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    normalized_files: list[str] = field(default_factory=list)
    staging_dir: str | None = None
    backup_dir: str | None = None


@dataclass(slots=True)
class _PlannedWrite:
    rel: str
    target: Path
    existed: bool
    before_bytes: bytes | None
    before_sha: str | None
    before_mode: int | None
    after_bytes: bytes
    after_sha: str
    backup_dir: str | None = None
    dev_ino: tuple[int, int] | None = None


@dataclass(slots=True)
class _RollbackLedger:
    backup_root: Path
    committed_modified: list[_PlannedWrite] = field(default_factory=list)
    committed_created: list[_PlannedWrite] = field(default_factory=list)


def _is_excluded(relative: Path, profile: VaultProfile) -> bool:
    if not profile.exclude_globs:
        return False
    path_text = relative.as_posix()
    return any(fnmatch(path_text, pattern) for pattern in profile.exclude_globs)


def _validate_lang_override(lang: str | None) -> str | None:
    if lang is None:
        return None
    cleaned = lang.strip()
    if len(cleaned) < 2:
        raise ValueError(f"Invalid --lang value {lang!r}: must be at least 2 characters")
    return cleaned


def _check_eligible_markdown_file(
    root: Path,
    relative: Path,
    profile: VaultProfile,
) -> tuple[bool, str | None, os.stat_result | None]:
    """Single eligibility rule used by inspect, staging copy, backup, and write.

    A path is eligible iff: not hidden, not excluded by ``exclude_globs``, no symlink
    in any component below ``root``, a regular file, and ``st_nlink == 1``.
    """
    parts = relative.parts
    if not parts or any(part.startswith(".") for part in parts):
        return False, "hidden", None
    if _is_excluded(relative, profile):
        return False, "excluded", None

    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False, "unreadable", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False, "symlink_ancestor", None

    leaf = root / relative
    try:
        leaf_st = os.lstat(leaf)
    except OSError:
        return False, "unreadable", None
    if stat.S_ISLNK(leaf_st.st_mode):
        return False, "symlink", None
    if not stat.S_ISREG(leaf_st.st_mode):
        return False, "non_regular", None
    if leaf_st.st_nlink != 1:
        return False, "hardlink", None
    return True, None, leaf_st


def _read_eligible_bytes(
    root: Path,
    relative: Path,
    profile: VaultProfile,
) -> tuple[bytes, os.stat_result] | None:
    """Verify eligibility before opening, then read without following links or blocking."""
    eligible, _, leaf_st = _check_eligible_markdown_file(root, relative, profile)
    if not eligible or leaf_st is None:
        return None

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(root / relative, flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_nlink != 1
            or (fst.st_dev, fst.st_ino) != (leaf_st.st_dev, leaf_st.st_ino)
        ):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), fst
    except OSError:
        return None
    finally:
        os.close(fd)


def _iter_markdown_entries(root: Path, profile: VaultProfile) -> tuple[list[Path], list[str]]:
    """Walk ``root`` without following directory symlinks; return ``(eligible, skipped)``."""
    eligible: list[Path] = []
    skipped: list[str] = []
    stack: list[Path] = [Path()]

    while stack:
        rel_dir = stack.pop()
        abs_dir = root / rel_dir if rel_dir.parts else root
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if rel_dir.parts:
                skipped.append(rel_dir.as_posix())
            continue

        subdirs: list[Path] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            rel = rel_dir / name if rel_dir.parts else Path(name)
            if _is_excluded(rel, profile):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                if name.endswith(".md"):
                    skipped.append(rel.as_posix())
                continue

            if stat.S_ISLNK(st.st_mode):
                # Never descend into linked directories or read linked markdown files.
                if name.endswith(".md") or _symlink_targets_dir(entry.path):
                    skipped.append(rel.as_posix())
                continue
            if stat.S_ISDIR(st.st_mode):
                subdirs.append(rel)
                continue
            if not name.endswith(".md"):
                continue

            ok, reason, _ = _check_eligible_markdown_file(root, rel, profile)
            if ok:
                eligible.append(rel)
            elif reason not in ("hidden", "excluded"):
                skipped.append(rel.as_posix())

        for sub in reversed(subdirs):
            stack.append(sub)

    eligible.sort(key=lambda p: p.as_posix())
    skipped = sorted(set(skipped))
    return eligible, skipped


def _symlink_targets_dir(path: str | Path) -> bool:
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def _require_safe_ancestors(root: Path, rel_paths: Iterable[Path]) -> None:
    """Refuse if any existing ancestor below ``root`` is a symlink or not a directory."""
    checked: set[Path] = set()
    for rel in rel_paths:
        cur = root
        rel_acc = Path()
        for part in rel.parts[:-1]:
            rel_acc = rel_acc / part
            cur = cur / part
            if rel_acc in checked:
                continue
            checked.add(rel_acc)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            except OSError as exc:
                raise MigrationBoundaryError(
                    f"migration_unsafe_ancestor:{rel_acc.as_posix()}: {exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise MigrationBoundaryError(
                    f"migration_unsafe_ancestor:{rel_acc.as_posix()}"
                )


def _require_safe_dir_chain(root: Path, rel_dir: Path) -> None:
    """Check every component of ``rel_dir`` (including the leaf directory itself)."""
    _require_safe_ancestors(root, [rel_dir / "_placeholder"])


def _ensure_safe_dir(root: Path, rel_dir: Path) -> Path:
    """Create ``root / rel_dir`` component by component without following symlinks."""
    cur = root
    rel_acc = Path()
    for part in rel_dir.parts:
        rel_acc = rel_acc / part
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            os.mkdir(cur)
            continue
        except OSError as exc:
            raise MigrationBoundaryError(
                f"migration_unsafe_ancestor:{rel_acc.as_posix()}: {exc}"
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MigrationBoundaryError(f"migration_unsafe_ancestor:{rel_acc.as_posix()}")
    return cur


def _allocate_run_dir(parent: Path, timestamp: str) -> Path:
    """Exclusively allocate a fresh run directory even when two runs share a timestamp."""
    for attempt in range(128):
        name = timestamp if attempt == 0 else f"{timestamp}-{secrets.token_hex(4)}"
        candidate = parent / name
        try:
            os.mkdir(candidate)
        except FileExistsError:
            continue
        return candidate
    raise OSError(errno.EEXIST, f"could not allocate unique migration directory in {parent}")


def _required_file_state(root: Path, rel_text: str, profile: VaultProfile) -> str:
    """Return ``'excluded'``, ``'unsafe_ancestor'``, ``'missing'``, or ``'present'``."""
    rel = Path(rel_text)
    if _is_excluded(rel, profile):
        return "excluded"
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unsafe_ancestor"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return "unsafe_ancestor"
    try:
        os.lstat(root / rel)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unsafe_ancestor"
    return "present"


def inspect_vault_for_migration(root: str | Path) -> MigrationReport:
    root_path = Path(root)
    profile = load_vault_profile(root_path)
    report = MigrationReport()

    eligible, skipped = _iter_markdown_entries(root_path, profile)
    skipped_set = set(skipped)

    for req in REQUIRED_FILES:
        state = _required_file_state(root_path, req, profile)
        if state == "missing":
            report.missing_files.append(req)
        elif state == "unsafe_ancestor":
            parent_rel = Path(req).parent.as_posix()
            if parent_rel and parent_rel != ".":
                skipped_set.add(parent_rel)

    for relative in eligible:
        rel = relative.as_posix()
        read_res = _read_eligible_bytes(root_path, relative, profile)
        if read_res is None:
            skipped_set.add(rel)
            continue
        raw_bytes, _ = read_res
        raw = raw_bytes.decode("utf-8", errors="replace")
        try:
            parse_document(raw, strict=True)
        except FrontmatterError:
            report.parse_failures.append(rel)
            continue
        if not has_frontmatter_delimiter(raw):
            report.pages_missing_frontmatter.append(rel)

    report.skipped_files = sorted(skipped_set)
    return report


def normalize_vault(
    root: str | Path,
    *,
    apply: bool = False,
    in_place: bool = False,
    lang: str | None = None,
) -> MigrationReport:
    lang_override = _validate_lang_override(lang)
    root_path = Path(root)
    profile = load_vault_profile(root_path)
    report = inspect_vault_for_migration(root_path)
    if not apply or report.parse_failures:
        return report

    # Validate every output ancestor BEFORE creating any directory or touching any file.
    non_excluded_required = [Path(req) for req in REQUIRED_FILES if not _is_excluded(Path(req), profile)]
    migration_sub = Path(".octopus-kb-migration") / ("backups" if in_place else "staging")
    _require_safe_dir_chain(root_path, migration_sub)
    _require_safe_ancestors(
        root_path,
        [
            *non_excluded_required,
            *(Path(rel) for rel in report.pages_missing_frontmatter),
        ],
    )
    for req in report.missing_files:
        try:
            os.lstat(root_path / req)
        except FileNotFoundError:
            pass
        else:
            raise MigrationBoundaryError(f"migration_unsafe_target:{req}")

    timestamp = _timestamp()
    if in_place:
        backups_root = _ensure_safe_dir(root_path, Path(".octopus-kb-migration") / "backups")
        backup_dir = _allocate_run_dir(backups_root, timestamp)
        report.backup_dir = str(backup_dir)
        ledger = _RollbackLedger(backup_root=backup_dir)
        try:
            _apply_in_place(root_path, profile, report, ledger, lang_override=lang_override)
        except MigrationConflictError as exc:
            rollback_conflicts = _rollback(root_path, ledger)
            all_conflicts = _dedupe_preserve_order([*exc.conflicts, *rollback_conflicts])
            raise MigrationConflictError(all_conflicts, backup_dir=str(backup_dir)) from exc
        except OSError as exc:
            rollback_conflicts = _rollback(root_path, ledger)
            if rollback_conflicts:
                raise MigrationConflictError(rollback_conflicts, backup_dir=str(backup_dir)) from exc
            raise
        return report

    staging_root = _ensure_safe_dir(root_path, Path(".octopus-kb-migration") / "staging")
    staging_dir = _allocate_run_dir(staging_root, timestamp)
    report.staging_dir = str(staging_dir)
    _stage_normalized_tree(root_path, staging_dir, profile, report, lang_override=lang_override)
    return report


def render_migration_report(report: MigrationReport) -> str:
    lines: list[str] = []
    for path in report.missing_files:
        lines.append(f"missing_file\t{path}")
    for path in report.pages_missing_frontmatter:
        lines.append(f"missing_frontmatter\t{path}")
    for path in report.parse_failures:
        lines.append(f"parse_failure\t{path}")
    for path in report.skipped_files:
        lines.append(f"skipped_file\t{path}")
    for path in report.normalized_files:
        lines.append(f"normalized\t{path}")
    if report.staging_dir:
        lines.append(f"staging_dir\t{report.staging_dir}")
    if report.backup_dir:
        lines.append(f"backup_dir\t{report.backup_dir}")
    return "\n".join(lines)


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _ensure_exact_mode(
    path: Path,
    mode: int,
    *,
    dev_ino: tuple[int, int] | None = None,
) -> None:
    """Restore permission bits stripped by the process umask without ever widening first."""
    target_mode = mode & 0o777
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return
        if dev_ino is not None and (fst.st_dev, fst.st_ino) != dev_ino:
            return
        if (stat.S_IMODE(fst.st_mode) & 0o777) != target_mode:
            os.fchmod(fd, target_mode)
    finally:
        os.close(fd)


def _read_regular_bytes_and_ident(path: Path) -> tuple[bytes, tuple[int, int]] | None:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), (fst.st_dev, fst.st_ino)
    except OSError:
        return None
    finally:
        os.close(fd)


def _record_if_materialized(plan: _PlannedWrite, ledger: _RollbackLedger) -> None:
    """After an OSError from a write, record ``plan`` for rollback if target already holds our bytes."""
    snap = _read_regular_bytes_and_ident(plan.target)
    if snap is None:
        return
    actual_bytes, ident = snap
    if hashlib.sha256(actual_bytes).hexdigest() != plan.after_sha:
        return
    if plan.existed:
        ledger.committed_modified.append(plan)
    else:
        if plan.dev_ino is None or ident != plan.dev_ino:
            return
        ledger.committed_created.append(plan)


def _apply_in_place(
    root: Path,
    profile: VaultProfile,
    report: MigrationReport,
    ledger: _RollbackLedger,
    *,
    lang_override: str | None = None,
) -> None:
    plans: list[_PlannedWrite] = []
    for rel in report.pages_missing_frontmatter:
        read_res = _read_eligible_bytes(root, Path(rel), profile)
        if read_res is None:
            raise MigrationConflictError([rel], backup_dir=str(ledger.backup_root))
        before_bytes, fst = read_res
        before_mode = stat.S_IMODE(fst.st_mode) & 0o777
        raw = before_bytes.decode("utf-8", errors="replace")
        meta = _default_meta_for_path(Path(rel), raw, lang_override=lang_override)
        after_bytes = f"{render_frontmatter(meta)}\n{raw.rstrip()}\n".encode("utf-8")
        plans.append(
            _PlannedWrite(
                rel=rel,
                target=root / rel,
                existed=True,
                before_bytes=before_bytes,
                before_sha=hashlib.sha256(before_bytes).hexdigest(),
                before_mode=before_mode,
                after_bytes=after_bytes,
                after_sha=hashlib.sha256(after_bytes).hexdigest(),
                backup_dir=str(ledger.backup_root),
            )
        )
    for rel in report.missing_files:
        after_bytes = _default_required_file(rel, lang_override=lang_override).encode("utf-8")
        plans.append(
            _PlannedWrite(
                rel=rel,
                target=root / rel,
                existed=False,
                before_bytes=None,
                before_sha=None,
                before_mode=None,
                after_bytes=after_bytes,
                after_sha=hashlib.sha256(after_bytes).hexdigest(),
                backup_dir=str(ledger.backup_root),
            )
        )

    for plan in plans:
        parent_rel = Path(plan.rel).parent
        if parent_rel.parts:
            _ensure_safe_dir(root, parent_rel)
        if plan.existed:
            assert plan.before_bytes is not None and plan.before_mode is not None
            backup_rel = Path(plan.rel)
            if backup_rel.parent.parts:
                _ensure_safe_dir(ledger.backup_root, backup_rel.parent)
            backup_path = ledger.backup_root / backup_rel
            b_out = guarded_replace(
                backup_path,
                "absent",
                plan.before_bytes,
                create_mode=plan.before_mode,
            )
            if not b_out.ok:
                raise MigrationConflictError([plan.rel], backup_dir=str(ledger.backup_root))
            _ensure_exact_mode(backup_path, plan.before_mode, dev_ino=b_out.dev_ino)
        try:
            _replace_staged_file(plan)
        except OSError:
            _record_if_materialized(plan, ledger)
            raise
        if plan.existed:
            ledger.committed_modified.append(plan)
        else:
            ledger.committed_created.append(plan)
        report.normalized_files.append(plan.rel)


def _replace_staged_file(plan: _PlannedWrite) -> None:
    if plan.existed:
        assert plan.before_sha is not None and plan.before_mode is not None
        outcome = guarded_replace(
            plan.target,
            plan.before_sha,
            plan.after_bytes,
            create_mode=plan.before_mode,
        )
    else:
        def _on_created(ident: tuple[int, int] | None) -> None:
            plan.dev_ino = ident

        outcome = guarded_replace(
            plan.target,
            "absent",
            plan.after_bytes,
            create_mode=0o666,
            on_created=_on_created,
        )
    if not outcome.ok:
        raise MigrationConflictError(
            [plan.rel],
            f"migration_conflict:{plan.rel}:{outcome.reason}",
            backup_dir=plan.backup_dir,
        )
    plan.dev_ino = outcome.dev_ino
    if plan.existed and plan.before_mode is not None:
        _ensure_exact_mode(plan.target, plan.before_mode, dev_ino=outcome.dev_ino)


def _rollback(root: Path, ledger: _RollbackLedger) -> list[str]:
    """Restore only files committed by this call that still hold this call's bytes."""
    conflicts: list[str] = []
    for plan in reversed(ledger.committed_modified):
        assert plan.before_bytes is not None and plan.before_mode is not None
        try:
            outcome = guarded_replace(
                plan.target,
                plan.after_sha,
                plan.before_bytes,
                create_mode=plan.before_mode,
            )
            if outcome.ok:
                _ensure_exact_mode(plan.target, plan.before_mode, dev_ino=outcome.dev_ino)
        except OSError:
            conflicts.append(plan.rel)
            continue
        if not outcome.ok:
            conflicts.append(plan.rel)

    for plan in reversed(ledger.committed_created):
        if plan.dev_ino is None:
            conflicts.append(plan.rel)
            continue
        try:
            outcome = guarded_unlink(plan.target, plan.dev_ino, expected_sha=plan.after_sha)
        except OSError:
            conflicts.append(plan.rel)
            continue
        if not outcome.ok:
            conflicts.append(plan.rel)

    return conflicts


def _stage_normalized_tree(
    source_root: Path,
    staging_root: Path,
    profile: VaultProfile,
    report: MigrationReport,
    *,
    lang_override: str | None = None,
) -> None:
    """Copy eligible unchanged pages and write normalized/required pages exclusively into staging."""
    missing_fm_set = set(report.pages_missing_frontmatter)
    eligible, skipped = _iter_markdown_entries(source_root, profile)
    skipped_set = set(report.skipped_files) | set(skipped)

    for relative in eligible:
        rel = relative.as_posix()
        read_res = _read_eligible_bytes(source_root, relative, profile)
        if read_res is None:
            skipped_set.add(rel)
            continue
        raw_bytes, fst = read_res
        src_mode = stat.S_IMODE(fst.st_mode) & 0o777
        target = staging_root / relative
        if relative.parent.parts:
            _ensure_safe_dir(staging_root, relative.parent)
        if rel in missing_fm_set:
            raw = raw_bytes.decode("utf-8", errors="replace")
            meta = _default_meta_for_path(relative, raw, lang_override=lang_override)
            content = f"{render_frontmatter(meta)}\n{raw.rstrip()}\n".encode("utf-8")
            out = guarded_replace(target, "absent", content, create_mode=src_mode)
            if not out.ok:
                raise MigrationConflictError([rel])
            _ensure_exact_mode(target, src_mode, dev_ino=out.dev_ino)
            report.normalized_files.append(rel)
        else:
            out = guarded_replace(target, "absent", raw_bytes, create_mode=src_mode)
            if not out.ok:
                raise MigrationConflictError([rel])
            _ensure_exact_mode(target, src_mode, dev_ino=out.dev_ino)

    for rel in report.missing_files:
        relative = Path(rel)
        if relative.parent.parts:
            _ensure_safe_dir(staging_root, relative.parent)
        content = _default_required_file(rel, lang_override=lang_override).encode("utf-8")
        out = guarded_replace(staging_root / relative, "absent", content, create_mode=0o666)
        if not out.ok:
            raise MigrationConflictError([rel])
        report.normalized_files.append(rel)

    report.skipped_files = sorted(skipped_set)


def _detect_lang(text: str) -> str:
    cjk_count = len(_CJK_RE.findall(text))
    latin_count = len(_LATIN_WORD_RE.findall(text))
    return "zh" if cjk_count > latin_count else "en"


def _extract_summary(raw: str, title: str) -> str:
    text = raw[1:] if raw.startswith("\ufeff") else raw
    fence_char = ""
    fence_len = 0
    in_html_comment = False

    for line in text.splitlines():
        stripped = line.strip()
        if fence_char:
            if stripped.startswith(fence_char * fence_len) and set(stripped) == {fence_char}:
                fence_char = ""
                fence_len = 0
            continue
        fence_match = _FENCE_OPEN_RE.match(stripped)
        if fence_match is not None:
            fence_char = fence_match.group(1)[0]
            fence_len = len(fence_match.group(1))
            continue
        if in_html_comment:
            if "-->" in stripped:
                in_html_comment = False
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_html_comment = True
            continue
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if _THEMATIC_BREAK_RE.fullmatch(stripped):
            continue
        if stripped.startswith("!["):
            continue
        if "|" in stripped and "-" in stripped and _TABLE_SEP_RE.fullmatch(stripped):
            continue
        prose = " ".join(stripped.split())
        if prose:
            return prose[:SUMMARY_MAX_CHARS]
    fallback = title.strip() or "Untitled"
    return fallback[:SUMMARY_MAX_CHARS]


def _default_meta_for_path(
    path: Path,
    raw: str = "",
    *,
    lang_override: str | None = None,
) -> PageMeta:
    title = path.stem or path.name
    is_raw = bool(path.parts) and path.parts[0] == "raw"
    resolved_lang = lang_override if lang_override is not None else _detect_lang(raw)
    summary = _extract_summary(raw, title)
    if is_raw:
        return PageMeta(
            title=title,
            page_type="raw_source",
            lang=resolved_lang,
            role="raw_source",
            layer="source",
            tags=[],
            summary=summary,
        )
    return PageMeta(
        title=title,
        page_type="note",
        lang=resolved_lang,
        role="note",
        layer="wiki",
        tags=[],
        summary=summary,
    )


def _default_required_file(rel: str, *, lang_override: str | None = None) -> str:
    title = Path(rel).stem
    role = {"AGENTS.md": "schema", "wiki/INDEX.md": "index", "wiki/LOG.md": "log"}[rel]
    body = f"# {title}\n"
    resolved_lang = lang_override if lang_override is not None else _detect_lang(body)
    summary = _extract_summary(body, title)
    meta = PageMeta(
        title=title,
        page_type="meta",
        lang=resolved_lang,
        role=role,
        layer="wiki",
        tags=[],
        summary=summary,
    )
    return f"{render_frontmatter(meta)}\n{body}"


def _timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d%H%M%S")
