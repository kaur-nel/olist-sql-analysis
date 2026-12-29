"""Write the order-level `Data` sheet (Excel table `tblOrders`) for hand-built PivotTables."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from src.load_data import ROOT, ConfigError, load_config, make_engine, setup_logging

log = logging.getLogger("olist.excel")
SQL_PATH = Path(__file__).with_name("order_level.sql")
MAX_DATA_ROWS = 1_048_575  # Excel's sheet limit minus the header
FORMATS = {"purchase_date": "yyyy-mm-dd", "price": "#,##0.00", "freight": "#,##0.00",
           "delivery_days": "0.00", "late_flag": "0", "review_score": "0"}


def write_workbook(df: pd.DataFrame, path: Path, force: bool = False) -> None:
    """Save `df` as an Excel table. Never overwrites unless forced."""
    if df.empty:
        raise ValueError("No rows to export. Run the pipeline first")
    if len(df) > MAX_DATA_ROWS:
        raise ValueError(f"{len(df)} rows do not fit in one Excel sheet")
    if path.exists() and not force:
        raise FileExistsError(
            f"{path} exists. Overwriting it deletes your pivots and slicers. Use --force")
    df = df.copy()
    df["purchase_date"] = pd.to_datetime(df["purchase_date"])
    for col in ("price", "freight", "delivery_days", "late_flag", "review_score"):
        df[col] = pd.to_numeric(df[col]).astype(float)

    book = Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(list(df.columns))
    for row in df.itertuples(index=False):
        sheet.append([None if pd.isna(v) else v for v in row])
    for index, name in enumerate(df.columns, start=1):
        letter = sheet.cell(row=1, column=index).column_letter
        sheet.column_dimensions[letter].width = 34 if name.endswith("_id") else 18
        if name in FORMATS:
            for (cell,) in sheet.iter_rows(min_row=2, min_col=index, max_col=index):
                cell.number_format = FORMATS[name]
    table = Table(displayName="tblOrders", ref=sheet.dimensions)
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    sheet.add_table(table)
    sheet.freeze_panes = "A2"
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="overwrite an existing workbook")
    args = parser.parse_args()
    try:
        cfg = load_config()
        setup_logging(ROOT / cfg["paths"]["log_file"])
        out = ROOT / cfg["excel"]["output"]
        with make_engine().connect() as conn:
            df = pd.read_sql_query(text(SQL_PATH.read_text(encoding="utf-8")), conn)
        write_workbook(df, out, args.force)
    except (ConfigError, KeyError, ValueError, OSError, SQLAlchemyError) as exc:
        log.error("Excel export failed: %s", exc)
        return 1
    total = pd.to_numeric(df["price"]).sum()
    log.info("Wrote %s: %d orders, total price %.2f", out, len(df), total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
