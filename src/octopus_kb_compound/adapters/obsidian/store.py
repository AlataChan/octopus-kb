from __future__ import annotations

import errno
import hashlib
import os
import stat
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Callable

import yaml

from octopus_kb_compound.adapters.base import PreparedWrite, TargetSnapshot, WriteReceipt
from octopus_kb_compound.adapters.obsidian.codec import (
    canonical_page_to_markdown,
    page_record_to_canonical,
)
from octopus_kb_compound.adapters.obsidian.paths import (
    require_obsidian_storage_ref,
    storage_ref_from_path,
)
from octopus_kb_compound.ckr.models import CanonicalPage, CanonicalRef, StorageRef
from octopus_kb_compound.ckr.operations import AddAliasOp, AppendLogOp, CanonicalOp, CreatePageOp
from octopus_kb_compound.frontmatter import parse_document
from octopus_kb_compound.links import build_alias_index, normalize_page_name
from octopus_kb_compound.models import PageRecord, VaultProfile
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.active import UNLEDGERED, load_view
from octopus_kb_compound.resolver import (
    VaultRootError,
    contained_destination,
    contained_leaf,
    is_revision_tree,
    require_inside,
    stat_stamp,
    vault_relative,
)


class FrontmatterNotRoundTrippableError(ValueError):
    """Raised when add_alias cannot safely round-trip a page's frontmatter."""


