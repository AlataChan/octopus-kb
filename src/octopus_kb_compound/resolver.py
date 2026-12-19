"""Trusted tenant-root resolution.

``OCTOPUS_KB_TENANT`` is the deployment tenant. ``OCTOPUS_KB_VAULTS`` is JSON
mapping ``vault_id`` to ``{"root", "allowed_access_labels"}``.

When ``OCTOPUS_KB_VAULTS`` is unset, the path the caller gave is the only
root, and existing single-vault CLI usage keeps working. When the variable
is set, enforcement is strict: ``realpath`` must land inside a configured
root. ``..``, absolute paths, and symlinks are all resolved before that check.
The filesystem under those roots is trusted only for this service account.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import unicodedata
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from typing import Any

from octopus_kb_compound.proposals import ValidateInputError, ValidateRuntimeError


MANAGED_DIR = ".octopus-kb"
_REVISION_TREES = {"activations", "revisions", "staging"}
_CONTROL_WRITE_NAMESPACES = (
    "txn",
    "audit",
    "inbox",
    "rejections",
    "deferred",
    "locks",
    "lineage",
    "proposals",
    "interpretations",
    "part-propose",
    "legacy-quarantine",
)
_CONTROL_INPLACE_NAMESPACES = frozenset({"locks", "lineage", "legacy-quarantine"})


class VaultRootError(Exception):
    """A path escaped the trusted roots. ``reason`` is the public name."""

    def __init__(self, reason: str = "outside_root") -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ConfiguredVault:
    vault_id: str
    root: Path
    allowed_access_labels: tuple[str, ...]


def deployment_tenant() -> str:
    """Tenant from deployment config. Never taken from an envelope."""
    value = os.environ.get("OCTOPUS_KB_TENANT", "default")
    return value or "default"


def configured_vaults() -> dict[str, ConfiguredVault] | None:
    """``None`` means the variable is unset and single-vault mode is in force."""
    raw = os.environ.get("OCTOPUS_KB_VAULTS")
    if raw is None:
        return None
    if not raw.strip():
        raise VaultRootError("vaults_unconfigured")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VaultRootError("vaults_unconfigured") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise VaultRootError("vaults_unconfigured")
    table: dict[str, ConfiguredVault] = {}
    for vault_id, entry in parsed.items():
        if not isinstance(vault_id, str) or not vault_id:
            raise VaultRootError("vaults_unconfigured")
        if not isinstance(entry, dict):
            raise VaultRootError("vaults_unconfigured")
        root = entry.get("root")
        labels = entry.get("allowed_access_labels")
        if not isinstance(root, str) or not root:
            raise VaultRootError("vaults_unconfigured")
        if not isinstance(labels, list) or not labels or not all(isinstance(item, str) and item for item in labels):
            raise VaultRootError("vaults_unconfigured")
        table[vault_id] = ConfiguredVault(vault_id, Path(root).resolve(), tuple(labels))
    return table


def require_mcp_mapping() -> None:
    """MCP serving needs a vault map. The CLI does not call this."""
    if configured_vaults() is not None:
        return
    if os.environ.get("OCTOPUS_KB_ALLOW_UNMAPPED") == "1":
        warnings.warn(
            "OCTOPUS_KB_VAULTS is unset; MCP is serving because OCTOPUS_KB_ALLOW_UNMAPPED=1",
            RuntimeWarning,
            stacklevel=2,
        )
        return
    warnings.warn(
        "OCTOPUS_KB_VAULTS is unset; refusing to serve MCP tools",
        RuntimeWarning,
        stacklevel=2,
    )
    raise SystemExit(2)


def resolve_vault_id(vault_id: str) -> ConfiguredVault:
    table = configured_vaults()
    if table is None or vault_id not in table:
        raise VaultRootError("vault_unconfigured")
    return table[vault_id]


def is_managed_path(path: str | Path) -> bool:
    """True when ``path`` is the managed tree or a file inside it."""
    return MANAGED_DIR in Path(path).parts


def is_revision_tree(path: str | Path) -> bool:
    """True for activation, revision, and staging leaves, not scratch files."""
    parts = Path(path).parts
    if MANAGED_DIR not in parts:
        return False
    index = parts.index(MANAGED_DIR)
    return len(parts) > index + 1 and parts[index + 1] in _REVISION_TREES


def vault_relative(root: str | Path, candidate: str | Path) -> str:
    """Real path of ``candidate`` relative to ``root``, after the leaf check."""
    boundary = Path(root).resolve()
    raw = Path(candidate)
    leaf = raw if raw.is_absolute() else boundary / raw
    return contained_leaf(boundary, leaf).relative_to(boundary).as_posix()


def resolve_vault(vault: str | Path) -> Path:
    """Return the real vault path, or raise ``VaultRootError``."""
    resolved = Path(vault).resolve()
    if is_managed_path(resolved):
        raise VaultRootError("managed_root")
    table = configured_vaults()
    if table is None:
        return resolved
    if any(_contained(resolved, item.root) for item in table.values()):
        return resolved
    raise VaultRootError("outside_root")


def require_inside(vault: str | Path, candidate: str | Path) -> Path:
    """Resolve ``candidate`` and require it to stay inside the vault root."""
    root = resolve_vault(vault)
    raw = Path(candidate)
    target = raw.resolve() if raw.is_absolute() else (Path(vault) / raw).resolve()
    boundary = root if configured_vaults() is not None else Path(vault).resolve()
    if not _contained(target, boundary):
        raise VaultRootError("outside_root")
    return target


def contained_leaf(root: str | Path, candidate: str | Path) -> Path:
    """Real path of one leaf that stays inside ``root``.

    Call this before reading the leaf. An escaping symlink, a broken link,
    and any other path whose realpath leaves ``root`` raise
    ``VaultRootError("outside_root")`` and are not opened. A missing
    non-symlink leaf inside ``root`` raises ``VaultRootError("not_found")``.
    """
    boundary = Path(root).resolve()
    raw = Path(candidate)
    if not raw.is_absolute():
        raw = boundary / raw
    try:
        target = raw.resolve(strict=True)
    except FileNotFoundError as exc:
        try:
            non_strict = raw.resolve(strict=False)
        except OSError:
            raise VaultRootError("outside_root") from exc
        if not _contained(non_strict, boundary):
            raise VaultRootError("outside_root") from exc
        if raw.is_symlink():
            raise VaultRootError("outside_root") from exc
        cur = boundary
        try:
            rel_parts = raw.relative_to(boundary).parts
        except ValueError:
            rel_parts = ()
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                raise VaultRootError("outside_root") from exc
        raise VaultRootError("not_found") from exc
    except OSError as exc:
        raise VaultRootError("outside_root") from exc
    if not _contained(target, boundary):
        raise VaultRootError("outside_root")
    return target


def is_canonical_rel_path(path: str) -> bool:
    """Return True iff ``path`` is a canonical relative POSIX NFC path."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path or path.endswith("/"):
        return False
    if any(seg in ("", ".", "..") for seg in path.split("/")):
        return False
    if unicodedata.normalize("NFC", path) != path:
        return False
    return PurePosixPath(path).as_posix() == path


