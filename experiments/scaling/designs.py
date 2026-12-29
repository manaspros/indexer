"""The designs by name, imported only when asked for, so that a missing package skips just that one."""
from __future__ import annotations

from importlib import import_module
from pathlib import Path

from base import Missing

DESIGNS = {
    "sqlite": ("design_sqlite", "SqliteDesign"),
    "duckdb-sql": ("design_duckdb", "SqlDesign"),
    "duckdb-fts": ("design_duckdb", "FtsDesign"),
    "ducklake": ("design_ducklake", "DuckLakeDesign"),
    "lancedb": ("design_lancedb", "LanceDesign"),
    "postgres-s3": ("design_unbuilt", "PostgresS3Design"),
    "iceberg": ("design_unbuilt", "IcebergDesign"),
}


def design_class(name: str) -> type:
    module, cls = DESIGNS[name]
    try:
        return getattr(import_module(module), cls)
    except ImportError as error:
        raise Missing(f"{error.name} is not installed") from error


def open_design(name: str, folder: Path):
    return design_class(name)(folder)


def settings(name: str) -> dict:
    cls = design_class(name)
    return getattr(cls, "SETTINGS", None) or getattr(import_module(DESIGNS[name][0]), "SETTINGS", {})
