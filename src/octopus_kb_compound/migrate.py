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
from octopus_kb_compound.resolver import stat_stamp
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
    """Raised when a file changed concurrently or cannot be safely rolled back."""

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
class _SnapPage:
    rel: str
    raw_bytes: bytes
    sha256: str
    mode: int
    dev_ino: tuple[int, int]
    needs_frontmatter: bool


@dataclass(slots=True)
class MigrationReport:
    missing_files: list[str] = field(default_factory=list)
    pages_missing_frontmatter: list[str] = field(default_factory=list)
    parse_failures: list[str] = field(default_factory=list)
    inspection_failures: list[str] = field(default_factory=list)
    inspection_failure_reasons: dict[str, str] = field(default_factory=dict)
    skipped_files: list[str] = field(default_factory=list)
    normalized_files: list[str] = field(default_factory=list)
    staging_dir: str | None = None
    backup_dir: str | None = None
    _snapshot: list[_SnapPage] = field(default_factory=list, repr=False, compare=False)


@dataclass(slots=True)
class _RollbackLedger:
    backup_root: Path
    published: list[_PlannedWrite] = field(default_factory=list)
    in_progress: _PlannedWrite | None = None


@dataclass(slots=True)
class _PlannedWrite:
    rel: str
    target: Path
    existed: bool
    before_bytes: bytes | None
    before_sha: str | None
    before_mode: int | None
    before_dev_ino: tuple[int, int] | None
    after_bytes: bytes
    after_sha: str
    backup_dir: str | None = None
    ledger: _RollbackLedger | None = None
    published_dev_ino: tuple[int, int] | None = None
    created_in_progress: bool = False
    created_dev_ino: tuple[int, int] | None = None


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