def find_inconsistent_dir_case(
    targets: Iterable[str],
    vault_root: Path | None = None,
) -> tuple[str, str] | None:
    """Return ``(a, b)`` if target parent dir prefixes differ in case within ``targets`` or vs disk."""
    seen: dict[str, str] = {}
    root_real = Path(vault_root).resolve() if vault_root is not None else None
    dir_cache: dict[Path, list[tuple[str, str]]] = {}

    for target in targets:
        if not is_canonical_rel_path(target):
            continue
        parts = target.split("/")
        if len(parts) < 2:
            continue
        parents = parts[:-1]
        for depth in range(1, len(parents) + 1):
            prefix = "/".join(parents[:depth])
            key = prefix.casefold()
            prev = seen.get(key)
            if prev is not None and prev != prefix:
                return prev, prefix
            seen[key] = prefix
        if root_real is None:
            continue
        cur = root_real
        for idx, seg in enumerate(parents):
            entries = dir_cache.get(cur)
            if entries is None:
                try:
                    with os.scandir(cur) as it:
                        entries = [
                            (e.name, unicodedata.normalize("NFC", e.name))
                            for e in sorted(it, key=lambda e: e.name)
                            if e.is_dir(follow_symlinks=False)
                        ]
                except (FileNotFoundError, NotADirectoryError):
                    break
                dir_cache[cur] = entries
            seg_cf = seg.casefold()
            exact_raw = next((r for r, n in entries if n == seg), None)
            if exact_raw is None:
                diff_nfc = next((n for _, n in entries if n.casefold() == seg_cf), None)
                if diff_nfc is not None:
                    return "/".join([*parents[:idx], diff_nfc]), "/".join(parents[: idx + 1])
                break
            cur = cur / exact_raw
    return None


