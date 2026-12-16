"""octopus-kb core package."""

from importlib.metadata import PackageNotFoundError, version as _dist_version
from pathlib import Path
import tomllib


def _resolve_version() -> str:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            project = data.get("project") or {}
            ver = project.get("version")
            if project.get("name") == "octopus-kb" and isinstance(ver, str) and ver:
                return ver
        except (OSError, ValueError):
            pass
    try:
        return _dist_version("octopus-kb")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _resolve_version()

from octopus_kb_compound.lookup import LookupResult, lookup_term
from octopus_kb_compound.neighbors import NeighborsResult, compute_neighbors
from octopus_kb_compound.proposals import (
    ProposalCollisionError,
    load_proposal,
    save_proposal,
    validate_proposal_dict,
)
from octopus_kb_compound.schema import (
    SchemaFinding,
    load_page_meta_schema,
    validate_frontmatter,
)

__all__ = [
    "__version__",
    "LookupResult",
    "NeighborsResult",
    "ProposalCollisionError",
    "SchemaFinding",
    "compute_neighbors",
    "export",
    "frontmatter",
    "impact",
    "ingest",
    "links",
    "lint",
    "lookup",
    "lookup_term",
    "load_proposal",
    "migrate",
    "models",
    "neighbors",
    "page_types",
    "planner",
    "proposals",
    "retrieve",
    "save_proposal",
    "load_page_meta_schema",
    "schema",
    "summary",
    "validate_frontmatter",
    "validate_proposal_dict",
    "vault",
]
