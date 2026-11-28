"""Registry-driven raw mirror of the public CBPF API into the dev DB schema ``cbpf``.

Every public surface of cbpfapi.unocha.org (27 vo3 and 9 vo1 entity sets, 28 public
``GlobalGenericDataExtract`` stored queries) and the public Beneficiary Data Tool
routes (10 tables) is described once in :mod:`src.cbpf_registry` as a
:class:`TableSpec`. This module turns a spec into a table: fetch (fanning out per
fund / per year where the API demands it), type the columns (OData ``$metadata`` for
entity sets, value inference for the untyped CSV stored queries), snake_case the
names, and full-replace the table in one transaction.

What a daily unattended run must never do is replace good rows with incomplete
ones, so a table is NOT replaced (its stored rows stay, the run exits 1) when:

* any call of its fan-out fails, after retries — except the misses its spec allows
  (``allowed_miss``: the three GT_* BDT templates that 404 every day);
* it comes back with fewer than ``expected_min_rows`` rows, with more than
  ``max_shrink`` fewer rows than its last good load, or with a fan-out call (a fund,
  year or template) that returned rows last time and returns none now
  (``allow_shrink`` overrides these three; the job takes it as a parameter).

Column drift upstream is absorbed: a new column is added; a column whose values no
longer fit its stored type is widened (bigint → numeric, anything else → text; a
column blank in every row today keeps its type), after dropping the registry views
that read the table, which are recreated in the same transaction (a view this
mirror doesn't own fails the table instead); a column missing from today's answer
stays NULL, and a column blank today that had values is recorded.

Every table carries ``fetched_at`` (when its fetch started) and each attempt appends
a row to ``cbpf.mirror_run`` — a failed one with ``n_rows`` NULL and the reason in
``note`` — the hook for the monthly snapshotting that is planned on top of this.

The AA-facing *normalized* CBPF tables in schema ``aa`` (``aa.cbpf_allocation``,
``aa.cbpf_project`` …, written by ``scripts/refresh_cbpf*.py``) are unchanged and
stay the tables downstream AA tracking reads; ``cbpf.*`` is the complete raw mirror.
"""
from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import sqlalchemy as sa
from sqlalchemy import text

from src import cbpf_api

SCHEMA = "cbpf"
_CHUNK = 2000
_MAX_FAILED_CALLS = 3      # stop fetching a table after this many failed calls
_SHRINK_MIN_ROWS = 50      # the shrink guard ignores tables smaller than this
_LOCK_TIMEOUT = "2min"     # a reader holding a lock fails the table, not the run


class ShrinkError(RuntimeError):
    """Today's answer is much smaller than the last load: refuse to replace it."""

# ----------------------------------------------------------------------------- spec
FANOUT_NONE, FANOUT_FUND, FANOUT_YEAR, FANOUT_FUND_YEAR = None, "fund", "year", "fund_year"


@dataclass
class TableSpec:
    """One mirrored table.

    name     – table name in schema ``cbpf``
    kind     – ``es`` (OData entity set), ``sp`` (stored query), ``bdt`` (Beneficiary
               Data Tool; ``source`` is the route)
    source   – entity-set name / SPCode / BDT route
    version  – ``vo3`` | ``vo1`` (entity sets only)
    params   – extra query parameters, sent verbatim (``None`` → blank)
    fanout   – None | ``fund`` (one call per distinct PFAbbrv) | ``year`` |
               ``fund_year``; the fund/year is injected via ``fund_param`` /
               ``year_param``
    years    – years to iterate for year fan-outs (default 2014 → this year)
    key      – natural key (checked at load, recorded in mirror_run, NOT enforced —
               a raw mirror must load what the API serves)
    group    – ERD grouping: fund | allocation | project | partner | reporting |
               finance | master | people | bdt
    joins    – [(local_col, "other_table.other_col"), …] join-by-convention edges
               for the ERD (the API declares no foreign keys)
    desc     – one line for the ERD / docs
    """
    name: str
    kind: str
    source: str
    version: str = "vo3"
    params: dict = field(default_factory=dict)
    fanout: str | None = FANOUT_NONE
    fund_param: str = "PoolfundCodeAbbrv"
    year_param: str = "AllocationYear"
    years: list[int] | None = None
    param_fanout: tuple[str, list] | None = None   # e.g. ("InstanceTypeId", [1..7])
    key: tuple[str, ...] = ()
    group: str = "other"
    joins: list[tuple[str, str]] = field(default_factory=list)
    desc: str = ""
    fmt: str = "csv"        # stored queries: CSV has more columns than JSON (!)
    dedupe: bool = True     # drop a row that repeats one from an EARLIER fan-out call
    expected_min_rows: int = 1   # an empty answer never replaces a populated table
    # (fund, year, extra, ApiError) -> True for a call that may fail without failing
    # the table; anything else that fails fails the table (stored rows kept)
    allowed_miss: Callable | None = None
    max_shrink: float = 0.25     # refuse a load with more than this share fewer rows

    def year_range(self) -> list[int]:
        return self.years or list(range(2014, date.today().year + 1))


