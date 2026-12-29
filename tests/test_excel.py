from __future__ import annotations

import pandas as pd
import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from src.excel.build_data_sheet import SQL_PATH, write_workbook


def test_query_gives_one_row_per_order_and_keeps_revenue(db):
    with db.connect() as conn:
        df = pd.read_sql_query(text(SQL_PATH.read_text(encoding="utf-8")), conn)
    assert df["order_id"].is_unique
    assert float(df["price"].sum()) == pytest.approx(460.00)


def test_workbook_has_typed_table_and_refuses_overwrite(db, tmp_path):
    with db.connect() as conn:
        df = pd.read_sql_query(text(SQL_PATH.read_text(encoding="utf-8")), conn)
    path = tmp_path / "book.xlsx"
    write_workbook(df, path)
    sheet = load_workbook(path)["Data"]
    assert "tblOrders" in sheet.tables and sheet.freeze_panes == "A2"
    assert sheet["B2"].is_date and isinstance(sheet["F2"].value, (int, float))
    with pytest.raises(FileExistsError):
        write_workbook(df, path)
    write_workbook(df, path, force=True)


def test_empty_data_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="No rows"):
        write_workbook(pd.DataFrame(), tmp_path / "x.xlsx")
