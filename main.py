"""
main.py - try one report from the command line.

Calls report_service.render() directly (no HTTP, no API key), exactly as the
API's /render route does, and saves the PDF it returns so you can open it.
Saving the file is this test script's doing - the service itself writes
nothing.

    python main.py --port 5430 --menu Supply --report "Work Order Traveler" ^
                   --filter wonumber=WO00080002

    python main.py --port 5430 --menu Demand --report "Sales Order" ^
                   --filter "orderdate>=2026-01-01" --filter "orderdate<=2026-01-31" ^
                   --filter partnumber=CA03*
    (quote any filter that uses < or >, or the command prompt treats it as
    a file redirect)

    python main.py --list          # every menu and report name

    python main.py --all --port 5434
    Renders every report once, unfiltered, and prints one pass/fail line
    each with the error for a failure. Saves nothing. Reports with very many
    rows unfiltered (the indented BOMs above all) will show as timed out -
    test those with a --filter instead.

    --database NAME picks the database on that port (default: PG_DATABASE).

Needs PG_HOST, PG_USER and PG_PASSWORD (and PG_DATABASE unless --database is
given) in the project root's .env file (report_service.py loads it), and a
built CrystalReportWrapper.exe.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if (HERE / "pythonScripts").is_dir():
    sys.path.insert(0, str(HERE / "pythonScripts"))

import report_service  # noqa: E402  (needs the path line above)


def parse_filter(items: list[str]) -> dict:
    """["sonumber=1234", "orderdate>=2026-01-01", "orderdate<=2026-01-31"]
    -> {"sonumber": "1234", "orderdate": {">=": "2026-01-01", "<=": "2026-01-31"}}
    """
    result: dict = {}
    for item in items:
        found = re.match(r"^([^<>=!]+)(<=|>=|!=|=|<|>)(.*)$", item)
        if not found:
            raise SystemExit(f"--filter takes COLUMN then one of = != < <= > >= then VALUE, got: {item}")
        column, operator, value = found.group(1).strip(), found.group(2), found.group(3)
        result.setdefault(column, {})[operator] = value
    # A lone "=" is sent in the short form, {"sonumber": "1234"}.
    return {c: (ops["="] if list(ops) == ["="] else ops) for c, ops in result.items()}


def render_all(port: int, database: str | None = None) -> int:
    """Render every report in reports_map once; print pass/fail per report."""
    reports_map = report_service.reports_map
    failed = 0
    total = 0
    not_set_up = []
    for menu, names in report_service.menus().items():
        for name in names:
            # A menu entry whose .rpt has no .sql file yet is not a failure.
            if reports_map.sql_for(reports_map.REPORTS[(menu, name)]) is None:
                not_set_up.append(f"{menu} / {name}")
                continue
            total += 1
            started = time.time()
            try:
                pdf = report_service.render(port, menu, name, database=database)
                print(f"ok    {time.time() - started:6.1f}s  {len(pdf):>10,} bytes  {menu} / {name}", flush=True)
            except (report_service.ReportNotFound, report_service.BadRequest, report_service.RenderFailed) as exc:
                failed += 1
                print(f"FAIL  {time.time() - started:6.1f}s  {menu} / {name}\n      {exc.args[0]}", flush=True)
    print(f"\n{total - failed} of {total} rendered, {failed} failed")
    if not_set_up:
        print(f"{len(not_set_up)} menu entries skipped (no REPORT_SQL entry in reports_map.py):")
        for entry in not_set_up:
            print(f"      {entry}")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Render one report to a PDF file.")
    parser.add_argument("--list", action="store_true", help="print every menu and report name, then exit")
    parser.add_argument("--all", action="store_true",
                        help="render every report once (needs --port); prints pass/fail, saves nothing")
    parser.add_argument("--port", type=int, help="Postgres port of the database to render from")
    parser.add_argument("--database", help="database name on that port (default: PG_DATABASE from .env)")
    parser.add_argument("--menu", help='e.g. "Supply"')
    parser.add_argument("--report", help='e.g. "Work Order Traveler"')
    parser.add_argument("--filter", action="append", default=[], metavar="COLUMN=VALUE",
                        help='repeatable. Also != < <= > >=, and * ? wildcards. '
                             'Put quotes around one that uses < or >: "orderdate>=2026-01-01"')
    parser.add_argument("--out", default="test_render.pdf", help="where to save the PDF (default: test_render.pdf)")
    args = parser.parse_args()

    # Show the worker's diagnostics (rows fetched per table, filter applied).
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.list:
        for menu, names in report_service.menus().items():
            print(menu)
            for name in names:
                print(f"    {name}")
        return 0

    if args.all:
        if args.port is None:
            parser.error("--all needs --port")
        return render_all(args.port, args.database)

    if args.port is None or not args.menu or not args.report:
        parser.error("--port, --menu and --report are required (or use --list or --all)")

    try:
        pdf = report_service.render(args.port, args.menu, args.report, parse_filter(args.filter),
                                    database=args.database)
    except (report_service.ReportNotFound, report_service.BadRequest, report_service.RenderFailed) as exc:
        print(f"{type(exc).__name__}: {exc.args[0]}", file=sys.stderr)
        return 1

    Path(args.out).write_bytes(pdf)
    print(f"{len(pdf):,} bytes -> {Path(args.out).resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