class ObsidianStore:
    """Filesystem-backed Obsidian adapter.

    This adapter keeps path-shaped storage refs explicit so existing CLI and
    audit contracts remain stable while callers migrate to CKR operations.
    """

    def __init__(self, root: str | Path, profile: VaultProfile | None = None, view=None):
        self.root = Path(root)
        self.profile = profile or load_vault_profile(self.root)
        self._view = view
        self._on_create_committed: Callable[[str, int, int], None] | None = None
        self._expected_before_hashes: dict[str, str | None] | None = None

    def list_pages(self) -> list[CanonicalPage]:
        return [
            page_record_to_canonical(page)
            for page in self.list_page_records()
        ]

    def list_page_records(self) -> list[PageRecord]:
        return self.view().pages

    def provenance_for(self, path: str) -> dict:
        return dict(self.view().provenance.get(path, UNLEDGERED))

    def view(self):
        if self._view is None:
            self._view = load_view(self.root, self.profile)
        return self._view

    def read_page(self, ref: CanonicalRef | StorageRef) -> CanonicalPage:
        if isinstance(ref, StorageRef):
            storage = require_obsidian_storage_ref(ref)
            raw = self.read_markdown(storage.locator)
            frontmatter, body = parse_document(raw)
            title = str(frontmatter.get("title") or Path(storage.locator).stem)
            return page_record_to_canonical(
                PageRecord(path=storage.locator, title=title, body=body, frontmatter=frontmatter)
            )

        matches = [
            page
            for page in self.list_pages()
            if page.ref.id == ref.id
            or normalize_page_name(page.ref.title or "") == normalize_page_name(ref.title or "")
        ]
        if len(matches) != 1:
            raise KeyError(f"canonical page not found: {ref.id}")
        return matches[0]

    def resolve_alias(self, term: str) -> CanonicalRef | None:
        pages = self.list_page_records()
        alias_index = build_alias_index(pages)
        title = alias_index.get(normalize_page_name(term))
        if title is None:
            return None
        candidates = [page for page in pages if page.title == title]
        if len(candidates) != 1:
            return None
        return page_record_to_canonical(candidates[0]).ref

    def read_markdown(self, locator: str) -> str:
        pinned = self.view().text_by_path.get(locator)
        if pinned is not None:
            return pinned
        target = require_inside(self.root, locator)
        relative = vault_relative(self.root, target)
        pinned = self.view().text_by_path.get(relative)
        if pinned is not None:
            return pinned
        if is_revision_tree(relative) or is_revision_tree(locator):
            raise VaultRootError("inactive_revision")
        return contained_leaf(self.root, target).read_text(encoding="utf-8", errors="replace")

    def markdown_by_path(self, pages: list[PageRecord]) -> dict[str, str]:
        return {page.path: self.read_markdown(page.path) for page in pages}

    def prepare_ops(self, ops: list[CanonicalOp]) -> PreparedWrite:
        content_by_path: dict[str, str] = {}
        snapshots: dict[str, TargetSnapshot] = {}
        seen_create_keys: set[str] = set()
        planned_keys: set[str] = set()
        create_locators: set[str] = set()
        for op in ops:
            if isinstance(op, AppendLogOp):
                rel_path = require_obsidian_storage_ref(op.target).locator
                dest = contained_destination(self.root, rel_path)
                current = content_by_path.get(rel_path)
                if current is None:
                    snap = _snapshot_target(dest)
                    snapshots[rel_path] = snap
                    current = snap.raw_bytes.decode("utf-8") if snap.exists and snap.raw_bytes is not None else ""
                if current and not current.endswith("\n"):
                    current += "\n"
                content_by_path[rel_path] = current + op.entry + "\n"
                planned_keys.add(_normalize_target_key(rel_path))
                continue

            if isinstance(op, CreatePageOp):
                storage = require_obsidian_storage_ref(op.page.storage)
                rel_path = storage.locator
                dest = contained_destination(self.root, rel_path)
                key = _normalize_target_key(rel_path)
                if key in seen_create_keys or key in planned_keys:
                    raise FileExistsError(f"duplicate create_page target: {rel_path}")
                if _destination_exists(dest):
                    raise FileExistsError(f"create_page target already exists: {rel_path}")
                seen_create_keys.add(key)
                planned_keys.add(key)
                create_locators.add(rel_path)
                snapshots[rel_path] = TargetSnapshot(exists=False, raw_bytes=None, before_sha256=None)
                content_by_path[rel_path] = canonical_page_to_markdown(op.page)
                continue

            if isinstance(op, AddAliasOp):
                rel_path = require_obsidian_storage_ref(op.target).locator
                dest = contained_destination(self.root, rel_path)
                current = content_by_path.get(rel_path)
                if current is None:
                    snap = _snapshot_target(dest)
                    if not snap.exists or snap.raw_bytes is None:
                        raise FileNotFoundError(dest)
                    snapshots[rel_path] = snap
                    try:
                        current = snap.raw_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise FrontmatterNotRoundTrippableError(
                            "frontmatter_not_round_trippable"
                        ) from exc
                content_by_path[rel_path] = safe_add_alias_render(current, op.alias)
                planned_keys.add(_normalize_target_key(rel_path))
                continue

            raise ValueError(f"unsupported canonical operation: {op!r}")

        created: list[StorageRef] = []
        modified: list[StorageRef] = []
        for rel_path in sorted(content_by_path):
            ref = storage_ref_from_path(rel_path)
            snap = snapshots[rel_path]
            if rel_path in create_locators or not snap.exists:
                created.append(ref)
            else:
                modified.append(ref)
        return PreparedWrite(
            content_by_path=content_by_path,
            created=created,
            modified=modified,
            snapshots=snapshots,
        )

    def apply_ops(
        self,
        ops: list[CanonicalOp],
        *,
        prepared: PreparedWrite | None = None,
        staged_dir: Path | None = None,
    ) -> WriteReceipt:
        from octopus_kb_compound.txn import guarded_replace

        prepared = prepared or self.prepare_ops(ops)
        resolved_destinations = {
            rel_path: contained_destination(self.root, rel_path)
            for rel_path in prepared.content_by_path
        }
        created_paths = {ref.locator for ref in prepared.created}
        for op in ops:
            if isinstance(op, CreatePageOp):
                created_paths.add(require_obsidian_storage_ref(op.page.storage).locator)

        for rel_path, content in prepared.content_by_path.items():
            destination = resolved_destinations[rel_path]
            is_create = rel_path in created_paths
            if is_create:
                expected: object = "absent"
            elif self._expected_before_hashes is not None and rel_path in self._expected_before_hashes:
                expected_sha = self._expected_before_hashes[rel_path]
                expected = "absent" if expected_sha is None else expected_sha
            elif rel_path in prepared.snapshots:
                snap = prepared.snapshots[rel_path]
                if snap.exists and not snap.before_sha256:
                    raise ValueError(f"missing_snapshot:{rel_path}")
                expected = "absent" if not snap.exists else snap.before_sha256
            else:
                raise ValueError(f"missing_snapshot:{rel_path}")

            payload = (
                (staged_dir / rel_path).read_bytes()
                if staged_dir is not None
                else content.encode("utf-8")
            )
            outcome = guarded_replace(destination, expected, payload)
            if not outcome.ok:
                if is_create or expected == "absent":
                    raise FileExistsError(f"stale_pre_image:{rel_path}")
                raise RuntimeError(f"stale_pre_image:{rel_path}")
            if is_create and self._on_create_committed is not None and outcome.dev_ino is not None:
                self._on_create_committed(rel_path, outcome.dev_ino[0], outcome.dev_ino[1])
        return WriteReceipt(
            created=list(prepared.created),
            modified=list(prepared.modified),
        )