# --------------------------------------------------------------------------- fetch
def _call(spec: TableSpec, fund: str | None, year: int | None, extra: dict | None = None) -> list[dict]:
    params = dict(spec.params)
    if year is not None:
        params[spec.year_param] = year
    if extra:
        params.update(extra)
    if spec.kind == "es":
        if fund is not None:
            params["poolfundAbbrv"] = fund
        return cbpf_api.entity_set(spec.source, spec.version, fmt="json", **params)
    if spec.kind == "sp":
        return cbpf_api.stored_query(spec.source, fund=fund, fmt=spec.fmt, **params)
    if spec.kind == "bdt":
        import requests

        from src import bdt_api
        try:
            return bdt_api.get(spec.source, **params)
        except requests.HTTPError as e:
            # e.g. the GT_* global-scenario templates 404 on /beneficiary/ — the spec's
            # allowed_miss decides whether that fails the table
            status = e.response.status_code if e.response is not None else None
            raise cbpf_api.ApiError(str(e), status=status) from e
    raise ValueError(spec.kind)


def _label(fund: str | None, year: int | None, extra: dict | None) -> str:
    parts = [str(x) for x in (fund, year) if x is not None]
    parts += [f"{k}={v}" for k, v in (extra or {}).items()]
    return " ".join(parts) or "the call"


def fetch(spec: TableSpec, funds: list[str] | None = None,
          verbose: bool = True) -> tuple[list[dict], int, int, list[str], dict[str, int]]:
    """All rows for a spec (fan-out applied).

    Returns (rows, n_requests, dropped, misses, call_rows); ``call_rows`` maps each
    answered call (fund / year / parameter) to its row count, so the load can tell
    when a call that used to return rows returns none.

    Every call must answer. A call that fails after the client's retries fails the
    whole table (ApiError naming the calls; the caller keeps the stored rows), except
    the misses the spec allows, which are returned so the load can record them.
    Fetching stops after _MAX_FAILED_CALLS failures. Failures print even when not
    verbose."""
    funds = funds if funds is not None else cbpf_api.fund_abbrevs()
    if spec.fanout in (FANOUT_FUND, FANOUT_FUND_YEAR) and not funds:
        raise cbpf_api.ApiError(f"{spec.name}: the pooled-fund list is empty")
    calls: list[tuple[str | None, int | None]]
    if spec.fanout == FANOUT_FUND:
        calls = [(f, None) for f in funds]
    elif spec.fanout == FANOUT_YEAR:
        calls = [(None, y) for y in spec.year_range()]
    elif spec.fanout == FANOUT_FUND_YEAR:
        calls = [(f, y) for f in funds for y in spec.year_range()]
    else:
        calls = [(None, None)]
    extras: list[dict | None] = [None]
    if spec.param_fanout:
        pname, pvals = spec.param_fanout
        if callable(pvals):          # e.g. BDT template names, looked up at run time
            pvals = pvals()
        extras = [{pname: v} for v in pvals]
    calls = [(f, y, e) for f, y in calls for e in extras]
    if not calls:
        raise cbpf_api.ApiError(f"{spec.name}: no calls to make (empty fan-out list)")
    rows: list[dict] = []
    seen: set[str] = set()     # rows from earlier calls (dedupe across calls only)
    dropped = 0
    misses: list[str] = []
    failures: list[str] = []
    call_rows: dict[str, int] = {}
    for i, (fund, year, extra) in enumerate(calls, 1):
        try:
            got = _call(spec, fund, year, extra)
        except cbpf_api.ApiError as e:
            label = _label(fund, year, extra)
            if spec.allowed_miss is not None and spec.allowed_miss(fund, year, extra, e):
                misses.append(label)
                continue
            failures.append(f"{label}: {str(e)[:160]}")
            print(f"    {spec.name} [{label}] call failed: {str(e)[:160]}", flush=True)
            if len(failures) >= _MAX_FAILED_CALLS:
                break
            continue
        call_rows[_label(fund, year, extra)] = len(got)
        if extra:
            # carry the fan-out value on every row (BDT group rows don't name their
            # group; a status row doesn't repeat its InstanceTypeId in every feed)
            for r in got:
                for k, v in extra.items():
                    # skip when the feed already has it under another spelling
                    # (template_name vs TemplateName) — snake_case would collide
                    if not any(cbpf_api.snake(c) == cbpf_api.snake(k) for c in r):
                        r[k] = v
        if spec.dedupe and len(calls) > 1:
            # A row identical to one from an EARLIER call is fan-out overlap (e.g.
            # regional child funds sharing one PFAbbrv) and is dropped. Duplicates
            # inside one answer are kept: tables are the API's answers verbatim.
            keys = [json.dumps(r, sort_keys=True, default=str) for r in got]
            keep = [r for r, k in zip(got, keys, strict=True) if k not in seen]
            dropped += len(got) - len(keep)
            seen.update(keys)
            got = keep
        rows.extend(got)
        if verbose and len(calls) > 1 and (i % 10 == 0 or i == len(calls)):
            print(f"    {spec.name}: {i}/{len(calls)} calls, {len(rows)} rows", flush=True)
    if failures:
        early = " (stopped early)" if len(failures) >= _MAX_FAILED_CALLS else ""
        raise cbpf_api.ApiError(f"{spec.name}: {len(failures)} of {len(calls)} calls failed{early} — "
                                + "; ".join(failures))
    if misses:
        print(f"    {spec.name}: {len(misses)} allowed miss(es): {', '.join(misses)}")
    if dropped and verbose:
        print(f"    {spec.name}: dropped {dropped} rows repeated from an earlier call")
    return rows, len(calls), dropped, misses, call_rows


