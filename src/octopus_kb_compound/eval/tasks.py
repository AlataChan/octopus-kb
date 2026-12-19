"""Loader for YAML eval task suites."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

import jsonschema
import yaml


class EvalError(Exception):
    """Raised when an eval task suite cannot be loaded or validated."""


@dataclass(frozen=True)
class Task:
    id: str
    type: str
    query: str | None
    expected: dict[str, Any]


@dataclass(frozen=True)
class TaskSuite:
    version: int
    corpus: Path
    tasks: list[Task]


def load_task_suite(path: Path | str) -> TaskSuite:
    """Load and validate a v1 eval task suite YAML file."""

    task_path = Path(path)
    try:
        data = yaml.safe_load(task_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvalError(f"failed to read task suite: {task_path}") from exc
    except yaml.YAMLError as exc:
        raise EvalError(f"invalid YAML in task suite: {task_path}") from exc

    if data is None:
        data = {}

    _validate_task_suite(data)
    corpus = _resolve_corpus_path(str(data["corpus"]), task_path)

    return TaskSuite(
        version=int(data["version"]),
        corpus=corpus,
        tasks=[
            Task(
                id=str(task["id"]),
                type=str(task["type"]),
                query=task.get("query"),
                expected=dict(task["expected"]),
            )
            for task in data["tasks"]
        ],
    )


def _resolve_corpus_path(raw_corpus: str, task_path: Path) -> Path:
    corpus = Path(raw_corpus)
    if corpus.is_absolute():
        if corpus.is_dir():
            return corpus.resolve()
        raise EvalError(f"corpus directory not found: {corpus}")

    suite_candidate = (task_path.resolve().parent / corpus).resolve()
    cwd_candidate = (Path.cwd() / corpus).resolve()
    for candidate in (suite_candidate, cwd_candidate):
        if candidate.is_dir():
            return candidate
    tried = [str(suite_candidate)]
    if cwd_candidate != suite_candidate:
        tried.append(str(cwd_candidate))
    raise EvalError(
        f"corpus directory not found for {raw_corpus!r}; tried: {', '.join(tried)}"
    )


def _validate_task_suite(data: Any) -> None:
    schema = json.loads(_schema_path().read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda error: list(error.path))
    if errors:
        first = errors[0]
        path = ".".join(str(part) for part in first.path)
        prefix = f"{path}: " if path else ""
        raise EvalError(f"{prefix}{first.message}")


def _schema_path():
    return files("octopus_kb_compound").joinpath("_schemas", "eval", "tasks-v1.json")