class _UniqueKeyBaseLoader(yaml.BaseLoader):
    """PyYAML BaseLoader subclass that rejects duplicate or unhashable mapping keys."""

    def construct_mapping(self, node, deep: bool = False):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        mapping: dict = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unacceptable key (unhashable)",
                    key_node.start_mark,
                ) from exc
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_UniqueKeyBaseLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _UniqueKeyBaseLoader.construct_mapping,
)


def read_utf8_raw(path: Path) -> str:
    """Read UTF-8 text without universal-newline translation so CRLF is preserved."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc


def _split_frontmatter_raw(text: str) -> tuple[str, str]:
    if text.startswith("---\r\n"):
        pos = 5
    elif text.startswith("---\n"):
        pos = 4
    else:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    fm_start = pos
    while True:
        nl = text.find("\n", pos)
        if nl == -1:
            if text[pos:] == "---":
                return text[fm_start:pos], ""
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
        line_end = nl - 1 if nl > pos and text[nl - 1] == "\r" else nl
        if text[pos:line_end] == "---":
            return text[fm_start:pos], text[nl + 1 :]
        pos = nl + 1


def _has_yaml_comments(fm_text: str) -> bool:
    block_indent: int | None = None
    for line in fm_text.splitlines():
        if block_indent is not None:
            if line == "" or (len(line) - len(line.lstrip(" ")) > block_indent):
                continue
            block_indent = None

        stripped = line.lstrip(" ")
        if not stripped:
            continue
        if stripped.startswith("#"):
            return True

        in_single = False
        in_double = False
        escaped = False
        for idx, ch in enumerate(line):
            if in_double:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_double = False
                continue
            if in_single:
                if ch == "'":
                    in_single = False
                continue
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (idx == 0 or line[idx - 1] in (" ", "\t")):
                return True

        if ":" in line:
            _, rest = line.split(":", 1)
            val = rest.strip()
            if val and val[0] in ("|", ">"):
                block_indent = len(line) - len(stripped)
    return False


def safe_add_alias_render(original: str, alias: str) -> str:
    """Render an add_alias update and verify round-trip fidelity via PyYAML BaseLoader."""
    if original.startswith("\ufeff"):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    orig_fm_text, orig_body = _split_frontmatter_raw(original)
    if _has_yaml_comments(orig_fm_text):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    try:
        orig_fm = yaml.load(orig_fm_text, Loader=_UniqueKeyBaseLoader)
    except yaml.YAMLError as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc
    if not isinstance(orig_fm, dict):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    orig_aliases = orig_fm.get("aliases")
    if orig_aliases is None:
        old_aliases: list[str] = []
    elif isinstance(orig_aliases, list) and all(isinstance(item, str) for item in orig_aliases):
        old_aliases = list(orig_aliases)
    else:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
    expected_aliases = list(old_aliases) if alias in old_aliases else [*old_aliases, alias]

    parsed_fm, _ = parse_document(original)
    for key, orig_val in orig_fm.items():
        if (
            isinstance(orig_val, str)
            and orig_val.endswith("\n")
            and isinstance(parsed_fm.get(key), str)
            and parsed_fm[key] + "\n" == orig_val
        ):
            parsed_fm[key] = orig_val

    aliases = parsed_fm.get("aliases")
    if not isinstance(aliases, list):
        aliases = []
    if alias not in aliases:
        aliases.append(alias)
    parsed_fm["aliases"] = aliases

    candidate = f"---\n{_render_yaml_floor(parsed_fm)}---\n{orig_body}"

    cand_fm_text, cand_body = _split_frontmatter_raw(candidate)
    try:
        cand_fm = yaml.load(cand_fm_text, Loader=_UniqueKeyBaseLoader)
    except yaml.YAMLError as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc
    if not isinstance(cand_fm, dict):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    if cand_body.encode("utf-8") != orig_body.encode("utf-8"):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
    if cand_fm.get("aliases") != expected_aliases:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    orig_other = {k: v for k, v in orig_fm.items() if k != "aliases"}
    cand_other = {k: v for k, v in cand_fm.items() if k != "aliases"}
    if cand_other != orig_other:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    return candidate


def _render_page(frontmatter: dict, body: str) -> str:
    payload = _render_yaml_floor(frontmatter)
    if body and not body.endswith("\n"):
        body += "\n"
    return f"---\n{payload}---\n{body}"


def _render_yaml_floor(frontmatter: dict) -> str:
    lines: list[str] = []
    for key, value in frontmatter.items():
        if value is None:
            continue
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {_quote_scalar(item)}")
            continue
        text = str(value)
        if "\n" in text:
            body_text = text[:-1] if text.endswith("\n") else text
            lines.append(f"{key}: |")
            for subline in body_text.split("\n"):
                lines.append(f"  {subline}" if subline else "")
            continue
        lines.append(f"{key}: {_quote_scalar(text)}")
    return "\n".join(lines) + "\n"


def _quote_scalar(value) -> str:
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


_HARDLINK_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        errno.EPERM,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EXDEV,
    )
)


def _snapshot_target(dest: Path) -> TargetSnapshot:
    """Read ``dest`` once via ``O_NOFOLLOW`` with R4 stability check; capture bytes, SHA-256, and identity."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(dest, flags)
    except FileNotFoundError:
        return TargetSnapshot(exists=False, raw_bytes=None, before_sha256=None)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise VaultRootError("symlink_in_path") from exc
        raise
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise VaultRootError("outside_root")
        stamp_before = stat_stamp(st_before)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        if stat_stamp(os.fstat(fd)) != stamp_before:
            raise RuntimeError(f"unstable_read:{dest.name}")
    finally:
        os.close(fd)
    try:
        lst_after = os.lstat(dest)
    except FileNotFoundError as exc:
        raise RuntimeError(f"unstable_read:{dest.name}") from exc
    if (
        stat.S_ISLNK(lst_after.st_mode)
        or not stat.S_ISREG(lst_after.st_mode)
        or stat_stamp(lst_after) != stamp_before
    ):
        raise RuntimeError(f"unstable_read:{dest.name}")
    return TargetSnapshot(
        exists=True,
        raw_bytes=raw,
        before_sha256=hashlib.sha256(raw).hexdigest(),
        st_dev=st_before.st_dev,
        st_ino=st_before.st_ino,
    )