def normalize_rel_path(path: str) -> str:
    """Normalise a relative POSIX path to canonical NFC form for ledger/recovery comparison."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        raise ValueError(f"invalid_ledger_path: {path!r}")
    if path.startswith("/") or path.endswith("/"):
        raise ValueError(f"invalid_ledger_path: {path}")
    if ".." in path.split("/"):
        raise ValueError(f"invalid_ledger_path: {path}")
    pure = PurePosixPath(unicodedata.normalize("NFC", path))
    if pure.is_absolute():
        raise ValueError(f"invalid_ledger_path: {path}")
    norm = pure.as_posix()
    if norm in ("", ".") or not is_canonical_rel_path(norm):
        raise ValueError(f"invalid_ledger_path: {path}")
    return norm


def contained_destination(root: str | Path, rel: str | Path) -> Path:
    """Validate and resolve a write destination inside ``root / 'wiki'``.

    Resolves the deepest existing parent strictly, requires that parent to stay
    inside ``root`` and ``wiki/`` (when under ``wiki/``), and rejects any symlink
    component along the path or at the leaf itself.
    """
    boundary = Path(root).resolve()
    rel_str = rel.as_posix() if isinstance(rel, Path) else str(rel)
    if not rel_str or "\x00" in rel_str or "\\" in rel_str:
        raise VaultRootError("outside_root")
    pure = PurePosixPath(rel_str)
    if pure.is_absolute():
        raise VaultRootError("outside_root")
    parts = pure.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise VaultRootError("outside_root")
    if any(part.startswith(".") for part in parts):
        raise VaultRootError("outside_root")

    # Walk every component to reject symlinks before any mkdir or write.
    cur = boundary
    for idx, part in enumerate(parts):
        cur = cur / part
        if cur.is_symlink():
            try:
                target_real = cur.resolve()
            except (OSError, RuntimeError) as exc:
                raise VaultRootError("outside_root") from exc
            if not _contained(target_real, boundary):
                raise VaultRootError("outside_root")
            wiki_dir = boundary / "wiki"
            if not _contained(target_real, wiki_dir):
                raise VaultRootError("outside_wiki")
            raise VaultRootError("symlink_in_path")
        if idx < len(parts) - 1 and cur.exists() and not cur.is_dir():
            raise VaultRootError("outside_root")

    if len(parts) < 2 or parts[0] != "wiki":
        raise VaultRootError("outside_wiki")

    # Find deepest existing parent strictly, then join remaining non-existent parts.
    candidate = boundary.joinpath(*parts)
    trailing: list[str] = [parts[-1]]
    parent = candidate.parent
    while not parent.exists():
        trailing.append(parent.name)
        if parent == boundary or parent.parent == parent:
            raise VaultRootError("outside_root")
        parent = parent.parent

    try:
        real_parent = parent.resolve(strict=True)
    except OSError as exc:
        raise VaultRootError("outside_root") from exc
    if not _contained(real_parent, boundary):
        raise VaultRootError("outside_root")

    wiki_path = boundary / "wiki"
    if wiki_path.is_symlink():
        raise VaultRootError("outside_root")
    if wiki_path.exists():
        if not wiki_path.is_dir():
            raise VaultRootError("outside_wiki")
        wiki_real = wiki_path.resolve(strict=True)
        if not _contained(wiki_real, boundary):
            raise VaultRootError("outside_root")
        if not _contained(real_parent, wiki_real):
            raise VaultRootError("outside_wiki")
    else:
        wiki_real = wiki_path

    resolved = real_parent.joinpath(*reversed(trailing))
    if not _contained(resolved, boundary) or resolved == boundary:
        raise VaultRootError("outside_root")
    if not _contained(resolved, wiki_real) or resolved == wiki_real:
        raise VaultRootError("outside_wiki")
    return resolved


def _contained(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    )
)


def stat_stamp(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Cheap POSIX stability tuple checked across guarded reads (R4)."""
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino)