def _symlink_targets_dir(path: str | Path) -> bool:
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def _read_snapshot_file(
    path: Path, expected_ident: tuple[int, int]
) -> tuple[str, tuple[bytes, os.stat_result] | None]:
    """Read one enumerated regular markdown file without following links or blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return ("skip" if exc.errno == errno.ELOOP else "unreadable"), None
    try:
        fst_before = os.fstat(fd)
        if not stat.S_ISREG(fst_before.st_mode) or fst_before.st_nlink != 1:
            return "skip", None
        if (fst_before.st_dev, fst_before.st_ino) != expected_ident:
            return "changed_during_read", None
        stamp_before = stat_stamp(fst_before)
        chunks: list[bytes] = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        data = b"".join(chunks)
        fst_after = os.fstat(fd)
        if (
            stat_stamp(fst_after) != stamp_before
            or len(data) != fst_before.st_size
            or len(data) != fst_after.st_size
        ):
            return "changed_during_read", None
        return "ok", (data, fst_after)
    except OSError:
        return "unreadable", None
    finally:
        os.close(fd)


def _extract_frontmatter_header_bytes(raw_bytes: bytes) -> tuple[bool, bytes | None]:
    """Return ``(has_opener, header_bytes_or_none)`` without decoding the page body."""
    body = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
    normalized = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if not normalized.startswith(b"---\n"):
        return False, None
    lines = normalized.split(b"\n")
    for idx, line in enumerate(lines[1:], start=1):
        if line == b"---":
            return True, b"\n".join(lines[: idx + 1]) + b"\n"
    return True, None


def _classify_page_bytes(raw_bytes: bytes) -> str:
    """Return ``'has_frontmatter'``, ``'needs_frontmatter'``, ``'parse_failure'``, or ``'not_utf8'``."""
    has_opener, header_bytes = _extract_frontmatter_header_bytes(raw_bytes)
    if has_opener:
        if header_bytes is None:
            try:
                raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return "not_utf8"
            return "parse_failure"
        try:
            header_text = header_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return "not_utf8"
        try:
            parse_document(header_text, strict=True)
        except FrontmatterError:
            return "parse_failure"
        return "has_frontmatter"
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return "not_utf8"
    try:
        parse_document(raw, strict=True)
    except FrontmatterError:
        return "parse_failure"
    return "has_frontmatter" if has_frontmatter_delimiter(raw) else "needs_frontmatter"


def _required_file_state(root: Path, rel_text: str, profile: VaultProfile) -> str:
    """Return ``'excluded'``, ``'unsafe_ancestor'``, ``'inspection_failure'``, ``'missing'``, or ``'present'``."""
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
            return "inspection_failure"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return "unsafe_ancestor"
    try:
        os.lstat(root / rel)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "inspection_failure"
    return "present"


def _scan_vault(root: Path, profile: VaultProfile) -> MigrationReport:
    """Enumerate, read, and classify the vault in a single link-safe snapshot."""
    report = MigrationReport()
    skipped: set[str] = set()
    failure_reasons: dict[str, str] = {}
    stack: list[Path] = [Path()]

    while stack:
        rel_dir = stack.pop()
        abs_dir = root / rel_dir if rel_dir.parts else root
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            failure_reasons[rel_dir.as_posix() if rel_dir.parts else "."] = "unreadable"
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
                failure_reasons[rel.as_posix()] = "unreadable"
                continue

            if stat.S_ISLNK(st.st_mode):
                if name.endswith(".md") or _symlink_targets_dir(entry.path):
                    skipped.add(rel.as_posix())
                continue
            if stat.S_ISDIR(st.st_mode):
                subdirs.append(rel)
                continue
            if not name.endswith(".md"):
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                skipped.add(rel.as_posix())
                continue

            rel_text = rel.as_posix()
            status, payload = _read_snapshot_file(root / rel, (st.st_dev, st.st_ino))
            if status == "skip":
                skipped.add(rel_text)
                continue
            if status != "ok" or payload is None:
                failure_reasons[rel_text] = status
                continue

            raw_bytes, fst = payload
            kind = _classify_page_bytes(raw_bytes)
            if kind == "parse_failure":
                report.parse_failures.append(rel_text)
                continue
            if kind == "not_utf8":
                failure_reasons[rel_text] = "not_utf8"
                continue

            needs_fm = kind == "needs_frontmatter"
            if needs_fm:
                report.pages_missing_frontmatter.append(rel_text)
            report._snapshot.append(
                _SnapPage(
                    rel=rel_text,
                    raw_bytes=raw_bytes,
                    sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    mode=stat.S_IMODE(fst.st_mode) & 0o777,
                    dev_ino=(fst.st_dev, fst.st_ino),
                    needs_frontmatter=needs_fm,
                )
            )

        stack.extend(reversed(subdirs))

    for req in REQUIRED_FILES:
        state = _required_file_state(root, req, profile)
        if state == "missing":
            report.missing_files.append(req)
        elif state == "unsafe_ancestor":
            parent_rel = Path(req).parent.as_posix()
            if parent_rel and parent_rel != ".":
                skipped.add(parent_rel)
        elif state == "inspection_failure":
            failure_reasons.setdefault(req, "unreadable")

    report.pages_missing_frontmatter.sort()
    report.parse_failures.sort()
    report.inspection_failures = sorted(failure_reasons)
    report.inspection_failure_reasons = {
        path: failure_reasons[path] for path in report.inspection_failures
    }
    report.skipped_files = sorted(skipped)
    report._snapshot.sort(key=lambda page: page.rel)
    return report


def _walk_safe_dir(root: Path, rel_dir: Path, *, create: bool, checked: set[Path] | None = None) -> Path:
    """Verify (and optionally create) ``root / rel_dir`` component by component without following symlinks."""
    cur = root
    rel_acc = Path()
    for part in rel_dir.parts:
        rel_acc = rel_acc / part
        cur = cur / part
        if checked is not None and rel_acc in checked:
            continue
        if checked is not None:
            checked.add(rel_acc)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                break
            try:
                os.mkdir(cur)
                continue
            except FileExistsError:
                st = os.lstat(cur)
        except OSError as exc:
            raise MigrationBoundaryError(
                f"migration_unsafe_ancestor:{rel_acc.as_posix()}: {exc}"
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MigrationBoundaryError(f"migration_unsafe_ancestor:{rel_acc.as_posix()}")
    return cur


def _require_safe_ancestors(root: Path, rel_paths: Iterable[Path]) -> None:
    """Refuse if any existing ancestor below ``root`` is a symlink or not a directory."""
    checked: set[Path] = set()
    for rel in rel_paths:
        if rel.parent.parts:
            _walk_safe_dir(root, rel.parent, create=False, checked=checked)


def _allocate_run_dir(parent: Path, timestamp: str) -> Path:
    """Exclusively allocate a private (0700) run directory even on same-second runs."""
    for attempt in range(128):
        name = timestamp if attempt == 0 else f"{timestamp}-{secrets.token_hex(4)}"
        candidate = parent / name
        try:
            os.mkdir(candidate, 0o700)
        except FileExistsError:
            continue
        return candidate
    raise OSError(errno.EEXIST, f"could not allocate unique migration directory in {parent}")


def inspect_vault_for_migration(root: str | Path) -> MigrationReport:
    root_path = Path(root)
    return _scan_vault(root_path, load_vault_profile(root_path))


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
    if not apply or report.parse_failures or report.inspection_failures:
        report._snapshot.clear()
        return report

    # Validate every output ancestor BEFORE creating any directory or touching any file.
    non_excluded_required = [
        Path(req) for req in REQUIRED_FILES if not _is_excluded(Path(req), profile)
    ]
    migration_sub = Path(".octopus-kb-migration") / ("backups" if in_place else "staging")
    _require_safe_ancestors(
        root_path,
        [
            migration_sub / "_placeholder",
            *non_excluded_required,
            *(Path(rel) for rel in report.pages_missing_frontmatter),
        ],
    )
    for req in report.missing_files:
        try:
            os.lstat(root_path / req)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise MigrationBoundaryError(f"migration_unsafe_target:{req}: {exc}") from exc
        else:
            raise MigrationBoundaryError(f"migration_unsafe_target:{req}")

    timestamp = _timestamp()
    try:
        if in_place:
            backups_root = _walk_safe_dir(root_path, migration_sub, create=True)
            backup_dir = _allocate_run_dir(backups_root, timestamp)
            report.backup_dir = str(backup_dir)
            ledger = _RollbackLedger(backup_root=backup_dir)
            try:
                _apply_in_place(root_path, report, ledger, lang_override=lang_override)
            except Exception as exc:
                rollback_conflicts = _rollback(ledger)
                if isinstance(exc, MigrationConflictError):
                    all_conflicts = list(dict.fromkeys([*exc.conflicts, *rollback_conflicts]))
                    raise MigrationConflictError(all_conflicts, backup_dir=str(backup_dir)) from exc
                if rollback_conflicts:
                    raise MigrationConflictError(
                        rollback_conflicts, backup_dir=str(backup_dir)
                    ) from exc
                raise
            return report

        staging_root = _walk_safe_dir(root_path, migration_sub, create=True)
        staging_dir = _allocate_run_dir(staging_root, timestamp)
        report.staging_dir = str(staging_dir)
        _stage_normalized_tree(staging_dir, report, lang_override=lang_override)
        return report
    finally:
        report._snapshot.clear()


def render_migration_report(report: MigrationReport) -> str:
    lines = [
        f"{tag}\t{path}"
        for tag, paths in (
            ("missing_file", report.missing_files),
            ("missing_frontmatter", report.pages_missing_frontmatter),
            ("parse_failure", report.parse_failures),
        )
        for path in paths
    ]
    for path in report.inspection_failures:
        reason = report.inspection_failure_reasons.get(path, "unreadable")
        lines.append(f"inspection_failure\t{path}\t{reason}")
    for tag, paths in (
        ("skipped_file", report.skipped_files),
        ("normalized", report.normalized_files),
    ):
        lines.extend(f"{tag}\t{path}" for path in paths)
    if report.staging_dir:
        lines.append(f"staging_dir\t{report.staging_dir}")
    if report.backup_dir:
        lines.append(f"backup_dir\t{report.backup_dir}")
    return "\n".join(lines)


def _normalized_bytes(rel: str, raw_bytes: bytes, *, lang_override: str | None) -> bytes:
    raw = raw_bytes.decode("utf-8")
    body = raw[1:] if raw.startswith("\ufeff") else raw
    meta = _default_meta_for_path(Path(rel), body, lang_override=lang_override)
    return f"{render_frontmatter(meta)}\n{body.rstrip()}\n".encode("utf-8")


def _apply_in_place(
    root: Path,
    report: MigrationReport,
    ledger: _RollbackLedger,
    *,
    lang_override: str | None = None,
) -> None:
    backup_dir_str = str(ledger.backup_root)
    plans: list[_PlannedWrite] = []
    for snap in report._snapshot:
        if not snap.needs_frontmatter:
            continue
        after_bytes = _normalized_bytes(snap.rel, snap.raw_bytes, lang_override=lang_override)
        plans.append(
            _PlannedWrite(
                rel=snap.rel,
                target=root / snap.rel,
                existed=True,
                before_bytes=snap.raw_bytes,
                before_sha=snap.sha256,
                before_mode=snap.mode,
                before_dev_ino=snap.dev_ino,
                after_bytes=after_bytes,
                after_sha=hashlib.sha256(after_bytes).hexdigest(),
                backup_dir=backup_dir_str,
                ledger=ledger,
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
                before_dev_ino=None,
                after_bytes=after_bytes,
                after_sha=hashlib.sha256(after_bytes).hexdigest(),
                backup_dir=backup_dir_str,
                ledger=ledger,
            )
        )

    for plan in plans:
        parent_rel = Path(plan.rel).parent
        if parent_rel.parts:
            _walk_safe_dir(root, parent_rel, create=True)
        if plan.existed:
            assert plan.before_bytes is not None and plan.before_mode is not None
            if parent_rel.parts:
                _walk_safe_dir(ledger.backup_root, parent_rel, create=True)
            backup_path = ledger.backup_root / plan.rel
            b_out = guarded_replace(
                backup_path,
                "absent",
                plan.before_bytes,
                create_mode=plan.before_mode,
                exact_mode=True,
            )
            if not b_out.ok:
                raise MigrationConflictError([plan.rel], backup_dir=backup_dir_str)

        ledger.in_progress = plan
        try:
            _replace_staged_file(plan)
        finally:
            if ledger.in_progress is plan and not plan.created_in_progress:
                ledger.in_progress = None
        report.normalized_files.append(plan.rel)


def _replace_staged_file(plan: _PlannedWrite) -> None:
    def _on_published(ident: tuple[int, int]) -> None:
        plan.published_dev_ino = ident
        if plan.ledger is not None:
            plan.ledger.published.append(plan)
            plan.ledger.in_progress = None

    if plan.existed:
        assert plan.before_sha is not None and plan.before_mode is not None
        outcome = guarded_replace(
            plan.target,
            plan.before_sha,
            plan.after_bytes,
            create_mode=plan.before_mode,
            exact_mode=True,
            expected_ident=plan.before_dev_ino,
            expected_mode=plan.before_mode,
            on_published=_on_published,
        )
    else:
        def _on_created(ident: tuple[int, int] | None) -> None:
            plan.created_in_progress = True
            plan.created_dev_ino = ident

        outcome = guarded_replace(
            plan.target,
            "absent",
            plan.after_bytes,
            create_mode=0o666,
            on_created=_on_created,
            on_published=_on_published,
        )
    if not outcome.ok:
        raise MigrationConflictError(
            [plan.rel],
            f"migration_conflict:{plan.rel}:{outcome.reason}",
            backup_dir=plan.backup_dir,
        )


def _undo_entry(plan: _PlannedWrite) -> bool:
    """Undo one write only when recorded identity, content, and (for modified pages) mode match."""
    if plan.existed:
        if plan.published_dev_ino is None:
            return False
        assert plan.before_bytes is not None and plan.before_mode is not None
        return guarded_replace(
            plan.target,
            plan.after_sha,
            plan.before_bytes,
            create_mode=plan.before_mode,
            exact_mode=True,
            expected_ident=plan.published_dev_ino,
            expected_mode=plan.before_mode,
        ).ok
    ident = plan.published_dev_ino if plan.published_dev_ino is not None else plan.created_dev_ino
    if ident is None:
        return False
    return guarded_unlink(plan.target, ident, expected_sha=plan.after_sha).ok


def _rollback(ledger: _RollbackLedger) -> list[str]:
    """Undo in-progress and published writes in strict reverse publication order."""
    to_undo = list(reversed(ledger.published))
    if ledger.in_progress is not None and ledger.in_progress.created_in_progress:
        to_undo.insert(0, ledger.in_progress)
    conflicts: list[str] = []
    for plan in to_undo:
        try:
            ok = _undo_entry(plan)
        except OSError:
            ok = False
        if not ok:
            conflicts.append(plan.rel)
    return list(dict.fromkeys(conflicts))


def _stage_normalized_tree(
    staging_root: Path,
    report: MigrationReport,
    *,
    lang_override: str | None = None,
) -> None:
    """Write the single snapshot's unchanged, normalized, and required pages into staging."""
    for snap in report._snapshot:
        relative = Path(snap.rel)
        target = staging_root / relative
        if relative.parent.parts:
            _walk_safe_dir(staging_root, relative.parent, create=True)
        payload = (
            _normalized_bytes(snap.rel, snap.raw_bytes, lang_override=lang_override)
            if snap.needs_frontmatter
            else snap.raw_bytes
        )
        out = guarded_replace(
            target, "absent", payload, create_mode=snap.mode, exact_mode=True
        )
        if not out.ok:
            raise MigrationConflictError([snap.rel])
        if snap.needs_frontmatter:
            report.normalized_files.append(snap.rel)

    for rel in report.missing_files:
        relative = Path(rel)
        if relative.parent.parts:
            _walk_safe_dir(staging_root, relative.parent, create=True)
        content = _default_required_file(rel, lang_override=lang_override).encode("utf-8")
        out = guarded_replace(staging_root / relative, "absent", content, create_mode=0o666)
        if not out.ok:
            raise MigrationConflictError([rel])
        report.normalized_files.append(rel)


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
        if (
            not stripped
            or stripped.startswith("#")
            or _THEMATIC_BREAK_RE.fullmatch(stripped)
            or stripped.startswith("![")
            or ("|" in stripped and "-" in stripped and _TABLE_SEP_RE.fullmatch(stripped))
        ):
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
    return PageMeta(
        title=title,
        page_type="raw_source" if is_raw else "note",
        lang=resolved_lang,
        role="raw_source" if is_raw else "note",
        layer="source" if is_raw else "wiki",
        tags=[],
        summary=summary,
    )


def _default_required_file(rel: str, *, lang_override: str | None = None) -> str:
    title = Path(rel).stem
    role = {"AGENTS.md": "schema", "wiki/INDEX.md": "index", "wiki/LOG.md": "log"}[rel]
    body = f"# {title}\n"
    resolved_lang = lang_override if lang_override is not None else _detect_lang(body)
    meta = PageMeta(
        title=title,
        page_type="meta",
        lang=resolved_lang,
        role=role,
        layer="wiki",
        tags=[],
        summary=_extract_summary(body, title),
    )
    return f"{render_frontmatter(meta)}\n{body}"


def _timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d%H%M%S")
