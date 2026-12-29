"""Small ETL job: extract CSVs, transform (validate and cast), load with upserts.

Bad rows go to `etl_quarantine` with a reason, and every run is recorded in
`etl_run_log`. All tables are loaded in one transaction: all or nothing.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from src.load_data import (
    ROOT,
    ConfigError,
    DataValidationError,
    cast_column,
    copy_table,
    create_schema,
    get_column_types,
    load_config,
    make_engine,
    read_statements,
    setup_logging,
)

log = logging.getLogger("olist.etl")

EXIT_OK, EXIT_DB_ERROR, EXIT_CONFIG, EXIT_DATA, EXIT_DB_DOWN = 0, 1, 2, 3, 4

AUDIT_DDL = (
    """CREATE TABLE IF NOT EXISTS etl_run_log (
        run_id VARCHAR(32) PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        ended_at TIMESTAMPTZ,
        rows_in INTEGER, rows_out INTEGER, rows_rejected INTEGER,
        status VARCHAR(10) NOT NULL,
        error TEXT)""",
    """CREATE TABLE IF NOT EXISTS etl_quarantine (
        id BIGSERIAL PRIMARY KEY,
        run_id VARCHAR(32) NOT NULL,
        source_file VARCHAR NOT NULL,
        table_name VARCHAR NOT NULL,
        reason TEXT NOT NULL,
        raw_row TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
)


class DatabaseUnavailableError(Exception):
    """Raised when the database cannot be reached after all retries."""


@dataclass
class TableMeta:
    """What the database says about one target table."""

    types: dict[str, str]
    max_lengths: dict[str, int]
    required: list[str]
    primary_key: list[str]
    foreign_keys: list[tuple[str, str, str]]  # (column, parent_table, parent_column)


@dataclass
class Stats:
    rows_in: int = 0
    rows_out: int = 0
    rows_rejected: int = 0


def rejected_row(reason: str, values: object) -> dict[str, str]:
    return {"reason": reason, "raw_row": json.dumps(values, ensure_ascii=False)}


# ---- extract
def extract(path: Path, columns: list[str], table: str) -> tuple[pd.DataFrame, list[dict]]:
    """Read a CSV as text. Rows with the wrong number of fields are rejected."""
    if not path.exists():
        raise DataValidationError(f"{table}: file not found: {path}")
    good: list[list[str]] = []
    rejected: list[dict] = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, strict=True)
            header = next(reader, None)
            if header is None:
                raise DataValidationError(f"{table}: {path.name} is empty")
            if sorted(header) != sorted(columns):
                raise DataValidationError(
                    f"{table}: column mismatch. expected={columns} found={header}")
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    reason = f"expected {len(header)} fields, got {len(row)}"
                    rejected.append(rejected_row(reason, row))
                else:
                    good.append(row)
    except (csv.Error, UnicodeDecodeError) as exc:
        raise DataValidationError(f"{table}: cannot read {path.name}: {exc}") from exc
    if not good and not rejected:
        raise DataValidationError(f"{table}: {path.name} has no rows")
    df = pd.DataFrame(good, columns=header, dtype=str).replace("", None)
    return df[columns], rejected


# ---- transform
def invalid_values(s: pd.Series, sql_type: str) -> pd.Series:
    """True where a non-empty value cannot be converted to the column type."""
    if sql_type.startswith("timestamp"):
        parsed = pd.to_datetime(s, errors="coerce", format="%Y-%m-%d %H:%M:%S")
    elif sql_type in ("integer", "numeric", "double precision"):
        parsed = pd.to_numeric(s, errors="coerce")
        if sql_type == "integer":
            parsed = parsed.where(parsed % 1 == 0)
    else:
        return pd.Series(False, index=s.index)
    return s.notna() & parsed.isna()


def transform(df: pd.DataFrame, meta: TableMeta, table: str,
              parents: dict[str, set] | None = None) -> tuple[pd.DataFrame, list[dict]]:
    """Split rows into (typed good rows, rejected rows with reasons).

    `parents` maps a foreign key column to the set of values that exist in the parent.
    The first failing rule wins. For duplicate keys the first row is kept.
    """
    reason = pd.Series(None, index=df.index, dtype=object)

    def flag(mask: pd.Series, message: str) -> None:
        reason[mask & reason.isna()] = message

    for col in meta.required:
        flag(df[col].isna(), f"missing required value: {col}")
    for col, sql_type in meta.types.items():
        flag(invalid_values(df[col], sql_type), f"invalid {sql_type}: {col}")
    for col, length in meta.max_lengths.items():
        flag(df[col].str.len() > length, f"longer than {length} characters: {col}")
    for col, known in (parents or {}).items():
        flag(df[col].notna() & ~df[col].isin(known), f"orphan key: {col}")
    if meta.primary_key:
        valid = df[reason.isna()]
        dupes = valid.index[valid.duplicated(meta.primary_key, keep="first")]
        flag(pd.Series(df.index.isin(dupes), index=df.index),
             f"duplicate key: {', '.join(meta.primary_key)}")

    bad = reason.notna()
    rejected = [
        rejected_row(reason[i], {k: (None if pd.isna(v) else v) for k, v in row.items()})
        for i, row in zip(df.index[bad], df[bad].to_dict("records"), strict=True)
    ]
    good = df[~bad].copy()
    for col, sql_type in meta.types.items():
        good[col] = cast_column(good[col], sql_type, table, col)
    return good, rejected


