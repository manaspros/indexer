"""Designs that are planned: the interface is base.Design, and there is no code behind it yet.

postgres-s3 (e): containers, grants, items and passages' positions as rows in Postgres; passage text in
S3-style object storage, fetched by key. BM25 statistics must come from readable containers only.
iceberg: Parquet files under an Apache Iceberg catalog, queried by DuckDB, as ducklake is today.
"""
from __future__ import annotations

from pathlib import Path

from base import NotBuilt


class PostgresS3Design:
    def __init__(self, folder: Path) -> None:
        raise NotBuilt("postgres-s3 is not built yet: it needs a Postgres server and object storage")


class IcebergDesign:
    def __init__(self, folder: Path) -> None:
        raise NotBuilt("iceberg is not built yet")
