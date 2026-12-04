"""
report_service.py

Renders one report: render(port, menu, report, filter) -> PDF bytes.

Stateless. Nothing is written to disk and nothing is kept between calls;
every call runs the same five steps, top to bottom:

    1. Check the port.
    2. Look up (menu, report) in reports_map.py -> the .rpt and .sql files.
    3. Start CrystalReportWrapper.exe and send it one JSON request on stdin.
    4. The worker loads the report, runs its SQL against Postgres on that
       port, and writes the PDF to stdout (see CrystalReportWrapper/Program.cs).
    5. Return those bytes.

Crystal Reports has no Python SDK, which is why step 4 is a separate C#
process. A fresh process per request also means a crash inside the Crystal
runtime cannot take the API down or leak anything into the next request.

CONFIGURATION (environment variables, read once at startup)
    PG_HOST, PG_USER, PG_PASSWORD
        The Postgres server and the report service's own login - ZMRP's
        read-only, hidden service account zmrp_rpt (SecureZMRP's
        Database/migrations/0008_report_server_login.sql), never a person's
        login or a superuser. Read by the worker, which inherits this
        process's environment. They never travel in a request.
        Outside Docker these are read from the .env file in the project root.
    PG_DATABASE
        Only for a request that names no database (a ZMRP build older than
        2026-11-19). The port and the database come from the request.
    RPTCONVERT_ALLOWED_PORTS
        Optional. Comma-separated ports the service may connect to, e.g.
        "5430,5431". Unset = any port.
    RPTCONVERT_ALLOWED_DATABASES
        Optional. Comma-separated database names the service may connect to.
        Unset = any database the login can reach.
    RPTCONVERT_REQUIRE_DATABASE
        Optional. "1" refuses a request that names no database, instead of
        falling back to PG_DATABASE. Turn it on once every ZMRP is updated.
    RPTCONVERT_WORKER_EXE
        Optional. Path to CrystalReportWrapper.exe.
    RPTCONVERT_LOGO_IMAGE
        Optional. Full path of the company logo image; default is the
        "image" named in config/report_logos.json, in the config folder.

config/report_logos.json says which reports get the company logo and where
(section and position). None of the legacy .rpt files has a picture in it,
so the worker adds it in memory (CrystalReportWrapper/ReportLogo.cs). A bad
or missing file, or a missing image, only means no logo - never a failed
render.

jsonInspections/global_report_parameters.json holds the values for report
parameters (CompanyName, QuantityDecimals, ...). It is sent whole with every
request; the worker uses the ones the report defines.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping, Optional

import reports_map

log = logging.getLogger("report_service")

HERE = Path(__file__).resolve().parent
# pythonScripts/ on the host; flattened into the app root in the Docker image.
ROOT = HERE.parent if (HERE.parent / "reports").is_dir() else HERE

# Outside Docker nothing loads .env for us, so read the project root's .env
# here. A variable that is already set wins over the file. In Docker, Compose
# has set everything already and the image contains no .env, so this does
# nothing there. The worker inherits this process's environment.
ENV_FILE = ROOT / ".env"
if ENV_FILE.is_file():
    for _line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        _name, _separator, _value = _line.strip().partition("=")
        if _separator and _name and not _name.startswith("#"):
            os.environ.setdefault(_name.strip(), _value.strip().strip('"'))

REPORTS_DIR = ROOT / "reports"
SQL_DIR = ROOT / "SQLqueries"
PARAMETERS_PATH = ROOT / "jsonInspections" / "global_report_parameters.json"
WORKER_EXE = Path(os.environ.get(
    "RPTCONVERT_WORKER_EXE",
    str(ROOT / "CrystalReportWrapper" / "bin" / "Release" / "net48" / "CrystalReportWrapper.exe"),
))
WORKER_TIMEOUT_SECONDS = 120

ALLOWED_PORTS = frozenset(
    int(p) for p in os.environ.get("RPTCONVERT_ALLOWED_PORTS", "").replace(",", " ").split()
)
ALLOWED_DATABASES = frozenset(
    os.environ.get("RPTCONVERT_ALLOWED_DATABASES", "").replace(",", " ").split()
)
REQUIRE_DATABASE = os.environ.get("RPTCONVERT_REQUIRE_DATABASE", "").strip().lower() in ("1", "true", "yes")
# A Postgres database name as ZMRP's databases are named: letters, digits,
# "_" and "-", at most 63 bytes. It only ever reaches Npgsql's connection
# string builder, which quotes it, but nothing else has a reason to pass.
_DATABASE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}")
# utf-8-sig: tolerate a BOM if the file was saved from a Windows editor.
REPORT_PARAMETERS: dict[str, Any] = json.loads(PARAMETERS_PATH.read_text(encoding="utf-8-sig"))

LOGO_CONFIG_PATH = ROOT / "config" / "report_logos.json"


def _load_logos(path: Path = LOGO_CONFIG_PATH) -> dict[str, dict[str, Any]]:
    """{.rpt file name (lowercase): the worker's "logo" object} from
    config/report_logos.json. Empty - no logos - when the file or the image
    is missing or the file is malformed; that is logged, never raised."""
    if not path.is_file():
        log.info("no %s - reports render without a logo", path)
        return {}
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        image = Path(os.environ.get("RPTCONVERT_LOGO_IMAGE") or (path.parent / config["image"]))
        placements = config.get("reports") or {}
    except (ValueError, KeyError, TypeError, OSError) as exc:
        log.error("%s is not usable (%s) - reports render without a logo", path, exc)
        return {}
    if not image.is_file():
        log.error("logo image %s not found - reports render without a logo", image)
        return {}
    logos: dict[str, dict[str, Any]] = {}
    for rpt_file, where in placements.items():
        try:
            logos[str(rpt_file).lower()] = {
                "path": str(image),
                "section": str(where["section"]),
                **{k: int(where.get(k) or 0) for k in ("left", "top", "width", "height")},
            }
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.error("%s: bad placement for %s (%s) - that report gets no logo", path, rpt_file, exc)
    return logos


# Read once at startup, like REPORT_PARAMETERS: restart the service after
# changing the logo or its placements.
REPORT_LOGOS = _load_logos()

FILTER_OPERATORS = ("=", "!=", "<", "<=", ">", ">=")

# Worker exit codes - see Program.cs.
_EXIT_RENDERED = 0
_EXIT_BAD_REQUEST = 2


class ReportNotFound(KeyError):
    """No report with that (menu, name) in reports_map.REPORTS."""


class BadRequest(ValueError):
    """The request itself is wrong: bad port, bad filter value, or a filter
    column that no table in the report has."""


class RenderFailed(RuntimeError):
    """The request was fine but the report could not be rendered."""


def render(
    port: int,
    menu: str,
    report: str,
    filter: Optional[Mapping[str, Any]] = None,
    query: Optional[str] = None,
    values: Optional[Mapping[str, Any]] = None,
    database: Optional[str] = None,
) -> bytes:
    """Render one report to PDF and return the bytes.

    port:   the Postgres port of the database to render from.
    database: the database's name on that port (what ZMRP is logged into).
            None = PG_DATABASE from the environment, unless
            RPTCONVERT_REQUIRE_DATABASE is on.
    menu, report: the report's menu and display name, as in reports_map.REPORTS
            (e.g. "Products", "Bill of Materials").
    filter: {column name: what to match}. Narrows every table in the report
            that has that column; different columns are combined with AND.
            Empty or None renders the whole report. What to match is one of:
              1234 or "WO0008"           equals
              "CA03*"                    wildcard: * any characters, ? one
              {">=": "2026-01-01",       operators =  !=  <  <=  >  >=
               "<=": "2026-01-31"}       (several = AND; dates as YYYY-MM-DD)
            Full rules: CrystalReportWrapper/ReportFilter.cs.
    query, values: one of the report's queries (reports_map.QUERIES - the
            original's "Queries" drop-down) by label, and the answers to its
            prompts, {prompt column: answer}. Turned into filter conditions
            by reports_map.query_filter() and combined with `filter`.
    """
    filter = dict(filter or {})
    if query:
        try:
            from_query = reports_map.query_filter(menu, report, query, dict(values or {}))
        except reports_map.QueryInputError as exc:
            raise BadRequest(str(exc)) from None
        clash = sorted(set(filter) & set(from_query))
        if clash:
            raise BadRequest(f"filter and query both set: {', '.join(clash)}")
        filter.update(from_query)
    elif values:
        raise BadRequest("values were sent without a query")

    # 1. Check the request.
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise BadRequest(f"port must be a whole number from 1 to 65535, got {port!r}")
    if ALLOWED_PORTS and port not in ALLOWED_PORTS:
        raise BadRequest(f"port {port} is not one of this service's databases")
    database = _check_database(database)
    for column, match in filter.items():
        _check_filter(column, match)

    # 2. Which files is this report?
    try:
        rpt_file = reports_map.REPORTS[(menu, report)]
    except KeyError:
        raise ReportNotFound(f"No report named '{report}' under menu '{menu}'") from None
    sql_file = reports_map.sql_for(rpt_file)
    if sql_file is None:
        raise RenderFailed(f"{rpt_file} has no entry in reports_map.REPORT_SQL")

    # 3-4. Run the worker: request on stdin, PDF on stdout.
    request = {
        "reportPath": str(REPORTS_DIR / rpt_file),
        "sqlPath": str(SQL_DIR / sql_file),
        "port": port,
        "filter": filter,
        "parameters": REPORT_PARAMETERS,
    }
    logo = REPORT_LOGOS.get(rpt_file.lower())
    if logo:
        request["logo"] = logo
    # The database goes to this one worker as PG_DATABASE (Program.cs reads
    # it from the environment) - never os.environ, which every concurrent
    # render thread shares.
    worker_env = {**os.environ, "PG_DATABASE": database}
    try:
        worker = subprocess.run(
            [str(WORKER_EXE)],
            input=json.dumps(request).encode("utf-8"),
            capture_output=True,
            timeout=WORKER_TIMEOUT_SECONDS,
            env=worker_env,
        )
    except FileNotFoundError:
        raise RenderFailed(f"Crystal Reports worker not found at {WORKER_EXE}") from None
    except subprocess.TimeoutExpired:
        raise RenderFailed(f"Report did not finish within {WORKER_TIMEOUT_SECONDS} seconds") from None

    if worker.stderr:
        log.info("worker [%s / %s]:\n%s", menu, report, worker.stderr.decode("utf-8", "replace").rstrip())

    # 5. The PDF, or the worker's error.
    if worker.returncode == _EXIT_RENDERED:
        return worker.stdout
    message = _worker_error(worker)
    if worker.returncode == _EXIT_BAD_REQUEST:
        raise BadRequest(message)
    raise RenderFailed(message)


def _check_database(database: Optional[str]) -> str:
    """The database name to render from: the request's, checked, or - for a
    request without one - PG_DATABASE. Raises BadRequest."""
    if database is None or database == "":
        if REQUIRE_DATABASE:
            raise BadRequest("database is required - update ZMRP, which sends the database it is logged into")
        database = os.environ.get("PG_DATABASE", "")
        if not database:
            raise BadRequest("the request names no database and PG_DATABASE is not set on the report server")
        return database
    if not isinstance(database, str) or not _DATABASE_NAME.fullmatch(database):
        raise BadRequest(f"database must be a plain database name, got {database!r}")
    if ALLOWED_DATABASES and database not in ALLOWED_DATABASES:
        raise BadRequest(f"database '{database}' is not one of this service's databases")
    return database


def _check_filter(column: str, match: Any) -> None:
    """Shape only - a scalar, or {operator: scalar}. What the value means for
    the column's type (date, number, text) is decided by the worker."""
    comparisons = match if isinstance(match, dict) else {"=": match}
    if not comparisons:
        raise BadRequest(f"filter on '{column}' is empty")
    for operator, value in comparisons.items():
        if operator not in FILTER_OPERATORS:
            raise BadRequest(
                f"filter on '{column}' uses unknown operator '{operator}'. "
                f"Use one of: {'  '.join(FILTER_OPERATORS)}"
            )
        if not isinstance(value, (str, int, float, bool)):
            raise BadRequest(f"filter value for '{column}' must be text, a number or true/false")


def menus() -> dict[str, list[str]]:
    """{menu: [report names]} - every report, flat."""
    return reports_map.menus()


def menu_tree() -> dict[str, list]:
    """{menu: [entries]} with groups nested and each report's queries and
    prompts - see reports_map.menu_tree(). What /menus serves."""
    return reports_map.menu_tree()


def _worker_error(worker: subprocess.CompletedProcess) -> str:
    """On failure the worker's stdout is {"error": "..."} instead of a PDF."""
    try:
        return str(json.loads(worker.stdout.decode("utf-8"))["error"])
    except (ValueError, KeyError, TypeError):
        # It died before it could report (e.g. the Crystal runtime is missing).
        detail = worker.stderr.decode("utf-8", "replace").strip() or "no output"
        return f"Worker exited with code {worker.returncode}: {detail}"
