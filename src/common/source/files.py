"""Index frozen source text by canonical skill path."""
from __future__ import annotations

from typing import Any

from skillflow.common.source.snapshot import _member_path


def task_source_files(source: dict[str, Any]) -> dict[str, str]:
    """Namespace readable frozen members without changing paths or contents."""
    if not isinstance(source, dict) or not isinstance(source.get("files"), list):
        raise ValueError("source must contain its readable file list")
    result: dict[str, str] = {}
    for entry in source["files"]:
        if not isinstance(entry, dict) or type(entry.get("path")) is not str or type(entry.get("content")) is not str:
            raise ValueError("source file must have a string path and content")
        path = entry["path"]
        if _member_path(path) != path:
            raise ValueError("source paths must retain their canonical relative spelling")
        name = f"skill/{path}"
        if name in result:
            raise ValueError("duplicate source file path")
        result[name] = entry["content"]
    if not result:
        raise ValueError("source must contain at least one readable file")
    return result