def fsync_regular_file(path: Path) -> None:
    """Open an existing regular non-hardlinked file with ``O_NOFOLLOW`` and ``fsync`` it."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{path.name}")
        if fst.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{path.name}:hardlink")
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(directory: Path) -> None:
    """Fsync a directory descriptor, failing closed on I/O errors.

    Only ``EINVAL`` / ``ENOTSUP`` / ``EOPNOTSUPP`` (returned by filesystems that
    do not support directory fsync) are tolerated.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                raise
    finally:
        os.close(fd)


def _control_symlink_error(rel: str) -> ValidateInputError:
    if rel == f"{MANAGED_DIR}/legacy-quarantine" or rel.startswith(f"{MANAGED_DIR}/legacy-quarantine/"):
        return ValidateInputError(
            f"control_tree_unsafe:{rel} (control_dir_symlink:{rel}; see docs/recovery.md)"
        )
    return ValidateInputError(f"control_tree_unsafe:{rel} (control_dir_symlink:{rel})")


def unexpected_txn_entry_error(name: str) -> ValidateInputError:
    """Return a clear error for an unexpected non-directory entry directly under ``txn/``."""
    return ValidateInputError(
        f"unexpected_txn_entry:{name} "
        f"(unexpected non-directory entry {MANAGED_DIR}/txn/{name}; inspect and remove it before retrying)"
    )