def _normalize_target_key(rel_path: str) -> str:
    return unicodedata.normalize("NFC", PurePosixPath(rel_path).as_posix()).casefold()


def _destination_exists(dest: Path) -> bool:
    if dest.is_symlink() or dest.exists():
        return True
    parent = dest.parent
    if parent.is_dir() and not parent.is_symlink():
        want = unicodedata.normalize("NFC", dest.name).casefold()
        try:
            for child in parent.iterdir():
                if unicodedata.normalize("NFC", child.name).casefold() == want:
                    return True
        except OSError:
            return False
    return False


def _exclusive_create_bytes(destination: Path, payload: bytes) -> tuple[int, int]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(destination, flags, 0o666)
    try:
        opened_stat = os.fstat(fd)
        dev_ino = (opened_stat.st_dev, opened_stat.st_ino)
    except Exception:
        os.close(fd)
        raise
    written_stamp: tuple[int, int, int, int, int] | None = None
    with os.fdopen(fd, "wb") as handle:
        try:
            handle.write(payload)
            handle.flush()
            written_stamp = stat_stamp(os.fstat(handle.fileno()))
            os.fsync(handle.fileno())
        except Exception:
            if written_stamp is not None:
                try:
                    fd_now = os.fstat(handle.fileno())
                    current_stat = os.lstat(destination)
                except OSError:
                    fd_now = None
                    current_stat = None
                if (
                    fd_now is not None
                    and current_stat is not None
                    and not stat.S_ISLNK(current_stat.st_mode)
                    and stat.S_ISREG(current_stat.st_mode)
                    and current_stat.st_nlink == 1
                    and stat_stamp(fd_now) == written_stamp
                    and stat_stamp(current_stat) == written_stamp
                ):
                    destination.unlink(missing_ok=True)
            raise
    return dev_ino