# -------------------------------------------------------------------------- typing
_INT = re.compile(r"^-?\d{1,18}$")
_NUM = re.compile(r"^-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d+)?)?$")
_US = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}( \d{1,2}:\d{2}(:\d{2})? ?[AP]M)?$")
_BOOL = {"true", "false"}

_EDM_TO_SA = {
    "Int16": sa.Integer, "Int32": sa.Integer, "Int64": sa.BigInteger,
    "Double": sa.Float, "Single": sa.Float, "Decimal": sa.Numeric,
    "DateTime": sa.DateTime, "DateTimeOffset": sa.DateTime, "Boolean": sa.Boolean,
    "String": sa.Text, "Guid": sa.Text, "Byte": sa.Integer,
}


class AllBlank(sa.Text):
    """Inferred type of a column with no non-blank value today: text for a new
    column, but it says nothing about an existing one, whose stored type is kept."""
    cache_ok = True


def _is_code(s: str) -> bool:
    """An integer-looking string with a leading zero (``0101``, ``-007``)."""
    t = s[1:] if s.startswith("-") else s
    return len(t) > 1 and t[0] == "0"


def _infer_type(values) -> type:
    """SQLAlchemy type for a column from its non-null values (CSV = all strings)."""
    kinds = set()
    for v in values:
        if v is None or (isinstance(v, str) and v.strip() == ""):
            continue
        if isinstance(v, bool):
            kinds.add("bool")
        elif isinstance(v, int):
            kinds.add("int")
        elif isinstance(v, float):
            kinds.add("num")
        elif isinstance(v, (dict, list)):
            kinds.add("json")
        else:
            s = str(v).strip()
            if _INT.match(s):
                if _is_code(s):      # "0101": a code, and its leading zero matters
                    return sa.Text
                kinds.add("int")
            elif _NUM.match(s):
                kinds.add("num")
            elif _ISO.match(s) or _US.match(s):
                kinds.add("ts")
            elif s.lower() in _BOOL:
                kinds.add("bool")
            else:
                return sa.Text
        if len(kinds) > 1 and kinds != {"int", "num"}:
            return sa.Text
    if not kinds:
        return AllBlank
    if kinds == {"json"}:
        return sa.JSON
    if kinds == {"bool"}:
        return sa.Boolean
    if kinds == {"ts"}:
        return sa.DateTime
    if kinds == {"int"}:
        return sa.BigInteger
    return sa.Numeric