# ---- database helpers
def connect_with_retry(engine: Engine, attempts: int, base_delay: float,
                       sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait for the database, doubling the delay after each failed attempt."""
    if attempts < 1 or base_delay < 0:
        raise ConfigError("etl.connect_attempts must be >= 1 and backoff_seconds >= 0")
    for attempt in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except OperationalError as exc:
            if attempt == attempts:
                raise DatabaseUnavailableError(
                    f"Database unreachable after {attempts} attempts: {exc.orig}") from exc
            delay = base_delay * 2 ** (attempt - 1)
            log.warning("Database not ready (attempt %d/%d), retrying in %.1fs",
                        attempt, attempts, delay)
            sleep(delay)


def ensure_schema(conn: Connection, schema_sql: Path) -> None:
    """Create missing tables without dropping existing ones, plus the two ETL tables."""
    for stmt in read_statements(schema_sql):
        if stmt.upper().startswith("CREATE TABLE "):
            conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS " + stmt[len("CREATE TABLE "):])
    for stmt in AUDIT_DDL:
        conn.exec_driver_sql(stmt)


def table_meta(conn: Connection, table: str) -> TableMeta:
    cols = conn.execute(text(
        "SELECT column_name, character_maximum_length, is_nullable "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = :t"), {"t": table}).all()
    keys = conn.execute(text(
        "SELECT c.contype, a.attname, p.relname, pa.attname "
        "FROM pg_constraint c "
        "CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(num, ord) "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num "
        "LEFT JOIN pg_class p ON p.oid = c.confrelid "
        "LEFT JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[k.ord] "
        "WHERE c.conrelid = CAST(:t AS regclass) AND c.contype IN ('p', 'f') "
        "ORDER BY k.ord"), {"t": table}).all()
    return TableMeta(
        types=get_column_types(conn, table),
        max_lengths={name: length for name, length, _ in cols if length},
        required=[name for name, _, nullable in cols if nullable == "NO"],
        primary_key=[col for kind, col, _, _ in keys if kind == "p"],
        foreign_keys=[(col, parent, pcol) for kind, col, parent, pcol in keys if kind == "f"],
    )


# ---- load
def load(conn: Connection, table: str, df: pd.DataFrame, meta: TableMeta) -> int:
    """Upsert on the primary key. Tables without one are replaced in full."""
    stage = f"stage_{table}"
    conn.exec_driver_sql(f"CREATE TEMP TABLE {stage} (LIKE {table}) ON COMMIT DROP")
    copy_table(conn, stage, df)
    columns = ", ".join(df.columns)
    insert = f"INSERT INTO {table} AS t ({columns}) SELECT {columns} FROM {stage}"
    if not meta.primary_key:
        conn.exec_driver_sql(f"DELETE FROM {table}")
        conn.exec_driver_sql(insert)
        return len(df)
    others = [c for c in df.columns if c not in meta.primary_key]
    conflict = f" ON CONFLICT ({', '.join(meta.primary_key)}) DO "
    if others:
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in others)
        old = ", ".join(f"t.{c}" for c in others)
        new = ", ".join(f"EXCLUDED.{c}" for c in others)
        conflict += f"UPDATE SET {updates} WHERE ROW({old}) IS DISTINCT FROM ROW({new})"
    else:
        conflict += "NOTHING"
    conn.exec_driver_sql(insert + conflict)
    return len(df)


def add_missing_constraints(engine: Engine, path: Path) -> None:
    """Add foreign keys and indexes that are not there yet."""
    for stmt in read_statements(path):
        words = stmt.split()
        with engine.connect() as conn:
            if "CONSTRAINT" in words:
                name = words[words.index("CONSTRAINT") + 1]
                found = conn.execute(text("SELECT 1 FROM pg_constraint WHERE conname = :n"),
                                     {"n": name}).scalar()
                if found:
                    continue
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(stmt)
        except IntegrityError:
            log.warning("Skipped (existing data violates it): %s", stmt[:90])


def load_all(engine: Engine, cfg: dict, raw_dir: Path, run_id: str,
             stats: Stats, quarantine: list[dict]) -> None:
    """Run extract, transform and load for every table inside one transaction."""
    max_pct = float(cfg["etl"]["max_reject_pct"])
    with engine.begin() as conn:
        for t in cfg["tables"]:
            table, path = t["name"], raw_dir / t["file"]
            meta = table_meta(conn, table)
            raw, bad_shape = extract(path, list(meta.types), table)
            parents = {
                col: set(conn.execute(text(f"SELECT {pcol} FROM {parent}")).scalars())
                for col, parent, pcol in meta.foreign_keys
            }
            good, bad_values = transform(raw, meta, table, parents)
            rejected = bad_shape + bad_values
            total = len(raw) + len(bad_shape)
            stats.rows_in += total
            stats.rows_rejected += len(rejected)
            quarantine.extend(
                {**r, "run_id": run_id, "source_file": t["file"], "table_name": table}
                for r in rejected)
            if len(rejected) * 100 > max_pct * total:
                raise DataValidationError(
                    f"{table}: {len(rejected)} of {total} rows rejected, more than {max_pct}%. "
                    f"First reason: {rejected[0]['reason']}")
            stats.rows_out += load(conn, table, good, meta)
            log.info("%-35s in=%d rejected=%d", table, total, len(rejected))


def finish_run(engine: Engine, run_id: str, stats: Stats, quarantine: list[dict],
               status: str, error: str | None) -> None:
    """Write quarantine rows and close the run record. Kept even if the load rolled back."""
    with engine.begin() as conn:
        if quarantine:
            conn.execute(text(
                "INSERT INTO etl_quarantine (run_id, source_file, table_name, reason, raw_row) "
                "VALUES (:run_id, :source_file, :table_name, :reason, :raw_row)"), quarantine)
        conn.execute(text(
            "UPDATE etl_run_log SET ended_at = now(), rows_in = :i, rows_out = :o, "
            "rows_rejected = :r, status = :s, error = :e WHERE run_id = :id"),
            {"i": stats.rows_in, "o": stats.rows_out if status == "success" else 0,
             "r": stats.rows_rejected, "s": status, "e": error, "id": run_id})


def run(engine: Engine, cfg: dict, raw_dir: Path, full_refresh: bool = False) -> int:
    """Run one ETL job and return its exit code."""
    stats, quarantine, run_id = Stats(), [], uuid.uuid4().hex
    try:
        settings = cfg["etl"]
        connect_with_retry(engine, int(settings["connect_attempts"]),
                           float(settings["backoff_seconds"]))
        schema = ROOT / cfg["paths"]["schema_sql"]
        if full_refresh:
            create_schema(engine, schema)
        with engine.begin() as conn:
            ensure_schema(conn, schema)
            conn.execute(text("INSERT INTO etl_run_log (run_id, status) VALUES (:id, 'running')"),
                         {"id": run_id})
    except DatabaseUnavailableError as exc:
        log.error("%s. Is Docker running? Try: docker compose ps", exc)
        return EXIT_DB_DOWN
    except (ConfigError, KeyError) as exc:
        log.error("Bad configuration: %s", exc)
        return EXIT_CONFIG
    except (FileNotFoundError, SQLAlchemyError) as exc:
        log.error("Could not start the run: %s", exc)
        return EXIT_DB_ERROR

    code, error = EXIT_OK, None
    try:
        load_all(engine, cfg, raw_dir, run_id, stats, quarantine)
        add_missing_constraints(engine, ROOT / cfg["paths"]["constraints_sql"])
    except (DataValidationError, FileNotFoundError) as exc:
        code, error = EXIT_DATA, str(exc)
    except (ConfigError, KeyError) as exc:
        code, error = EXIT_CONFIG, f"Bad configuration: {exc}"
    except SQLAlchemyError as exc:
        code, error = EXIT_DB_ERROR, str(exc)[:2000]

    try:
        finish_run(engine, run_id, stats, quarantine, "failed" if code else "success", error)
    except SQLAlchemyError as exc:
        log.error("Could not write the run log: %s", exc)
        code = code or EXIT_DB_ERROR
    if error:
        log.error("Load failed: %s", error)
    log.info("Run %s: in=%d rejected=%d exit=%d", run_id, stats.rows_in, stats.rows_rejected, code)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load the Olist CSVs into PostgreSQL.")
    parser.add_argument("--full-refresh", action="store_true",
                        help="drop and rebuild the raw tables before loading")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
        setup_logging(ROOT / cfg["paths"]["log_file"])
        engine = make_engine()
        raw_dir = ROOT / cfg["paths"]["raw_data"]
    except (ConfigError, KeyError, ValueError) as exc:
        log.error("Bad configuration: %s", exc)
        return EXIT_CONFIG
    return run(engine, cfg, raw_dir, args.full_refresh)
