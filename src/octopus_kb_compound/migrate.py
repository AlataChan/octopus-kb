from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
import os
import re
import shutil
import tempfile

from octopus_kb_compound.frontmatter import FrontmatterError, parse_document, render_frontmatter
from octopus_kb_compound.models import PageMeta, VaultProfile
from octopus_kb_compound.profile import load_vault_profile


REQUIRED_FILES = ("AGENTS.md", "wiki/INDEX.md", "wiki/LOG.md")
SUMMARY_MAX_CHARS = 160
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_THEMATIC_BREAK_RE = re.compile(r"([-*_])(?:\s*\1){2,}")
_TABLE_SEP_RE = re.compile(r"[\|\s:-]+")
_FENCE_OPEN_RE = re.compile(r"^([`~]{3,})")


@dataclass(slots=True)
class MigrationReport:
    missing_files: list[str] = field(default_factory=list)
    pages_missing_frontmatter: list[str] = field(default_factory=list)
    parse_failures: list[str] = field(default_factory=list)
    normalized_files: list[str] = field(default_factory=list)
    staging_dir: str | None = None
    backup_dir: str | None = None


@dataclass(slots=True)
class _RollbackLedger:
    backup_root: Path
    modified: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)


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


def inspect_vault_for_migration(root: str | Path) -> MigrationReport:
    root_path = Path(root)
    profile = load_vault_profile(root_path)
    report = MigrationReport()
    report.missing_files = [
        path
        for path in REQUIRED_FILES
        if not _is_excluded(Path(path), profile) and not (root_path / path).exists()
    ]

    for path in sorted(root_path.rglob("*.md")):
        relative = path.relative_to(root_path)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if _is_excluded(relative, profile):
            continue
        rel = relative.as_posix()
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            frontmatter, _ = parse_document(raw, strict=True)
        except (OSError, FrontmatterError):
            report.parse_failures.append(rel)
            continue
        if not frontmatter:
            report.pages_missing_frontmatter.append(rel)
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

    timestamp = _timestamp()
    if in_place:
        backup_dir = root_path / ".octopus-kb-migration" / "backups" / timestamp
        report.backup_dir = str(backup_dir)
        ledger = _RollbackLedger(backup_root=backup_dir)
        try:
            _apply_in_place(root_path, report, ledger, lang_override=lang_override)
        except OSError:
            _rollback(root_path, ledger)
            raise
        return report

    staging_dir = root_path / ".octopus-kb-migration" / "staging" / timestamp
    report.staging_dir = str(staging_dir)
    _copy_markdown_tree(root_path, staging_dir, profile)
    _write_normalized_files(root_path, staging_dir, report, lang_override=lang_override)
    return report


def render_migration_report(report: MigrationReport) -> str:
    lines: list[str] = []
    for path in report.missing_files:
        lines.append(f"missing_file\t{path}")
    for path in report.pages_missing_frontmatter:
        lines.append(f"missing_frontmatter\t{path}")
    for path in report.parse_failures:
        lines.append(f"parse_failure\t{path}")
    for path in report.normalized_files:
        lines.append(f"normalized\t{path}")
    if report.staging_dir:
        lines.append(f"staging_dir\t{report.staging_dir}")
    if report.backup_dir:
        lines.append(f"backup_dir\t{report.backup_dir}")
    return "\n".join(lines)


def _apply_in_place(
    root: Path,
    report: MigrationReport,
    ledger: _RollbackLedger,
    *,
    lang_override: str | None = None,
) -> None:
    plans: list[tuple[Path, str, bool]] = []
    for rel in report.pages_missing_frontmatter:
        source = root / rel
        existed = source.exists()
        raw = source.read_text(encoding="utf-8", errors="replace") if existed else ""
        meta = _default_meta_for_path(Path(rel), raw, lang_override=lang_override)
        content = f"{render_frontmatter(meta)}\n{raw.rstrip()}\n"
        plans.append((source, content, existed))
    for rel in report.missing_files:
        target = root / rel
        plans.append((target, _default_required_file(rel, lang_override=lang_override), target.exists()))

    staged: list[tuple[Path, Path, bool]] = []
    try:
        for target, content, existed in plans:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".octopus-tmp",
                delete=False,
            )
            try:
                handle.write(content)
            finally:
                handle.close()
            staged.append((Path(handle.name), target, existed))
    except OSError:
        for tmp, _, _ in staged:
            _safe_unlink(tmp)
        raise

    try:
        for tmp, target, existed in staged:
            rel = target.relative_to(root).as_posix()
            if existed:
                backup = ledger.backup_root / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                ledger.modified.append(rel)
            else:
                ledger.created.append(rel)
            _replace_staged_file(tmp, target)
            report.normalized_files.append(rel)
    except OSError:
        for tmp, _, _ in staged:
            _safe_unlink(tmp)
        raise


def _replace_staged_file(tmp: Path, target: Path) -> None:
    os.replace(tmp, target)


def _rollback(root: Path, ledger: _RollbackLedger) -> None:
    for rel in ledger.modified:
        backup = ledger.backup_root / rel
        if backup.exists():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target)
    for rel in ledger.created:
        _safe_unlink(root / rel)
    for stray in root.rglob("*.octopus-tmp"):
        _safe_unlink(stray)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _write_normalized_files(
    source_root: Path,
    target_root: Path,
    report: MigrationReport,
    *,
    lang_override: str | None = None,
) -> None:
    for rel in report.pages_missing_frontmatter:
        source = source_root / rel
        target = target_root / rel
        raw = source.read_text(encoding="utf-8", errors="replace")
        meta = _default_meta_for_path(Path(rel), raw, lang_override=lang_override)
        content = f"{render_frontmatter(meta)}\n{raw.rstrip()}\n"
        _atomic_write(target, content)
        report.normalized_files.append(rel)

    for rel in report.missing_files:
        target = target_root / rel
        content = _default_required_file(rel, lang_override=lang_override)
        _atomic_write(target, content)
        report.normalized_files.append(rel)


def _copy_markdown_tree(source_root: Path, target_root: Path, profile: VaultProfile) -> None:
    for source in sorted(source_root.rglob("*.md")):
        relative = source.relative_to(source_root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if _is_excluded(relative, profile):
            continue
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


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