def _coerce(v, sa_type):
    """Python value for a typed column (CSV strings → int/float/datetime/bool)."""
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None
    if sa_type is sa.JSON:
        return v
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    if sa_type in (sa.BigInteger, sa.Integer):
        if isinstance(v, int):           # incl. bool
            return int(v)
        s = str(v).strip()
        if _INT.match(s):
            return int(s)                # exact: no float round trip for long ids
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        return int(d) if d.is_finite() and d == d.to_integral_value() else None
    if sa_type is sa.Numeric:
        try:
            d = Decimal(str(v).strip())
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    if sa_type is sa.Float:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    if sa_type is sa.Boolean:
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("true", "1")
    if sa_type is sa.DateTime:
        if isinstance(v, datetime):
            return v
        s = re.sub(r"(\.\d{6})\d+", r"\1", str(v).strip())   # 7-digit fractions → 6
        try:
            dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
            return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            pass
        for f in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
                  "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
            try:
                return datetime.strptime(s, f)
            except ValueError:
                pass
        return None
    return cbpf_api.fix_mojibake(v) if isinstance(v, str) else str(v)


def build_columns(spec: TableSpec, rows: list[dict]) -> list[tuple[str, str, type]]:
    """[(api_name, snake_name, sa_type)] — metadata-typed for entity sets, inferred otherwise."""
    api_cols: list[str] = []
    for r in rows:
        for k in r.keys():
            if k not in api_cols:
                api_cols.append(k)
    typed: dict[str, type] = {}
    if spec.kind == "es":
        meta = dict(cbpf_api.metadata_types(spec.version).get(spec.source, []))
        for c in api_cols:
            edm = meta.get(c, "")
            if edm.startswith("Collection("):
                typed[c] = sa.JSON
            elif edm in _EDM_TO_SA:
                typed[c] = _EDM_TO_SA[edm]
    for c in api_cols:
        if c not in typed:
            typed[c] = _infer_type(r.get(c) for r in rows)
    out, seen = [], set()
    for c in api_cols:
        s = cbpf_api.snake(c)
        if s in seen:  # e.g. PooledFundId + PooledfundId both present
            s = s + "_2"
        seen.add(s)
        out.append((c, s, typed[c]))
    return out


# ---------------------------------------------------------------------------- load
RUN_DDL = f"""
create schema if not exists {SCHEMA};
create table if not exists {SCHEMA}.mirror_run (
    run_id       bigint generated always as identity primary key,
    table_name   text not null,
    kind         text not null,
    source       text not null,
    fetched_at   timestamptz not null,
    api_last_modified timestamptz,
    n_rows       int,
    n_requests   int,
    seconds      numeric,
    key_columns  text,
    key_unique   boolean,
    n_columns    int,
    note         text
);
create index if not exists mirror_run_table_idx on {SCHEMA}.mirror_run (table_name, fetched_at desc);
"""
# added in 2026-11; ALTER takes an exclusive lock even when the column exists, so
# it runs only when information_schema says the column is missing
_RUN_COLUMNS = {"call_rows": "jsonb"}


# stored Postgres type → category, and the SQLAlchemy type a value is coerced to
_PG_CAT = {"bigint": "int", "integer": "int", "smallint": "int",
           "numeric": "num", "double precision": "num", "real": "num",
           "timestamp without time zone": "ts", "timestamp with time zone": "ts", "date": "ts",
           "boolean": "bool", "json": "json", "jsonb": "json",
           "text": "text", "character varying": "text"}
_PG_SA = {"bigint": sa.BigInteger, "integer": sa.BigInteger, "smallint": sa.BigInteger,
          "numeric": sa.Numeric, "double precision": sa.Float, "real": sa.Float,
          "timestamp without time zone": sa.DateTime, "timestamp with time zone": sa.DateTime,
          "date": sa.DateTime, "boolean": sa.Boolean, "json": sa.JSON, "jsonb": sa.JSON,
          "text": sa.Text, "character varying": sa.Text}
_SA_CAT = {sa.BigInteger: "int", sa.Integer: "int", sa.Numeric: "num", sa.Float: "num",
           sa.DateTime: "ts", sa.Boolean: "bool", sa.JSON: "json", sa.Text: "text"}


def _reconcile(stored: str, inferred: type) -> tuple[type, str | None]:
    """(type to coerce today's values to, ALTER COLUMN target or None) for a column
    stored as ``stored`` (information_schema data_type) whose values today infer as
    ``inferred``. Widening only: bigint → numeric, anything else that disagrees →
    text, so no stored value is ever narrowed and no new value is rounded."""
    sc, ic = _PG_CAT.get(stored), _SA_CAT.get(inferred, "text")
    if sc is None:                     # a type this loader never creates: send text
        return sa.Text, None
    if inferred is AllBlank:           # no values today: nothing to reconcile
        return _PG_SA[stored], None
    if sc == ic or (sc == "num" and ic == "int"):
        return _PG_SA[stored], None
    if sc == "text":
        return sa.Text, None
    if sc == "int" and ic == "num":
        return sa.Numeric, "numeric"
    return sa.Text, "text"


