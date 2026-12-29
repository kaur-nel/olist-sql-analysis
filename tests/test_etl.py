"""ETL tests: re-runs, malformed rows, missing files, bad data and a database that is down."""
from __future__ import annotations

import shutil

import pytest
from sqlalchemy import create_engine, text

from src import etl
from src.load_data import ROOT, load_config

FIXTURES = ROOT / "tests" / "fixtures" / "mini"
ETL_DB = "olist_etl_test"


@pytest.fixture
def cfg():
    config = load_config()
    config["etl"] = {"connect_attempts": 1, "backoff_seconds": 0, "max_reject_pct": 100}
    return config


@pytest.fixture
def engine(db):
    """A fresh empty database for each test (`db` skips these if Postgres is missing)."""
    admin = db.execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {ETL_DB} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {ETL_DB}"))
    eng = create_engine(db.url.set(database=ETL_DB))
    yield eng
    eng.dispose()


@pytest.fixture
def raw(tmp_path):
    return shutil.copytree(FIXTURES, tmp_path / "raw")


def scalar(engine, sql):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar_one()


def counts(engine, cfg):
    return {t["name"]: scalar(engine, f"SELECT COUNT(*) FROM {t['name']}") for t in cfg["tables"]}


def append(path, line):
    content = path.read_bytes()
    if not content.endswith(b"\n"):
        content += b"\n"
    path.write_bytes(content + line.encode() + b"\n")


def test_rerun_creates_no_duplicates(engine, cfg, raw):
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    first = counts(engine, cfg)
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    assert counts(engine, cfg) == first
    assert scalar(engine, "SELECT COUNT(*) FROM etl_run_log WHERE status = 'success'") == 2


def test_rerun_updates_changed_values(engine, cfg, raw):
    etl.run(engine, cfg, raw)
    path = raw / "olist_customers_dataset.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].replace('"', "").split(",")
    first = lines[1].split(",")
    first[header.index("customer_state")] = "ZZ"
    path.write_text("\n".join([lines[0], ",".join(first), *lines[2:]]) + "\n", encoding="utf-8")
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    assert scalar(engine, "SELECT COUNT(*) FROM customers WHERE customer_state = 'ZZ'") == 1


def test_malformed_and_invalid_rows_are_quarantined(engine, cfg, raw):
    path = raw / "olist_order_items_dataset.csv"
    append(path, "only,two")
    append(path, "o1,x,p1,s1,2017-01-01 10:00:00,1.00,1.00")
    append(path, "nope,1,p1,s1,2017-01-01 10:00:00,1.00,1.00")
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    # the third bad row loads: foreign keys do not exist yet on a first load
    assert scalar(engine, "SELECT COUNT(*) FROM etl_quarantine") == 2
    assert scalar(engine, "SELECT rows_rejected FROM etl_run_log") == 2


def test_orphan_is_quarantined_once_foreign_keys_exist(engine, cfg, raw):
    etl.run(engine, cfg, raw)
    append(raw / "olist_order_items_dataset.csv",
           "nope,1,p1,s1,2017-01-01 10:00:00,1.00,1.00")
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    assert scalar(engine, "SELECT reason FROM etl_quarantine") == "orphan key: order_id"


def test_duplicate_key_is_quarantined(engine, cfg, raw):
    path = raw / "olist_sellers_dataset.csv"
    append(path, path.read_text(encoding="utf-8").splitlines()[1])
    assert etl.run(engine, cfg, raw) == etl.EXIT_OK
    assert scalar(engine, "SELECT reason FROM etl_quarantine") == "duplicate key: seller_id"


def test_missing_file_rolls_back_everything(engine, cfg, raw):
    (raw / "olist_order_reviews_dataset.csv").unlink()
    assert etl.run(engine, cfg, raw) == etl.EXIT_DATA
    assert set(counts(engine, cfg).values()) == {0}
    assert scalar(engine, "SELECT status FROM etl_run_log") == "failed"


def test_too_many_rejected_rows_fails_the_run(engine, cfg, raw):
    cfg["etl"]["max_reject_pct"] = 0
    append(raw / "olist_sellers_dataset.csv", "only-one-field")
    assert etl.run(engine, cfg, raw) == etl.EXIT_DATA
    assert scalar(engine, "SELECT COUNT(*) FROM etl_quarantine") == 1


def test_database_down_retries_then_returns_its_own_exit_code(cfg, tmp_path, monkeypatch):
    delays = []
    down = create_engine("postgresql+psycopg2://u:p@127.0.0.1:1/x")
    with pytest.raises(etl.DatabaseUnavailableError):
        etl.connect_with_retry(down, 3, 0.5, sleep=delays.append)
    assert delays == [0.5, 1.0]
    assert etl.run(down, cfg, tmp_path) == etl.EXIT_DB_DOWN
