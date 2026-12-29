# Excel workbook: steps to build by hand

Run `make excel-data` (Windows: `.\run.ps1 excel-data`), then open `outputs/olist_summary.xlsx`.
Work in desktop Excel: timelines and XLOOKUP need Excel 365 or 2021.

The script logs the order count and total price. The total should equal the README revenue.
Once you start building, save a copy under another name. `--force` deletes your work.

## Pivots sheet
Insert > PivotTable > Table/Range `tblOrders`. Create all four from the same source so one
slicer can drive them.

| Pivot | Rows | Values |
|---|---|---|
| Revenue by month | purchase_date (group by Years and Months) | Sum of price |
| Revenue by category | category, sorted by Sum of price, largest first | Sum of price |
| Orders by state | state, sorted largest first | Count of order_id |
| Late rate by category | category, filtered to count of late_flag >= 30 | Average of late_flag (percent), Count of late_flag |

`late_flag` is blank for undelivered orders, so Average of late_flag is the late rate.
A calculated field cannot count rows (it works on sums), so it gives a wrong late rate here.
If you must show a calculated field in an interview, first add a column `delivered` to tblOrders:
`=IF([@late_flag]="",0,1)`, then define the field as `=late_flag/delivered`.

## Formulas sheet
Put a month start date in B1, a state in B2 and an order_id in B3.

| What | Formula |
|---|---|
| Revenue for the month | `=SUMIFS(tblOrders[price],tblOrders[purchase_date],">="&B1,tblOrders[purchase_date],"<="&EOMONTH(B1,0))` |
| Orders in the state | `=COUNTIFS(tblOrders[state],B2)` |
| Late rate in the state | `=IFERROR(COUNTIFS(tblOrders[state],B2,tblOrders[late_flag],1)/COUNTIFS(tblOrders[state],B2,tblOrders[late_flag],"<>"),"n/a")` |
| Price of one order | `=XLOOKUP(B3,tblOrders[order_id],tblOrders[price],"not found")` |
| Same, INDEX/MATCH | `=IFERROR(INDEX(tblOrders[price],MATCH(B3,tblOrders[order_id],0)),"not found")` |

Next to each result add a check cell: formula minus the pivot value (use `GETPIVOTDATA`).
It should show 0. For money use `=ROUND(difference,2)`.

Compare with SQL: monthly revenue must match `outputs/q01_monthly_revenue.csv`. Category revenue
will **not** match q02, because this table gives each order one category.

## Dashboard sheet
1. Make three PivotCharts from the pivots and move them here.
2. Insert a slicer for state and one for category, and a timeline on purchase_date.
3. For each: right-click > Report Connections > tick all four pivots.
4. Add KPI cells (revenue, orders, late rate) with `GETPIVOTDATA`, then conditional formatting.
5. Click one slicer value and confirm every chart and KPI changes.

## README sheet and screenshots
Describe each sheet in one line. Save screenshots of the pivots, slicers and dashboard to
`docs/images/excel_*.png` and link them from the README.

After the data changes: Data > Refresh All, then re-check the check cells.