def _dependent_views(conn, table: str, column: str) -> list[tuple[str, str]]:
    """(schema, view) of every view that reads column ``column`` of cbpf.<table>
    (the only views Postgres makes an ALTER COLUMN TYPE wait for)."""
    return [tuple(r) for r in conn.execute(text("""
        select distinct vn.nspname, v.relname
        from pg_depend d
        join pg_rewrite r on r.oid = d.objid
        join pg_class v on v.oid = r.ev_class and v.relkind = 'v'
        join pg_namespace vn on vn.oid = v.relnamespace
        join pg_class t on t.oid = d.refobjid
        join pg_namespace tn on tn.oid = t.relnamespace
        join pg_attribute a on a.attrelid = t.oid and a.attnum = d.refobjsubid
        where d.classid = 'pg_rewrite'::regclass and d.refclassid = 'pg_class'::regclass
          and tn.nspname = :s and t.relname = :t and a.attname = :c and v.oid <> t.oid
        order by 1, 2"""), {"s": SCHEMA, "t": table, "c": column})]


def _alter_type(conn, spec: TableSpec, column: str, target: str, views: dict[str, str],
                dropped: list[str]) -> None:
    """ALTER COLUMN TYPE, first dropping the registry views that read the table
    (``views``: name → SQL; they are recreated later in the same transaction). A
    view this mirror does not own is never dropped: the table fails instead."""
    deps = [d for d in _dependent_views(conn, spec.name, column) if d[1] not in dropped]
    foreign = [f"{sc}.{v}" for sc, v in deps if sc != SCHEMA or v not in views]
    if foreign:
        raise RuntimeError(f"{spec.name}.{column} must change type to {target}, but views this "
                           f"mirror doesn't own read the table: {', '.join(foreign)}. Stored rows kept; "
                           "drop or change those views, then rerun")
    for _sc, v in deps:
        conn.execute(text(f'drop view if exists {SCHEMA}."{v}"'))
        dropped.append(v)
        print(f"    dropped view {v} (recreated after this table loads)")
    conn.execute(text(f'alter table {SCHEMA}.{spec.name} alter column "{column}" '
                      f'type {target} using "{column}"::{target}'))


def _stored_columns(conn, table: str) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute(text(
        "select column_name, data_type from information_schema.columns "
        "where table_schema = :s and table_name = :t"), {"s": SCHEMA, "t": table})}


def _ensure_table(conn, spec: TableSpec, cols, stored: dict[str, str], views: dict[str, str],
                  dropped: list[str]) -> tuple[sa.Table, list[tuple[str, str, type]], list[str]]:
    """Create the table, or bring the stored (already truncated) one in line with
    today's columns. Returns (table for the insert, [(api_name, snake_name,
    load_type)], changes). New columns are added; a column whose values no longer fit
    its stored type is widened (see _reconcile); columns missing today stay NULL."""
    if not stored:
        tbl = _table(spec, cols)
        tbl.create(conn)
        return tbl, cols, [f"created ({len(cols)} columns)"]
    out, changes = [], []
    for api, sn, t in cols:
        if sn not in stored:
            ddl = sa.schema.CreateColumn(sa.Column(sn, t)).compile(conn.engine)
            conn.execute(text(f"alter table {SCHEMA}.{spec.name} add column {ddl}"))
            changes.append(f"+{sn}")
            out.append((api, sn, t))
            continue
        load_type, alter_to = _reconcile(stored[sn], t)
        if alter_to:
            _alter_type(conn, spec, sn, alter_to, views, dropped)
            changes.append(f"{sn} {stored[sn]}→{alter_to}")
        out.append((api, sn, load_type))
    for c in changes:
        print(f"    {spec.name}: {c}")
    return _table(spec, out), out, changes


def _table(spec: TableSpec, cols) -> sa.Table:
    return sa.Table(spec.name, sa.MetaData(schema=SCHEMA),
                    *[sa.Column(sn, t) for _, sn, t in cols],
                    sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False))


def _typed_rows(rows: list[dict], cols, fetched_at: datetime) -> tuple[list[dict], dict[str, int]]:
    """Rows coerced to their load types, and per column the count of non-blank
    values the type could not hold (they would otherwise be stored as NULL)."""
    lost: dict[str, int] = {}
    out = []
    for r in rows:
        tr = {"fetched_at": fetched_at}
        for a, sn, t in cols:
            raw = r.get(a)
            v = _coerce(raw, t)
            if v is None and t is not sa.Text and raw is not None and str(raw).strip() != "":
                lost[sn] = lost.get(sn, 0) + 1
            tr[sn] = v
        out.append(tr)
    return out, lost


