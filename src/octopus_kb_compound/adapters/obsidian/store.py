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
from octopus_kb_compound.links import build_page_link_index, normalize_page_name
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
from octopus_kb_compound.yamlcodec import (
    compose_frontmatter,
    dump_alias_sequence,
    load_frontmatter,
    span_has_yaml_anchor_or_alias,
    span_has_yaml_comments,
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
        resolved = build_page_link_index(pages).resolve_target(term)
        if resolved is None:
            return None
        return page_record_to_canonical(resolved).ref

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


def read_utf8_raw(path: Path) -> str:
    """Read UTF-8 text without universal-newline translation so CRLF is preserved."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc


def _split_frontmatter_spans(text: str) -> tuple[int, int]:
    """Return ``(fm_start, fm_end)`` offsets of the YAML body inside ``text``."""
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
                return fm_start, pos
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
        line_end = nl - 1 if nl > pos and text[nl - 1] == "\r" else nl
        if text[pos:line_end] == "---":
            return fm_start, pos
        pos = nl + 1


def _typed_equal(left: object, right: object) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if list(left.keys()) != list(right.keys()):
            return False
        return all(_typed_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _typed_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def _block_seq_replace_end(
    fm_text: str,
    val_node: yaml.SequenceNode,
    *,
    root_col: int,
) -> int:
    """Compute replacement end offset for a block sequence value node.

    Preserves trailing blank lines and top-level comments belonging to subsequent
    keys (indented strictly less than the sequence's column), while keeping any
    inline or block-indented comments inside the replaced span so they are refused.
    """
    raw_end = val_node.end_mark.index
    if not val_node.value:
        return raw_end
    last_item = val_node.value[-1]
    last_end = last_item.end_mark.index
    if last_end >= raw_end:
        return raw_end

    if (
        isinstance(last_item, yaml.ScalarNode)
        and last_item.style in ("|", ">")
        and last_end > 0
        and fm_text[last_end - 1] == "\n"
    ):
        line_end = last_end
    else:
        nl = fm_text.find("\n", last_end, raw_end)
        line_end = (nl + 1) if nl != -1 else raw_end

    if line_end >= raw_end:
        return raw_end

    val_col = val_node.start_mark.column
    tail = fm_text[line_end:raw_end]
    for line in tail.splitlines():
        stripped = line.lstrip(" ")
        if not stripped:
            continue
        indent = len(line) - len(stripped)
        if not stripped.startswith("#"):
            return raw_end
        if val_col <= root_col or indent >= val_col:
            return raw_end
    return line_end


def _find_root_key_pair(
    root: yaml.MappingNode | None,
    target_key: str,
) -> tuple[yaml.Node, yaml.Node] | None:
    if root is None:
        return None
    for key_node, value_node in root.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == target_key:
            return key_node, value_node
    return None


def safe_add_alias_render(original: str, alias: str) -> str:
    """Surgically update only the ``aliases`` span in frontmatter without re-dumping."""
    has_bom = original.startswith("\ufeff")
    raw_text = original[1:] if has_bom else original

    fm_start, fm_end = _split_frontmatter_spans(raw_text)
    orig_fm_text = raw_text[fm_start:fm_end]
    eol = "\r\n" if ("\r\n" in raw_text[:fm_start] or "\r\n" in orig_fm_text) else "\n"

    try:
        list(yaml.scan(orig_fm_text, Loader=yaml.BaseLoader))
        root, orig_fm, _ = compose_frontmatter(orig_fm_text, empty_value_as_list=True)
    except (yaml.YAMLError, ValueError) as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc

    orig_aliases = orig_fm.get("aliases")
    if orig_aliases is None:
        old_aliases: list[str] = []
    elif isinstance(orig_aliases, list) and all(isinstance(item, str) for item in orig_aliases):
        old_aliases = list(orig_aliases)
    else:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
    expected_aliases = list(old_aliases) if alias in old_aliases else [*old_aliases, alias]

    pair = _find_root_key_pair(root, "aliases")
    root_col = root.start_mark.column if root is not None else 0

    if pair is None:
        if root is not None and root.flow_style:
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
        span_start = span_end = len(orig_fm_text)
        indent = " " * root_col
        item_indent = " " * (root_col + 2)
        block_lines = dump_alias_sequence(expected_aliases, flow_style=False).split("\n")
        prefix_nl = (
            eol
            if orig_fm_text and not orig_fm_text.endswith(("\n", "\r"))
            else ""
        )
        replacement = (
            f"{prefix_nl}{indent}aliases:{eol}"
            + eol.join(f"{item_indent}{line}" for line in block_lines)
            + eol
        )
    else:
        key_node, val_node = pair
        if val_node.start_mark.index < key_node.end_mark.index:
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

        if isinstance(val_node, yaml.ScalarNode):
            if val_node.style is not None or val_node.value != "":
                raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
            if root is not None and root.flow_style:
                span_start = val_node.start_mark.index
                span_end = val_node.end_mark.index
                replacement = dump_alias_sequence(expected_aliases, flow_style=True)
            else:
                nl = orig_fm_text.find("\n", val_node.end_mark.index)
                key_col = key_node.start_mark.column
                item_indent = " " * (key_col + 2)
                block_lines = dump_alias_sequence(expected_aliases, flow_style=False).split("\n")
                rendered_items = eol.join(f"{item_indent}{line}" for line in block_lines) + eol
                if nl != -1:
                    span_start = span_end = nl + 1
                    replacement = rendered_items
                else:
                    span_start = span_end = len(orig_fm_text)
                    replacement = eol + rendered_items
        elif isinstance(val_node, yaml.SequenceNode) and val_node.flow_style:
            span_start = val_node.start_mark.index
            span_end = val_node.end_mark.index
            replacement = dump_alias_sequence(expected_aliases, flow_style=True)
        elif isinstance(val_node, yaml.SequenceNode):
            if not val_node.value:
                raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
            span_start = val_node.start_mark.index
            span_end = _block_seq_replace_end(orig_fm_text, val_node, root_col=root_col)
            val_col = val_node.start_mark.column
            ends_with_nl = orig_fm_text[span_start:span_end].endswith("\n")
            block_lines = dump_alias_sequence(expected_aliases, flow_style=False).split("\n")
            replacement = eol.join(
                [block_lines[0], *(" " * val_col + line for line in block_lines[1:])]
            )
            if ends_with_nl:
                replacement += eol
        else:
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    try:
        if span_has_yaml_comments(orig_fm_text, span_start, span_end):
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
        if span_has_yaml_anchor_or_alias(orig_fm_text, span_start, span_end):
            raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")
    except yaml.YAMLError as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc

    new_fm_text = orig_fm_text[:span_start] + replacement + orig_fm_text[span_end:]
    prefix = "\ufeff" if has_bom else ""
    candidate = f"{prefix}{raw_text[:fm_start]}{new_fm_text}{raw_text[fm_end:]}"

    cand_raw = candidate[1:] if has_bom else candidate
    cand_fm_start, cand_fm_end = _split_frontmatter_spans(cand_raw)
    cand_fm_text = cand_raw[cand_fm_start:cand_fm_end]
    try:
        list(yaml.scan(cand_fm_text, Loader=yaml.BaseLoader))
        cand_fm = load_frontmatter(cand_fm_text, empty_value_as_list=True)
    except (yaml.YAMLError, ValueError) as exc:
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable") from exc

    if cand_raw[cand_fm_end:].encode("utf-8") != raw_text[fm_end:].encode("utf-8"):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    expected_fm = dict(orig_fm)
    expected_fm["aliases"] = list(expected_aliases)
    if not _typed_equal(cand_fm, expected_fm):
        raise FrontmatterNotRoundTrippableError("frontmatter_not_round_trippable")

    return candidate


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


def _exclusive_create_bytes(
    destination: Path,
    payload: bytes,
    *,
    create_mode: int | None = None,
    exact_mode: bool = False,
    on_created: Callable[[tuple[int, int] | None], None] | None = None,
) -> tuple[int, int]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    open_mode = 0o666 if create_mode is None else create_mode
    fd = os.open(destination, flags, open_mode)
    try:
        opened_stat = os.fstat(fd)
        dev_ino = (opened_stat.st_dev, opened_stat.st_ino)
    except Exception:
        os.close(fd)
        if on_created is not None:
            on_created(None)
        raise
    if on_created is not None:
        on_created(dev_ino)
    written_stamp: tuple[int, int, int, int, int] | None = None
    with os.fdopen(fd, "wb") as handle:
        try:
            if exact_mode and create_mode is not None:
                target_mode = create_mode & 0o777
                if (stat.S_IMODE(opened_stat.st_mode) & 0o777) != target_mode:
                    os.fchmod(handle.fileno(), target_mode)
            handle.write(payload)
            handle.flush()
            written_stamp = stat_stamp(os.fstat(handle.fileno()))
            os.fsync(handle.fileno())
        except Exception:
            if on_created is None and written_stamp is not None:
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
