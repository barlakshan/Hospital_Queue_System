"""Excel workbook for the admin analytics page, laid out for business analysis."""
from datetime import date, timedelta

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter


def build_analytics_workbook(data, generated_at):
    """Build the workbook from the same data the analytics page renders."""
    metrics = data["metrics"]
    total = metrics["tokens_30d"]
    days = [(date.fromisoformat(row["date"]), row["tokens"]) for row in data["daily_stats"]]
    start, end = days[0][0], days[-1][0]

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    growth = metrics["growth_percent"]
    listed_at_locations = sum(row["tokens"] for row in data["branch_stats"])
    listed_for_services = sum(row["tokens"] for row in data["service_stats"])
    _fill(summary, ("Metric", "Value"), [
        ("Generated at", generated_at.strftime("%Y-%m-%d %H:%M")),
        ("Period start", start),
        ("Period end", end),
        ("Patient visits (last 30 days)", total),
        ("Previous period start", start - timedelta(days=30)),
        ("Previous period end", start - timedelta(days=1)),
        ("Patient visits (previous 30 days)", metrics["tokens_previous_30d"]),
        ("Change vs previous 30 days", "n/a" if growth is None else growth / 100),
        ("Average visits per day", round(total / len(days), 1)),
        ("Active locations", metrics["active_branches"]),
        ("Active services", metrics["active_services"]),
        ("Top location", metrics["top_branch"] or "No demand yet"),
        ("Busiest department / service", metrics["top_service"] or "No demand yet"),
        # These two explain why a breakdown sheet may not add up to the total.
        ("Visits at inactive locations (not in By location)", total - listed_at_locations),
        ("Visits for inactive services (not in By service)", total - listed_for_services),
    ], widths=(50, 32))
    for row in summary.iter_rows(min_row=2):
        if row[0].value == "Change vs previous 30 days":
            row[1].number_format = "+0%;-0%;0%"

    daily = workbook.create_sheet("Daily visits")
    _fill(daily, ("Date", "Day", "Visits"),
          [(day, day.strftime("%A"), tokens) for day, tokens in days],
          widths=(14, 14, 10), filterable=True)
    _add_chart(daily, LineChart(), "Daily visits", value_column=3, anchor="E2")

    by_location = workbook.create_sheet("By location")
    _fill(by_location, ("Location", "City", "Visits (30 days)", "Share of visits"),
          [(row["label"], row["city"] or "", row["tokens"], _share(row["tokens"], total))
           for row in data["branch_stats"]],
          widths=(32, 20, 18, 18), filterable=True, percent_column=4)
    _add_chart(by_location, BarChart(), "Visits by location", value_column=3, anchor="F2")

    by_service = workbook.create_sheet("By service")
    _fill(by_service, ("Department / service", "Visits (30 days)", "Share of visits"),
          [(row["label"], row["tokens"], _share(row["tokens"], total))
           for row in data["service_stats"]],
          widths=(32, 18, 18), filterable=True, percent_column=3)
    _add_chart(by_service, BarChart(), "Visits by service", value_column=2, anchor="E2")

    return workbook


def _share(tokens, total):
    return tokens / total if total else 0


def _fill(sheet, headers, rows, widths, filterable=False, percent_column=None):
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # a name starting with "=" is not a formula
            elif isinstance(cell.value, date):
                cell.number_format = "yyyy-mm-dd"
        if percent_column:
            row[percent_column - 1].number_format = "0.0%"
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    if filterable:
        sheet.auto_filter.ref = sheet.dimensions


def _add_chart(sheet, chart, title, value_column, anchor):
    """Chart one value column against column A; skipped when there are no rows."""
    last_row = sheet.max_row
    if last_row < 2:
        return
    chart.title = title
    chart.legend = None
    chart.add_data(Reference(sheet, min_col=value_column, min_row=1, max_row=last_row),
                   titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=last_row))
    chart.width = 22
    if isinstance(chart, BarChart):
        chart.type = "bar"  # horizontal, like the page
        chart.x_axis.scaling.orientation = "maxMin"  # busiest at the top
        chart.height = max(7.5, 0.6 * (last_row - 1))
    else:
        chart.x_axis.number_format = "mm-dd"
    # Some Excel versions hide openpyxl axes unless this is explicit.
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    sheet.add_chart(chart, anchor)
