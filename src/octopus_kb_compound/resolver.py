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
import warnings
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from octopus_kb_compound.proposals import ValidateInputError


MANAGED_DIR = ".octopus-kb"
_REVISION_TREES = {"activations", "revisions", "staging"}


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
    and any other path whose realpath leaves ``root`` raise ``VaultRootError``
    and are not opened.
    """
    boundary = Path(root).resolve()
    try:
        target = Path(candidate).resolve(strict=True)
    except OSError as exc:
        raise VaultRootError("outside_root") from exc
    if not _contained(target, boundary):
        raise VaultRootError("outside_root")
    return target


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


def require_control_dir(
    root: str | Path,
    *parts: str,
    create: bool = False,
    sync_parent: bool = False,
) -> Path:
    """Validate that ``.octopus-kb`` and each component in ``parts`` is a real directory.

    Uses ``os.lstat`` on every component from ``.octopus-kb`` down, verifying none
    is a symlink and each resolves strictly inside ``root``. Raises
    ``ValidateInputError("control_dir_symlink:<rel>")`` on violation without mutating
    anything. When ``create=True``, creates missing components safely one by one.
    """
    vault_real = Path(root).resolve()
    chain = (MANAGED_DIR, *parts)
    cur = vault_real
    rel_parts: list[str] = []

    for part in chain:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise ValidateInputError(f"control_dir_symlink:{'/'.join([*rel_parts, part])}")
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
            raise ValidateInputError(f"control_dir_symlink:{rel_str}")
        try:
            resolved_cur = cur.resolve(strict=True)
        except OSError as exc:
            raise ValidateInputError(f"control_dir_symlink:{rel_str}") from exc
        if not resolved_cur.is_relative_to(vault_real) or resolved_cur == vault_real:
            raise ValidateInputError(f"control_dir_symlink:{rel_str}")
        if created_here and sync_parent:
            fsync_dir(cur.parent)

    return cur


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