def require_control_dir(
    root: str | Path,
    *parts: str,
    create: bool = False,
    sync_parent: bool = False,
    base_dir: str = MANAGED_DIR,
) -> Path:
    """Validate that ``base_dir`` (default ``.octopus-kb``) and each component in ``parts`` is a real directory.

    Uses ``os.lstat`` on every component from ``base_dir`` down, verifying none
    is a symlink and each resolves strictly inside ``root``. Raises
    ``ValidateInputError("control_tree_unsafe:<rel> (control_dir_symlink:<rel>)")``
    on violation without mutating anything. When ``create=True``, creates missing
    components safely one by one.
    """
    vault_real = Path(root).resolve()
    chain = (base_dir, *parts) if base_dir else tuple(parts)
    if not chain:
        raise _control_symlink_error(MANAGED_DIR)
    cur = vault_real
    rel_parts: list[str] = []

    for part in chain:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise _control_symlink_error("/".join([*rel_parts, part]))
        cur = cur / part
        rel_parts.append(part)
        rel_str = "/".join(rel_parts)

        created_here = False
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                return vault_real.joinpath(*chain)
            try:
                os.mkdir(cur)
                created_here = True
            except FileExistsError:
                pass
            st = os.lstat(cur)

        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise _control_symlink_error(rel_str)
        if created_here and (stat.S_IMODE(st.st_mode) & stat.S_IRWXU) != stat.S_IRWXU:
            os.chmod(cur, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            st = os.lstat(cur)
        try:
            resolved_cur = cur.resolve(strict=True)
        except OSError as exc:
            raise _control_symlink_error(rel_str) from exc
        if not resolved_cur.is_relative_to(vault_real) or resolved_cur == vault_real:
            raise _control_symlink_error(rel_str)
        if created_here and sync_parent:
            fsync_dir(cur.parent)

    return cur


def require_safe_inplace_leaf(
    root: str | Path,
    *parts: str,
    base_dir: str = MANAGED_DIR,
) -> Path:
    """Validate an in-place/append leaf inside ``root / base_dir`` via ``os.lstat``.

    Refuses symlinks, non-regular files, and hard links (``st_nlink > 1``).
    """
    if not parts:
        raise ValidateInputError(f"control_tree_unsafe:{base_dir or MANAGED_DIR}")
    parent = require_control_dir(root, *parts[:-1], create=False, base_dir=base_dir)
    leaf_name = parts[-1]
    rel = "/".join((base_dir, *parts)) if base_dir else "/".join(parts)
    if not leaf_name or leaf_name in (".", "..") or "/" in leaf_name or "\\" in leaf_name or "\x00" in leaf_name:
        raise ValidateInputError(f"control_tree_unsafe:{rel}")
    leaf = parent / leaf_name
    try:
        st = os.lstat(leaf)
    except FileNotFoundError:
        return leaf
    if stat.S_ISLNK(st.st_mode):
        raise _control_symlink_error(rel)
    if not stat.S_ISREG(st.st_mode):
        raise ValidateInputError(f"control_tree_unsafe:{rel}")
    if st.st_nlink > 1:
        raise ValidateInputError(f"control_tree_unsafe:{rel}:hardlink")
    return leaf


class ApplyLogIOError(ValidateRuntimeError):
    """I/O failure reading or appending ``.octopus-kb/apply-log.jsonl``."""


def read_apply_log(root: str | Path) -> list[dict[str, Any]]:
    """Read and strictly validate ``.octopus-kb/apply-log.jsonl`` at the byte level.

    Requires LF line endings (a lone CR or CRLF is torn), valid UTF-8, and one
    JSON object per line. Raises ``ValidateRuntimeError("apply_log_torn")`` on
    malformed content, ``ApplyLogIOError`` (a ``ValidateRuntimeError``) on I/O
    errors, and ``ValidateInputError`` on symlink or hard-link violations.
    """
    try:
        log_path = require_safe_inplace_leaf(root, "apply-log.jsonl")
        raw = log_path.read_bytes()
    except FileNotFoundError:
        return []
    except ValidateInputError:
        raise
    except OSError as exc:
        raise ApplyLogIOError(str(exc)) from exc

    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise ValidateRuntimeError("apply_log_torn")

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant: {token}")

    records: list[dict[str, Any]] = []
    for raw_line in raw[:-1].split(b"\n"):
        if not raw_line or b"\r" in raw_line:
            raise ValidateRuntimeError("apply_log_torn")
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidateRuntimeError("apply_log_torn") from exc
        try:
            item = json.loads(text, parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:
            raise ValidateRuntimeError("apply_log_torn") from exc
        if not isinstance(item, dict):
            raise ValidateRuntimeError("apply_log_torn")
        records.append(item)
    return records


def append_safe_inplace_line(root: str | Path, leaf_name: str, text: str) -> Path:
    """Safely append one line to a control leaf under ``.octopus-kb/``, refusing links."""
    directory = require_control_dir(root, create=True, sync_parent=True)
    target = require_safe_inplace_leaf(root, leaf_name)
    rel = f"{MANAGED_DIR}/{leaf_name}"
    existed = target.exists()
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(target, flags, 0o666)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _control_symlink_error(rel) from exc
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValidateInputError(f"control_tree_unsafe:{rel}")
        if fst.st_nlink > 1:
            raise ValidateInputError(f"control_tree_unsafe:{rel}:hardlink")
        payload = text.encode("utf-8")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if not existed:
        fsync_dir(directory)
    return target


def check_control_tree(root: str | Path) -> None:
    """Verify integrity of every writable ``.octopus-kb`` namespace using ``lstat``.

    Walks txn, audit, inbox, rejections, deferred, locks, lineage, proposals,
    interpretations, part-propose, legacy-quarantine, and the leaf
    ``apply-log.jsonl`` without following links. Leaves ``revisions/``,
    ``staging/``, and ``activations/`` untouched because they hold frozen
    envelope evidence. Restarts once if a cooperating process removes a
    directory during an unlocked walk.
    """
    vault_real = Path(root).resolve()
    meta = vault_real / MANAGED_DIR
    for attempt in range(2):
        try:
            try:
                meta_st = os.lstat(meta)
            except FileNotFoundError:
                return
            if stat.S_ISLNK(meta_st.st_mode) or not stat.S_ISDIR(meta_st.st_mode):
                raise _control_symlink_error(MANAGED_DIR)
            try:
                meta_real = meta.resolve(strict=True)
            except OSError as exc:
                raise _control_symlink_error(MANAGED_DIR) from exc
            if not meta_real.is_relative_to(vault_real) or meta_real == vault_real:
                raise _control_symlink_error(MANAGED_DIR)

            require_safe_inplace_leaf(vault_real, "apply-log.jsonl")

            for ns in _CONTROL_WRITE_NAMESPACES:
                ns_path = meta / ns
                rel_ns = f"{MANAGED_DIR}/{ns}"
                try:
                    ns_st = os.lstat(ns_path)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(ns_st.st_mode) or not stat.S_ISDIR(ns_st.st_mode):
                    raise _control_symlink_error(rel_ns)
                stack = [ns_path]
                while stack:
                    current = stack.pop()
                    with os.scandir(current) as entries:
                        for entry in entries:
                            entry_path = Path(entry.path)
                            try:
                                rel = entry_path.relative_to(vault_real).as_posix()
                            except ValueError:
                                rel = entry_path.as_posix()
                            est = entry.stat(follow_symlinks=False)
                            if stat.S_ISLNK(est.st_mode):
                                raise _control_symlink_error(rel)
                            if stat.S_ISDIR(est.st_mode):
                                stack.append(entry_path)
                            elif stat.S_ISREG(est.st_mode):
                                if ns in _CONTROL_INPLACE_NAMESPACES or (
                                    ns == "interpretations" and entry.name == ".lock"
                                ):
                                    if est.st_nlink > 1:
                                        if ns == "legacy-quarantine":
                                            raise ValidateInputError(
                                                f"control_tree_unsafe:{rel}:hardlink (see docs/recovery.md)"
                                            )
                                        raise ValidateInputError(
                                            f"control_tree_unsafe:{rel}:hardlink"
                                        )
                            else:
                                if ns == "txn" and current == ns_path:
                                    raise unexpected_txn_entry_error(entry.name)
                                if ns == "legacy-quarantine":
                                    raise ValidateInputError(
                                        f"control_tree_unsafe:{rel} (see docs/recovery.md)"
                                    )
                                raise ValidateInputError(f"control_tree_unsafe:{rel}")
            return
        except FileNotFoundError:
            if attempt == 0:
                continue
            raise


def check_casefold_dir_collision(
    directory: Path,
    target_id: str,
    *,
    suffix: str = "",
) -> Path | None:
    """Return exact match in ``directory`` or raise on case-folded spelling collision."""
    if not directory.is_dir():
        return None
    want_cf = target_id.casefold()
    exact: Path | None = None
    suffix_cf = suffix.casefold()
    for entry in sorted(directory.iterdir()):
        name = entry.name
        if suffix:
            if not name.casefold().endswith(suffix_cf):
                continue
            stem = name[: -len(suffix)]
        else:
            stem = name
        if stem.casefold() == want_cf:
            if stem != target_id:
                raise ValidateInputError("proposal_id_casefold_collision")
            exact = entry
    return exact


def atomic_write_bytes(target: Path, payload: bytes) -> None:
    """Write ``payload`` to a new temp file in ``target.parent``, fsync, and replace."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