def _last_good(conn, table: str) -> tuple[int | None, dict | None]:
    """(n_rows, call_rows) of the table's last successful load."""
    r = conn.execute(text(
        f"select n_rows, call_rows from {SCHEMA}.mirror_run where table_name = :t and n_rows is not null "
        "order by fetched_at desc, run_id desc limit 1"), {"t": table}).first()
    return (r[0], r[1]) if r else (None, None)


_OVERRIDE = ("If the drop is real, load it once with the job parameter cbpf_allow_shrink={t} "
             "(see README, 'A table that keeps failing'), or locally "
             "scripts/refresh_cbpf_full.py --only {t} --allow-shrink {t}")


def load(conn, spec: TableSpec, rows: list[dict], fetched_at: datetime, n_requests: int,
         seconds: float, api_last_modified: str | None = None, dropped: int = 0,
         misses: list[str] | None = None, allow_shrink: bool = False,
         call_rows: dict[str, int] | None = None, views: dict[str, str] | None = None) -> dict:
    """Full-replace one table inside the caller's transaction (all or nothing).

    Refused (ShrinkError, stored rows kept) unless ``allow_shrink``: more than
    ``max_shrink`` fewer rows than the last good load, or a fan-out call (a fund,
    year or template) that returned rows last time and returns none now. ``views``:
    the registry views (name → SQL) this may drop for a column type change; they are
    recreated before the transaction commits."""
    views = views or {}
    prev_n, prev_calls = _last_good(conn, spec.name)
    if not allow_shrink:
        if (prev_n is not None and prev_n >= _SHRINK_MIN_ROWS
                and len(rows) < (1 - spec.max_shrink) * prev_n):
            raise ShrinkError(f"{len(rows):,} rows against {prev_n:,} at the last load (more than "
                              f"{spec.max_shrink:.0%} fewer); stored rows kept. " + _OVERRIDE.format(t=spec.name))
        if prev_calls and call_rows is not None and len(prev_calls) > 1:
            gone = sorted(k for k, n in prev_calls.items() if n and not call_rows.get(k))
            if gone:
                raise ShrinkError(f"{len(gone)} call(s) that returned rows at the last load return none now "
                                  f"(missing from the fan-out or empty): {', '.join(gone[:12])}"
                                  + (" …" if len(gone) > 12 else "") + "; stored rows kept. "
                                  + _OVERRIDE.format(t=spec.name))
    conn.execute(text(f"set local lock_timeout = '{_LOCK_TIMEOUT}'"))
    cols = build_columns(spec, rows)
    stored = _stored_columns(conn, spec.name)
    # A column with values in the stored table and none today (checked before the
    # truncate): blank in every row of today's answer, or missing from it. Loaded as
    # today's answer says, but recorded.
    def _blank(v) -> bool:
        return v is None or (isinstance(v, str) and v.strip() == "")
    today = {sn for _a, sn, _t in cols}
    candidates = [(sn, "blank in every row") for a, sn, _t in cols
                  if sn in stored and all(_blank(r.get(a)) for r in rows)]
    candidates += [(sn, "missing from the answer") for sn in stored
                   if sn not in today and sn != "fetched_at"]
    if not rows:  # an empty answer (loaded under allow_shrink) says nothing about single columns
        candidates = []
    went_blank = []
    for sn, how in candidates:
        n = conn.execute(text(f'select count(*) from {SCHEMA}.{spec.name} where "{sn}" is not null')).scalar()
        if n:
            went_blank.append(f"{sn} ({how}; {n:,} stored values)")
    if went_blank:
        print(f"    WARNING {spec.name}: no values today, had values before: {', '.join(went_blank)}")
    if stored:
        conn.execute(text(f"truncate {SCHEMA}.{spec.name}"))   # before any ALTER: nothing to rewrite
    views_dropped: list[str] = []
    tbl, cols, changes = _ensure_table(conn, spec, cols, stored, views, views_dropped)
    key = tuple(cbpf_api.snake(k) if k not in {s for _, s, _ in cols} else k for k in spec.key)
    typed_rows, lost = _typed_rows(rows, cols, fetched_at)
    if lost:
        # A value its column's type can't hold (an unparseable date, say) would be
        # stored as NULL. Widen those columns to text instead, so nothing is lost.
        for sn, n in sorted(lost.items()):
            _alter_type(conn, spec, sn, "text", views, views_dropped)
            changes.append(f"{sn}→text ({n} values didn't fit)")
            print(f"    {spec.name}: {changes[-1]}")
        cols = [(a, sn, sa.Text if sn in lost else t) for a, sn, t in cols]
        tbl = _table(spec, cols)
        typed_rows, lost = _typed_rows(rows, cols, fetched_at)
        assert not lost
    key_unique = None
    if key and typed_rows:
        keys = {tuple(r.get(k) for k in key) for r in typed_rows}
        key_unique = len(keys) == len(typed_rows)
    for i in range(0, len(typed_rows), _CHUNK):
        conn.execute(tbl.insert(), typed_rows[i:i + _CHUNK])
    not_rebuilt = []
    for v in views_dropped:
        try:
            with conn.begin_nested():
                conn.execute(text(f"create view {SCHEMA}.{v} as {views[v]}"))
            print(f"    recreated view {v}")
        except Exception as e:  # noqa: BLE001 — the end-of-run create_views retries it
            not_rebuilt.append(v)
            print(f"    could not recreate view {v} yet ({type(e).__name__}); retried at the end of the run")
    note = "; ".join(filter(None, [
        None if key_unique in (None, True) else "declared key not unique in feed",
        f"{dropped} rows repeated from an earlier call dropped" if dropped else None,
        f"{len(misses)} allowed miss(es): {', '.join(misses)}" if misses else None,
        ("schema: " + ", ".join(c for c in changes if not c.startswith("created"))) if
        any(not c.startswith("created") for c in changes) else None,
        f"no values today, had values: {', '.join(went_blank)}" if went_blank else None,
        f"views not yet recreated: {', '.join(not_rebuilt)}" if not_rebuilt else None,
    ])) or None
    _log_run(conn, spec, fetched_at, api_last_modified, n_rows=len(typed_rows), n_requests=n_requests,
             seconds=seconds, key=key, key_unique=key_unique, n_columns=len(cols), note=note,
             call_rows=call_rows)
    return dict(rows=len(typed_rows), cols=len(cols), key_unique=key_unique, changes=changes)


def _log_run(conn, spec: TableSpec, fetched_at: datetime, api_last_modified: str | None, *,
             n_rows: int | None, n_requests: int | None, seconds: float | None,
             key: tuple = (), key_unique: bool | None = None, n_columns: int | None = None,
             note: str | None = None, call_rows: dict[str, int] | None = None) -> None:
    conn.execute(text(f"""
        insert into {SCHEMA}.mirror_run (table_name, kind, source, fetched_at, api_last_modified,
            n_rows, n_requests, seconds, key_columns, key_unique, n_columns, note, call_rows)
        values (:t, :k, :src, :fa, :lm, :n, :nr, :sec, :kc, :ku, :nc, :note, cast(:cr as jsonb))"""),
        dict(t=spec.name, k=spec.kind, src=f"{spec.version}:{spec.source}" if spec.kind == "es" else spec.source,
             fa=fetched_at, lm=api_last_modified, n=n_rows, nr=n_requests,
             sec=None if seconds is None else round(seconds, 1), kc=",".join(key) or None,
             ku=key_unique, nc=n_columns, note=note,
             cr=None if call_rows is None else json.dumps(call_rows, sort_keys=True)))


def _log_failure(engine, spec: TableSpec, fetched_at: datetime, api_last_modified: str | None,
                 stage: str, error: str, n_requests: int | None, seconds: float,
                 call_rows: dict[str, int] | None = None) -> None:
    """A failed table leaves a mirror_run row (n_rows NULL) beside its kept rows."""
    try:
        engine.dispose()   # the pooled connection may have idled through a long fetch
        with engine.begin() as c:
            _log_run(c, spec, fetched_at, api_last_modified, n_rows=None, n_requests=n_requests,
                     seconds=seconds, note=f"FAILED {stage}: {error[:900]}", call_rows=call_rows)
    except Exception as e:  # noqa: BLE001
        print(f"  (could not log the failure to {SCHEMA}.mirror_run: {e})", file=sys.stderr)


def create_views(engine, views) -> list[str]:
    """(name, group, desc, sql) → cbpf.<name>, each dropped and recreated in its own
    transaction, so one failing view leaves the others in place. Returns the
    "name: error" of each view that failed. Derived cuts are views, never tables:
    every cbpf.* table is a verbatim API response."""
    failed = []
    for name, _group, _desc, sql in views:
        try:
            with engine.begin() as c:
                c.execute(text(f"set local lock_timeout = '{_LOCK_TIMEOUT}'"))
                c.execute(text(f"drop view if exists {SCHEMA}.{name}"))
                c.execute(text(f"create view {SCHEMA}.{name} as {sql}"))
        except Exception as e:  # noqa: BLE001
            failed.append(f"{name}: {type(e).__name__}: {str(e).splitlines()[0][:200]}")
    ok = [v[0] for v in views if not any(f.startswith(v[0] + ":") for f in failed)]
    print(f"{len(ok)}/{len(views)} views refreshed: " + ", ".join(ok))
    for f in failed:
        print(f"  FAILED view {f}", file=sys.stderr)
    return failed


def refresh(engine, specs: list[TableSpec], funds: list[str] | None = None,
            dry_run: bool = False, verbose: bool = True,
            allow_shrink: set[str] | bool = False, views=None) -> list[dict]:
    """Fetch + full-replace each spec in its own transaction; one failure ≠ whole run.

    A failed table keeps its stored rows and gets a FAILED row in mirror_run.
    ``allow_shrink``: table names (or True for all) the size guards skip (minimum rows,
    shrink, per-call loss).
    ``views``: the registry's VIEWS, which a column type change may drop and rebuild."""
    view_sql = {v[0]: v[3] for v in (views or [])}
    results = []
    lm = None
    try:
        lm = cbpf_api.last_modified()
    except Exception as e:  # noqa: BLE001
        print(f"LastModified unavailable: {e}")
    if not dry_run:
        with engine.begin() as c:
            c.execute(text(f"set local lock_timeout = '{_LOCK_TIMEOUT}'"))
            for stmt in [s for s in RUN_DDL.split(";\n") if s.strip()]:
                c.execute(text(stmt))
            have = {r[0] for r in c.execute(text(
                "select column_name from information_schema.columns "
                "where table_schema = :s and table_name = 'mirror_run'"), {"s": SCHEMA})}
            for col, typ in _RUN_COLUMNS.items():
                if col not in have:
                    c.execute(text(f"alter table {SCHEMA}.mirror_run add column {col} {typ}"))
    for spec in specs:
        t0 = time.time()
        fetched_at = datetime.now(timezone.utc)
        print(f"{spec.name} ← {spec.kind}:{spec.source}" + (f" [{spec.fanout}]" if spec.fanout else ""), flush=True)

        def fail(stage: str, err: str, n_req: int | None = None, calls=None, _spec=spec, _t0=t0, _fa=fetched_at):
            print(f"  FAILED {stage}: {err[:500]}", file=sys.stderr, flush=True)
            results.append(dict(table=_spec.name, error=f"{stage}: {err}"))
            if not dry_run:
                _log_failure(engine, _spec, _fa, lm, stage, err, n_req, time.time() - _t0, calls)

        try:
            rows, n_req, dropped, misses, call_rows = fetch(spec, funds=funds, verbose=verbose)
        except Exception as e:  # noqa: BLE001
            fail("fetch", f"{type(e).__name__}: {e}")
            continue
        shrink_ok = allow_shrink is True or (isinstance(allow_shrink, set) and spec.name in allow_shrink)
        if len(rows) < spec.expected_min_rows and not shrink_ok:
            fail("check", f"{len(rows)} rows < expected minimum {spec.expected_min_rows}; stored rows kept. "
                 + _OVERRIDE.format(t=spec.name), n_req, call_rows)
            continue
        if dry_run:
            cols = build_columns(spec, rows)
            print(f"  {len(rows)} rows, {len(cols)} cols, {n_req} requests, {time.time()-t0:.0f}s")
            results.append(dict(table=spec.name, rows=len(rows), cols=len(cols)))
            continue
        try:
            # a pooled connection may have sat idle through a long fetch: start fresh
            engine.dispose()
            with engine.begin() as c:
                r = load(c, spec, rows, fetched_at, n_req, time.time() - t0, lm, dropped, misses,
                         shrink_ok, call_rows, view_sql)
        except Exception as e:  # noqa: BLE001
            fail("load", f"{type(e).__name__}: {e}", n_req, call_rows)
            continue
        print(f"  loaded {r['rows']} rows × {r['cols']} cols in {time.time()-t0:.0f}s"
              + ("" if r["key_unique"] in (None, True) else "  ⚠ declared key not unique"))
        results.append(dict(table=spec.name, **r))
        del rows
    return results
