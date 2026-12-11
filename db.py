"""
Database layer for the SCN2 L&D Page.

Implements the data model behind the concept paper: a central portal
with Planning / Training / Staffing sections that roll up into four
levels of scorecard (Compliance, Staffing Compliance, L&D, Senior
Leadership), plus a weekly training plan, an escalation/callout log,
trainer success metrics, and an L&D Operations structure.

Backed by Postgres (via RDS) when DATABASE_URL or Elastic Beanstalk's
RDS_* environment variables are present — this is the supported
production setup, since RDS is shared across every instance behind the
load balancer, unlike a local SQLite file. Falls back to a local SQLite
file only when no RDS connection info is configured (local dev without
a database attached). The get_db()/get_conn_kind() wrapper below hides
the differences so the rest of this file (121 call sites) never needs to
know or care which backend is live — see PGConnection/PGCursor.
"""
import sqlite3
import os
import json
import csv
import io
import uuid
import re
from collections import Counter, defaultdict
import threading
import functools
import logging
from datetime import datetime, date, timedelta
from urllib.parse import quote

import xt_processes

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "app.db")
GLOBAL_DB_PATH = os.path.join(os.path.dirname(__file__), "data", "sites_registry.db")
DEFAULT_SITE_CODE = "SCN2"

# Every request sets this once (see application.py's before_request
# hook) based on the session's current site, and every get_db() call
# for the rest of that request reads it — a thread-local rather than a
# plain module global so two requests being handled concurrently on
# different threads never see each other's site. Defaults to SCN2 (the
# site this app already had all its data under before multi-site
# support existed) so nothing that doesn't call set_current_site
# explicitly — a script, a test, a background job — silently loses
# access to the original data.
_site_context = threading.local()


def set_current_site(site_code):
    """Sets which site's database subsequent get_db() calls on this
    thread should connect to, for the rest of the current request."""
    _site_context.site = (site_code or DEFAULT_SITE_CODE).strip().upper()


def get_current_site():
    return getattr(_site_context, "site", None) or DEFAULT_SITE_CODE


def _safe_site_slug(site_code):
    """Lowercase, alnum/underscore-only version of a site code, safe to
    interpolate into a Postgres schema name or SQLite filename. Site
    codes are also validated at creation time (see create_site), but
    this is the last line of defense against anything reaching a raw
    SQL statement unsanitized."""
    return re.sub(r"[^a-z0-9_]", "", (site_code or "").strip().lower())


def _site_schema_name(site_code):
    """Postgres schema for one site. SCN2 stays in the default 'public'
    schema — that's where every table already lived before multi-site
    support existed, so this needs no migration for existing data.
    Every other site gets its own schema, created by create_site()."""
    site_code = (site_code or DEFAULT_SITE_CODE).strip().upper()
    if site_code == DEFAULT_SITE_CODE:
        return "public"
    return "site_" + _safe_site_slug(site_code)


def _site_db_path(site_code):
    """SQLite file for one site — same reasoning as _site_schema_name:
    SCN2 keeps using the original app.db so existing local/dev
    databases keep working with zero migration."""
    site_code = (site_code or DEFAULT_SITE_CODE).strip().upper()
    if site_code == DEFAULT_SITE_CODE:
        return DB_PATH
    return os.path.join(os.path.dirname(DB_PATH), f"app_{_safe_site_slug(site_code)}.db")


def _pg_dsn():
    """Returns a psycopg2-ready connection string if RDS/Postgres is
    configured via environment variables, else None (meaning: use local
    SQLite). Supports both a plain DATABASE_URL and the RDS_* variables
    Elastic Beanstalk auto-injects when an RDS instance is attached to
    the environment. RDS enforces SSL by default (rds.force_ssl) — a DSN
    with no sslmode gets rejected with a slightly cryptic "no pg_hba.conf
    entry... no encryption" error, so sslmode=require is always added
    unless the DSN already specifies one."""
    url = os.environ.get("DATABASE_URL")
    if url:
        # Some providers hand out "postgres://"; psycopg2 wants "postgresql://".
        url = url.replace("postgres://", "postgresql://", 1)
    else:
        host = os.environ.get("RDS_HOSTNAME")
        if not host:
            return None
        port = os.environ.get("RDS_PORT", "5432")
        dbname = os.environ.get("RDS_DB_NAME", "ebdb")
        user = os.environ.get("RDS_USERNAME")
        password = os.environ.get("RDS_PASSWORD")
        url = f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
    if "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=require"
    return url


USE_POSTGRES = _pg_dsn() is not None

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool

    # A fresh connection to RDS costs a real network round-trip (TCP +
    # SSL + auth) — cheap to ignore against a local SQLite file, but with
    # ~30-90 get_db() calls on some pages that adds up fast over the
    # network. Pooling keeps a handful of warm connections open per
    # gunicorn worker process instead of paying that cost on every call;
    # PGConnection.close() below returns a connection to the pool rather
    # than actually closing it, so none of the ~100 existing call sites
    # need to change. Each gunicorn worker gets its own pool because this
    # module is imported fresh in each forked worker process (the
    # Procfile doesn't use --preload) — if that ever changes, this pool
    # would need to move to per-worker post-fork setup instead of
    # module-level init, or every worker would share one pool's
    # connections across process boundaries, which is unsafe.
    #
    # Deliberately NOT created here at import time: if RDS is briefly
    # unreachable (still provisioning, a security group not open yet, a
    # network blip), eagerly connecting during module import would take
    # the whole app down at boot — gunicorn workers would fail to start
    # at all, which is a much worse failure than a handful of requests
    # getting a clear database error while the app itself stays up and
    # keeps serving everything else. _get_pg_pool() below creates it
    # lazily on first actual use instead, with a short connect_timeout
    # so a genuine outage fails fast rather than hanging the worker.
    _pg_pool = None
    _pg_pool_lock = threading.Lock()
    # Per worker process: 8 request threads and room for background work.
    # Two processes take at most 32 of RDS's connections.
    PG_POOL_MAX = 16

    def _get_pg_pool():
        global _pg_pool
        if _pg_pool is None:
            with _pg_pool_lock:
                if _pg_pool is None:
                    # Sized for the threaded web workers (Procfile): each
                    # thread holds one connection for its whole request
                    # (request scope), a request waiting on the model
                    # included, and the background re-attribution checks
                    # one out per statement. The pool refuses rather than
                    # waits when empty, so it must cover them all.
                    _pg_pool = psycopg2.pool.ThreadedConnectionPool(1, PG_POOL_MAX, _pg_dsn(), connect_timeout=5)
        return _pg_pool

# Tables whose primary key is a SERIAL/AUTOINCREMENT 'id' column — only
# these are safe to auto-append RETURNING id to on INSERT (see PGCursor
# below). A few tables use a natural-key primary key instead (login,
# employee_login) and have no 'id' column at all.
_TABLES_WITH_ID_PK = {
    "xt_scenarios", "xt_feedback", "xt_lend_rules",
    "tracked_items", "weekly_plan", "escalations", "record_escalations",
    "trainer_metrics", "ops_structure", "uploads", "trainings",
    "training_topic_links", "xt_hours", "training_slots", "slot_attendees",
    "trainer_am_assignments", "role_requests", "ambassadors",
    "ambassador_meetings", "ambassador_meeting_attendance",
    "ambassador_meeting_documents", "escalation_tickets", "escalation_ticket_records",
    "escalation_ticket_comments", "ir_roster", "ir_dashboard", "ir_umbrella", "ir_learn",
    "ir_role_config", "xt_standards", "ambassador_targets", "olr_weekly_metrics", "internal_xt_targets",
    "user_department_assignments", "ambassador_indirect_roles", "de_tech_role_mapping",
    "training_requests", "training_request_nominees",
    "floor_snapshots", "floor_presence",
    # floor_clock and floor_identity key on a natural column, not an id.
    "xt_exclusions", "ambassador_process_definitions", "ambassador_training_sessions",
    "xt_target_changes", "xt_rollup_snapshots", "xt_rollup_counts", "process_volume",
    "shift_time_sets", "shift_time_days", "shift_rotations", "shift_rotation_days",
    "process_plan",
    # xt_training_costs keys on the process name and shift_codes on the
    # code, not an id.
}
_INSERT_TABLE_RE = re.compile(r"INSERT\s+INTO\s+(\w+)", re.IGNORECASE)


class PGCursor:
    """Wraps a psycopg2 cursor so call sites written for sqlite3 keep
    working untouched: translates '?' placeholders to '%s', and — since
    Postgres has no cursor.lastrowid — appends RETURNING id to INSERTs
    against a table known to have an 'id' PK (see _TABLES_WITH_ID_PK)
    and exposes the returned value as .lastrowid, same as sqlite3. The
    connection runs in autocommit mode (see PGConnection), so a bad
    statement never poisons a later one in the same request the way a
    manual transaction would."""

    def __init__(self, cursor):
        self._cur = cursor
        self.lastrowid = None

    def _translate(self, query):
        return query.replace("?", "%s")

    def execute(self, query, params=()):
        q = self._translate(query)
        table_match = _INSERT_TABLE_RE.search(q)
        is_insert = (
            table_match is not None
            and table_match.group(1).lower() in _TABLES_WITH_ID_PK
            and "RETURNING" not in q.upper()
        )
        if is_insert:
            q = q.rstrip().rstrip(";") + " RETURNING id"
        self._cur.execute(q, params)
        if is_insert:
            row = self._cur.fetchone()
            self.lastrowid = row["id"] if row else None
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self):
        return self._cur.rowcount


class PGConnection:
    """Wraps a psycopg2 connection so the rest of db.py — written against
    sqlite3's conn.execute()/conn.executescript() API — works unchanged
    against Postgres. Runs in autocommit mode: this app's call pattern is
    short-lived per-request connections doing a handful of statements
    followed by conn.commit()/conn.close(), never a rollback — autocommit
    makes each statement durable immediately and, importantly, means one
    bad statement can't abort a whole transaction and block every
    statement after it (Postgres's default behavior otherwise)."""

    def __init__(self, conn):
        conn.autocommit = True
        self._conn = conn

    def execute(self, query, params=()):
        cur = PGCursor(self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
        return cur.execute(query, params)

    def cursor(self):
        # A handful of CSV-import functions grab one cursor and reuse it
        # across a row loop (rather than conn.execute() per row) — same
        # PGCursor wrapper either way.
        return PGCursor(self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))

    def executescript(self, script):
        # Postgres has no PRAGMA statements and no AUTOINCREMENT keyword;
        # translate the SQLite schema syntax to Postgres equivalents, then
        # run each statement in turn (psycopg2 doesn't support executing
        # several ;-separated statements in one call the way sqlite3 does).
        #
        # NEVER put a "--" comment inside a script passed to this method.
        # Splitting on ";" is naive about what a semicolon means: sqlite3's
        # own executescript() parses the whole script and handles comments
        # properly, so a comment here works locally and then breaks against
        # Postgres only. A comment holding a semicolon is split in half —
        # the front becomes a comment-only statement ("can't execute an
        # empty query") and the tail becomes prose in front of real SQL (a
        # syntax error). Either one aborts init_db(), which runs from
        # before_request, so every request 500s. This has cost a
        # production outage once; keep schema comments in Python, above
        # the call. test_schema_scripts.py enforces it.
        script = re.sub(r"\bINTEGER PRIMARY KEY AUTOINCREMENT\b", "SERIAL PRIMARY KEY", script, flags=re.IGNORECASE)
        cur = self._conn.cursor()
        for statement in script.split(";"):
            statement = statement.strip()
            if not statement or statement.upper().startswith("PRAGMA"):
                continue
            # Defense in depth for the first half of the failure above: a
            # chunk with nothing executable left in it is skipped rather
            # than sent to psycopg2 as an empty query.
            if all(not line.strip() or line.strip().startswith("--")
                   for line in statement.split("\n")):
                continue
            cur.execute(statement)

    def commit(self):
        pass  # autocommit is on — nothing to flush

    def close(self):
        _get_pg_pool().putconn(self._conn)  # returned to the pool, not actually closed


def _new_site_connection(site_code):
    """Opens a genuinely new connection to one site's data. This is the
    original, unpooled-at-the-request-level get_db() body — every
    caller now goes through get_db() below, which reuses one of these
    for the whole request instead of opening one per call."""
    if USE_POSTGRES:
        conn = _get_pg_pool().getconn()
        # autocommit must be set before running anything on this
        # connection, not after — a pooled connection may come back
        # from getconn() already mid-transaction from however it was
        # last used, and psycopg2 refuses to change autocommit while a
        # transaction is open ("set_session cannot be used inside a
        # transaction"). Setting it first means the SET search_path
        # below never itself opens a transaction in the first place.
        conn.autocommit = True
        # Pooled connections are reused across requests for potentially
        # different sites, so the search_path has to be (re-)set on
        # every checkout, not just once — a connection that last served
        # an STR1 request would otherwise still be pointed at STR1's
        # schema on the next request that borrows it, even for SCN2.
        schema = _site_schema_name(site_code)
        cur = conn.cursor()
        cur.execute(f'SET search_path TO "{schema}", public')
        cur.close()
        return PGConnection(conn)
    conn = sqlite3.connect(_site_db_path(site_code), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _new_global_connection():
    """Opens a genuinely new connection to the site-independent registry
    — the original get_global_db() body, same relationship to
    get_global_db() as _new_site_connection has to get_db()."""
    if USE_POSTGRES:
        conn = _get_pg_pool().getconn()
        # See the matching comment in _new_site_connection() — autocommit
        # must be set before the SET search_path query runs, not after.
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute('SET search_path TO "public"')
        cur.close()
        return PGConnection(conn)
    os.makedirs(os.path.dirname(GLOBAL_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(GLOBAL_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


# Statements that only read. Anything else invalidates the per-request
# lookup memo below — see _RequestConnection.execute.
_READ_ONLY_SQL_RE = re.compile(r"^\s*(SELECT|PRAGMA|WITH|EXPLAIN)\b", re.IGNORECASE)


class _RequestCursor:
    """Wraps a cursor taken from a request-scoped connection purely so
    writes issued through it (the CSV importers take one cursor and
    reuse it across a row loop) invalidate the lookup memo the same way
    writes issued through conn.execute() do."""

    def __init__(self, cursor):
        self._cur = cursor

    def execute(self, query, params=()):
        if not _READ_ONLY_SQL_RE.match(query):
            _invalidate_request_memo()
        return self._cur.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _RequestConnection:
    """One real connection, shared by every get_db() call in a single
    request.

    The app's ~120 data-access helpers are each written as a
    self-contained `conn = get_db() ... conn.close()` block, which is
    clear to read but meant one real connection open (and, on Postgres,
    one `SET search_path` network round-trip) per helper call — and the
    scorecard/ranking pages call those helpers thousands of times to
    render a single page. This wrapper keeps that call style working
    untouched while making close() a no-op: the connection is opened
    once per request and genuinely released in end_request_scope(),
    which Flask's teardown_request guarantees runs even when the view
    raises.

    Holding a connection for a whole request is only safe because
    PGConnection forces autocommit: an autocommit connection sitting
    idle between statements holds no open transaction, so it pins no
    MVCC snapshot, holds no row locks, and never shows up as 'idle in
    transaction'. Were this app using default (transactional) psycopg2
    connections, this change would trade a connection-churn problem for
    a much worse long-transaction one.
    """

    def __init__(self, conn, site_code):
        self._conn = conn
        self.site_code = site_code

    def execute(self, query, params=()):
        if not _READ_ONLY_SQL_RE.match(query):
            _invalidate_request_memo()
        return self._conn.execute(query, params)

    def cursor(self):
        return _RequestCursor(self._conn.cursor())

    def executescript(self, script):
        _invalidate_request_memo()
        return self._conn.executescript(script)

    def commit(self):
        # Still a real commit: SQLite needs it for durability, and
        # PGConnection.commit() is already a no-op under autocommit.
        return self._conn.commit()

    def close(self):
        # Deliberately does nothing. end_request_scope() owns the real
        # close for the connection's whole request-long lifetime.
        return None

    def _really_close(self):
        try:
            self._conn.close()
        except Exception:
            # A connection already broken by an earlier error must not
            # stop the rest of teardown from releasing everything else —
            # a leak here is exactly what exhausted the pool before.
            pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


# Per-request connection reuse and lookup memoization. Thread-local for
# the same reason the site context is (see _site_context): two requests
# handled concurrently on different threads must never share either.
_request_state = threading.local()


def _scope():
    return getattr(_request_state, "scope", None)


def begin_request_scope():
    """Starts a request's connection scope — called from application.py's
    before_request. Until this is called (a script, a test, a background
    job), get_db() behaves exactly as it always did and opens a fresh
    connection per call, so nothing outside a request context changes."""
    _request_state.scope = {"site": None, "global": None, "memo": {}}


def end_request_scope():
    """Releases whatever this request opened — called from
    teardown_request, which Flask runs even when the view raised, so a
    failing request can never leak a pooled connection."""
    scope = _scope()
    _request_state.scope = None
    if not scope:
        return
    for key in ("site", "global"):
        conn = scope.get(key)
        if conn is not None:
            conn._really_close()


def _invalidate_request_memo():
    """Any write through a request-scoped connection drops the whole
    lookup memo. Coarse on purpose: a route that changes a role and then
    re-reads it in the same request must see the new value, and dropping
    everything is the version of that rule with no per-function
    exceptions to get wrong."""
    scope = _scope()
    if scope is not None:
        scope["memo"].clear()


def _memo_key(value):
    """A hashable stand-in for one memo argument.

    Lists are how this app spells a manager scope and a section list, so
    refusing to key on them meant the busiest lookups in the app — the
    ones taking a scope — silently never cached at all. Order is kept
    rather than sorted, because ["am1","am2"] and ["am2","am1"] are the
    same question but a list whose order a caller cares about would be
    wrong to flatten; keeping it only costs a duplicate entry."""
    if isinstance(value, (list, tuple)):
        return ("seq", tuple(_memo_key(v) for v in value))
    if isinstance(value, (set, frozenset)):
        return ("set", tuple(sorted(_memo_key(v) for v in value)))
    if isinstance(value, dict):
        return ("map", tuple(sorted((k, _memo_key(v)) for k, v in value.items())))
    return value


def request_memoize(fn):
    """Memoizes one read-only lookup for the duration of a single
    request, keyed by the current site plus the call's arguments.

    Only for functions that read slowly-changing org/profile data and
    whose return value callers don't mutate. Outside a request scope
    this is a straight pass-through, and any write through a
    request-scoped connection clears the memo (see
    _invalidate_request_memo), so a cached value can't outlive a change
    to the rows behind it.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        scope = _scope()
        if scope is None:
            return fn(*args, **kwargs)
        try:
            key = (fn.__name__, get_current_site(),
                   tuple(_memo_key(a) for a in args),
                   tuple(sorted((k, _memo_key(v)) for k, v in kwargs.items()))
                   if kwargs else ())
            hash(key)
        except TypeError:
            # An argument nothing can be keyed on — just don't cache.
            return fn(*args, **kwargs)
        memo = scope["memo"]
        if key in memo:
            return memo[key]
        value = fn(*args, **kwargs)
        memo[key] = value
        return value

    wrapper.__wrapped__ = fn
    return wrapper


def get_db():
    """Connection scoped to the current site (see set_current_site) —
    Postgres via a schema-scoped search_path, SQLite via a per-site
    file. Every one of this file's ~120 existing call sites keeps
    working unchanged: whichever site was set for this request, every
    query on this connection transparently only sees that site's data.

    Inside a request (see begin_request_scope) the same connection is
    handed back to every caller and close() on it is a no-op, so a page
    that calls a hundred helpers opens one connection rather than a
    hundred. The scope holds a single site connection at a time: when
    the site context changes mid-request — which only Regional
    Overview's per-site loop does — the previous site's connection is
    released before the new one is opened, so that loop costs one
    connection per site in sequence rather than holding all of them at
    once against a pool that maxes out at 10.
    """
    site_code = get_current_site()
    scope = _scope()
    if scope is None:
        return _new_site_connection(site_code)
    existing = scope["site"]
    if existing is not None:
        if existing.site_code == site_code:
            return existing
        existing._really_close()
        # Connections are per-site; anything memoized for the old site
        # must not be read back under the new one. (The memo key includes
        # the site too — this is the belt to that braces.)
        scope["memo"].clear()
        scope["site"] = None
    conn = _RequestConnection(_new_site_connection(site_code), site_code)
    scope["site"] = conn
    return conn


def get_global_db():
    """Connection to the small, site-independent registry: the list of
    sites themselves, and who has cross-site (regional) access — this
    is what the site switcher and Weekly Business Review read, and it
    must be reachable no matter which site is 'current', so it's never
    routed through get_db()/set_current_site. Postgres: always the
    'public' schema explicitly, regardless of the current site's
    search_path. SQLite: a dedicated file, separate from any site's
    per-site database file.

    Request-scoped in the same way as get_db(), in its own slot — it
    stays valid across a site switch, since it doesn't depend on which
    site is current.
    """
    scope = _scope()
    if scope is None:
        return _new_global_connection()
    existing = scope["global"]
    if existing is not None:
        return existing
    conn = _RequestConnection(_new_global_connection(), None)
    scope["global"] = conn
    return conn

def get_storage_diagnostics():
    """Self-check for the exact 'data disappears on refresh' failure mode
    this is meant to prevent: local SQLite/local disk only exist on ONE
    EB instance, so if the environment is running more than one, only
    the instance that received a given write has it — a different
    instance serving the next request won't. Surfaced on L&D Settings so
    an admin can tell at a glance whether the environment variables that
    switch this over to shared storage (RDS, S3) are actually picked up,
    without needing AWS console access to check."""
    pg_dsn = _pg_dsn()
    db_detail = None
    if USE_POSTGRES and pg_dsn:
        # Don't leak the password — show host/db only.
        try:
            after_at = pg_dsn.split("@", 1)[1]
            db_detail = after_at.split("?")[0]
        except IndexError:
            db_detail = None
    return {
        "db_backend": "postgres" if USE_POSTGRES else "sqlite",
        "db_detail": db_detail,
        "storage_backend": "s3" if USE_S3 else "local",
        "storage_detail": S3_BUCKET if USE_S3 else None,
    }

# Sections match the concept paper's structure exactly, so the UI labels
# and the data model never drift apart.
SECTIONS = {
    "planning_compliance": "Compliance & Refresher Training",
    "planning_de_tech": "DE Technical Briefing",
    "planning_indirect_roles": "Indirect Roles Compliance",
    "planning_bts": "BTS Compliance",
    "training_learn": "Self-Learning — Learn",
    "training_curiosity": "Self-Learning — Curiosity",
    "training_compliance_self": "Self-Learning — Compliance",
    "staffing_xt": "Cross-Training (XT) Status",
    "staffing_instructor": "Ambassador / Peer Availability",
    "staffing_indirect_coverage": "Indirect Role Coverage",
    "compliance_safety": "Safety Training Compliance",
    "xt_hours": "Cross-Training — Hours on Function",
}

# The only sections L&D/Trainers can push data into via the Upload page.
# Everything else in SECTIONS still exists and still feeds Reporting/AM
# Overview — it's just sourced some other way, not through manual upload.
UPLOADABLE_SECTIONS = ["compliance_safety", "planning_de_tech", "planning_indirect_roles", "planning_bts"]

# CSV import once also offered xt_hours, the LDMT Hours on Function
# export. It no longer does: xt_hours is built from the FCLM history
# (rebuild_hours_from_fclm) and from nowhere else, so every page that
# reads trained status, hours on a process or home department — the
# standards, retention, ambassador readiness — reads FCLM. An upload
# beside the sync would be overwritten by the next sync, or worse,
# would quietly win until it was.
CSV_IMPORT_SECTIONS = list(UPLOADABLE_SECTIONS)

PLANNING_SECTIONS = ["planning_compliance", "planning_de_tech", "planning_indirect_roles", "planning_bts"]
TRAINING_SECTIONS = ["training_learn", "training_curiosity", "training_compliance_self"]
STAFFING_SECTIONS = ["staffing_xt", "staffing_instructor", "staffing_indirect_coverage"]
COMPLIANCE_SECTIONS = ["compliance_safety"]

# L&D Management shift tabs
SHIFTS = {"early": "Early Shift", "late": "Late Shift", "night": "Night Shift"}
DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

# Ambassador Management — departments that carry their own ambassador roster
# per shift.
AMBASSADOR_DEPARTMENTS = ["Receive", "RSP", "Pack Singles", "Pack Multis", "AFE", "Ship Dock", "ICQA"]

# The same physical area goes by more than one name depending on which
# data source you're looking at — the Indirect Role Helper table (and
# the raw IR Dashboard/Umbrella exports it's built from) call AFE's area
# "Chutings", never "AFE"; other exports may use combined shorthand like
# "IC/QA/CS" for ICQA. Ambassador targets, process lists, and any
# AM-department comparison need to treat these as the same department,
# not silently fail to match because of which system a name came from.
DEPARTMENT_ALIAS_GROUPS = {
    "AFE": {"AFE", "Chutings"},
    "ICQA": {"ICQA", "IC/QA/CS", "IC", "QA", "CS"},
}


def department_group(name):
    """Every known name-variant for this department, so matching can
    treat informal/alternate names (Chutings for AFE, IC/QA/CS for
    ICQA) as the same department. Returns {name} unchanged for anything
    with no known aliases."""
    if not name:
        return {name}
    name = name.strip()
    for canonical, group in DEPARTMENT_ALIAS_GROUPS.items():
        if name == canonical or name in group:
            return group
    return {name}


def normalize_department(name):
    """The canonical department name (AFE, ICQA, ...) for a raw value
    that might be an informal alias — used wherever a department needs
    to be compared against AMBASSADOR_DEPARTMENTS or looked up in
    AMBASSADOR_DEPT_PROCESSES, both of which are keyed by canonical
    name only."""
    if not name:
        return name
    name = name.strip()
    for canonical, group in DEPARTMENT_ALIAS_GROUPS.items():
        if name == canonical or name in group:
            return canonical
    return name


def get_app_setting(key, default=None):
    conn = get_db()
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_app_setting(key, value, updated_by):
    conn = get_db()
    conn.execute(
        "INSERT INTO app_settings (key, value, updated_by, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
        (key, str(value), updated_by, _now()),
    )
    conn.commit()
    conn.close()


# How many days a person can go without being staffed on a process
# before their proficiency status is considered to become Lapsed. This
# is a single uniform threshold applied the same way regardless of
# their CURRENT status (Proficient, Refresh, or Practice) — it is not
# a separate per-tier countdown, so "days until expiry" always means
# "days until this person is projected to become Lapsed on this
# process," never "days until they drop one step down the ladder."
# This is a genuine operational policy value this app has no
# authoritative source for —
# it isn't defined anywhere in the data or any spec seen so far — so
# it's a configurable setting (app_settings key
# 'xt_proficiency_expiry_days'), not a hardcoded constant. The 90-day
# default below is only a placeholder until the real policy is
# confirmed and set via Cross-Training Definitions.
XT_PROFICIENCY_EXPIRY_DAYS_DEFAULT = 90


def get_xt_proficiency_expiry_days():
    val = get_app_setting("xt_proficiency_expiry_days")
    try:
        return int(val) if val is not None else XT_PROFICIENCY_EXPIRY_DAYS_DEFAULT
    except ValueError:
        return XT_PROFICIENCY_EXPIRY_DAYS_DEFAULT


# The smallest group size a Trainer-generated draft slot will be created
# for — running a session for one or two people isn't worth the
# instructor's time, so anyone left over after grouping by topic in
# chunks under this size stays unscheduled rather than getting a slot
# of their own; they're picked up automatically next time the draft
# generator runs and there are enough of them. Trainer-editable via
# Weekly Training Plan, not a hardcoded constant, since this is a
# staffing/cost judgment call, not a fact this app can derive.
TRAINER_DRAFT_MIN_CAPACITY_DEFAULT = 4


def get_trainer_draft_min_capacity():
    val = get_app_setting("trainer_draft_min_capacity")
    try:
        return max(1, int(val)) if val is not None else TRAINER_DRAFT_MIN_CAPACITY_DEFAULT
    except ValueError:
        return TRAINER_DRAFT_MIN_CAPACITY_DEFAULT


def set_trainer_draft_min_capacity(value, updated_by):
    value = max(1, int(value))
    set_app_setting("trainer_draft_min_capacity", value, updated_by)
    return value


def find_training_id_for_topic(sections, topic):
    """The trainings catalog entry that covers this topic, if any is
    linked (see training_topic_links / L&D Settings) — checked across
    every section a metric can appear under, since Safety Compliance's
    topics can be linked from either planning_compliance or
    compliance_safety. Used so a generated draft slot shows the real
    training name instead of 'Untitled training.'"""
    conn = get_db()
    ph = ",".join("?" * len(sections))
    row = conn.execute(
        f"SELECT training_id FROM training_topic_links WHERE section IN ({ph}) AND topic=? LIMIT 1",
        list(sections) + [topic],
    ).fetchone()
    conn.close()
    return row["training_id"] if row else None


def compute_xt_expiry(last_date_on_process, proficiency_status=None, threshold_days=None):
    """Given a last-worked-the-process date, the date this person is
    projected to become Lapsed on this process if they never get
    staffed on it again, and how many days from today that is
    (negative = already past it). This is a single uniform threshold —
    it applies the same way whether they're currently Proficient,
    Refresh, or Practice, so the result always means 'days until
    Lapsed,' never 'days until dropping one step down the ladder.'
    Returns (expiry_date, days_until) or (None, None) if there's no
    last-date on record, OR if their status is already Lapsed — Lapsed
    is the bottom of the ladder, there's nothing further to project
    (and if last_date_on_process happens to be recent, showing a
    projected date would nonsensically land in the FUTURE, which is
    exactly backwards)."""
    if not last_date_on_process:
        return None, None
    if proficiency_status == "Lapsed":
        return None, None
    if threshold_days is None:
        threshold_days = get_xt_proficiency_expiry_days()
    try:
        last_dt = datetime.strptime(last_date_on_process[:10], "%Y-%m-%d").date()
    except ValueError:
        return None, None
    expiry = last_dt + timedelta(days=threshold_days)
    days_until = (expiry - date.today()).days
    return expiry.isoformat(), days_until


@request_memoize
def _assigned_departments_by_login():
    """The whole department-assignment table, by login — same reason as
    _user_roles_by_login: the rankings ask once per manager."""
    conn = get_db()
    rows = conn.execute(
        "SELECT login, department FROM user_department_assignments ORDER BY login, department"
    ).fetchall()
    conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["login"], []).append(normalize_department(r["department"]))
    return out


def get_assigned_departments(login):
    """Departments explicitly assigned to this login — used for Senior
    Operations Managers, who don't have one personal department the way
    an Area Manager does but still need real Indirect Roles, Cross-
    Training, and Ambassador metrics on their own scorecard. Returned
    in canonical form (aliases resolved)."""
    return list(_assigned_departments_by_login().get(login, []))


def add_assigned_department(login, department, assigned_by):
    conn = get_db()
    conn.execute(
        "INSERT INTO user_department_assignments (login, department, assigned_by, assigned_at) VALUES (?,?,?,?) "
        "ON CONFLICT (login, department) DO NOTHING",
        (login, normalize_department(department), assigned_by, _now()),
    )
    conn.commit()
    conn.close()


def remove_assigned_department(login, department):
    conn = get_db()
    conn.execute(
        "DELETE FROM user_department_assignments WHERE login=? AND department=?",
        (login, normalize_department(department)),
    )
    conn.commit()
    conn.close()

# Ambassador Meetings — the weekly meeting groupings. Pack Multis, Pack
# Singles, and AFE share one meeting; everyone else meets on their own.
# ICQA doesn't have a standing weekly meeting, so it's deliberately left
# out here even though it has its own ambassador roster above.
AMBASSADOR_MEETING_GROUPS = [
    ("receive", "Receive", ["Receive"]),
    ("rsp", "RSP", ["RSP"]),
    ("pack", "Pack Multis, Pack Singles & AFE", ["Pack Multis", "Pack Singles", "AFE"]),
    ("ship_dock", "Ship Dock", ["Ship Dock"]),
]
AMBASSADOR_MEETING_GROUP_MAP = {key: (label, depts) for key, label, depts in AMBASSADOR_MEETING_GROUPS}

# The 3-card grouping for the Reporting page's Attendance/Hours tabs —
# a coarser rollup than AMBASSADOR_MEETING_GROUPS above (which drives
# the actual meeting schedule): Receive and RSP combined into one card
# here, Pack stays as-is, Ship Dock stays as-is. Note ICQA isn't in any
# of these three, same as it isn't in AMBASSADOR_MEETING_GROUPS either —
# it has no ambassador meeting cadence in this app currently.
AMBASSADOR_REPORT_CARD_GROUPS = [
    ("receive_rsp", "Receive & RSP", ["Receive", "RSP"]),
    ("pack", "Pack Multis, Pack Singles & AFE/Chutings", ["Pack Multis", "Pack Singles", "AFE"]),
    ("ship_dock", "Ship Dock", ["Ship Dock"]),
]

# Ambassador Management — which Merged Function process(es) to show hours
# for, per department, and the flag threshold. Matched case-insensitively
# against xt_hours.merged_function; a process with no matching row at all
# (never trained in it) counts as 0 hours, not missing.
AMBASSADOR_DEPT_PROCESSES = {
    "Receive": ["Each Receive", "Decant", "Pallet Decant", "PAX"],
    "RSP": ["Stow Each Nike", "Stow Each Nike Light", "Pick"],
    "Pack Multis": ["Pack Multis", "Pick to Rebin"],
    "AFE": ["Rebin", "Induct", "Chutings"],
    "Pack Singles": ["Pack Singles", "SmartPaper"],
}
# ^ Only used once, to seed ambassador_process_definitions on a fresh
# database (see init_db) — the live source of truth is that table from
# then on, editable by admins via Ambassador Definitions. Don't read
# this dict directly anywhere else; use get_ambassador_processes_by_department().
AMBASSADOR_HOURS_FLAG_THRESHOLD = 20
AMBASSADOR_PRACTICE_HEALTH_TARGET = 95


def ambassador_process_threshold(process):
    """Every tracked ambassador process uses the same 20-hour standard."""
    return AMBASSADOR_HOURS_FLAG_THRESHOLD


def get_ambassador_processes_by_department():
    """{department: [process, ...]} from ambassador_process_definitions —
    the admin-editable live source of truth for which processes count
    toward Ambassador Practice Health in which department. A department
    with no rows here simply isn't tracked at all (shown as such on the
    Ambassador Practice page, not as a misleading 0)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT department, process FROM ambassador_process_definitions ORDER BY department, process"
    ).fetchall()
    conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["department"], []).append(r["process"])
    return out


def get_ambassador_process_definitions():
    """Every process definition row, for the Ambassador Definitions admin
    page — includes id (for deletion) and who added it and when."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM ambassador_process_definitions ORDER BY department, process"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_ambassador_process_definition(department, process, added_by):
    """Adds one (department, process) pair to be tracked for Ambassador
    Practice Health. Re-adding the same pair is a harmless no-op via
    ON CONFLICT, not a duplicate row."""
    department = (department or "").strip()
    process = (process or "").strip()
    if not department or not process:
        raise ValueError("department and process are both required")
    if department not in AMBASSADOR_DEPARTMENTS:
        raise ValueError(f"'{department}' isn't a recognized Ambassador department")
    conn = get_db()
    conn.execute(
        """INSERT INTO ambassador_process_definitions (department, process, added_by, added_at)
           VALUES (?,?,?,?)
           ON CONFLICT (department, process) DO NOTHING""",
        (department, process, added_by, _now()),
    )
    conn.commit()
    conn.close()


def remove_ambassador_process_definition(definition_id):
    """Removes one process definition — the department stops being
    tracked for that specific process going forward (existing xt_hours
    data isn't touched; this only changes what's tracked from now on)."""
    conn = get_db()
    conn.execute("DELETE FROM ambassador_process_definitions WHERE id=?", (definition_id,))
    conn.commit()
    conn.close()

AMBASSADOR_ATTENDANCE_STATUSES = [
    ("present", "Present"),
    ("absent", "Absent"),
    ("onsite_no_attend", "Onsite, did not attend"),
    ("excused", "Excused"),
]
AMBASSADOR_ATTENDANCE_LABELS = dict(AMBASSADOR_ATTENDANCE_STATUSES)

AMBASSADOR_MEETING_STATUSES = {"held": "Held", "cancelled": "Cancelled", "biweekly_skip": "Biweekly — no meeting this week"}

# Meeting documents (agendas, slide decks, photos) are stored in S3 when
# an S3_BUCKET is configured — required for a multi-instance deployment,
# same reason as RDS for the database: local instance disk isn't shared
# across EB instances behind the load balancer, so an upload one instance
# receives would be invisible to requests any other instance serves.
# Falls back to local disk (data/ambassador_docs/) when no bucket is
# configured, for local dev without S3 attached.
AMBASSADOR_DOCS_DIR = os.path.join(os.path.dirname(__file__), "data", "ambassador_docs")
AMBASSADOR_DOC_ALLOWED_EXT = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".jpg", ".jpeg", ".png", ".gif", ".webp"}
AMBASSADOR_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}

S3_BUCKET = os.environ.get("S3_BUCKET") or os.environ.get("AWS_S3_BUCKET")
USE_S3 = bool(S3_BUCKET)

if USE_S3:
    import boto3
    _s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def storage_save(stored_name, file_obj):
    """Saves an uploaded file (a werkzeug FileStorage, already at its
    start) under stored_name — to S3 if configured, else local disk."""
    if USE_S3:
        _s3_client.upload_fileobj(file_obj, S3_BUCKET, stored_name)
    else:
        os.makedirs(AMBASSADOR_DOCS_DIR, exist_ok=True)
        file_obj.save(os.path.join(AMBASSADOR_DOCS_DIR, stored_name))


def storage_delete(stored_name):
    if USE_S3:
        _s3_client.delete_object(Bucket=S3_BUCKET, Key=stored_name)
    else:
        path = os.path.join(AMBASSADOR_DOCS_DIR, stored_name)
        if os.path.exists(path):
            os.remove(path)


def storage_presigned_url(stored_name, original_name, content_type, inline, expires_in=300):
    """S3 mode only: a short-lived signed URL the browser can be
    redirected straight to, with the same inline-vs-download and
    filename behavior the local-disk route provides — so S3 mode is a
    drop-in replacement, not a different experience."""
    disposition = "inline" if inline else "attachment"
    return _s3_client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": S3_BUCKET, "Key": stored_name,
            "ResponseContentType": content_type or "application/octet-stream",
            "ResponseContentDisposition": f'{disposition}; filename="{original_name}"',
        },
        ExpiresIn=expires_in,
    )


def storage_local_path(stored_name):
    """Local-disk mode only — the on-disk path for a stored file."""
    return os.path.join(AMBASSADOR_DOCS_DIR, stored_name)


def storage_exists(stored_name):
    if USE_S3:
        try:
            _s3_client.head_object(Bucket=S3_BUCKET, Key=stored_name)
            return True
        except Exception:
            return False
    return os.path.exists(storage_local_path(stored_name))

# Roles that have a specific shift assignment (Team Lead / Trainer / Area
# Manager / Operations Manager). Learning Manager and Senior Operations
# Manager are exempt — they're responsible for their whole org across all
# shifts, not one in particular.
SHIFT_BOUND_ROLES = {"team_lead", "trainer", "am", "om"}

# DE Technical Briefing is normally the managers' own responsibility on the
# floor, not something L&D centrally schedules — except these two, which
# DO get offered via the Weekly Training Plan same as Safety Compliance.
DE_TECH_CENTRALLY_SCHEDULED = ["FSRI", "Robotic Arm Palletizer"]


def _derive_shift(shift_pattern):
    """Shift codes in the operational data are prefixed D/L/N for
    early/late/night (e.g. 'D08A5CPY', 'L58F8R80', 'N58FC5JI')."""
    if not shift_pattern:
        return None
    return {"D": "early", "L": "late", "N": "night"}.get(shift_pattern[0].upper())


def _ir_shift(raw):
    """The Indirect Role tool's own 'shift' column uses F/S/N or
    ES/LS/NS — a different convention from _derive_shift's D/L/N shift
    PATTERN codes, so it gets its own mapping."""
    t = (raw or "").strip().upper()
    if t in ("F", "ES"):
        return "early"
    if t in ("S", "LS"):
        return "late"
    if t in ("N", "NS"):
        return "night"
    return None


def get_employee_shift(employee_login):
    """Best-effort shift lookup for one employee, checked across every
    source that happens to carry it — ir_dashboard first (most direct
    for Indirect Roles work), then xt_hours. Returns None if the
    employee isn't in either, which callers must handle explicitly
    rather than silently defaulting to a shift they were never
    confirmed to work."""
    if not employee_login:
        return None
    conn = get_db()
    row = conn.execute(
        "SELECT shift_pattern FROM ir_dashboard WHERE lower(login)=? AND shift_pattern IS NOT NULL LIMIT 1",
        (employee_login.lower(),),
    ).fetchone()
    if row and row["shift_pattern"]:
        shift = _derive_shift(row["shift_pattern"])
        if shift:
            conn.close()
            return shift
    row = conn.execute(
        "SELECT shift FROM xt_hours WHERE lower(employee_login)=? AND shift IS NOT NULL LIMIT 1",
        (employee_login.lower(),),
    ).fetchone()
    conn.close()
    return row["shift"] if row else None


def get_de_tech_centrally_scheduled_gaps():
    """Everyone currently overdue or gapped on FSRI or the Robotic Arm
    Palletizer briefing — the two DE Technical Briefing topics that are
    centrally scheduled by Trainers rather than planned by an Area
    Manager/Team Lead and executed by an Indirect Roles Ambassador (see
    DE_TECH_CENTRALLY_SCHEDULED). Grouped by shift, with each person's
    shift resolved via get_employee_shift — anyone whose shift can't be
    determined is kept in its own 'unknown' bucket rather than silently
    dropped or guessed into a shift."""
    return get_trainer_planned_gaps(["planning_de_tech"], topic_filter=DE_TECH_CENTRALLY_SCHEDULED)


# Which of the 7 L&D metrics a Trainer plans directly, versus which are
# planned by an Area Manager/Team Lead and executed by an Indirect
# Roles Ambassador. Trainers plan all of Safety Compliance, plus DE
# Tech's two centrally-scheduled topics specifically (FSRI, Robotic Arm
# Palletizer — everything else in DE Tech, and all of Indirect Roles,
# is Ambassador territory, not Trainer territory). Each entry maps a
# metric_key to (sections, topic_filter) — topic_filter=None means
# every topic in those sections counts, not just a named subset.
TRAINER_PLANNED_METRICS = {
    "safety_compliance": (["planning_compliance", "compliance_safety"], None),
    "de_tech": (["planning_de_tech"], DE_TECH_CENTRALLY_SCHEDULED),
}


def get_de_tech_ambassador_gaps():
    """Everyone currently overdue or gapped on any DE Technical Briefing
    topic OTHER than FSRI/Robotic Arm Palletizer — the topics an Area
    Manager/Team Lead plans directly, executed by an Indirect Roles
    Ambassador qualified for that topic (see
    get_ambassadors_qualified_for_topic). Same shape and shift-grouping
    as get_trainer_planned_gaps."""
    conn = get_db()
    exclude_ph = ",".join("?" * len(DE_TECH_CENTRALLY_SCHEDULED))
    status_ph = ",".join("?" * len(STATUS_GAP))
    rows = conn.execute(
        f"""SELECT employee_login, full_name, am_login, subcategory, status, due_date
            FROM tracked_items
            WHERE section='planning_de_tech' AND status IN ({status_ph})
              AND subcategory NOT IN ({exclude_ph})""",
        list(STATUS_GAP) + list(DE_TECH_CENTRALLY_SCHEDULED),
    ).fetchall()
    conn.close()
    by_shift = {"early": [], "late": [], "night": [], "unknown": []}
    for r in rows:
        shift = get_employee_shift(r["employee_login"]) or "unknown"
        by_shift.setdefault(shift, []).append({
            "employee_login": r["employee_login"],
            "full_name": r["full_name"] or r["employee_login"],
            "am_login": r["am_login"],
            "topic": r["subcategory"],
            "status": r["status"],
            "due_date": r["due_date"],
        })
    return by_shift


def get_ambassadors_qualified_for_topic(metric_key, topic, shift=None):
    """Every active Indirect Roles Ambassador set up to train the given
    topic — for metric_key='de_tech', via the chain ambassador →
    ambassador_indirect_roles → de_tech_role_mapping → this topic; for
    metric_key='indirect_roles', the same chain minus the last hop
    (topic is itself an ir_role_config.role name). Optionally narrowed
    to one shift, since an Area Manager planning a session needs an
    ambassador who's actually working that shift."""
    conn = get_db()
    if metric_key == "de_tech":
        q = """SELECT DISTINCT a.id, a.login, a.full_name, a.shift, a.department
               FROM ambassadors a
               JOIN ambassador_indirect_roles air ON air.ambassador_id = a.id
               JOIN de_tech_role_mapping dtm ON dtm.ir_role_config_id = air.ir_role_config_id
               WHERE a.active=1 AND a.is_indirect_roles_ambassador=1 AND dtm.de_tech_topic=?"""
        params = [topic]
    elif metric_key == "indirect_roles":
        q = """SELECT DISTINCT a.id, a.login, a.full_name, a.shift, a.department
               FROM ambassadors a
               JOIN ambassador_indirect_roles air ON air.ambassador_id = a.id
               JOIN ir_role_config irc ON irc.id = air.ir_role_config_id
               WHERE a.active=1 AND a.is_indirect_roles_ambassador=1 AND irc.role=?"""
        params = [topic]
    else:
        conn.close()
        return []
    if shift:
        q += " AND a.shift=?"
        params.append(shift)
    q += " ORDER BY a.full_name, a.login"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    conn.close()
    return rows


def add_ambassador_training_session(metric_key, topic, employee_login, employee_name,
                                     ambassador_login, ambassador_name, shift,
                                     planned_date, planned_time, planned_by):
    """An Area Manager/Team Lead planning one associate into a session
    with a specific Ambassador — for the topics Ambassadors execute
    (regular DE Tech topics, and all of Indirect Roles), not the two
    Trainer-led DE Tech topics (see TRAINER_PLANNED_METRICS for those
    instead)."""
    conn = get_db()
    conn.execute(
        """INSERT INTO ambassador_training_sessions
           (metric_key, topic, employee_login, employee_name, ambassador_login, ambassador_name,
            shift, planned_date, planned_time, planned_by, planned_at, status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?, 'planned')""",
        (metric_key, topic, employee_login, employee_name, ambassador_login, ambassador_name,
         shift, planned_date, planned_time, planned_by, _now()),
    )
    conn.commit()
    conn.close()


def get_ambassador_training_sessions(planned_by=None, week_start=None):
    """Sessions an Area Manager/Team Lead has already planned — narrowed
    to one planner and/or one calendar week (Sunday-Saturday, matching
    week_dates elsewhere in this app) when given."""
    conn = get_db()
    q = "SELECT * FROM ambassador_training_sessions WHERE status != 'cancelled'"
    params = []
    if planned_by:
        q += " AND planned_by=?"
        params.append(planned_by)
    if week_start:
        dates = week_dates(week_start)
        q += f" AND planned_date IN ({','.join('?' * len(dates))})"
        params += dates
    q += " ORDER BY planned_date, planned_time"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    conn.close()
    return rows


def cancel_ambassador_training_session(session_id, cancelled_by):
    """Soft-cancel — keeps the row (so a planner can see it was
    cancelled rather than just vanishing) but excludes it from
    get_ambassador_training_sessions and no longer counts as 'already
    planned' for duplicate-booking checks."""
    conn = get_db()
    conn.execute("UPDATE ambassador_training_sessions SET status='cancelled' WHERE id=?", (session_id,))
    conn.commit()
    conn.close()


def get_trainer_planned_gaps(sections, topic_filter=None):
    """Everyone currently overdue or gapped within the given
    tracked_items section(s) — optionally narrowed to a specific set of
    topics (subcategory values); pass None to include every topic in
    those sections. Grouped by shift, with each person's shift resolved
    via get_employee_shift — anyone whose shift can't be determined is
    kept in its own 'unknown' bucket rather than silently dropped or
    guessed into a shift. This is the general-purpose version behind
    every Trainer-planned metric (see TRAINER_PLANNED_METRICS) — DE
    Tech's FSRI/Robotic-Arm-Palletizer carve-out is just one call into
    this with a topic_filter; Safety Compliance is the same call with
    none, since a Trainer plans every Safety topic, not a named subset."""
    conn = get_db()
    section_ph = ",".join("?" * len(sections))
    status_ph = ",".join("?" * len(STATUS_GAP))
    q = f"""SELECT employee_login, full_name, am_login, subcategory, status, due_date
            FROM tracked_items
            WHERE section IN ({section_ph}) AND status IN ({status_ph})"""
    params = list(sections) + list(STATUS_GAP)
    if topic_filter:
        q += f" AND subcategory IN ({','.join('?' * len(topic_filter))})"
        params += list(topic_filter)
    rows = conn.execute(q, params).fetchall()
    conn.close()
    by_shift = {"early": [], "late": [], "night": [], "unknown": []}
    for r in rows:
        shift = get_employee_shift(r["employee_login"]) or "unknown"
        by_shift.setdefault(shift, []).append({
            "employee_login": r["employee_login"],
            "full_name": r["full_name"] or r["employee_login"],
            "am_login": r["am_login"],
            "topic": r["subcategory"],
            "status": r["status"],
            "due_date": r["due_date"],
        })
    return by_shift


def _ci_row(row):
    """Case-insensitive header lookup for a csv.DictReader row — the
    Indirect Role tool's four source exports don't consistently agree on
    header casing across sheets ('shift' vs 'Shift'), so every lookup
    here is by lowercased header name."""
    return {(k or "").strip().lower(): v for k, v in row.items() if k}


def _ir_rows_from_upload(file_bytes, filename):
    """Yields case-insensitive-keyed row dicts from either a CSV or an
    .xlsx upload — the Indirect Role tool's four sources are equally
    likely to arrive as either, since they're usually just an export
    someone re-saves. Detects by filename extension, falling back to
    CSV if it doesn't look like an Excel file."""
    if (filename or "").lower().endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows_iter = ws.iter_rows(values_only=True)
        try:
            headers = [str(h).strip() if h is not None else "" for h in next(rows_iter)]
        except StopIteration:
            return
        for row in rows_iter:
            if row is None or all(v is None for v in row):
                continue
            d = {headers[i]: row[i] for i in range(min(len(headers), len(row)))}
            yield _ci_row(d)
        wb.close()
    else:
        text = file_bytes.decode("utf-8-sig")
        for row in csv.DictReader(io.StringIO(text)):
            yield _ci_row(row)


def ingest_ir_roster_csv(file_bytes, filename):
    """employeeList-SCN2 — the roster export (CSV or .xlsx). Only used
    for one thing: flagging Management Area ID 20, which the Jambuster
    role excludes from counting (matches the source tool's dA20
    exclusion list)."""
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    cur.execute("DELETE FROM ir_roster")
    n = 0
    for row in _ir_rows_from_upload(file_bytes, filename):
        login = _clean(row.get("user id") or row.get("employee login") or row.get("login"))
        if not login:
            continue
        cur.execute(
            "INSERT INTO ir_roster (login, management_area_id, full_name, updated_at) VALUES (?,?,?,?)",
            (login, _clean(row.get("management area id")), _clean(row.get("employee name")), now),
        )
        n += 1
    cur.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                (filename, "ir_roster", now, n))
    conn.commit()
    conn.close()
    return n


def ingest_ir_dashboard_csv(file_bytes, filename):
    """IR Dashboard — the main Indirect Role assignment + status export
    (CSV or .xlsx). Raw data only — no Shift/Area/Home Process columns
    needed; those get derived at report time from the raw Shift Code
    plus the roster upload, the same way the source workbook's A/B/C
    formula columns did."""
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    cur.execute("DELETE FROM ir_dashboard")
    n = 0
    for row in _ir_rows_from_upload(file_bytes, filename):
        login = _clean(row.get("employee login"))
        if not login:
            continue
        cur.execute(
            """INSERT INTO ir_dashboard (login, full_name, shift_pattern, manager_login, hours_90, indirect_role, indirect_role_status, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (login, _clean(row.get("full name")), _clean(row.get("shift code")), _clean(row.get("manager login")),
             _clean(row.get("hours in last 3 months")),
             _clean(row.get("indirect role")), _clean(row.get("indirect role status")), now),
        )
        n += 1
    cur.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                (filename, "ir_dashboard", now, n))
    conn.commit()
    conn.close()
    return n


def ingest_ir_umbrella_csv(file_bytes, filename):
    """Umbrella — certificate-based role tracking export (CSV or .xlsx).
    Raw data only — see ingest_ir_dashboard_csv."""
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    cur.execute("DELETE FROM ir_umbrella")
    n = 0
    for row in _ir_rows_from_upload(file_bytes, filename):
        login = _clean(row.get("employee login"))
        if not login:
            continue
        cur.execute(
            """INSERT INTO ir_umbrella (login, full_name, shift_pattern, manager_login, certificate_title, certificate_status, certificate_earned_date, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (login, _clean(row.get("full name")), _clean(row.get("shift pattern")), _clean(row.get("manager login")),
             _clean(row.get("certificate title")),
             _clean(row.get("certificate status")), _clean(row.get("certificate earned date")), now),
        )
        n += 1
    cur.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                (filename, "ir_umbrella", now, n))
    conn.commit()
    conn.close()
    return n


def ingest_ir_learn_csv(file_bytes, filename):
    """Learn — training-completion-based role tracking export (CSV or
    .xlsx). Raw data only — see ingest_ir_dashboard_csv."""
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    cur.execute("DELETE FROM ir_learn")
    n = 0
    for row in _ir_rows_from_upload(file_bytes, filename):
        login = _clean(row.get("employee login"))
        if not login:
            continue
        cur.execute(
            "INSERT INTO ir_learn (login, full_name, shift_pattern, manager_login, training_name, status, updated_at) VALUES (?,?,?,?,?,?,?)",
            (login, _clean(row.get("full name")), _clean(row.get("shift pattern")), _clean(row.get("manager login")),
             _clean(row.get("training name")), _clean(row.get("status")), now),
        )
        n += 1
    cur.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                (filename, "ir_learn", now, n))
    conn.commit()
    conn.close()
    return n

# Indirect Role tool — role catalog, ported faithfully from the source
# workbook's IR_Config sheet (built by SetupConfigSheet in the VBA). This
# is only the SEED data — it's loaded into the ir_role_config table once
# on first init, and from then on the DB table (editable by Senior Ops
# Managers and Trainers on the Definitions tab) is the source of truth,
# not this constant.
# row: (section, role, src_type, area, home_process, match_vals, es, ls,
# ns, special). src_type picks which of the 4 imports (ir_dashboard/
# ir_umbrella/ir_learn) to match against and how; es/ls/ns are the target
# headcount per shift (Early/Late/Night); special flags a handful of
# roles needing extra logic beyond plain matching (see
# compute_ir_overview).
IR_ROLE_CONFIG_CORRECTIONS = [
    # (section, role, old_src, old_match_vals, old_home_process, new_src, new_match_vals, new_home_process)
    ("ICQA", "POD Banding Operator", "UMB", "EUCF_ ILT_ARS_Pod Band and Weaving", "ICQA",
     "IR", "POD Banding Operator", "ICQA"),
    ("INBOUND", "OmniScan", "UMB", "EUCF_ILT_ALL_Omniscan", "RSP",
     "UMB", "EUCF_ILT_ALL_Omniscan", "RSP|Receive"),
    ("CPT", "Loader", "LEARN", "SUBSTR:loader|SUBSTR:loading", "Ship Dock",
     "LEARN", "SCN2 Ship Load Securing PMV DE|SCN2 Ship Load Securing PMV EN", "Ship Dock"),
    ("Quality", "Recirc Auditor", "LEARN", "SUBSTR:recirc", "Ship Dock",
     "LEARN", "SCN2 Ship Recirc Audit PMVs", "Ship Dock"),
    ("Operator", "Jackpot Operator", "IR", "Jackpot Operator", "Ship Dock",
     "LEARN", "SCN2 Ship Jackpot Operator PMVs EN|SCN2 Ship Jackpot Operator PMVs DE", "Ship Dock"),
]
IR_ROLE_CONFIG = [
    ("ICQA", "ISS Problem Solver", "IR", "ICQA", "ICQA", "ISS Problem Solver", 5, 5, 5, ""),
    ("ICQA", "Sweeper", "IR", "ICQA", "ICQA", "Sweeper", 20, 20, 20, ""),
    ("ICQA", "ICQA Problem Solver", "IR", "ICQA", "ICQA", "ICQA Problem Solver", 5, 5, 5, ""),
    ("ICQA", "Blitz Cleaner", "UMB", "ICQA", "ICQA", "AR Floor Clean Blitz Certification", 8, 6, 8, ""),
    ("ICQA", "Receive Problem Solver", "IR", "ICQA", "ICQA", "Receive Problem Solver", 5, 5, 5, ""),
    ("ICQA", "POD Banding Operator", "IR", "ICQA", "ICQA", "POD Banding Operator", 12, 0, 0, ""),
    ("ICQA", "ICQA Peer Trainer", "PT", "ICQA", "ICQA", "PREFIX:EUCF_NTU_PT_", 0, 0, 0, "PT_DEDUP"),
    ("INBOUND", "Amnesty Floor Monitor", "IR", "IB", "RSP", "Amnesty Floor Monitor", 18, 18, 18, ""),
    ("INBOUND", "Blitz Cleaner", "UMB", "IB", "RSP", "AR Floor Clean Blitz Certification", 36, 33, 36, ""),
    ("INBOUND", "Jambuster Plus", "JAMIB", "IB", "Receive",
     "Prereq: Indoor Marshall|Prereq: Dock Clerk|Prereq: Amnesty Floor Monitor|Prereq-Zert: EUCF_NTU_AMB_Receive|Jambuster-Zert: EUCF_ILT_ALL_Jambuster_Plus",
     0, 0, 0, "JAMBUSTER"),
    ("INBOUND", "Ergo Pack machine operator", "IR", "IB", "Receive", "Ergo Pack machine operator", 5, 5, 5, ""),
    ("INBOUND", "Dock Clerk", "IR", "IB", "Receive", "Dock Clerk", 3, 3, 3, ""),
    ("INBOUND", "Indoor Marshall", "IR", "IB", "Receive", "Indoor Marshall", 8, 8, 8, ""),
    ("INBOUND", "TUG Walkie Stow", "IR", "IB", "RSP", "TUG Walkie Stow", 20, 20, 20, ""),
    ("INBOUND", "OmniScan", "UMB", "IB", "RSP|Receive", "EUCF_ILT_ALL_Omniscan", -1, -1, -1, ""),
    ("INBOUND", "Vernier Phase 1 (Weight)", "UMB", "IB", "RSP", "EUCF_ILT_ALL_Weights Measurement Mettler Toledo", 4, 4, 4, ""),
    ("INBOUND", "Vernier Phase 2 (Boxfit)", "UMB", "IB", "RSP", "EUCF_ILT_ALL_Dimensions Measurement Box Fit", 0, 4, 0, ""),
    ("INBOUND", "Vernier Phase 3 (Caliper)", "UMB", "IB", "RSP", "EUCF_ILT_ALL_Dimensions Measurement Caliper", 0, 4, 0, ""),
    ("INBOUND", "IB PIT Driver", "IR", "IB", "Receive", "Pedestrian Powered Pallet Jack", 20, 20, 20, ""),
    ("INBOUND", "IB Peer Trainer", "PT", "IB", "Receive",
     "EUCF_NTU_PT_Indoor Marshall|EUCF_NTU_PT_IB Water Spider|EUCF_NTU_PT_Dock Clerk|EUCF_NTU_PT_Receive PG",
     0, 0, 0, "PT_LIST"),
    ("PRE-SLAM", "Cubiscan operator", "IR", "PRE-SLAM", "", "Cubiscan operator", 10, 10, 10, ""),
    ("PRE-SLAM", "Water spider Pack -- P2R", "IR", "PRE-SLAM", "Pack Multis", "Water spider Pack", 5, 5, 5, "WATERSPIDER"),
    ("PRE-SLAM", "Water spider Pack -- SP", "IR", "PRE-SLAM", "Pack Singles", "Water spider Pack", 8, 8, 8, "WATERSPIDER"),
    ("PRE-SLAM", "Water spider Pack -- AFE", "IR", "PRE-SLAM", "Chutings", "Water spider Pack", 4, 4, 4, "WATERSPIDER"),
    ("PRE-SLAM", "E-Pump Truck P2R", "UMB", "PRE-SLAM", "Pack Multis", "EUCF_NTU_ALL_Electric Pump Truck", 4, 4, 4, ""),
    ("PRE-SLAM", "E-Pump Truck SP", "UMB", "PRE-SLAM", "Pack Singles", "EUCF_NTU_ALL_Electric Pump Truck", 4, 4, 4, ""),
    ("PRE-SLAM", "E-Pump Truck AFE", "UMB", "PRE-SLAM", "Chutings", "EUCF_NTU_ALL_Electric Pump Truck", 4, 4, 4, ""),
    ("PRE-SLAM", "SLAM Operator", "IR", "PRE-SLAM", "", "SLAM Operator", 8, 8, 8, ""),
    ("PRE-SLAM", "Pack PG -- P2R", "IR", "PRE-SLAM", "Pack Multis", "Pack PG", -1, -1, -1, ""),
    ("PRE-SLAM", "Pack PG -- SP", "IR", "PRE-SLAM", "Pack Singles", "Pack PG", -1, -1, -1, ""),
    ("PRE-SLAM", "Pack PG -- AFE", "IR", "PRE-SLAM", "Chutings", "Pack PG", -1, -1, -1, ""),
    ("PRE-SLAM", "Outbound Problem Solver", "IR", "PRE-SLAM", "", "Outbound Problem Solver", 20, 20, 20, ""),
    ("PRE-SLAM", "Jambuster Plus AFE / SP", "JAMPS", "PRE-SLAM", "PRE-SLAM/Pack Singles/Chutings",
     "Prereq: SLAM Operator|Prereq: Pack PG|Prereq-Zert: EUCF_ALL_AFE Induct|Prereq-Zert: EUCF_ILT_ARS_AFE Rebin|Prereq-Zert: EUCF_ILT_Smart Pac Paper|Prereq-Zert: EUCF_ALL_Pack Process Guide|Jambuster-Zert: EUCF_ILT_ALL_Jambuster_Plus",
     75, 73, 73, "JAMBUSTER"),
    ("OUTBOUND", "OB Peer Trainer", "PT", "", "",
     "EUCF_NTU_PT_OB Kick-Out|EUCF_NTU_PT_OB Problem Solve|EUCF_NTU_PT_TSO Problem Solver|EUCF_NTU_PT_OB Slam Operator|EUCF_NTU_PT_Ship PS|EUCF_NTU_PT_OB Water Spider|EUCF_NTU_PT_Pack PG|EUCF_NTU_PT_Cubiscan|EUCF_NTU_PT_Tote Replenisher Pick|EUCF_NTU_PT_Vendor Return Process_Guide|EUCF_NTU_PT_Vendor Return PS|EUCF_NTU_PT_Vendor Return Waterspider",
     0, 0, 0, "PT_LIST"),
    ("CPT", "Ship Clerk", "IR", "POST-SLAM", "Ship Dock", "Ship Clerk", 4, 4, 4, ""),
    ("CPT", "CPT Auditor", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship CPT Audit PMVs DE|SCN2 Ship CPT Audit PMVs EN", 10, 10, 10, "DEDUP"),
    ("CPT", "Indoor Marshall", "IR", "POST-SLAM", "Ship Dock", "Indoor Marshall", 20, 20, 20, ""),
    ("CPT", "Loader", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship Load Securing PMV DE|SCN2 Ship Load Securing PMV EN", 27, 27, 27, ""),
    ("CPT", "CPT Peer Trainer", "PT", "POST-SLAM", "Ship Dock", "PREFIX:EUCF_NTU_PT_", 3, 3, 3, "PT_DEDUP"),
    ("Quality", "Recirc Auditor", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship Recirc Audit PMVs", 6, 6, 6, ""),
    ("Quality", "VAST Auditor", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship VAST Audit PMV", 7, 7, 7, ""),
    ("Quality", "Stage Auditor", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship Stage Auditor PMVs DE|SCN2 Ship Stage Auditor PMVs", 8, 8, 8, "DEDUP"),
    ("Quality", "Netz Cleaner", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship Netz Cleaner PMVs", 5, 5, 5, ""),
    ("Quality", "Quality Peer Trainer", "PT", "POST-SLAM", "Ship Dock", "PREFIX:EUCF_NTU_PT_", 3, 3, 3, "PT_DEDUP"),
    ("Operator", "FSRI (Flat Sorter Robotic Induct)", "IR", "POST-SLAM", "Ship Dock", "FSRI (Flat Sorter Robotic Induct)", 6, 6, 6, ""),
    ("Operator", "Manual Inductor", "UMB", "POST-SLAM", "Ship Dock", "EUCF_ILT_ALL_Manual Induct", 9, 9, 9, ""),
    ("Operator", "TSO", "IR", "POST-SLAM", "Ship Dock", "Ship auditor", 13, 13, 13, "TSO_KOMBI"),
    ("Operator", "Jackpot Operator", "LEARN", "POST-SLAM", "Ship Dock", "SCN2 Ship Jackpot Operator PMVs EN|SCN2 Ship Jackpot Operator PMVs DE", 6, 6, 6, ""),
    ("Operator", "Operator Peer Trainer", "PT", "POST-SLAM", "Ship Dock", "PREFIX:EUCF_NTU_PT_", 2, 2, 2, "PT_DEDUP"),
    ("Other", "OB PIT Driver", "IR", "POST-SLAM", "Ship Dock", "Pedestrian Powered Pallet Jack", 60, 60, 60, ""),
    ("Other", "Jambuster", "IR", "POST-SLAM", "", "Jambuster", 40, 40, 40, ""),
    ("TOM", "Outdoor Marshall", "IR", "POST-SLAM", "TOM", "Outdoor Marshall", 12, 12, 12, ""),
    ("TOM", "Gatehouse Supervisor", "IR", "POST-SLAM", "TOM", "Gatehouse Supervisor", 6, 6, 6, ""),
    ("TOM", "OB Peer Trainer", "PT", "POST-SLAM", "TOM", "PREFIX:EUCF_NTU_PT_", 0, 0, 0, "PT_DEDUP"),
]

# Ported from the source workbook's Helper sheet — this is exactly what
# lets uploads skip the manually-added A/B/C columns (shift/Area/Home
# Process) on employeeList-SCN2, Learn, Umbrella, and IR Dashboard: those
# were never real data, just formulas re-deriving this same lookup. Two
# tables: shift pattern code -> F/S/N letter, and (roster-derived)
# management area id -> (home process, area).
IR_HELPER_SHIFT_PATTERNS = {'D05A5CBY': 'F', 'D06A5CJG': 'F', 'D08A5CPY': 'F', 'D09A5CXL': 'F', 'D14A5AXS': 'F', 'D16A5AFK': 'S', 'D48R1SE6': 'F', 'D58F80RF': 'F', 'D58F81ZO': 'F', 'D58F82QB': 'F', 'D58F82QE': 'F', 'D58F82YR': 'F', 'D58F83RC': 'F', 'D58F83YA': 'F', 'D58F85CC': 'F', 'D58F88KL': 'F', 'D58F88MZ': 'F', 'D58F88W2': 'F', 'D58F89AV': 'F', 'D58F89PT': 'F', 'D58F89RZ': 'F', 'D58F8IYU': 'F', 'D58F8RPV': 'F', 'D58F8SNO': 'F', 'D58F8U2L': 'F', 'D58F8W3Z': 'F', 'D58F8WHO': 'F', 'L38P18AN': 'S', 'L38P1SEK': 'S', 'L58F10MT': 'S', 'L58F10WI': 'S', 'L58F12XE': 'S', 'L58F13EN': 'S', 'L58F13VT': 'S', 'L58F1C4E': 'S', 'L58F1IX3': 'S', 'L58F1J2T': 'S', 'L58F1J3V': 'S', 'L58F1UO5': 'S', 'L58F1VJC': 'S', 'L58F8A1R': 'S', 'L58F8R80': 'S', 'N57F63TN': 'N', 'N57F642W': 'N', 'N57F645G': 'N', 'N57F68AG': 'N', 'N57F6AOW': 'N', 'N57F6C24': 'N', 'N57F6CW4': 'N', 'N57F6D8T': 'N', 'N57F6FDO': 'N', 'N57F6IVD': 'N', 'N57F6QNU': 'N', 'N57F6SEO': 'N', 'N57F6SII': 'N', 'N57F6SZ3': 'N', 'N57F6TPT': 'N', 'N57F6UF0': 'N', 'N57F6VBB': 'N', 'N57F6VOL': 'N', 'N57F6WIK': 'N', 'N57F6WP2': 'N', 'N57F6XN4': 'N', 'N58F12L0': 'N', 'N58F1SET': 'N', 'N58FC0B9': 'N', 'N58FC29V': 'N', 'N58FC454': 'N', 'N58FC5JI': 'N', 'N58FC7UI': 'N', 'N58FC7UU': 'N', 'N58FC9I6': 'N', 'N58FCD66': 'N', 'N58FCR1S': 'N', 'N58FCUJZ': 'N', 'N58FCULU': 'N', 'N58FCVLA': 'N', 'N57F6FHD': 'N', 'N57F6IZ2': 'N'}

IR_HELPER_AREA_BY_ID = {1: ('Receive', 'IB'), 2: ('Receive', 'IB'), 3: ('RSP', 'IB'), 4: (None, None), 5: ('IB TL', 'IB TL'), 6: ('IB Problem Solve', 'ICQA'), 7: ('Ship Dock', 'POST-SLAM'), 8: ('RSP', 'IB'), 9: (None, None), 10: (None, 'POST-SLAM'), 11: (None, None), 12: ('OBPS', 'PRE-SLAM'), 13: ('RSP', 'IB'), 14: ('Chutings', 'PRE-SLAM'), 15: ('Chutings', 'PRE-SLAM'), 16: ('Chutings', 'PRE-SLAM'), 17: ('Pack Multis', 'PRE-SLAM'), 18: ('Pack Singles', 'PRE-SLAM'), 19: ('OB TL', 'OB TL'), 20: ('OBPS', 'PRE-SLAM'), 21: ('Ship Dock', 'POST-SLAM'), 22: (None, None), 23: (None, None), 24: ('Vendor Returns', 'PRE-SLAM'), 25: (None, None), 26: ('Manager', 'Manager'), 27: ('ICQA', 'ICQA'), 28: (None, None), 29: ('TOM', 'POST-SLAM'), 30: ('TOM', 'POST-SLAM'), 31: ('TOM', 'POST-SLAM'), 32: (None, None), 33: ('L&D', 'L&D'), 34: ('Safety', 'Safety'), 35: (None, None), 36: (None, None), 37: (None, None), 38: (None, None), 39: (None, None), 40: (None, None), 41: (None, None), 42: (None, None), 43: (None, None), 44: (None, None)}


@request_memoize
def get_ir_role_config_rows():
    """The live, editable role catalog from the DB — same shape as
    IR_ROLE_CONFIG plus each row's id, for the Definitions tab and for
    compute_ir_overview() to read from."""
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM ir_role_config ORDER BY sort_order, id").fetchall()]
    conn.close()
    return rows


def get_real_de_tech_topics():
    """Every distinct DE Technical Briefing subcategory actually seen in
    uploaded data — excludes FSRI and the Robotic Arm Palletizer, which
    are centrally scheduled rather than tied to a specific Indirect
    Role."""
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT subcategory FROM tracked_items WHERE section='planning_de_tech' AND subcategory IS NOT NULL ORDER BY subcategory"
    ).fetchall()
    conn.close()
    return [r["subcategory"] for r in rows if r["subcategory"] not in DE_TECH_CENTRALLY_SCHEDULED]


def get_de_tech_role_mapping(ir_role_config_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT de_tech_topic FROM de_tech_role_mapping WHERE ir_role_config_id=? ORDER BY de_tech_topic",
        (ir_role_config_id,),
    ).fetchall()
    conn.close()
    return [r["de_tech_topic"] for r in rows]


def get_all_de_tech_role_mappings():
    """Every role's mapped DE Tech topics in one call — {role_id: [topics]}."""
    conn = get_db()
    rows = conn.execute("SELECT ir_role_config_id, de_tech_topic FROM de_tech_role_mapping ORDER BY de_tech_topic").fetchall()
    conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["ir_role_config_id"], []).append(r["de_tech_topic"])
    return out


def set_de_tech_role_mapping(ir_role_config_id, topics, mapped_by):
    """Replaces the full set of DE Tech topics mapped to this role —
    same resubmit-the-whole-selection pattern as every other
    assignment picker in this app."""
    conn = get_db()
    conn.execute("DELETE FROM de_tech_role_mapping WHERE ir_role_config_id=?", (ir_role_config_id,))
    now = _now()
    for topic in topics:
        conn.execute(
            "INSERT INTO de_tech_role_mapping (ir_role_config_id, de_tech_topic, mapped_by, mapped_at) VALUES (?,?,?,?)",
            (ir_role_config_id, topic, mapped_by, now),
        )
    conn.commit()
    conn.close()


def search_ir_roster(query, limit=20):
    """Login-or-name search over the employeeList-SCN2 upload, for the
    'add associates to train' picker on the gap-bucket drill-down — lets
    a manager pull in anyone from the roster, not just whoever the
    matching engine happened to flag as a gap."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    conn = get_db()
    like = f"%{q.lower()}%"
    rows = conn.execute(
        "SELECT DISTINCT login, full_name FROM ir_roster WHERE LOWER(login) LIKE ? OR LOWER(full_name) LIKE ? ORDER BY full_name LIMIT ?",
        (like, like, limit),
    ).fetchall()
    conn.close()
    return [{"login": r["login"], "full_name": r["full_name"]} for r in rows]


def update_ir_role_config_row(row_id, es, ls, ns, area, home_process, match_vals, special):
    conn = get_db()
    conn.execute(
        """UPDATE ir_role_config SET es=?, ls=?, ns=?, area=?, home_process=?, match_vals=?, special=?
           WHERE id=?""",
        (es, ls, ns, area, home_process, match_vals, special, row_id),
    )
    conn.commit()
    conn.close()


# My L&D Scorecard — 6 fixed categories shown on the AM Overview, each rolling
# up one or more underlying sections into a single 0-100 compliance score.
SCORECARD_CATEGORIES = [
    ("safety_compliance", "Safety Compliance", ["planning_compliance", "compliance_safety"]),
    ("de_tech", "DE Technical Briefing", ["planning_de_tech"]),
    ("indirect_roles", "Indirect Roles", ["planning_indirect_roles", "staffing_indirect_coverage"]),
    ("cross_training", "Cross-Training", ["staffing_xt"]),
    ("instructor_mgmt", "Ambassador Availability", ["staffing_instructor"]),
    ("ambassador_readiness", "Ambassador Readiness", []),
    ("bts_compliance", "BTS Compliance", ["planning_bts"]),
]
SCORECARD_CATEGORY_MAP = {key: (label, sections) for key, label, sections in SCORECARD_CATEGORIES}

STATUS_OK = {"Compliant", "Graduated", "Complete", "Fully Covered", "On Track"}
STATUS_RISK = {"Due Soon", "In Progress", "Partially Covered"}
STATUS_GAP = {"Overdue", "Not Started", "Not Covered", "Gap"}


def init_global_db():
    """Creates the site-independent registry — the sites table itself,
    and who has cross-site (regional) access — if it doesn't exist yet.
    SCN2 is always guaranteed to exist as a registered site here, since
    it's the site every table already had data under before multi-site
    support existed; nothing needs to explicitly create it first."""
    conn = get_global_db()
    if USE_POSTGRES:
        conn.execute("SELECT pg_advisory_lock(727301727302)")
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sites (
                site_code TEXT PRIMARY KEY,
                site_name TEXT NOT NULL,
                region TEXT,
                created_by TEXT,
                created_at TEXT
            );

            CREATE TABLE IF NOT EXISTS global_admins (
                login TEXT PRIMARY KEY,
                added_by TEXT,
                added_at TEXT
            );
            """
        )
        existing = conn.execute("SELECT COUNT(*) as n FROM sites").fetchone()["n"]
        if existing == 0:
            conn.execute(
                "INSERT INTO sites (site_code, site_name, region, created_by, created_at) VALUES (?,?,?,?,?)",
                (DEFAULT_SITE_CODE, "SCN2", None, "system-seed", _now()),
            )
        conn.commit()
    finally:
        if USE_POSTGRES:
            conn.execute("SELECT pg_advisory_unlock(727301727302)")
        conn.close()


def get_sites():
    """Every registered site, for the site switcher and Weekly Business
    Review — always includes SCN2."""
    conn = get_global_db()
    rows = conn.execute("SELECT * FROM sites ORDER BY site_code").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_site(site_code):
    conn = get_global_db()
    row = conn.execute("SELECT * FROM sites WHERE site_code=?", ((site_code or "").strip().upper(),)).fetchone()
    conn.close()
    return dict(row) if row else None


def create_site(site_code, site_name, region, created_by):
    """Registers a new site and gives it a completely empty database —
    no Indirect Role definitions, no Cross-Training standards, no
    Ambassador departments or processes, no roster, no uploaded data.
    Everything an admin sees after switching to this new site is
    exactly what init_db() creates from scratch: empty tables, ready to
    be configured through the same Definitions pages used for any
    other site (Indirect Roles, Cross-Training, Ambassador Definitions)
    — there's no separate 'setup wizard,' those pages already are one."""
    site_code = (site_code or "").strip().upper()
    site_name = (site_name or "").strip()
    if not re.match(r"^[A-Z0-9]{2,10}$", site_code):
        raise ValueError("Site code must be 2-10 letters/numbers, e.g. STR1")
    if not site_name:
        raise ValueError("Site name is required")
    if get_site(site_code):
        raise ValueError(f"'{site_code}' is already registered")

    conn = get_global_db()
    conn.execute(
        "INSERT INTO sites (site_code, site_name, region, created_by, created_at) VALUES (?,?,?,?,?)",
        (site_code, site_name, (region or "").strip() or None, created_by, _now()),
    )
    conn.commit()
    conn.close()

    # Build this site's empty tables under its own schema/file. init_db()
    # itself is written to operate on "whatever get_db() currently
    # points to," so the only thing needed here is to point it at the
    # new site before calling it — nothing about init_db() needs to
    # know multi-site support exists at all.
    previous_site = get_current_site()
    try:
        set_current_site(site_code)
        init_db()
    finally:
        set_current_site(previous_site)


def is_global_admin(login):
    """Whether this login has cross-site (regional) access — sees the
    site switcher's 'All sites' option and the Weekly Business Review,
    regardless of their per-site role at whichever site is current."""
    if not login:
        return False
    conn = get_global_db()
    row = conn.execute("SELECT 1 FROM global_admins WHERE login=?", (login.strip().lower(),)).fetchone()
    conn.close()
    return row is not None


def add_global_admin(login, added_by):
    login = (login or "").strip().lower()
    if not login:
        raise ValueError("A login is required")
    conn = get_global_db()
    conn.execute(
        "INSERT INTO global_admins (login, added_by, added_at) VALUES (?,?,?) ON CONFLICT (login) DO NOTHING",
        (login, added_by, _now()),
    )
    conn.commit()
    conn.close()


def remove_global_admin(login):
    conn = get_global_db()
    conn.execute("DELETE FROM global_admins WHERE login=?", ((login or "").strip().lower(),))
    conn.commit()
    conn.close()


def get_global_admins():
    conn = get_global_db()
    rows = conn.execute("SELECT * FROM global_admins ORDER BY login").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if not USE_S3:
        os.makedirs(AMBASSADOR_DOCS_DIR, exist_ok=True)
    conn = get_db()
    if USE_POSTGRES:
        # Serializes schema setup across every gunicorn worker that might
        # call this at roughly the same moment right after a deploy (each
        # worker is a separate process with its own _db_initialized flag,
        # so several can race to run this concurrently). Without this,
        # two workers both running "CREATE INDEX IF NOT EXISTS" at the
        # same instant can still hit a duplicate-key error on Postgres's
        # internal catalog — the existence check and the creation aren't
        # atomic together under true concurrency, so IF NOT EXISTS alone
        # isn't race-proof. This blocks until free, then proceeds — by
        # which point whichever worker got there first has already
        # created everything, so every worker after it just finds
        # IF NOT EXISTS correctly no-op'ing with nothing left to race on.
        conn.execute("SELECT pg_advisory_lock(727301727301)")
        # A site other than the default lives in its own Postgres schema,
        # and until now nothing created it. Postgres accepts a
        # search_path naming a schema that does not exist and then
        # resolves every unqualified name to the next entry — "public" —
        # so without this a new site's CREATE TABLE IF NOT EXISTS found
        # the default site's tables already there, did nothing, and that
        # site then read and wrote the default site's data. Under the
        # advisory lock, because CREATE SCHEMA IF NOT EXISTS races on the
        # catalog between workers exactly as the indexes below do. On
        # SQLite each site is its own file, so none of this can happen
        # there, which is why the bug was invisible until Postgres.
        schema = _site_schema_name(get_current_site())
        if schema != "public":
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            # The search_path was set when this connection was opened,
            # which may have been before the schema existed; set it
            # again so every CREATE TABLE below lands in this site's
            # schema rather than in public.
            conn.execute(f'SET search_path TO "{schema}", public')
    try:
        conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS org_map (
            employee_login TEXT PRIMARY KEY,
            full_name TEXT,
            fc TEXT,
            am_login TEXT,
            role_title TEXT
        );

        CREATE TABLE IF NOT EXISTS tracked_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section TEXT NOT NULL,
            employee_login TEXT,
            full_name TEXT,
            fc TEXT,
            am_login TEXT,
            subcategory TEXT,
            status TEXT NOT NULL,
            due_date TEXT,
            value REAL,
            notes TEXT,
            updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ti_section ON tracked_items(section);
        CREATE INDEX IF NOT EXISTS idx_ti_am ON tracked_items(am_login);
        CREATE INDEX IF NOT EXISTS idx_ti_fc ON tracked_items(fc);
        CREATE INDEX IF NOT EXISTS idx_ti_am_section ON tracked_items(am_login, section);

        CREATE TABLE IF NOT EXISTS weekly_plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT NOT NULL,
            fc TEXT,
            planned_date TEXT NOT NULL,
            capacity INTEGER,
            attendee_count INTEGER,
            instructor TEXT,
            room TEXT,
            notes TEXT,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS escalations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            fc TEXT,
            description TEXT NOT NULL,
            severity TEXT DEFAULT 'Medium',
            status TEXT DEFAULT 'Open',
            raised_by TEXT,
            created_at TEXT,
            resolved_at TEXT
        );

        CREATE TABLE IF NOT EXISTS record_escalations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tracked_item_id INTEGER NOT NULL REFERENCES tracked_items(id),
            phase INTEGER NOT NULL DEFAULT 1,
            target_login TEXT,
            target_role TEXT,
            status TEXT DEFAULT 'open',
            escalated_by TEXT,
            escalated_at TEXT,
            resolved_by TEXT,
            resolved_at TEXT,
            UNIQUE(tracked_item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_rec_esc_target ON record_escalations(target_login, status);
        CREATE INDEX IF NOT EXISTS idx_rec_esc_role ON record_escalations(target_role, status);

        CREATE TABLE IF NOT EXISTS escalation_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_number TEXT NOT NULL UNIQUE,
            categories TEXT NOT NULL,
            description TEXT,
            target_login TEXT,
            stage TEXT,
            status TEXT DEFAULT 'open',
            created_by TEXT,
            created_at TEXT,
            resolved_by TEXT,
            resolved_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_esc_ticket_target ON escalation_tickets(target_login, status);

        CREATE TABLE IF NOT EXISTS escalation_ticket_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES escalation_tickets(id),
            tracked_item_id INTEGER REFERENCES tracked_items(id),
            category TEXT
        );

        CREATE TABLE IF NOT EXISTS escalation_ticket_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES escalation_tickets(id),
            comment TEXT NOT NULL,
            comment_type TEXT DEFAULT 'comment',
            posted_by TEXT,
            posted_at TEXT,
            reviewed INTEGER DEFAULT 0,
            reviewed_by TEXT,
            reviewed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_esc_comment_ticket ON escalation_ticket_comments(ticket_id);

        CREATE TABLE IF NOT EXISTS trainer_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trainer_login TEXT NOT NULL,
            full_name TEXT,
            fc TEXT,
            metric_name TEXT NOT NULL,
            metric_value REAL NOT NULL,
            period TEXT NOT NULL,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS ops_structure (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role_title TEXT NOT NULL,
            person_name TEXT,
            reports_to TEXT,
            scope_note TEXT,
            sort_order INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT,
            section TEXT,
            uploaded_at TEXT,
            row_count INTEGER
        );

        CREATE TABLE IF NOT EXISTS trainings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT,
            validity_note TEXT,
            active INTEGER DEFAULT 1,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS training_topic_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            training_id INTEGER NOT NULL REFERENCES trainings(id),
            section TEXT NOT NULL,
            topic TEXT NOT NULL,
            UNIQUE(training_id, section, topic)
        );

        CREATE TABLE IF NOT EXISTS xt_hours (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fc TEXT,
            fclm_mapped TEXT,
            employee_id TEXT,
            employee_login TEXT,
            full_name TEXT,
            supervisor_login TEXT,
            proficiency_status TEXT,
            merged_function TEXT,
            job_title TEXT,
            active_status TEXT,
            trained_status TEXT,
            fclm_area TEXT,
            shift_pattern TEXT,
            shift TEXT,
            hours_60 REAL,
            hours_90 REAL,
            hours_180 REAL,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS ir_roster (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT, management_area_id TEXT, full_name TEXT, updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ir_roster_login ON ir_roster(login);

        CREATE TABLE IF NOT EXISTS ir_dashboard (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT, full_name TEXT, shift TEXT, area TEXT, home_process TEXT,
            indirect_role TEXT, indirect_role_status TEXT, updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ir_dash_login ON ir_dashboard(login);
        CREATE INDEX IF NOT EXISTS idx_ir_dash_role ON ir_dashboard(indirect_role);

        CREATE TABLE IF NOT EXISTS ir_umbrella (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT, full_name TEXT, shift TEXT, area TEXT, home_process TEXT,
            certificate_title TEXT, certificate_status TEXT, certificate_earned_date TEXT, updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ir_umb_login ON ir_umbrella(login);
        CREATE INDEX IF NOT EXISTS idx_ir_umb_cert ON ir_umbrella(certificate_title);

        CREATE TABLE IF NOT EXISTS ir_learn (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT, full_name TEXT, shift TEXT, training_name TEXT, status TEXT, updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ir_learn_login ON ir_learn(login);
        CREATE INDEX IF NOT EXISTS idx_xt_hours_lookup ON xt_hours(fclm_mapped, merged_function, shift, employee_login);
        CREATE INDEX IF NOT EXISTS idx_xt_hours_supervisor_lower ON xt_hours(lower(supervisor_login));

        CREATE TABLE IF NOT EXISTS ir_role_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sort_order INTEGER,
            section TEXT, role TEXT, src_type TEXT, area TEXT, home_process TEXT,
            match_vals TEXT, es INTEGER, ls INTEGER, ns INTEGER, special TEXT
        );

        CREATE TABLE IF NOT EXISTS xt_standards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sort_order INTEGER,
            scenario TEXT NOT NULL DEFAULT 'general',
            std_key TEXT NOT NULL,
            label TEXT, xt_group TEXT, source TEXT, target TEXT,
            pct_early REAL, pct_late REAL, pct_night REAL
        );
        CREATE INDEX IF NOT EXISTS idx_xt_standards_scenario ON xt_standards(scenario);

        CREATE TABLE IF NOT EXISTS internal_xt_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sort_order INTEGER,
            direction TEXT NOT NULL,
            label TEXT NOT NULL,
            source_dept TEXT,
            target_process TEXT,
            target_early INTEGER, target_late INTEGER, target_night INTEGER
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS xt_exclusions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_login TEXT NOT NULL,
            merged_function TEXT NOT NULL,
            reason TEXT NOT NULL,
            excluded_by TEXT,
            excluded_at TEXT,
            UNIQUE(employee_login, merged_function)
        );

        CREATE TABLE IF NOT EXISTS ambassador_process_definitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            department TEXT NOT NULL,
            process TEXT NOT NULL,
            added_by TEXT,
            added_at TEXT,
            UNIQUE(department, process)
        );

        CREATE TABLE IF NOT EXISTS ambassador_training_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            metric_key TEXT NOT NULL,
            topic TEXT NOT NULL,
            employee_login TEXT NOT NULL,
            employee_name TEXT,
            ambassador_login TEXT,
            ambassador_name TEXT,
            shift TEXT NOT NULL,
            planned_date TEXT NOT NULL,
            planned_time TEXT,
            planned_by TEXT,
            planned_at TEXT,
            status TEXT DEFAULT 'planned'
        );
        CREATE INDEX IF NOT EXISTS idx_amb_sessions_by_planner ON ambassador_training_sessions(planned_by, planned_date);

        CREATE TABLE IF NOT EXISTS training_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift TEXT NOT NULL,
            week_start TEXT NOT NULL,
            day_index INTEGER NOT NULL,
            training_id INTEGER REFERENCES trainings(id),
            start_time TEXT,
            capacity INTEGER,
            instructor TEXT,
            room TEXT,
            notes TEXT,
            created_by TEXT,
            created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_slots_week ON training_slots(week_start, shift);

        CREATE TABLE IF NOT EXISTS slot_attendees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_id INTEGER NOT NULL REFERENCES training_slots(id),
            employee_login TEXT NOT NULL,
            full_name TEXT,
            fc TEXT,
            added_by TEXT,
            added_at TEXT,
            UNIQUE(slot_id, employee_login)
        );

        CREATE TABLE IF NOT EXISTS trainers (
            login TEXT PRIMARY KEY,
            full_name TEXT,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS trainer_am_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trainer_login TEXT NOT NULL REFERENCES trainers(login),
            am_login TEXT NOT NULL,
            assigned_at TEXT,
            UNIQUE(trainer_login, am_login)
        );

        CREATE TABLE IF NOT EXISTS user_roles (
            login TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            shift TEXT,
            assigned_by TEXT,
            assigned_at TEXT
        );

        CREATE TABLE IF NOT EXISTS role_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT NOT NULL,
            requested_role TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            requested_at TEXT,
            decided_by TEXT,
            decided_at TEXT
        );

        CREATE TABLE IF NOT EXISTS ambassadors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            department TEXT NOT NULL,
            shift TEXT NOT NULL,
            login TEXT NOT NULL,
            full_name TEXT,
            active INTEGER DEFAULT 1,
            added_by TEXT,
            added_at TEXT,
            delisted_by TEXT,
            delisted_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ambassadors_shift_dept ON ambassadors(shift, department, active);

        CREATE TABLE IF NOT EXISTS ambassador_indirect_roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ambassador_id INTEGER NOT NULL,
            ir_role_config_id INTEGER NOT NULL,
            assigned_by TEXT,
            assigned_at TEXT,
            UNIQUE(ambassador_id, ir_role_config_id)
        );

        CREATE TABLE IF NOT EXISTS de_tech_role_mapping (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ir_role_config_id INTEGER NOT NULL,
            de_tech_topic TEXT NOT NULL,
            mapped_by TEXT,
            mapped_at TEXT,
            UNIQUE(ir_role_config_id, de_tech_topic)
        );

        CREATE TABLE IF NOT EXISTS user_department_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT NOT NULL,
            department TEXT NOT NULL,
            assigned_by TEXT,
            assigned_at TEXT,
            UNIQUE(login, department)
        );

        CREATE TABLE IF NOT EXISTS ambassador_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            department TEXT NOT NULL,
            shift TEXT NOT NULL,
            target INTEGER NOT NULL DEFAULT 0,
            UNIQUE(department, shift)
        );

        CREATE TABLE IF NOT EXISTS training_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT NOT NULL,
            metric_key TEXT,
            shift TEXT,
            department TEXT,
            reason TEXT,
            needed_by TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            requested_by TEXT,
            requested_at TEXT,
            decided_by TEXT,
            decided_at TEXT,
            decision_note TEXT,
            slot_id INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_training_requests_status ON training_requests(status, requested_at);
        CREATE INDEX IF NOT EXISTS idx_training_requests_by ON training_requests(requested_by);

        CREATE TABLE IF NOT EXISTS training_request_nominees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            employee_login TEXT NOT NULL,
            full_name TEXT,
            UNIQUE(request_id, employee_login)
        );
        CREATE INDEX IF NOT EXISTS idx_training_request_nominees ON training_request_nominees(request_id);

        CREATE TABLE IF NOT EXISTS shift_pulse_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS floor_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            taken_at TEXT NOT NULL,
            taken_by TEXT,
            window_start TEXT,
            window_end TEXT,
            source TEXT,
            reader_version TEXT,
            row_count INTEGER DEFAULT 0,
            matched_count INTEGER DEFAULT 0,
            station_count INTEGER DEFAULT 0,
            process_count INTEGER DEFAULT 0,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_floor_snapshots_taken ON floor_snapshots(taken_at);

        CREATE TABLE IF NOT EXISTS floor_presence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER NOT NULL,
            employee_id TEXT,
            employee_login TEXT,
            full_name TEXT,
            manager_name TEXT,
            process_key TEXT,
            process_name TEXT,
            function_name TEXT,
            station TEXT,
            paid_hours REAL
        );
        CREATE INDEX IF NOT EXISTS idx_floor_presence_snapshot ON floor_presence(snapshot_id);
        CREATE INDEX IF NOT EXISTS idx_floor_presence_login ON floor_presence(employee_login);

        CREATE TABLE IF NOT EXISTS floor_clock (
            employee_login TEXT PRIMARY KEY,
            employee_id TEXT,
            clock_state TEXT,
            clocked_in_at TEXT,
            clocked_out_at TEXT,
            photo_url TEXT,
            shift_code TEXT,
            home_location TEXT,
            current_title TEXT,
            current_process TEXT,
            current_function TEXT,
            current_kind TEXT,
            task_started_at TEXT,
            checked_at TEXT,
            checked_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_floor_clock_checked ON floor_clock(checked_at);

        CREATE TABLE IF NOT EXISTS floor_identity (
            employee_id TEXT PRIMARY KEY,
            employee_login TEXT,
            full_name TEXT,
            resolved_by TEXT,
            first_seen TEXT,
            last_seen TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_floor_identity_login ON floor_identity(employee_login);

        CREATE TABLE IF NOT EXISTS olr_weekly_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT NOT NULL,
            week_start TEXT NOT NULL,
            metric_key TEXT NOT NULL,
            value REAL,
            uploaded_by TEXT,
            uploaded_at TEXT,
            UNIQUE(login, week_start, metric_key)
        );
        CREATE INDEX IF NOT EXISTS idx_olr_login_week ON olr_weekly_metrics(login, week_start);

        CREATE TABLE IF NOT EXISTS ambassador_meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start TEXT NOT NULL,
            shift TEXT NOT NULL,
            group_key TEXT NOT NULL,
            notes TEXT,
            created_by TEXT,
            created_at TEXT,
            UNIQUE(week_start, shift, group_key)
        );

        CREATE TABLE IF NOT EXISTS ambassador_meeting_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER NOT NULL REFERENCES ambassador_meetings(id),
            ambassador_id INTEGER NOT NULL REFERENCES ambassadors(id),
            login TEXT,
            full_name TEXT,
            department TEXT,
            attended INTEGER DEFAULT 0,
            notes TEXT,
            recorded_by TEXT,
            recorded_at TEXT,
            UNIQUE(meeting_id, ambassador_id)
        );

        CREATE TABLE IF NOT EXISTS ambassador_meeting_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER NOT NULL REFERENCES ambassador_meetings(id),
            stored_filename TEXT NOT NULL,
            original_name TEXT NOT NULL,
            content_type TEXT,
            uploaded_by TEXT,
            uploaded_at TEXT
        );

        CREATE TABLE IF NOT EXISTS xt_target_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            changed_at TEXT NOT NULL,
            changed_by TEXT,
            batch TEXT,
            kind TEXT NOT NULL,
            scenario TEXT,
            target_id INTEGER,
            target_key TEXT,
            label TEXT,
            field TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            delta REAL,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_xt_target_changes_at ON xt_target_changes(changed_at);
        CREATE INDEX IF NOT EXISTS idx_xt_target_changes_batch ON xt_target_changes(batch);

        CREATE TABLE IF NOT EXISTS xt_rollup_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            taken_at TEXT NOT NULL,
            filename TEXT,
            row_count INTEGER,
            taken_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_xt_rollup_snapshots_at ON xt_rollup_snapshots(taken_at);

        CREATE TABLE IF NOT EXISTS xt_rollup_counts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER NOT NULL REFERENCES xt_rollup_snapshots(id),
            department TEXT,
            process TEXT,
            shift TEXT,
            trained_status TEXT,
            proficiency_status TEXT,
            n INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_xt_rollup_counts_snap ON xt_rollup_counts(snapshot_id);

        CREATE TABLE IF NOT EXISTS process_volume (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fc TEXT,
            work_date TEXT NOT NULL,
            shift TEXT NOT NULL,
            process TEXT NOT NULL,
            units REAL,
            hours REAL,
            source TEXT,
            uploaded_by TEXT,
            uploaded_at TEXT,
            UNIQUE(fc, work_date, shift, process)
        );
        CREATE INDEX IF NOT EXISTS idx_process_volume_date ON process_volume(work_date);
        CREATE INDEX IF NOT EXISTS idx_process_volume_process ON process_volume(process, shift);

        CREATE TABLE IF NOT EXISTS xt_training_costs (
            process TEXT PRIMARY KEY,
            train_hours REAL,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS shift_time_sets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            shift TEXT NOT NULL,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS shift_time_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id INTEGER NOT NULL REFERENCES shift_time_sets(id),
            weekday INTEGER NOT NULL,
            start_time TEXT,
            end_time TEXT,
            unpaid_break_minutes INTEGER DEFAULT 0,
            UNIQUE(set_id, weekday)
        );

        CREATE TABLE IF NOT EXISTS shift_rotations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            cycle_weeks INTEGER NOT NULL DEFAULT 1,
            anchor_monday TEXT,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS shift_rotation_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rotation_id INTEGER NOT NULL REFERENCES shift_rotations(id),
            cycle_week INTEGER NOT NULL,
            weekday INTEGER NOT NULL,
            working INTEGER NOT NULL DEFAULT 1,
            UNIQUE(rotation_id, cycle_week, weekday)
        );

        CREATE TABLE IF NOT EXISTS shift_codes (
            code TEXT PRIMARY KEY,
            shift TEXT,
            time_set_id INTEGER REFERENCES shift_time_sets(id),
            rotation_id INTEGER REFERENCES shift_rotations(id),
            active INTEGER DEFAULT 1,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS process_plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            process TEXT NOT NULL,
            shift TEXT,
            plan_rate REAL,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT,
            UNIQUE(process, shift)
        );
        CREATE TABLE IF NOT EXISTS employee_roster (
            employee_login TEXT PRIMARY KEY,
            employee_id TEXT,
            full_name TEXT,
            department_id TEXT,
            management_area_id TEXT,
            shift_pattern TEXT,
            shift TEXT,
            employment_type TEXT,
            job_title TEXT,
            start_date TEXT,
            status TEXT,
            manager_name TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS shift_calendar (
            cohort TEXT NOT NULL,
            work_date TEXT NOT NULL,
            shift_code TEXT,
            side TEXT,
            shift TEXT,
            pattern TEXT,
            main_process TEXT,
            start_at TEXT,
            end_at TEXT,
            hours REAL,
            source TEXT,
            uploaded_at TEXT,
            break_minutes REAL,
            gross_hours REAL,
            PRIMARY KEY (cohort, work_date)
        );
        CREATE INDEX IF NOT EXISTS idx_shift_calendar_code ON shift_calendar(shift_code, work_date);
        CREATE TABLE IF NOT EXISTS associate_day (
            work_date TEXT NOT NULL,
            shift TEXT NOT NULL,
            employee_login TEXT NOT NULL,
            process TEXT NOT NULL,
            fclm_function TEXT,
            units REAL,
            hours REAL,
            source TEXT,
            uploaded_at TEXT,
            PRIMARY KEY (work_date, shift, employee_login, process)
        );
        CREATE INDEX IF NOT EXISTS idx_associate_day_date ON associate_day(work_date);
        CREATE TABLE IF NOT EXISTS xt_scenarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            start_date TEXT,
            weeks INTEGER,
            multiplier REAL,
            notes TEXT,
            created_by TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS xt_scenario_lines (
            scenario_id INTEGER NOT NULL,
            process TEXT NOT NULL,
            shift TEXT NOT NULL,
            planned_units REAL,
            plan_rate REAL,
            PRIMARY KEY (scenario_id, process, shift)
        );
        CREATE TABLE IF NOT EXISTS associate_week (
            week_start TEXT NOT NULL,
            employee_login TEXT NOT NULL,
            process TEXT NOT NULL,
            units REAL,
            hours REAL,
            source TEXT,
            uploaded_at TEXT,
            PRIMARY KEY (week_start, employee_login, process)
        );
        CREATE TABLE IF NOT EXISTS xt_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT,
            created_by TEXT,
            process TEXT NOT NULL,
            shift TEXT NOT NULL,
            basis TEXT,
            verdict TEXT,
            current_target INTEGER,
            proposed_target INTEGER,
            predicted_coverage REAL,
            sources TEXT,
            decision TEXT NOT NULL,
            reason_kind TEXT,
            reason TEXT
        );
        CREATE TABLE IF NOT EXISTS xt_ai_predictions (
            context TEXT NOT NULL,
            cell_id TEXT NOT NULL,
            item_hash TEXT NOT NULL,
            prediction TEXT,
            checked TEXT,
            model_id TEXT,
            created_at TEXT,
            PRIMARY KEY (context, cell_id)
        );
        CREATE TABLE IF NOT EXISTS xt_lend_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            department TEXT NOT NULL,
            shift TEXT,
            weekdays TEXT,
            reason TEXT,
            feedback_id INTEGER,
            created_by TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS fclm_sync_log (
            sync_date TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT,
            row_count INTEGER,
            detail TEXT,
            taken_by TEXT,
            taken_at TEXT,
            PRIMARY KEY (sync_date, kind)
        );
        CREATE TABLE IF NOT EXISTS fclm_streams (
            process_id TEXT NOT NULL,
            function_id TEXT NOT NULL,
            process_name TEXT,
            function_name TEXT,
            job TEXT,
            process TEXT NOT NULL,
            note TEXT,
            updated_by TEXT,
            updated_at TEXT,
            PRIMARY KEY (process_id, function_id)
        );
        CREATE TABLE IF NOT EXISTS fclm_stream_rows (
            span TEXT NOT NULL,
            period TEXT NOT NULL,
            shift TEXT NOT NULL,
            employee_login TEXT NOT NULL,
            process_id TEXT NOT NULL,
            function_id TEXT NOT NULL,
            function_name TEXT,
            units REAL,
            hours REAL,
            PRIMARY KEY (span, period, shift, employee_login, process_id, function_id)
        );
        CREATE INDEX IF NOT EXISTS idx_fclm_stream_rows_period ON fclm_stream_rows(span, period);
        CREATE TABLE IF NOT EXISTS fclm_ppr_raw (
            work_date TEXT PRIMARY KEY,
            items TEXT
        );
        CREATE TABLE IF NOT EXISTS ops_plans (
            plan_week TEXT PRIMARY KEY,
            report_name TEXT,
            report_date TEXT,
            site TEXT,
            file_name TEXT,
            sections TEXT,
            row_count INTEGER,
            uploaded_by TEXT,
            uploaded_at TEXT
        );
        CREATE TABLE IF NOT EXISTS ops_plan_rows (
            plan_week TEXT NOT NULL,
            section TEXT NOT NULL,
            item TEXT NOT NULL,
            week_start TEXT NOT NULL,
            kind TEXT NOT NULL,
            value REAL,
            seq INTEGER,
            PRIMARY KEY (plan_week, section, item, week_start, kind)
        );
        """
    )
        # Safe migrations for columns added after the tables above first
        # shipped — CREATE TABLE IF NOT EXISTS doesn't retrofit existing
        # DBs, so these ALTERs run every startup and just no-op (via the
        # duplicate-column error) once already applied.
        for table, column, coltype in [
            ("tracked_items", "shift", "TEXT"),
            # Who put the row there. Uploads own their rows and may remove
            # the ones a later file no longer contains; a row somebody
            # typed in by hand is not an upload's to delete. NULL means an
            # upload wrote it before this column existed, which is true of
            # every historical row.
            ("tracked_items", "source", "TEXT"),
            ("tracked_items", "upload_batch", "TEXT"),
            ("user_roles", "shift", "TEXT"),
            ("user_roles", "reports_to", "TEXT"),
            ("user_roles", "department", "TEXT"),
            ("user_roles", "full_name", "TEXT"),
            ("user_roles", "title", "TEXT"),
            ("user_roles", "activated_at", "TEXT"),
            ("escalation_tickets", "phase", "INTEGER DEFAULT 1"),
            # A ticket's record as it was when it left the data (see
            # _release_items): the ticket outlives the export it came from.
            ("escalation_ticket_records", "snap_employee_login", "TEXT"),
            ("escalation_ticket_records", "snap_full_name", "TEXT"),
            ("escalation_ticket_records", "snap_fc", "TEXT"),
            ("escalation_ticket_records", "snap_subcategory", "TEXT"),
            ("escalation_ticket_records", "snap_status", "TEXT"),
            ("escalation_ticket_records", "snap_due_date", "TEXT"),
            ("escalation_ticket_records", "removed_at", "TEXT"),
            ("escalation_tickets", "concerning_manager", "TEXT"),
            ("escalation_tickets", "due_date", "TEXT"),
            ("ir_dashboard", "shift_pattern", "TEXT"),
            ("ir_umbrella", "shift_pattern", "TEXT"),
            ("ir_learn", "shift_pattern", "TEXT"),
            ("ir_dashboard", "manager_login", "TEXT"),
            ("ir_umbrella", "manager_login", "TEXT"),
            ("ir_learn", "manager_login", "TEXT"),
            ("ir_dashboard", "hours_90", "TEXT"),
            ("slot_attendees", "flagged", "INTEGER DEFAULT 0"),
            ("slot_attendees", "flag_reason", "TEXT"),
            ("ambassador_meetings", "status", "TEXT DEFAULT 'held'"),
            ("ambassador_meetings", "cancel_reason", "TEXT"),
            ("ambassador_meetings", "marked_by", "TEXT"),
            ("ambassador_meetings", "marked_at", "TEXT"),
            ("ambassador_meeting_attendance", "attendance_status", "TEXT"),
            ("escalation_tickets", "tickety_ticket_id", "TEXT"),
            ("escalation_tickets", "tickety_sync_error", "TEXT"),
            ("ambassadors", "is_process_ambassador", "INTEGER DEFAULT 1"),
            ("xt_hours", "last_date_on_process", "TEXT"),
            ("xt_hours", "raw_trained_status", "TEXT"),
            ("training_slots", "status", "TEXT DEFAULT 'approved'"),
            ("training_slots", "target_topic", "TEXT"),
            ("training_slots", "metric_key", "TEXT"),
            ("training_slots", "approved_by", "TEXT"),
            ("ambassadors", "is_indirect_roles_ambassador", "INTEGER DEFAULT 0"),
            # floor_clock and floor_snapshots shipped a release before
            # these columns existed, so a site that already deployed the
            # first version has the tables without them.
            ("floor_clock", "current_title", "TEXT"),
            ("floor_clock", "current_process", "TEXT"),
            ("floor_clock", "current_function", "TEXT"),
            ("floor_clock", "current_kind", "TEXT"),
            ("floor_clock", "task_started_at", "TEXT"),
            ("floor_snapshots", "reader_version", "TEXT"),
            ("process_volume", "plan_hours", "REAL"),
            ("process_volume", "plan_rate", "REAL"),
            ("process_volume", "department", "TEXT"),
            ("process_volume", "plan_units", "REAL"),
            # SSPOT can carry break times; paid hours are the shift less
            # its unpaid breaks, and the gross span is kept beside them.
            ("shift_calendar", "break_minutes", "REAL"),
            ("shift_calendar", "gross_hours", "REAL"),
        ]:
            if USE_POSTGRES:
                # Postgres supports IF NOT EXISTS directly — no exception
                # handling needed, and no risk of masking a real error.
                conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {coltype}")
            else:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
                except sqlite3.OperationalError:
                    pass

        # Re-uploading the same weekly compliance/planning export used to
        # add a fresh duplicate row every time instead of updating the
        # existing one — this cleans up anything already duplicated from
        # that (safe to run every startup: a no-op once there's nothing
        # left to merge) and then locks in a uniqueness rule so it can't
        # happen again; the two CSV ingesters below now upsert against
        # this key instead of blindly inserting.
        _dedupe_tracked_items(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ti_unique_key ON tracked_items(section, employee_login, subcategory)"
        )
        row = conn.execute("SELECT COUNT(*) as n FROM ir_role_config").fetchone()
        if row["n"] == 0 and get_current_site() == DEFAULT_SITE_CODE:
            # SCN2-specific seed only — a new site starts with zero
            # Indirect Role definitions and is configured from scratch
            # through the Indirect Roles Definitions page, since its
            # roles may have nothing in common with SCN2's.
            for i, (section, role, src, area, hp, vals, es, ls, ns, special) in enumerate(IR_ROLE_CONFIG):
                conn.execute(
                    """INSERT INTO ir_role_config (sort_order, section, role, src_type, area, home_process, match_vals, es, ls, ns, special)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (i, section, role, src, area, hp, vals, es, ls, ns, special),
                )
        else:
            # Corrections to role definitions that were wrong from the
            # original seed (confirmed against real IR Dashboard/Learn/
            # Umbrella data and the source workbook's own config sheet)
            # — applied only to rows still sitting at the exact old
            # broken value, so a manual edit made since first seeding is
            # never overwritten.
            for section, role, old_src, old_vals, old_hp, new_src, new_vals, new_hp in IR_ROLE_CONFIG_CORRECTIONS:
                conn.execute(
                    """UPDATE ir_role_config SET src_type=?, match_vals=?, home_process=?
                       WHERE section=? AND role=? AND src_type=? AND match_vals=? AND home_process=?""",
                    (new_src, new_vals, new_hp, section, role, old_src, old_vals, old_hp),
                )
        # Same idea for any AM whose department got auto-filled with an
        # informal alias (Chutings, IC/QA/CS, ...) before department
        # normalization existed — canonicalize it now so Ambassador
        # matching actually finds them. Only touches rows still sitting
        # at the raw alias value, so a manually-entered department is
        # never overwritten.
        for canonical, group in DEPARTMENT_ALIAS_GROUPS.items():
            for alias in group:
                if alias == canonical:
                    continue
                conn.execute(
                    "UPDATE user_roles SET department=? WHERE department=?",
                    (canonical, alias),
                )
                # Same for ambassador records themselves — the "Add
                # ambassador" form only ever offers canonical names, but
                # an already-stored row from before this alias system
                # existed (or added some other way) could still be
                # sitting on the raw alias.
                conn.execute(
                    "UPDATE ambassadors SET department=? WHERE department=?",
                    (canonical, alias),
                )
        xt_row = conn.execute("SELECT COUNT(*) as n FROM xt_standards").fetchone()
        if xt_row["n"] == 0 and get_current_site() == DEFAULT_SITE_CODE:
            # SCN2-specific seed only — a new site starts with no
            # Cross-Training standards; its own paths are set up through
            # Cross-Training Definitions.
            for scenario in ("general", "q1", "q2", "q3", "q4"):
                for i, std in enumerate(XT_STANDARDS_SEED):
                    conn.execute(
                        """INSERT INTO xt_standards (sort_order, scenario, std_key, label, xt_group, source, target, pct_early, pct_late, pct_night)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (i, scenario, std["key"], std["label"], std["group"], ",".join(std["source"]), std["target"],
                         std["pct"]["early"], std["pct"]["late"], std["pct"]["night"]),
                    )
        internal_xt_row = conn.execute("SELECT COUNT(*) as n FROM internal_xt_targets").fetchone()
        if internal_xt_row["n"] == 0 and get_current_site() == DEFAULT_SITE_CODE:
            # SCN2-specific seed only — see the ir_role_config/xt_standards
            # seeds above for the same reasoning.
            for i, (direction, label, source_dept, target_process, es, ls, ns) in enumerate(INTERNAL_XT_TARGETS_SEED):
                conn.execute(
                    """INSERT INTO internal_xt_targets (sort_order, direction, label, source_dept, target_process, target_early, target_late, target_night)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (i, direction, label, source_dept, target_process, es, ls, ns),
                )
        amb_row = conn.execute("SELECT COUNT(*) as n FROM ambassador_targets").fetchone()
        if amb_row["n"] == 0 and get_current_site() == DEFAULT_SITE_CODE:
            # SCN2-specific seed only — AMBASSADOR_DEPARTMENTS is
            # currently a hardcoded list of SCN2's department names, so
            # pre-creating zero-target rows for them on a new site would
            # be misleading (those department names may not even exist
            # there). A new site currently has no Ambassador department
            # list of its own yet — see the "Known limitation" note on
            # create_site's docstring.
            for department in AMBASSADOR_DEPARTMENTS:
                for shift in SHIFTS:
                    conn.execute(
                        "INSERT INTO ambassador_targets (department, shift, target) VALUES (?,?,0)",
                        (department, shift),
                    )
        amb_proc_row = conn.execute("SELECT COUNT(*) as n FROM ambassador_process_definitions").fetchone()
        if amb_proc_row["n"] == 0 and get_current_site() == DEFAULT_SITE_CODE:
            # One-time seed from the processes this app originally shipped
            # with hardcoded — preserves existing behavior for departments
            # that were already being tracked, without assuming anything
            # about departments (Ship Dock, ICQA) that never had a process
            # list defined; those simply start with none, same as before,
            # until an admin adds some via Ambassador Definitions. Only
            # for SCN2 — a new site starts with zero process definitions,
            # same reasoning as the seeds above.
            for department, processes in AMBASSADOR_DEPT_PROCESSES.items():
                for process in processes:
                    conn.execute(
                        "INSERT INTO ambassador_process_definitions (department, process, added_by, added_at) VALUES (?,?,?,?)",
                        (department, process, "system-seed", _now()),
                    )
        conn.commit()
    finally:
        if USE_POSTGRES:
            conn.execute("SELECT pg_advisory_unlock(727301727301)")
        conn.close()


def _dedupe_tracked_items(conn):
    rows = conn.execute(
        "SELECT id, section, employee_login, subcategory FROM tracked_items "
        "WHERE employee_login IS NOT NULL AND subcategory IS NOT NULL"
    ).fetchall()
    groups = {}
    for r in rows:
        key = (r["section"], r["employee_login"], r["subcategory"])
        groups.setdefault(key, []).append(r["id"])
    for ids in groups.values():
        if len(ids) <= 1:
            continue
        ids.sort()
        keep_id = ids[-1]  # highest id = most recently inserted
        for dupe_id in ids[:-1]:
            # record_escalations.tracked_item_id is UNIQUE, so if the
            # survivor already has its own escalation, the duplicate's
            # can't be merged onto it — drop it rather than error.
            survivor_has_esc = conn.execute(
                "SELECT 1 FROM record_escalations WHERE tracked_item_id=?", (keep_id,)
            ).fetchone()
            if survivor_has_esc:
                conn.execute("DELETE FROM record_escalations WHERE tracked_item_id=?", (dupe_id,))
            else:
                conn.execute(
                    "UPDATE record_escalations SET tracked_item_id=? WHERE tracked_item_id=?",
                    (keep_id, dupe_id),
                )
            # A ticket's link moves to the survivor: same person, same
            # topic, the record the ticket is about.
            conn.execute("UPDATE escalation_ticket_records SET tracked_item_id=? WHERE tracked_item_id=?",
                         (keep_id, dupe_id))
            conn.execute("DELETE FROM tracked_items WHERE id=?", (dupe_id,))


def _now():
    return datetime.utcnow().isoformat()


def _clean(v):
    if v is None:
        return None
    v = str(v).strip()
    return v or None


# --------------------------------------------------------------- items ----

# How much of a section one upload may remove before it is treated as
# the wrong file rather than a real change in the population. The floor
# keeps the share from firing on tiny sections, where two rows out of
# three is not evidence of anything.
PRUNE_SHARE_LIMIT = 0.5
PRUNE_FLOOR = 25


def _prune_items_not_in_upload(cur, section, batch, fcs):
    """Remove the rows of one section that this upload did not contain.

    These files are exports of a whole population, not lists of changes:
    a person who has left is simply absent from the next one. Upserting
    without this left them behind at whatever status they had on the day
    they went, for good — and because tracked_items is what the Safety
    scorecard counts, their old supervisor kept a score built out of
    records nobody could still affect, identical after every update.

    Two things bound what it removes. Rows somebody typed in by hand are
    not an upload's to delete, so only rows this import owns go (NULL
    counts as owned: every row written before the column existed came
    from an import). And it only prunes the FCs the file actually covers,
    so a file for one building cannot empty another; rows with no FC at
    all go with them, because nothing attributes them anywhere else.

    Returns how many rows were removed, for the upload to report: data
    disappearing is not something to do quietly.
    """
    if not batch:
        return {"removed": 0, "held_back": 0}
    where = ("section=? AND (upload_batch IS NULL OR upload_batch <> ?) "
             "AND (source IS NULL OR source='upload')")
    params = [section, batch]
    fcs = sorted({f for f in (fcs or []) if f})
    if fcs:
        where += " AND (fc IS NULL OR fc IN (" + ",".join("?" * len(fcs)) + "))"
        params.extend(fcs)

    stale = cur.execute("SELECT COUNT(*) AS n FROM tracked_items WHERE " + where,
                        params).fetchone()["n"] or 0
    if not stale:
        return {"removed": 0, "held_back": 0}

    # How much of this section the file would take out. A weekly export
    # loses a few people; one that would take out half of them is far
    # more likely to be the wrong file — filtered to one department,
    # truncated, or pointed at the wrong building — than a real exodus.
    # Deleting first and apologising afterwards is not recoverable, so a
    # file like that is loaded without pruning and the upload says so.
    in_scope = cur.execute(
        "SELECT COUNT(*) AS n FROM tracked_items WHERE section=? "
        "AND (source IS NULL OR source='upload')", [section]).fetchone()["n"] or 0
    if (stale >= PRUNE_FLOOR and in_scope
            and stale / in_scope > PRUNE_SHARE_LIMIT):
        return {"removed": 0, "held_back": stale}

    released = _release_items(cur, where, params)
    cur.execute("DELETE FROM tracked_items WHERE " + where, params)
    removed = cur.rowcount
    return {"removed": removed if removed and removed > 0 else 0, "held_back": 0, **released}


def _release_items(cur, where, params):
    """Let go of everything that points at the tracked_items about to be
    deleted (`where`/`params` select them), so the delete can happen.

    The incident: a safety upload on Postgres, which enforces the
    reference, failed outright — "violates foreign key constraint
    escalation_ticket_records_tracked_item_id_fkey" — because the prune
    tried to delete a record an escalation ticket was raised about.
    SQLite enforces it too (PRAGMA foreign_keys), but no test had ever
    pruned a record on a ticket.

    Two kinds of reference, two answers:
    - A ticket is a durable conversation with a manager, and its records
      are the evidence. Each is copied onto the ticket as it stood and
      detached, so the ticket still shows who, where, what and the status
      it had, marked as no longer in the data.
    - A record escalation chases one person's overdue record. Once the
      person has left the export there is nothing left to chase, so it
      goes with the record — and is counted, because the upload reports
      every removal.
    Returns the counts for the upload's message."""
    ids = "SELECT id FROM tracked_items WHERE " + where
    snap = lambda col: (f"(SELECT t.{col} FROM tracked_items t "
                        f"WHERE t.id = escalation_ticket_records.tracked_item_id)")
    # Every SET expression reads the row as it was before the update, in
    # SQLite and Postgres alike, so tracked_item_id is still set while
    # the snapshot columns read through it.
    cur.execute(
        "UPDATE escalation_ticket_records SET "
        f"snap_employee_login = {snap('employee_login')}, snap_full_name = {snap('full_name')}, "
        f"snap_fc = {snap('fc')}, snap_subcategory = {snap('subcategory')}, "
        f"snap_status = {snap('status')}, snap_due_date = {snap('due_date')}, "
        f"removed_at = ?, tracked_item_id = NULL WHERE tracked_item_id IN ({ids})",
        [_now()] + list(params))
    kept = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    cur.execute(f"DELETE FROM record_escalations WHERE tracked_item_id IN ({ids})", list(params))
    closed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return {"ticket_records_kept": kept, "escalations_closed": closed}


def add_tracked_item(section, employee_login, full_name, fc, am_login,
                      subcategory, status, due_date, value, notes):
    conn = get_db()
    conn.execute(
        """INSERT INTO tracked_items
           (section, employee_login, full_name, fc, am_login, subcategory,
            status, due_date, value, notes, updated_at, source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,'manual')""",
        (section, employee_login, full_name, fc, am_login, subcategory,
         status, due_date, value, notes, _now()),
    )
    conn.commit()
    conn.close()


def ingest_items_csv(section, file_bytes, filename):
    """Generic CSV ingestion for tracked_items. Expected columns (case
    insensitive, extras ignored): employee_login, full_name, fc, am_login,
    subcategory, status, due_date, value, notes."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    n = 0
    now = _now()
    # One token per import, so the prune below can tell the rows this
    # file just wrote from the ones the file no longer contains.
    batch = uuid.uuid4().hex
    seen_fcs = set()
    for row in reader:
        row = {k.strip().lower(): v for k, v in row.items() if k}
        status = _clean(row.get("status")) or "Not Started"
        val = row.get("value")
        try:
            val = float(val) if val not in (None, "") else None
        except ValueError:
            val = None
        cur.execute(
            """INSERT INTO tracked_items
               (section, employee_login, full_name, fc, am_login, subcategory,
                status, due_date, value, notes, updated_at, source, upload_batch)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'upload',?)
               ON CONFLICT (section, employee_login, subcategory) DO UPDATE SET
                 full_name=excluded.full_name, fc=excluded.fc, am_login=excluded.am_login,
                 status=excluded.status, due_date=excluded.due_date, value=excluded.value,
                 notes=excluded.notes, updated_at=excluded.updated_at,
                 source='upload', upload_batch=excluded.upload_batch""",
            (
                section,
                _clean(row.get("employee_login")),
                _clean(row.get("full_name")),
                _clean(row.get("fc")),
                _clean(row.get("am_login")),
                _clean(row.get("subcategory")),
                status,
                _clean(row.get("due_date")),
                val,
                _clean(row.get("notes")),
                now,
                batch,
            ),
        )
        emp = _clean(row.get("employee_login"))
        if emp:
            cur.execute(
                """INSERT INTO org_map (employee_login, full_name, fc, am_login, role_title)
                   VALUES (?,?,?,?,NULL)
                   ON CONFLICT(employee_login) DO UPDATE SET
                     full_name=COALESCE(excluded.full_name, org_map.full_name),
                     fc=COALESCE(excluded.fc, org_map.fc),
                     am_login=COALESCE(excluded.am_login, org_map.am_login)""",
                (emp, _clean(row.get("full_name")), _clean(row.get("fc")), _clean(row.get("am_login"))),
            )
        seen_fcs.add(_clean(row.get("fc")))
        n += 1
    pruned = _prune_items_not_in_upload(cur, section, batch, seen_fcs)
    conn.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, section, now, n),
    )
    conn.commit()
    conn.close()
    return {"loaded": n, **pruned}


def ingest_safety_compliance_csv(file_bytes, filename):
    """Ingests the Amazon safety-training-compliance export directly (the
    'Emp Login' / 'Detailed Topic' / 'Expiry Date In Use' style columns),
    mapping it onto the same tracked_items model as everything else so it
    rolls up into scorecards, the AM Overview and section_detail for free.
    Compliant Yes/No -> status; Expiry Date In Use -> due_date; Supervisor
    Login -> am_login (the AM/supervisor who owns that associate)."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    n = 0
    now = _now()
    # One token per import, so the prune below can tell the rows this
    # file just wrote from the ones the file no longer contains.
    batch = uuid.uuid4().hex
    seen_fcs = set()
    today = date.today().isoformat()
    for row in reader:
        row = {(k or "").strip(): v for k, v in row.items() if k}
        emp_login = _clean(row.get("Emp Login"))
        if not emp_login:
            continue
        full_name = _clean(row.get("Full Name"))
        if full_name and "," in full_name:
            last, _, first = full_name.partition(",")
            full_name = f"{first.strip()} {last.strip()}".strip()
        fc = _clean(row.get("FC"))
        am_login = _clean(row.get("Supervisor Login"))
        topic = _clean(row.get("Detailed Topic")) or _clean(row.get("Main Topic"))
        compliant = (_clean(row.get("Compliant Yes/No")) or "").lower() == "yes"
        due_raw = _clean(row.get("Expiry Date In Use"))
        due_date = due_raw[:10] if due_raw else None
        if compliant:
            status = "Compliant"
        elif due_date and due_date < today:
            status = "Overdue"
        elif due_date:
            status = "Due Soon"
        else:
            status = "Not Started"
        priority = _clean(row.get("Training Priority"))
        job_title = _clean(row.get("Job Title"))
        business_title = _clean(row.get("Business Title"))
        shift = _derive_shift(_clean(row.get("Shift Pattern")))
        notes_bits = [b for b in [business_title or job_title, f"Priority: {priority}" if priority else None] if b]
        cur.execute(
            """INSERT INTO tracked_items
               (section, employee_login, full_name, fc, am_login, subcategory,
                status, due_date, value, notes, shift, updated_at, source, upload_batch)
               VALUES ('compliance_safety',?,?,?,?,?,?,?,?,?,?,?,'upload',?)
               ON CONFLICT (section, employee_login, subcategory) DO UPDATE SET
                 full_name=excluded.full_name, fc=excluded.fc, am_login=excluded.am_login,
                 status=excluded.status, due_date=excluded.due_date, notes=excluded.notes,
                 shift=excluded.shift, updated_at=excluded.updated_at,
                 source='upload', upload_batch=excluded.upload_batch""",
            (emp_login, full_name, fc, am_login, topic, status, due_date, None,
             " · ".join(notes_bits) or None, shift, now, batch),
        )
        cur.execute(
            """INSERT INTO org_map (employee_login, full_name, fc, am_login, role_title)
               VALUES (?,?,?,?,?)
               ON CONFLICT(employee_login) DO UPDATE SET
                 full_name=COALESCE(excluded.full_name, org_map.full_name),
                 fc=COALESCE(excluded.fc, org_map.fc),
                 am_login=COALESCE(excluded.am_login, org_map.am_login),
                 role_title=COALESCE(excluded.role_title, org_map.role_title)""",
            (emp_login, full_name, fc, am_login, business_title),
        )
        seen_fcs.add(fc)
        n += 1
    pruned = _prune_items_not_in_upload(cur, "compliance_safety", batch, seen_fcs)
    conn.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, "compliance_safety", now, n),
    )
    conn.commit()
    conn.close()
    return {"loaded": n, **pruned}


BTS_STATUS_MAP = {
    "completed on time": "Compliant",
    "completed late": "Compliant",
    "overdue less than a week": "Due Soon",
    "overdue more than a week": "Overdue",
}


def ingest_bts_csv(file_bytes, filename):
    """Ingests the BTS Touchpoint & Course Compliance export directly
    (the 'Login' / 'Manager Login' / 'Course Name' / 'Course Status'
    style columns) — one row per employee per course or touchpoint, so
    the same employee legitimately appears many times. Course Name is
    used as the subcategory rather than Touchpoint Name, since
    Touchpoint Name is blank for the great majority of rows (it's only
    set on the handful of milestone rows — BTS Touchpoint 1/2,
    Onboarding, Graduation) while Course Name is always populated.
    Rows where 'Is now in the FC?' is No are skipped — tracking
    compliance for someone no longer on site isn't actionable, and
    including them would drag every rollup down with stale history."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    n = 0
    now = _now()
    # One token per import, so the prune below can tell the rows this
    # file just wrote from the ones the file no longer contains.
    batch = uuid.uuid4().hex
    seen_fcs = set()
    for row in reader:
        row = _ci_row(row)
        if (_clean(row.get("is now in the fc?")) or "").strip().lower() == "no":
            continue
        emp_login = _clean(row.get("login"))
        course = _clean(row.get("course name")) or _clean(row.get("touchpoint name"))
        if not emp_login or not course:
            continue
        fc = _clean(row.get("fc"))
        am_login = _clean(row.get("manager login"))
        raw_status = _clean(row.get("course status"))
        status = BTS_STATUS_MAP.get((raw_status or "").strip().lower(), raw_status or "Not Started")
        due_raw = _clean(row.get("training recommendation date"))
        due_date = due_raw[:10] if due_raw else None
        shift = _derive_shift(_clean(row.get("shift code")))
        cur.execute(
            """INSERT INTO tracked_items
               (section, employee_login, full_name, fc, am_login, subcategory,
                status, due_date, value, notes, shift, updated_at, source, upload_batch)
               VALUES ('planning_bts',?,?,?,?,?,?,?,?,?,?,?,'upload',?)
               ON CONFLICT (section, employee_login, subcategory) DO UPDATE SET
                 fc=excluded.fc, am_login=excluded.am_login, status=excluded.status,
                 due_date=excluded.due_date, notes=excluded.notes, shift=excluded.shift,
                 updated_at=excluded.updated_at,
                 source='upload', upload_batch=excluded.upload_batch""",
            (emp_login, None, fc, am_login, course, status, due_date, None, raw_status, shift, now, batch),
        )
        cur.execute(
            """INSERT INTO org_map (employee_login, full_name, fc, am_login, role_title)
               VALUES (?,?,?,?,NULL)
               ON CONFLICT(employee_login) DO UPDATE SET
                 fc=COALESCE(excluded.fc, org_map.fc),
                 am_login=COALESCE(excluded.am_login, org_map.am_login)""",
            (emp_login, None, fc, am_login),
        )
        seen_fcs.add(fc)
        n += 1
    pruned = _prune_items_not_in_upload(cur, "planning_bts", batch, seen_fcs)
    conn.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, "planning_bts", now, n),
    )
    conn.commit()
    conn.close()
    return {"loaded": n, **pruned}


def ingest_de_tech_csv(file_bytes, filename):
    """Ingests the DE Technical Briefing export directly. Handles two
    column naming generations, since the export was restructured at
    some point and both are still plausible to see: the original
    ('Employee Login' / 'Supervisor' / 'Compliant' / 'Refresher needed'
    / 'Priority' / 'Shift pattern') and the current one ('Login' /
    'Manager' / 'Compliant Yes/No' / 'Training Validity' / 'Valid Days'
    / 'Training Priority' / 'Shift'). DE Tech is normally the managers'
    own responsibility on the floor rather than something L&D centrally
    tracks, but the data still rolls up into Reporting/AM Overview the
    same as every other section — the Weekly Training Plan is what
    actually restricts itself to Safety Compliance plus the two DE Tech
    exceptions (see DE_TECH_CENTRALLY_SCHEDULED), not the ingestion here."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    n = 0
    now = _now()
    # One token per import, so the prune below can tell the rows this
    # file just wrote from the ones the file no longer contains.
    batch = uuid.uuid4().hex
    seen_fcs = set()
    today_d = date.today()
    today = today_d.isoformat()
    for row in reader:
        row = _ci_row(row)
        emp_login = _clean(row.get("login")) or _clean(row.get("employee login"))
        if not emp_login:
            continue
        fc = _clean(row.get("fc"))
        am_login = _clean(row.get("manager")) or _clean(row.get("supervisor"))
        topic = _clean(row.get("technical briefing"))
        compliant_raw = _clean(row.get("compliant yes/no")) or _clean(row.get("compliant"))
        compliant = (compliant_raw or "").strip().lower() == "yes"

        # Current format: a signed day-count (negative = overdue) is the
        # most reliable way to get an actual due_date, since "Training
        # Validity" is a date RANGE ("2025-08-12 to 2026-08-12") rather
        # than a single date — parsing the range's end would work too,
        # but the day-count is already exactly what's needed with no
        # string-splitting to get wrong.
        valid_days_raw = _clean(row.get("valid days"))
        due_date = None
        if valid_days_raw is not None:
            try:
                due_date = (today_d + timedelta(days=int(float(valid_days_raw)))).isoformat()
            except ValueError:
                due_date = None
        if due_date is None:
            # Original format fallback: a single "Refresher needed" date.
            due_raw = _clean(row.get("refresher needed"))
            due_date = due_raw[:10] if due_raw else None

        priority = _clean(row.get("training priority")) or _clean(row.get("priority"))
        priority_norm = (priority or "").lower()
        # The priority tier is the most authoritative signal when present
        # (it already correctly distinguishes "compliant but expiring
        # soon" from "compliant with plenty of time left" — Compliant
        # Yes/No alone can't make that distinction, since both read
        # "Yes"), so it's checked before falling back to the Yes/No flag
        # or a raw due-date comparison for older exports without it.
        if "high" in priority_norm or "expired" in priority_norm:
            status = "Overdue"
        elif "medium" in priority_norm:
            status = "Due Soon"
        elif compliant_raw is not None:
            status = "Compliant" if compliant else "Overdue"
        elif due_date and due_date < today:
            status = "Overdue"
        elif due_date:
            status = "Due Soon"
        else:
            status = "Not Started"

        shift_raw = _clean(row.get("shift")) or _clean(row.get("shift pattern"))
        shift = _derive_shift(shift_raw)
        cur.execute(
            """INSERT INTO tracked_items
               (section, employee_login, full_name, fc, am_login, subcategory,
                status, due_date, value, notes, shift, updated_at, source, upload_batch)
               VALUES ('planning_de_tech',?,?,?,?,?,?,?,?,?,?,?,'upload',?)
               ON CONFLICT (section, employee_login, subcategory) DO UPDATE SET
                 fc=excluded.fc, am_login=excluded.am_login, status=excluded.status,
                 due_date=excluded.due_date, notes=excluded.notes, shift=excluded.shift,
                 updated_at=excluded.updated_at,
                 source='upload', upload_batch=excluded.upload_batch""",
            (emp_login, None, fc, am_login, topic, status, due_date, None,
             f"Priority: {priority}" if priority else None, shift, now, batch),
        )
        cur.execute(
            """INSERT INTO org_map (employee_login, full_name, fc, am_login, role_title)
               VALUES (?,?,?,?,?)
               ON CONFLICT(employee_login) DO UPDATE SET
                 fc=COALESCE(excluded.fc, org_map.fc),
                 am_login=COALESCE(excluded.am_login, org_map.am_login)""",
            (emp_login, None, fc, am_login, None),
        )
        seen_fcs.add(fc)
        n += 1
    pruned = _prune_items_not_in_upload(cur, "planning_de_tech", batch, seen_fcs)
    conn.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, "planning_de_tech", now, n),
    )
    conn.commit()
    conn.close()
    return {"loaded": n, **pruned}


# ------------------------------------------------------- Cross-Training --
# "Hours on Function" export: one row per (employee, function) they have
# proficiency/hours data for — long format, not the tracked_items shape,
# since it's about proven proficiency across many processes at once
# rather than a single compliance status.

def ingest_xt_hours_csv(file_bytes, filename, uploaded_by=None):
    """Full-replace ingest — each upload is a fresh census, not an
    incremental delta, so the table is cleared and reloaded each time.
    Column lookups are case-insensitive (via _ci_row) — the source
    export's header casing isn't something this code should have to
    assume, and a mismatch here previously meant a column would fail
    to match silently rather than error, leaving that field NULL for
    every row with no indication anything was wrong."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    cur.execute("DELETE FROM xt_hours")
    excluded_pairs = {
        (r["employee_login"].lower(), r["merged_function"].lower())
        for r in conn.execute("SELECT employee_login, merged_function FROM xt_exclusions").fetchall()
    }
    n = 0
    for row in reader:
        row = _ci_row(row)
        employee_login = _clean(row.get("employee login"))
        if not employee_login:
            continue
        shift_pattern = _clean(row.get("shift"))
        merged_function = _clean(row.get("merged functions"))
        raw_trained_status = _clean(row.get("trained status"))
        # An exclusion overrides whatever the source data says — it
        # exists specifically to say "don't count this person as
        # trained here regardless of what the upload claims" — but the
        # original value is kept in raw_trained_status so removing the
        # exclusion later can restore it without needing a re-upload.
        is_excluded = merged_function and (employee_login.lower(), merged_function.lower()) in excluded_pairs
        trained_status = "Excluded" if is_excluded else raw_trained_status

        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        cur.execute(
            """INSERT INTO xt_hours
               (fc, fclm_mapped, employee_id, employee_login, full_name, supervisor_login,
                proficiency_status, merged_function, job_title, active_status, trained_status, raw_trained_status,
                fclm_area, shift_pattern, shift, hours_60, hours_90, hours_180, last_date_on_process, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _clean(row.get("fc")), _clean(row.get("fclm mapped")), _clean(row.get("employee id")),
                employee_login, _clean(row.get("user name")), _clean(row.get("supervisor login")),
                _clean(row.get("proficiency status")), merged_function,
                _clean(row.get("job title")), _clean(row.get("active status")), trained_status, raw_trained_status,
                _clean(row.get("fclm area")), shift_pattern, _derive_shift(shift_pattern),
                _num(row.get("total_hours_60")), _num(row.get("total_hours_90")), _num(row.get("total_hours_180")),
                (_clean(row.get("last date on process")) or "")[:10] or None,
                now,
            ),
        )
        n += 1
    cur.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, "xt_hours", now, n),
    )
    # This import has just deleted the previous census, so the only
    # record of what the trained population looked like before today is
    # the rollup taken here. See record_xt_rollup.
    record_xt_rollup(conn, filename=filename, taken_by=uploaded_by)
    conn.commit()
    conn.close()
    return n


def get_xt_exclusions():
    """Every active exclusion, with the associate's current manager,
    home department, and shift joined in from xt_hours (their most
    recent-looking row for that process, if any — an exclusion can
    exist for someone not currently in the uploaded data at all, e.g.
    entered ahead of the next upload)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM xt_exclusions ORDER BY excluded_at DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        profile = conn.execute(
            "SELECT full_name, fclm_mapped, supervisor_login, shift FROM xt_hours WHERE lower(employee_login)=? AND lower(merged_function)=? LIMIT 1",
            (d["employee_login"].lower(), d["merged_function"].lower()),
        ).fetchone()
        d["full_name"] = profile["full_name"] if profile else None
        d["fclm_mapped"] = profile["fclm_mapped"] if profile else None
        d["supervisor_login"] = profile["supervisor_login"] if profile else None
        d["shift"] = profile["shift"] if profile else None
        out.append(d)
    conn.close()
    return out


def add_xt_exclusion(employee_login, merged_function, reason, excluded_by):
    """Excludes one associate from counting as Trained on one process —
    takes effect immediately against whatever's currently loaded in
    xt_hours (not just future uploads), by overwriting trained_status
    to 'Excluded' for any matching row right now. The real status is
    kept in raw_trained_status so removing the exclusion can restore
    it without needing a re-upload."""
    employee_login = (employee_login or "").strip()
    merged_function = (merged_function or "").strip()
    reason = (reason or "").strip()
    if not employee_login or not merged_function or not reason:
        raise ValueError("employee_login, merged_function, and reason are all required")
    conn = get_db()
    conn.execute(
        """INSERT INTO xt_exclusions (employee_login, merged_function, reason, excluded_by, excluded_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT (employee_login, merged_function) DO UPDATE SET
             reason=excluded.reason, excluded_by=excluded.excluded_by, excluded_at=excluded.excluded_at""",
        (employee_login, merged_function, reason, excluded_by, _now()),
    )
    conn.execute(
        "UPDATE xt_hours SET trained_status='Excluded' WHERE lower(employee_login)=? AND lower(merged_function)=?",
        (employee_login.lower(), merged_function.lower()),
    )
    conn.commit()
    conn.close()


def remove_xt_exclusion(exclusion_id):
    """Removes an exclusion and immediately restores the affected
    xt_hours row(s) to their real trained_status from raw_trained_status
    — without this, the row would stay stuck as 'Excluded' until the
    next upload happened to overwrite it."""
    conn = get_db()
    row = conn.execute("SELECT * FROM xt_exclusions WHERE id=?", (exclusion_id,)).fetchone()
    if not row:
        conn.close()
        return
    conn.execute("DELETE FROM xt_exclusions WHERE id=?", (exclusion_id,))
    conn.execute(
        "UPDATE xt_hours SET trained_status=raw_trained_status WHERE lower(employee_login)=? AND lower(merged_function)=? AND trained_status='Excluded'",
        (row["employee_login"].lower(), row["merged_function"].lower()),
    )
    conn.commit()
    conn.close()


def xt_hours_freshness():
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) n FROM xt_hours").fetchone()
    up = conn.execute(
        "SELECT uploaded_at, filename FROM uploads WHERE section='xt_hours' ORDER BY uploaded_at DESC LIMIT 1"
    ).fetchone()
    conn.close()
    # Whether what the pages read today came from FCLM or is an LDMT
    # file left from before the upload was removed: a site that has not
    # synced yet still has one, and the sync card says so.
    return {"n": row["n"], "ts": up["uploaded_at"] if up else None,
            "from_fclm": bool(up and (up["filename"] or "").startswith(FCLM_HOURS_FILENAME))}


def reset_xt_hours():
    conn = get_db()
    conn.execute("DELETE FROM xt_hours")
    conn.commit()
    conn.close()


# The 10 approved cross-training paths this build covers, transcribed
# from the Cross-Training Standards reference sheet. Sources are lists of
# fclm-mapped home departments (confirmed against the real export):
# P2R = Pack Multis, SM = Pack Singles, AFE = Chutings, Ship = Ship Dock,
# Decant = Receive, STOW (as a home dept) = RSP, IB (as a home dept) =
# Receive too — Receive/Decant is Amazon's inbound intake function, so it
# legitimately shows up both standalone (Decant XT row) and folded into
# the combined "STOW/IB" source pool. Targets are Merged Functions values
# (who's actually trained into that process, regardless of home dept).
# Rows involving ICQA, a standalone IB target, and Preslam are left out —
# their definitions weren't specified precisely enough to compute without
# guessing at real headcount numbers.
# Seed data only — loaded into the DB-backed xt_standards table once
# (identically for all 5 scenarios: general, q1, q2, q3, q4) the first
# time the app starts against an empty table. After that, the DB rows
# are authoritative; this constant is never read again at runtime — see
# get_xt_standards() below, which queries the table instead.
XT_STANDARDS_SEED = [
    {"key": "p2r_stow", "label": "P2R → STOW", "pct_label": "25%/20%/30%", "group": "ib",
     "source": ["Pack Multis"], "target": "Stow Each Nike",
     "pct": {"early": 0.25, "late": 0.20, "night": 0.30}},
    {"key": "sm_stow", "label": "SM → STOW", "pct_label": "30%/25%/30%", "group": "ib",
     "source": ["Pack Singles"], "target": "Stow Each Nike",
     "pct": {"early": 0.30, "late": 0.25, "night": 0.30}},
    {"key": "afe_stow", "label": "AFE → STOW", "pct_label": "30%/30%/30%", "group": "ib",
     "source": ["Chutings"], "target": "Stow Each Nike",
     "pct": {"early": 0.30, "late": 0.30, "night": 0.30}},
    {"key": "ship_stow", "label": "SHIP XT → STOW", "pct_label": "40%/35%/35%", "group": "ib",
     "source": ["Ship Dock"], "target": "Stow Each Nike",
     "pct": {"early": 0.40, "late": 0.35, "night": 0.35}},
    {"key": "decant_stow", "label": "DECANT XT → STOW", "pct_label": "20%", "group": "ib",
     "source": ["Receive"], "target": "Stow Each Nike",
     "pct": {"early": 0.20, "late": 0.20, "night": 0.20}},
    {"key": "stowib_sm", "label": "STOW/IB → SM", "pct_label": "6.5%/3.5%/4.5%", "group": "ob",
     "source": ["RSP", "Receive"], "target": "Pack Singles",
     "pct": {"early": 0.065, "late": 0.035, "night": 0.045}},
    {"key": "stowib_afe", "label": "STOW/IB → AFE", "pct_label": "4.5%/3%/3%", "group": "ob",
     "source": ["RSP", "Receive"], "target": "Chutings",
     "pct": {"early": 0.045, "late": 0.03, "night": 0.03}},
    {"key": "stowib_p2r", "label": "STOW/IB → P2R", "pct_label": "5%/5%/5.5%", "group": "ob",
     "source": ["RSP", "Receive"], "target": "Pack Multis",
     "pct": {"early": 0.05, "late": 0.05, "night": 0.055}},
    {"key": "stow_pickarsaw", "label": "STOW → PICK ARSAW", "pct_label": "40%/40%/42%", "group": "ob",
     "source": ["RSP"], "target": "Pick",
     "pct": {"early": 0.40, "late": 0.40, "night": 0.42}},
    {"key": "stow_p2rpick", "label": "STOW → P2R PICK", "pct_label": "3.5%/1.7%/3%", "group": "ob",
     "source": ["RSP"], "target": "Pick To Rebin",
     "pct": {"early": 0.035, "late": 0.017, "night": 0.03}},
]

def _xt_source_employees(conn, source_depts, shift):
    rosters = xt_rosters_if_worthwhile()
    if rosters is not None:
        out = set()
        for dept in source_depts:
            out |= rosters["by_dept_shift"].get((dept, shift), set())
        return out
    placeholders = ",".join("?" * len(source_depts))
    rows = conn.execute(
        f"SELECT DISTINCT employee_login FROM xt_hours WHERE fclm_mapped IN ({placeholders}) AND shift=?",
        list(source_depts) + [shift],
    ).fetchall()
    return {r["employee_login"] for r in rows}


def _xt_trained_profiles(conn, source_emps, process, shift):
    if not source_emps or not process:
        return []
    grouped = xt_processes.is_sm(process)
    names = tuple(xt_processes.SM_NAMES) if grouped else (process,)
    match = "LOWER(TRIM(merged_function))" if grouped else "merged_function"
    source_marks = ",".join("?" for _ in source_emps)
    name_marks = ",".join("?" for _ in names)
    found = conn.execute(
        f"""SELECT employee_login, full_name, fclm_mapped, job_title, supervisor_login, merged_function,
                   proficiency_status, last_date_on_process, hours_60, hours_90, hours_180
            FROM xt_hours WHERE employee_login IN ({source_marks}) AND {match} IN ({name_marks})
              AND trained_status='Trained' AND shift=? ORDER BY id""",
        [*source_emps, *names, shift],
    ).fetchall()
    by_person = defaultdict(dict)
    for row in found:
        login = row["employee_login"]
        name = xt_processes.SM_NAMES[row["merged_function"].strip().lower()] if grouped else process
        parts = by_person[login.lower() if grouped else login]
        previous = parts.get(name)
        if previous is None or _xt_profile_rank(row) > _xt_profile_rank(previous):
            parts[name] = row
    out = []
    for parts in by_person.values():
        profile = dict(max(parts.values(), key=_xt_profile_rank), shift=shift)
        if grouped:
            hour_rows = [parts[xt_processes.PACK_SINGLES]] if xt_processes.PACK_SINGLES in parts else list(parts.values())
            for field in ("hours_60", "hours_90", "hours_180"):
                values = [row[field] for row in hour_rows if row[field] is not None]
                profile[field] = sum(values) if values else None
        out.append(profile)
    return out


def _xt_profile_rank(row):
    return (row["proficiency_status"] != "Lapsed", row["last_date_on_process"] or "")


def _xt_home_for(homes, process):
    """A process's home department from xt_process_home_departments(),
    whose keys are the stored function names: matched exactly, then
    without case, and for Pack Singles by any of its four jobs."""
    if not process or not homes:
        return None
    if process in homes:
        return homes[process]
    lowered = {k.strip().lower(): v for k, v in homes.items() if k}
    names = list(xt_processes.SM_NAMES) if xt_processes.is_sm(process) else [process]
    for name in names:
        if name.strip().lower() in lowered:
            return lowered[name.strip().lower()]
    return None


def _xt_qualification_mix(conn, home, sources, process, shift, profiles):
    """Veterans against cross-trainees on one path and shift, counted on
    qualifications only (11 Dec, the site's ask): the home team's people
    trained on the process are veterans, everyone trained from the other
    sources is a cross-trainee. A share, not a rate: it says how much of
    the trained pool is the process's own team."""
    if not home:
        return {"vet_qualified": None, "ct_qualified": None, "vet_share": None}
    home_emps = _xt_source_employees(conn, [home], shift)
    vets = len(_xt_trained_profiles(conn, home_emps, process, shift))
    cts = sum(1 for p in profiles if p["employee_login"] not in home_emps)
    total = vets + cts
    return {"vet_qualified": vets, "ct_qualified": cts,
            "vet_share": round(vets / total, 3) if total else None}


def _xt_shift_counts(conn, sources, process, shift, threshold_days, *, pct=None, fixed_target=0, home=None):
    source_emps = _xt_source_employees(conn, sources, shift) if sources else set()
    headcount = len(source_emps)
    target = round(headcount * pct) if pct is not None else fixed_target
    profiles = _xt_trained_profiles(conn, source_emps, process, shift)
    mix = _xt_qualification_mix(conn, home, sources, process, shift, profiles)
    expiring_records = []
    for profile in profiles:
        _, days_until = compute_xt_expiry(profile["last_date_on_process"], profile["proficiency_status"], threshold_days)
        if days_until is not None:
            expiring_records.append({"login": profile["employee_login"], "name": profile["full_name"] or profile["employee_login"],
                                     "days_until": days_until, "manager_login": profile["supervisor_login"],
                                     "hours_180": profile["hours_180"]})
    return {"headcount": headcount, "target": target, "actual": len(profiles), "pct": pct,
            "gap": len(profiles) - target, "expiring_records": expiring_records, **mix}


def xt_rosters_if_worthwhile():
    """Who is in which department, on which shift, under which manager,
    and who is trained on what — read once, when a request has asked
    enough times to earn it.

    The cross-training gap number is computed per manager, and for each
    manager per department-and-shift, and for each of those per target
    process. One manager's page is a handful of lookups; the ranking
    page runs the whole thing forty-four times over and the lookups run
    into the hundreds. None here means the caller keeps its own query,
    which is still the right one for the single-manager case.

    `by_dept_shift` answers "who works here", `by_manager` narrows that
    to one manager's people, and `trained` answers "who is trained on
    this process on this shift", which is the join the inner loop was
    issuing one statement at a time."""
    def load():
        conn = get_db()
        rows = conn.execute(
            "SELECT employee_login, fclm_mapped, shift, lower(supervisor_login) AS supervisor, "
            "merged_function, trained_status, proficiency_status FROM xt_hours "
            "WHERE employee_login IS NOT NULL").fetchall()
        conn.close()
        by_dept_shift, by_manager, trained = {}, {}, {}
        for r in rows:
            login = r["employee_login"]
            key = (r["fclm_mapped"], r["shift"])
            by_dept_shift.setdefault(key, set()).add(login)
            by_manager.setdefault(key + (r["supervisor"],), set()).add(login)
            if r["trained_status"] == "Trained":
                process = xt_processes.standard_process(r["merged_function"])
                statuses = trained.setdefault((process, r["shift"]), {})
                if process != xt_processes.PACK_SINGLES or r["proficiency_status"] != "Lapsed" or login not in statuses:
                    statuses[login] = r["proficiency_status"]
        return {"by_dept_shift": by_dept_shift, "by_manager": by_manager, "trained": trained}

    return bulk_read_after("xt_rosters", load)


XT_SCENARIOS = [("general", "General"), ("q1", "Q1"), ("q2", "Q2"), ("q3", "Q3"), ("q4", "Q4")]


# A second, separate internal reporting table alongside the scenario-
# based standards above — same live headcount-vs-target computation,
# but its own fixed set of rows (not scenario-toggled) matching an
# existing internal spreadsheet. Source departments/target process
# names are BEST-EFFORT GUESSES transcribed from that spreadsheet, not
# verified against real xt_hours data the way the rest of this file's
# department names were — "AFE" -> "Chutings" and the Induct/Rebin
# process names are confirmed (same ones AMBASSADOR_DEPT_PROCESSES
# already uses), but Pax/Minion Stow/Stow from Pallet/P2R Pick/P2R
# Pack/SNS/SPP are not confirmed and may need correcting once checked
# against real data — that's exactly why this is editable rather than
# baked in as a constant like most of the rest of this file.
INTERNAL_XT_TARGETS_SEED = [
    ("Inbound", "Pax", "Receive", "Pax", 25, 25, 25),
    ("Inbound", "Minion Stow", "Receive", "Minion Stow", 50, 50, 50),
    ("Inbound", "Stow from Pallet", "Receive", "Stow from Pallet", 10, 10, 10),
    ("Outbound", "AFE Induct", "Chutings", "Induct", 20, 20, 20),
    ("Outbound", "AFE Rebin", "Chutings", "Rebin", 35, 35, 35),
    ("Outbound", "P2R Pick", "Pack Multis", "Pick", 47, 46, 52),
    ("Outbound", "P2R Pack", "Pack Multis", "Pack", 62, 60, 67),
    ("Outbound", "SNS", "Ship Dock", "SNS", 30, 30, 35),
    ("Outbound", "SPP", "Ship Dock", "SPP", 12, 10, 10),
]


@request_memoize
def get_internal_xt_targets():
    """The live, editable row list for the Internal Cross-Training
    Overview table — same shape as INTERNAL_XT_TARGETS_SEED plus each
    row's id."""
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM internal_xt_targets ORDER BY sort_order, id").fetchall()]
    conn.close()
    return rows


def bulk_update_internal_xt_targets(rows, changed_by=None, note=None):
    """rows: list of dicts, each {id, label, source_dept, target_process,
    target_early, target_late, target_night} — one 'Save all changes'
    button for the whole table, matching the pattern used everywhere
    else in this app.

    Logged the same way the standards are, and for the same reason:
    these are the numbers a quarter gets reviewed against, and "it used
    to say 25" is not something anybody should have to remember."""
    conn = get_db()
    ids = [r["id"] for r in rows]
    before = {}
    if ids:
        before = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT * FROM internal_xt_targets WHERE id IN ({','.join('?' * len(ids))})",
            ids).fetchall()}
    for r in rows:
        conn.execute(
            """UPDATE internal_xt_targets SET label=?, source_dept=?, target_process=?,
               target_early=?, target_late=?, target_night=? WHERE id=?""",
            (r["label"], r["source_dept"], r["target_process"],
             r["target_early"], r["target_late"], r["target_night"], r["id"]),
        )
    conn.commit()
    conn.close()

    entries = []
    for r in rows:
        old_row = before.get(r["id"])
        if not old_row:
            continue
        for field in ("label", "source_dept", "target_process",
                      "target_early", "target_late", "target_night"):
            entries.append({
                "kind": "internal", "target_id": r["id"],
                "target_key": old_row.get("label"),
                "label": r.get("label") or old_row.get("label"), "field": field,
                "old_value": old_row.get(field), "new_value": r.get(field),
            })
    return record_xt_target_changes(entries, changed_by=changed_by, note=note)


def get_internal_xt_overview():
    """Live Home HC / Target / Net Actuals / Gap per shift for the
    Internal Cross-Training Overview, grouped by direction (Inbound/
    Outbound) the way the source spreadsheet groups them — same live
    headcount computation as the scenario-based Cross-Training
    Standards above, and shaped to match exactly (key, label,
    pct_label, per-shift target/actual/gap/headcount/expiring_records)
    so it can render with the exact same card macro, not a separate
    table layout."""
    rows = get_internal_xt_targets()
    conn = get_db()
    threshold_days = get_xt_proficiency_expiry_days()
    out = {"Inbound": [], "Outbound": []}
    homes = xt_process_home_departments()
    for r in rows:
        entry = {
            "key": f"internal_{r['id']}", "label": r["label"],
            "pct_label": f"{r['target_early']}/{r['target_late']}/{r['target_night']}",
            "source_dept": r["source_dept"], "target_process": r["target_process"], "shifts": {},
        }
        entry["qualification_jobs"] = xt_processes.SM_JOBS if xt_processes.is_sm(r["target_process"]) else ()
        for shift in SHIFTS:
            entry["shifts"][shift] = _xt_shift_counts(
                conn, [r["source_dept"]] if r["source_dept"] else [], r["target_process"], shift,
                threshold_days, fixed_target=r[f"target_{shift}"] or 0,
                home=_xt_home_for(homes, r["target_process"]),
            )
        out.setdefault(r["direction"], []).append(entry)
    conn.close()
    return out


def get_internal_xt_trained_employees(target_id, shift=None):
    """The people behind an Internal Cross-Training target's Net
    Actuals number — same shape and logic as get_xt_trained_employees,
    for one internal_xt_targets row instead of a scenario standard."""
    conn = get_db()
    row = conn.execute("SELECT * FROM internal_xt_targets WHERE id=?", (target_id,)).fetchone()
    if not row or not row["source_dept"]:
        conn.close()
        return []
    shifts = [shift] if shift else ["early", "late", "night"]
    out = []
    for sh in shifts:
        source_emps = _xt_source_employees(conn, [row["source_dept"]], sh)
        out.extend(_xt_trained_profiles(conn, source_emps, row["target_process"], sh))
    conn.close()
    out.sort(key=lambda r: (r["shift"], r.get("full_name") or ""))
    return out


@request_memoize
def get_xt_standard_defs(scenario="general"):
    """The live, editable standards catalog for one scenario (General or
    a specific quarter) — same shape XT_STANDARDS_SEED used to be, plus
    each row's id, for the Definitions tab and for get_xt_standards() to
    read from."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM xt_standards WHERE scenario=? ORDER BY sort_order, id", (scenario,)
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["source"] = [s.strip() for s in (d["source"] or "").split(",") if s.strip()]
        d["pct"] = {"early": d.pop("pct_early") or 0, "late": d.pop("pct_late") or 0, "night": d.pop("pct_night") or 0}
        d["key"] = d.pop("std_key")
        d["group"] = d.pop("xt_group")
        out.append(d)
    return out


# Percentages are stored as fractions and read by people as percents, so
# the change log keeps the percent: "Early % 20 -> 25, +5" is a sentence,
# "0.2 -> 0.25, +0.05" is a puzzle.
def _xt_standard_log_values(row):
    return {
        "label": row.get("label"),
        "group": row.get("group") if "group" in row else row.get("xt_group"),
        "source": ",".join(row["source"]) if isinstance(row.get("source"), list) else row.get("source"),
        "target": row.get("target"),
        "pct_early": round((row.get("pct_early") or 0) * 100, 2),
        "pct_late": round((row.get("pct_late") or 0) * 100, 2),
        "pct_night": round((row.get("pct_night") or 0) * 100, 2),
    }


def _xt_standard_rows_by_id(conn, ids):
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT * FROM xt_standards WHERE id IN ({','.join('?' * len(ids))})", list(ids)
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def add_xt_standard(scenario, key, label, group, source_depts, target, pct_early, pct_late, pct_night,
                    changed_by=None, note=None):
    conn = get_db()
    max_sort = conn.execute("SELECT MAX(sort_order) as m FROM xt_standards WHERE scenario=?", (scenario,)).fetchone()
    sort_order = (max_sort["m"] or 0) + 1
    conn.execute(
        """INSERT INTO xt_standards (sort_order, scenario, std_key, label, xt_group, source, target, pct_early, pct_late, pct_night)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (sort_order, scenario, key, label, group, ",".join(source_depts), target, pct_early, pct_late, pct_night),
    )
    conn.commit()
    conn.close()
    record_xt_target_changes(
        [{"kind": "standard", "scenario": scenario, "target_key": key, "label": label,
          "field": "created", "old_value": None,
          "new_value": f"{round((pct_early or 0) * 100)}/{round((pct_late or 0) * 100)}/"
                       f"{round((pct_night or 0) * 100)}% of {', '.join(source_depts) or 'nothing'}"}],
        changed_by=changed_by, note=note)


def update_xt_standard(row_id, label, group, source_depts, target, pct_early, pct_late, pct_night,
                       changed_by=None, note=None):
    bulk_update_xt_standards([{
        "id": row_id, "label": label, "group": group, "source": source_depts,
        "target": target, "pct_early": pct_early, "pct_late": pct_late, "pct_night": pct_night,
    }], changed_by=changed_by, note=note)


def bulk_update_xt_standards(rows, changed_by=None, note=None):
    """rows: list of dicts, each {id, label, group, source (list),
    target, pct_early, pct_late, pct_night} — the single 'Save all
    changes' button on the Definitions table updates every row in one
    request instead of needing a Save per row.

    The old values are read before the write and the difference is
    logged, so the record of what a target used to be does not depend on
    anyone remembering to make one. A save that changes nothing logs
    nothing (see record_xt_target_changes)."""
    conn = get_db()
    before = _xt_standard_rows_by_id(conn, [r["id"] for r in rows])
    for r in rows:
        conn.execute(
            "UPDATE xt_standards SET label=?, xt_group=?, source=?, target=?, pct_early=?, pct_late=?, pct_night=? WHERE id=?",
            (r["label"], r["group"], ",".join(r["source"]), r["target"],
             r["pct_early"], r["pct_late"], r["pct_night"], r["id"]),
        )
    conn.commit()
    conn.close()

    entries = []
    for r in rows:
        old_row = before.get(r["id"])
        if not old_row:
            continue
        old_values = _xt_standard_log_values(old_row)
        new_values = _xt_standard_log_values(r)
        for field in ("label", "group", "source", "target", "pct_early", "pct_late", "pct_night"):
            entries.append({
                "kind": "standard", "scenario": old_row.get("scenario"),
                "target_id": r["id"], "target_key": old_row.get("std_key"),
                "label": r.get("label") or old_row.get("label"), "field": field,
                "old_value": old_values[field], "new_value": new_values[field],
            })
    return record_xt_target_changes(entries, changed_by=changed_by, note=note)


def delete_xt_standard(row_id, changed_by=None, note=None):
    conn = get_db()
    row = conn.execute("SELECT * FROM xt_standards WHERE id=?", (row_id,)).fetchone()
    removed = dict(row) if row else None
    conn.execute("DELETE FROM xt_standards WHERE id=?", (row_id,))
    conn.commit()
    conn.close()
    if removed:
        values = _xt_standard_log_values(removed)
        record_xt_target_changes(
            [{"kind": "standard", "scenario": removed.get("scenario"), "target_id": row_id,
              "target_key": removed.get("std_key"), "label": removed.get("label"),
              "field": "removed",
              "old_value": f"{values['pct_early']}/{values['pct_late']}/{values['pct_night']}% "
                           f"of {removed.get('source') or 'nothing'}",
              "new_value": None}],
            changed_by=changed_by, note=note)


def get_safety_compliance_health():
    """Site-wide Safety Training Compliance — every record, not scoped
    to any one manager: overall on-track %, how many are currently
    Overdue, and how many distinct managers have at least one overdue
    record. The 'Safety Compliance Health' card on Reporting."""
    conn = get_db()
    rows = conn.execute(
        "SELECT status, COUNT(*) as n FROM tracked_items WHERE section='compliance_safety' GROUP BY status"
    ).fetchall()
    overdue_managers = conn.execute(
        "SELECT COUNT(DISTINCT am_login) as n FROM tracked_items WHERE section='compliance_safety' AND am_login IS NOT NULL AND status IN ({})".format(
            ",".join("?" * len(STATUS_GAP))
        ),
        list(STATUS_GAP),
    ).fetchone()
    conn.close()
    total = sum(r["n"] for r in rows)
    ok = sum(r["n"] for r in rows if r["status"] in STATUS_OK)
    overdue = sum(r["n"] for r in rows if r["status"] in STATUS_GAP)
    pct = round(100 * ok / total) if total else None
    return {"pct": pct, "total": total, "overdue": overdue, "overdue_managers": overdue_managers["n"]}


def get_xt_site_compliance(scenario="general"):
    """Site-wide Cross-Training compliance across every approved path
    and shift: how many of each path+shift's target are actually
    trained, capped at 100% per path+shift — meeting every target
    reads 100%, and overshooting a target never pushes the overall
    rate past 100%, it only adds to 'excess' — the total headcount
    trained ABOVE target, summed across every path+shift."""
    standards = get_xt_standards(scenario)
    capped_sum = 0
    target_sum = 0
    excess = 0
    for std in standards:
        for s in std["shifts"].values():
            if s["target"] <= 0:
                continue
            capped_sum += min(s["actual"], s["target"])
            target_sum += s["target"]
            if s["actual"] > s["target"]:
                excess += s["actual"] - s["target"]
    pct = round(100 * capped_sum / target_sum) if target_sum > 0 else None
    return {"pct": pct, "excess": excess, "target_total": target_sum}


def get_xt_standards(scenario="general"):
    """Live-computed Target / Net Actuals / Gap per shift for each
    approved cross-training path in the given scenario, straight from
    the currently-loaded xt_hours data — recalculates automatically on
    every fresh upload, nothing cached. Each shift also carries a
    record (login, name, days-until-expiry) for every counted associate
    who isn't already Lapsed, so the page can show a live 'N becoming
    Lapsed in X days' projection — and let clicking that number list
    exactly who they are — without another round trip."""
    defs = get_xt_standard_defs(scenario)
    conn = get_db()
    threshold_days = get_xt_proficiency_expiry_days()
    homes = xt_process_home_departments()
    out = []
    for std in defs:
        row = {
            "id": std["id"], "key": std["key"], "label": std["label"], "group": std["group"],
            "pct_label": f"{round(std['pct']['early']*100)}%/{round(std['pct']['late']*100)}%/{round(std['pct']['night']*100)}%",
            "shifts": {},
        }
        row["qualification_jobs"] = xt_processes.SM_JOBS if xt_processes.is_sm(std["target"]) else ()
        for shift in SHIFTS:
            row["shifts"][shift] = _xt_shift_counts(conn, std["source"], std["target"], shift,
                                                    threshold_days, pct=std["pct"][shift],
                                                    home=_xt_home_for(homes, std["target"]))
        out.append(row)
    conn.close()
    return out


def get_xt_standards_for_departments(departments, scenario="general"):
    """The subset of get_xt_standards()'s rows relevant to ANY of the
    given departments — same numbers, same computation, just filtered
    to paths whose source pool includes at least one of them (matched
    against every known alias, not just the exact name). A path that
    applies to two of the given departments still appears once, not
    twice. Used for the Cross-Training drill-down section on AM
    Overview and Trainer Overview alike — an AM passes their one
    department, a Trainer/OM/SOM passes every department across their
    assigned or reporting AMs."""
    if not departments:
        return []
    all_rows = get_xt_standards(scenario)
    wanted = set()
    for d in departments:
        wanted |= department_group(normalize_department(d))
    defs_by_key = {d["key"]: d for d in get_xt_standard_defs(scenario)}
    out = []
    for row in all_rows:
        std = defs_by_key.get(row["key"])
        if not std:
            continue
        row_depts = {normalize_department(s) for s in std["source"]}
        if row_depts & wanted:
            out.append(row)
    return out


def get_xt_standards_for_department(department, scenario="general"):
    """Single-department convenience wrapper around
    get_xt_standards_for_departments — kept separate since most callers
    (an AM viewing their own drill-down) only ever have the one."""
    return get_xt_standards_for_departments([department] if department else [], scenario)


def get_xt_trained_employees(key, shift=None, scenario="general"):
    """The actual people behind a Net Actuals number — everyone in a
    path's source pool who's Trained in its target function. Pass shift
    for one shift's list (what clicking an Actuals cell shows); omit it
    for all three shifts at once (what clicking the path label shows)."""
    defs = get_xt_standard_defs(scenario)
    std = next((s for s in defs if s["key"] == key), None)
    if not std or not std["source"]:
        return []
    shifts = [shift] if shift else ["early", "late", "night"]
    conn = get_db()
    out = []
    for sh in shifts:
        source_emps = _xt_source_employees(conn, std["source"], sh)
        out.extend(_xt_trained_profiles(conn, source_emps, std["target"], sh))
    conn.close()
    out.sort(key=lambda r: (r["shift"], r.get("full_name") or ""))
    return out


def get_xt_dept_process_matrix(shift=None):
    """Home department × process grid — how many distinct employees are
    Trained in each Merged Function, by their fclm-mapped home
    department. This is the whole raw picture, not just the ten approved
    standard paths — it's what surfaces cross-training that's actually
    happening but isn't one of the tracked standards. Pass shift to see
    one shift's coverage instead of all three combined."""
    conn = get_db()
    q = """SELECT fclm_mapped, merged_function, COUNT(DISTINCT employee_login) as n
           FROM xt_hours
           WHERE trained_status='Trained' AND fclm_mapped IS NOT NULL AND merged_function IS NOT NULL"""
    params = []
    if shift:
        q += " AND shift=?"
        params.append(shift)
    q += " GROUP BY fclm_mapped, merged_function"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    depts = sorted({r["fclm_mapped"] for r in rows})
    procs = sorted({r["merged_function"] for r in rows})
    grid = {(r["fclm_mapped"], r["merged_function"]): r["n"] for r in rows}
    return {"depts": depts, "procs": procs, "grid": grid}


def _xt_employee_profiles(logins):
    """Shared helper: given a list of employee_logins, returns each one's
    full list of function rows (process, trained status, shift, hours,
    last date on the process, and its projected expiry — see
    compute_xt_expiry)."""
    if not logins:
        return []
    conn = get_db()
    placeholders = ",".join("?" * len(logins))
    rows = conn.execute(
        f"""SELECT employee_login, full_name, fclm_mapped, merged_function, trained_status,
                   proficiency_status, shift, hours_60, hours_90, hours_180, last_date_on_process
            FROM xt_hours WHERE employee_login IN ({placeholders})
            ORDER BY full_name, merged_function""",
        logins,
    ).fetchall()
    conn.close()
    threshold_days = get_xt_proficiency_expiry_days()
    by_emp = {}
    for r in rows:
        d = dict(r)
        expiry_date, days_until = compute_xt_expiry(d.get("last_date_on_process"), d.get("proficiency_status"), threshold_days)
        d["expiry_date"] = expiry_date
        d["days_until_expiry"] = days_until
        emp = by_emp.setdefault(d["employee_login"], {
            "employee_login": d["employee_login"], "full_name": d["full_name"],
            "fclm_mapped": d["fclm_mapped"], "functions": [],
        })
        emp["functions"].append(d)
    return list(by_emp.values())


def search_xt_employees(query, limit=25):
    """Employees matching a name/login search, each carrying their full
    list of function rows — the 'what is this associate trained for'
    lookup. Accepts several comma-separated names/logins at once, e.g.
    'denicata, tadeberh, John Smith' — each term matched independently
    and the results combined."""
    query = (query or "").strip()
    terms = [t.strip() for t in query.split(",") if t.strip() and len(t.strip()) >= 2]
    if not terms:
        return []
    conn = get_db()
    logins = []
    seen = set()
    for term in terms:
        q = f"%{term.lower()}%"
        rows = conn.execute(
            """SELECT DISTINCT employee_login, full_name FROM xt_hours
               WHERE lower(full_name) LIKE ? OR lower(employee_login) LIKE ?
               ORDER BY full_name LIMIT ?""",
            (q, q, limit),
        ).fetchall()
        for r in rows:
            if r["employee_login"] not in seen:
                seen.add(r["employee_login"])
                logins.append(r["employee_login"])
    conn.close()
    return _xt_employee_profiles(logins)


def get_xt_coverage_table(shift=None, manager_login=None, department=None, process=None):
    """Combined filter: a shift, together with a manager OR a
    department (either one matches — not both required), further
    narrowed to only associates actually Trained in a specific process
    if one's given. Requires at least one of manager_login/department/
    process; shift alone would just be the whole workforce on that
    shift, which isn't a useful lookup here."""
    conn = get_db()
    conditions, params = [], []
    if shift:
        conditions.append("shift=?")
        params.append(shift)
    or_parts, or_params = [], []
    if manager_login:
        or_parts.append("lower(supervisor_login)=?")
        or_params.append(manager_login.strip().lower())
    if department:
        or_parts.append("fclm_mapped=?")
        or_params.append(department)
    if not or_parts and not process:
        conn.close()
        return []
    if or_parts:
        conditions.append("(" + " OR ".join(or_parts) + ")")
        params += or_params
    if process:
        conditions.append("merged_function=? AND trained_status='Trained'")
        params.append(process)
    q = "SELECT DISTINCT employee_login FROM xt_hours WHERE " + " AND ".join(conditions)
    logins = [r["employee_login"] for r in conn.execute(q, params).fetchall()]
    conn.close()
    return _xt_employee_profiles(logins)


def get_xt_team(manager_login):
    """Direct reports of a manager, per the supervisor_login field in the
    hours-on-function export — each with their full function profile.
    Only one level deep: this data doesn't carry a manager-of-managers
    chain the way user_roles/reports_to does."""
    manager_login = (manager_login or "").strip()
    if not manager_login:
        return []
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT employee_login FROM xt_hours WHERE lower(supervisor_login)=?",
        (manager_login.lower(),),
    ).fetchall()
    conn.close()
    logins = [r["employee_login"] for r in rows]
    return _xt_employee_profiles(logins)




# ====================================================================
# Shift configuration
#
# A shift code says two things about somebody, and the console used to
# read only the first letter of it.
#
#   * which set of working times they are on. The times are fixed, but
#     they are not the same every day — a Saturday is rarely the same
#     length as a Tuesday;
#   * which days they have off, and when those days move. A code
#     averages five working days a week and gets there by rotating: six
#     one week, four the next, five the week after, with the free days
#     moving through the cycle.
#
# So the model is three tables and a join. A time set is the fixed
# hours, per weekday. A rotation is which weekdays are worked, per week
# of a cycle, anchored to a real Monday so "week 2 of 3" means a date
# and not a guess. A code points at one of each.
#
# What this buys the rest of the console is a real answer to "how many
# hours is this person available on this day", which the capacity and
# target maths had been approximating with one number for the whole
# site.
# ====================================================================

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
WEEKDAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Where a code is not configured yet, this is what the capacity maths
# assumes: a plain five-day week of this length. Deliberately the same
# number the single site-wide setting used to hold, so nothing moves on
# the day this ships — it only gets more accurate as codes are mapped.
SHIFT_FALLBACK_HOURS = 9.5
SHIFT_FALLBACK_DAYS = 5


def _minutes(value):
    """Minutes past midnight from 'HH:MM', or None."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        hours, minutes = text.split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except (ValueError, TypeError):
        return None


def shift_day_hours(start_time, end_time, unpaid_break_minutes=0):
    """Paid hours between two clock times, minus the unpaid break.

    A night shift ends on the next day, so an end earlier than the start
    is tomorrow rather than a mistake — getting that wrong would have
    every night code reading as a negative day."""
    start, end = _minutes(start_time), _minutes(end_time)
    if start is None or end is None:
        return 0.0
    span = end - start
    if span <= 0:
        span += 24 * 60
    span -= (unpaid_break_minutes or 0)
    return round(max(0.0, span) / 60.0, 2)


@request_memoize
def get_shift_time_sets():
    """Every working-time set, each with its seven days."""
    conn = get_db()
    sets = [dict(r) for r in conn.execute(
        "SELECT * FROM shift_time_sets ORDER BY shift, name").fetchall()]
    days = conn.execute("SELECT * FROM shift_time_days").fetchall()
    conn.close()
    by_set = {}
    for d in days:
        by_set.setdefault(d["set_id"], {})[d["weekday"]] = dict(d)
    for entry in sets:
        entry["days"] = []
        for weekday in range(7):
            day = by_set.get(entry["id"], {}).get(weekday) or {}
            hours = shift_day_hours(day.get("start_time"), day.get("end_time"),
                                    day.get("unpaid_break_minutes"))
            entry["days"].append({
                "weekday": weekday, "name": WEEKDAYS[weekday], "short": WEEKDAY_SHORT[weekday],
                "start_time": day.get("start_time"), "end_time": day.get("end_time"),
                "unpaid_break_minutes": day.get("unpaid_break_minutes") or 0,
                "hours": hours,
            })
        worked = [d for d in entry["days"] if d["hours"]]
        entry["hours_by_weekday"] = {d["weekday"]: d["hours"] for d in entry["days"]}
        entry["typical_hours"] = round(sum(d["hours"] for d in worked) / len(worked), 2) if worked else 0.0
        entry["days_with_times"] = len(worked)
    return sets


def save_shift_time_set(set_id, name, shift, days, note=None, updated_by=None):
    """Create or replace one working-time set. `days` is a list of
    {weekday, start_time, end_time, unpaid_break_minutes}; a day with no
    start or end is simply not a day this set works."""
    shift = shift if shift in SHIFTS else "early"
    conn = get_db()
    cur = conn.cursor()
    if set_id:
        cur.execute("UPDATE shift_time_sets SET name=?, shift=?, note=?, updated_by=?, updated_at=? "
                    "WHERE id=?", (name, shift, note, updated_by, _now(), set_id))
    else:
        cur.execute("INSERT INTO shift_time_sets (name, shift, note, updated_by, updated_at) "
                    "VALUES (?,?,?,?,?)", (name, shift, note, updated_by, _now()))
        set_id = cur.lastrowid
    cur.execute("DELETE FROM shift_time_days WHERE set_id=?", (set_id,))
    for day in days or []:
        weekday = int(day.get("weekday"))
        start, end = (day.get("start_time") or "").strip(), (day.get("end_time") or "").strip()
        if not start or not end:
            continue
        cur.execute(
            "INSERT INTO shift_time_days (set_id, weekday, start_time, end_time, unpaid_break_minutes) "
            "VALUES (?,?,?,?,?)",
            (set_id, weekday, start, end, int(day.get("unpaid_break_minutes") or 0)))
    conn.commit()
    conn.close()
    return set_id


def delete_shift_time_set(set_id):
    conn = get_db()
    conn.execute("UPDATE shift_codes SET time_set_id=NULL WHERE time_set_id=?", (set_id,))
    conn.execute("DELETE FROM shift_time_days WHERE set_id=?", (set_id,))
    conn.execute("DELETE FROM shift_time_sets WHERE id=?", (set_id,))
    conn.commit()
    conn.close()


@request_memoize
def get_shift_rotations():
    """Every rotation, with its grid of worked days per cycle week."""
    conn = get_db()
    rotations = [dict(r) for r in conn.execute(
        "SELECT * FROM shift_rotations ORDER BY name").fetchall()]
    days = conn.execute("SELECT * FROM shift_rotation_days").fetchall()
    conn.close()
    grid = {}
    for d in days:
        grid.setdefault(d["rotation_id"], {}).setdefault(d["cycle_week"], {})[d["weekday"]] = bool(d["working"])
    for rotation in rotations:
        weeks = max(1, rotation["cycle_weeks"] or 1)
        rotation["weeks"] = []
        total = 0
        for week in range(weeks):
            worked = [grid.get(rotation["id"], {}).get(week, {}).get(wd, False) for wd in range(7)]
            total += sum(1 for w in worked if w)
            rotation["weeks"].append({
                "cycle_week": week, "worked": worked,
                "days": sum(1 for w in worked if w),
                "off": [WEEKDAY_SHORT[i] for i, w in enumerate(worked) if not w],
            })
        rotation["average_days"] = round(total / weeks, 2) if weeks else 0.0
    return rotations


def save_shift_rotation(rotation_id, name, cycle_weeks, grid, anchor_monday=None,
                        note=None, updated_by=None):
    """Create or replace one rotation. `grid` is {cycle_week: [7 bools]}.

    The anchor is a real Monday: without one, "week 2 of 3" cannot be
    turned into a date, and the whole point of storing the cycle is
    being able to say whether somebody is in today."""
    cycle_weeks = max(1, min(int(cycle_weeks or 1), 12))
    conn = get_db()
    cur = conn.cursor()
    if rotation_id:
        cur.execute("UPDATE shift_rotations SET name=?, cycle_weeks=?, anchor_monday=?, note=?, "
                    "updated_by=?, updated_at=? WHERE id=?",
                    (name, cycle_weeks, anchor_monday, note, updated_by, _now(), rotation_id))
    else:
        cur.execute("INSERT INTO shift_rotations (name, cycle_weeks, anchor_monday, note, "
                    "updated_by, updated_at) VALUES (?,?,?,?,?,?)",
                    (name, cycle_weeks, anchor_monday, note, updated_by, _now()))
        rotation_id = cur.lastrowid
    cur.execute("DELETE FROM shift_rotation_days WHERE rotation_id=?", (rotation_id,))
    for week in range(cycle_weeks):
        worked = (grid or {}).get(week) or []
        for weekday in range(7):
            cur.execute(
                "INSERT INTO shift_rotation_days (rotation_id, cycle_week, weekday, working) "
                "VALUES (?,?,?,?)",
                (rotation_id, week, weekday, 1 if (weekday < len(worked) and worked[weekday]) else 0))
    conn.commit()
    conn.close()
    return rotation_id


def delete_shift_rotation(rotation_id):
    conn = get_db()
    conn.execute("UPDATE shift_codes SET rotation_id=NULL WHERE rotation_id=?", (rotation_id,))
    conn.execute("DELETE FROM shift_rotation_days WHERE rotation_id=?", (rotation_id,))
    conn.execute("DELETE FROM shift_rotations WHERE id=?", (rotation_id,))
    conn.commit()
    conn.close()


def _most_common(counter):
    """The most frequent key; a tie goes to the first in a fixed order, so
    the answer does not depend on the order rows came back in."""
    return max(sorted(counter, key=repr), key=lambda k: counter[k]) if counter else None


@request_memoize
def sspot_shift_patterns():
    """What the SSPOT calendar says each shift code works, per base code.

    SSPOT schedules a cohort — the code plus a side, 'D58F81ZO-IB', -OB,
    -IC for ICQA — while the roster and every other export carry only the
    base code. Nothing read the calendar for the Shifts page, so a site
    with a full SSPOT export still showed every code unconfigured and
    costed everyone at the flat fallback. A code works a date when any of
    its sides does, as the replay reads it: the sides of one code differ
    by a day or two in seventy, and the roster cannot say which side a
    person is on.

    Beyond the dates the calendar covers, a code gets its typical week:
    as many days as it averaged over the full weeks, on the weekdays it
    worked most, at its most common times. A rotation is not inferred. Most codes' weeks do not
    repeat in any cycle fourteen weeks can confirm, and a guessed cycle
    would be stated as fact on every date it reached."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT shift_code, shift, work_date, start_at, end_at, hours, break_minutes "
                            "FROM shift_calendar WHERE shift_code IS NOT NULL AND shift_code <> ''").fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    raw = defaultdict(lambda: {"hours": defaultdict(Counter), "times": defaultdict(Counter), "shift": Counter()})
    for r in rows:
        code = (r["shift_code"] or "").strip().upper()
        day = (r["work_date"] or "")[:10]
        try:
            weekday = date.fromisoformat(day).weekday()
        except ValueError:
            continue
        entry = raw[code]
        entry["hours"][day][r["hours"]] += 1
        entry["shift"][r["shift"]] += 1
        if r["start_at"] and r["end_at"]:
            entry["times"][weekday][(r["start_at"][11:16], r["end_at"][11:16], r["hours"], r["break_minutes"])] += 1
        entry["breaks"] = entry.get("breaks") or r["break_minutes"] is not None
    patterns = {}
    for code, entry in raw.items():
        dates = {day: _most_common(hours) for day, hours in entry["hours"].items()}
        lo, hi = min(dates), max(dates)
        first, last = date.fromisoformat(lo), date.fromisoformat(hi)
        monday = first + timedelta(days=(7 - first.weekday()) % 7)
        full = []                                         # Mondays of weeks the calendar covers whole
        while monday + timedelta(days=6) <= last:
            full.append(monday)
            monday += timedelta(days=7)
        weeks = full or sorted({date.fromisoformat(d) - timedelta(days=date.fromisoformat(d).weekday())
                                for d in dates})
        worked_in = Counter()
        hours_total = days_total = 0.0
        for monday in weeks:
            for offset in range(7):
                day = (monday + timedelta(days=offset)).isoformat()
                if day in dates:
                    worked_in[offset] += 1
                    if full:
                        days_total += 1
                        hours_total += dates[day] or 0.0
        # As many days as the code really averages, on the weekdays it works
        # most. "Every weekday worked in half the weeks" gave a code that
        # averages five days a six-day week, and every date past the
        # calendar a fifth more capacity than the site schedules.
        if full:
            per_week = max(0, min(7, round(days_total / len(full))))
        else:
            per_week = sum(1 for wd in range(7) if worked_in[wd] * 2 >= len(weeks))
        busiest = sorted(range(7), key=lambda wd: (-worked_in[wd], wd))[:per_week]
        typical = [wd in busiest and worked_in[wd] > 0 for wd in range(7)]
        shift = _most_common(entry["shift"]) or _derive_shift(code)
        days = []
        for wd in range(7):
            start, end, hours, unpaid = _most_common(entry["times"][wd]) or (None, None, None, None)
            days.append({"weekday": wd, "name": WEEKDAYS[wd], "short": WEEKDAY_SHORT[wd],
                         "start_time": start, "end_time": end, "unpaid_break_minutes": int(unpaid or 0),
                         "hours": (hours or 0.0) if typical[wd] else 0.0})
        worked = [d for d in days if d["hours"]]
        time_set = {"id": None, "name": "SSPOT", "shift": shift, "note": None, "source": "sspot", "days": days,
                    "hours_by_weekday": {d["weekday"]: d["hours"] for d in days},
                    "typical_hours": round(sum(d["hours"] for d in worked) / len(worked), 2) if worked else 0.0,
                    "days_with_times": len(worked)}
        rotation = {"id": None, "name": "SSPOT typical week", "cycle_weeks": 1, "anchor_monday": None,
                    "source": "sspot", "average_days": sum(typical),
                    "weeks": [{"cycle_week": 0, "worked": typical, "days": sum(typical),
                               "off": [WEEKDAY_SHORT[i] for i, w in enumerate(typical) if not w]}]}
        patterns[code] = {
            "code": code, "shift": shift, "dates": dates, "first_day": lo, "last_day": hi,
            "breaks": bool(entry.get("breaks")),
            "time_set": time_set, "rotation": rotation,
            # Measured over the weeks the calendar covers whole, not the
            # typical week: a code on six days one week and four the next
            # averages five, and its typical week may say four or six.
            "average_days": round(days_total / len(full), 2) if full else float(sum(typical)),
            "average_hours": round(hours_total / len(full), 2) if full else round(
                sum(d["hours"] for d in days), 2),
        }
    return patterns


@request_memoize
def get_shift_codes():
    """Every code with its times and rotation resolved: the ones a
    manager configured, then the SSPOT calendar for every code that has
    no working times set by hand (`source` says which). Codes only the
    calendar knows are included, marked `virtual`, so the length of a
    shift on a date counts everyone SSPOT schedules on it."""
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM shift_codes ORDER BY code").fetchall()]
    conn.close()
    sets = {s["id"]: s for s in get_shift_time_sets()}
    rotations = {r["id"]: r for r in get_shift_rotations()}
    patterns = sspot_shift_patterns()
    known = {row["code"] for row in rows}
    rows += [{"code": code, "shift": None, "time_set_id": None, "rotation_id": None, "active": 1,
              "note": None, "virtual": True} for code in sorted(set(patterns) - known)]
    rows.sort(key=lambda row: row["code"])
    for row in rows:
        row["time_set"] = sets.get(row["time_set_id"])
        row["rotation"] = rotations.get(row["rotation_id"])
        row["sspot"] = None
        row["source"] = "manual" if row["time_set"] else None
        if not row["time_set"] and row["code"] in patterns:
            pattern = patterns[row["code"]]
            row.update(sspot=pattern, source="sspot", time_set=pattern["time_set"],
                       rotation=pattern["rotation"], configured=True, average_days=pattern["average_days"],
                       average_hours=pattern["average_hours"], shift=row["shift"] or pattern["shift"])
            continue
        row["shift"] = row["shift"] or (row["time_set"] or {}).get("shift") or _derive_shift(row["code"])
        row["configured"] = bool(row["time_set"])
        row["average_days"] = (row["rotation"] or {}).get("average_days")
        if row["time_set"] and row["rotation"]:
            total = 0.0
            for week in row["rotation"]["weeks"]:
                for weekday, worked in enumerate(week["worked"]):
                    if worked:
                        total += row["time_set"]["hours_by_weekday"].get(weekday, 0.0)
            weeks = len(row["rotation"]["weeks"]) or 1
            row["average_hours"] = round(total / weeks, 2)
        elif row["time_set"]:
            row["average_hours"] = round(row["time_set"]["typical_hours"] * SHIFT_FALLBACK_DAYS, 2)
        else:
            row["average_hours"] = None
    return rows


def save_shift_code(code, shift=None, time_set_id=None, rotation_id=None,
                    active=True, note=None, updated_by=None):
    code = (code or "").strip().upper()
    if not code:
        return
    conn = get_db()
    conn.execute(
        """INSERT INTO shift_codes (code, shift, time_set_id, rotation_id, active, note,
                                    updated_by, updated_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT (code) DO UPDATE SET
             shift=excluded.shift, time_set_id=excluded.time_set_id,
             rotation_id=excluded.rotation_id, active=excluded.active, note=excluded.note,
             updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (code, shift if shift in SHIFTS else None, time_set_id or None, rotation_id or None,
         1 if active else 0, (note or "").strip() or None, updated_by, _now()))
    conn.commit()
    conn.close()


def delete_shift_code(code):
    conn = get_db()
    conn.execute("DELETE FROM shift_codes WHERE code=?", ((code or "").strip().upper(),))
    conn.commit()
    conn.close()


@request_memoize
def seen_shift_codes():
    """Every shift code the uploaded data actually contains, with how
    many people are on it.

    So the configuration page can be a list of the codes this site really
    runs rather than a blank form — nobody should have to go and find
    out which codes exist before they can describe them."""
    conn = get_db()
    counts = {}
    for sql, column in (
            ("SELECT shift_pattern AS code, COUNT(DISTINCT employee_login) AS n FROM xt_hours "
             "WHERE shift_pattern IS NOT NULL AND shift_pattern <> '' GROUP BY shift_pattern", "code"),
            ("SELECT shift_pattern AS code, COUNT(DISTINCT login) AS n FROM ir_dashboard "
             "WHERE shift_pattern IS NOT NULL AND shift_pattern <> '' GROUP BY shift_pattern", "code"),
            ("SELECT shift_code AS code, COUNT(DISTINCT employee_login) AS n FROM floor_clock "
             "WHERE shift_code IS NOT NULL AND shift_code <> '' GROUP BY shift_code", "code")):
        try:
            for row in conn.execute(sql).fetchall():
                code = (row["code"] or "").strip().upper()
                if code:
                    counts[code] = max(counts.get(code, 0), row["n"] or 0)
        except Exception:
            # A table an older deployment has not built yet is not a
            # reason to refuse to show the codes the others know about.
            continue
    conn.close()
    return counts


_SHIFT_INDEX = (None, {})


def _shift_code_index(codes):
    """{code: entry} for a list from get_shift_codes, built once per list.
    It was rebuilt on every call, and a page asks for every code on every
    day of a period: a hundred codes over a quarter is nine thousand dict
    builds of a hundred entries each. The list itself is kept, not its
    id, so a new list at a reused address cannot read an old index. The
    list and its index are swapped in as one tuple: the web workers are
    threaded, and set in two steps another thread could read one list's
    index against another list."""
    global _SHIFT_INDEX
    cached_codes, cached_index = _SHIFT_INDEX
    if cached_codes is codes:
        return cached_index
    index = {c["code"]: c for c in codes}
    _SHIFT_INDEX = (codes, index)
    return index


def shift_code_day(code, day, codes=None):
    """What one code does on one date: whether it is a working day and
    how many paid hours it is.

    Falls back, loudly rather than silently: an unconfigured code is
    reported as unconfigured and costed at the site fallback, so a page
    can say how much of its answer is assumption."""
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day[:10])
        except ValueError:
            return {"working": False, "hours": 0.0, "configured": False, "reason": "bad date"}
    code = (code or "").strip().upper()
    entry = _shift_code_index(codes if codes is not None else get_shift_codes()).get(code)
    weekday = day.weekday()
    if not entry or not entry.get("time_set"):
        working = weekday < SHIFT_FALLBACK_DAYS
        return {"working": working, "hours": SHIFT_FALLBACK_HOURS if working else 0.0,
                "configured": False, "shift": _derive_shift(code),
                "reason": "code not configured" if code else "no code"}
    if not entry.get("active", 1):
        return {"working": False, "hours": 0.0, "configured": True,
                "shift": entry["shift"], "reason": "code retired"}
    pattern = entry.get("sspot") if entry.get("source") == "sspot" else None
    if pattern and pattern["first_day"] <= day.isoformat() <= pattern["last_day"]:
        iso = day.isoformat()
        if iso not in pattern["dates"]:
            return {"working": False, "hours": 0.0, "configured": True, "shift": entry["shift"],
                    "source": "sspot", "reason": "rostered off"}
        hours = pattern["dates"][iso] or entry["time_set"]["hours_by_weekday"].get(weekday) or SHIFT_FALLBACK_HOURS
        return {"working": True, "hours": hours, "configured": True, "shift": entry["shift"],
                "source": "sspot", "reason": None}
    if pattern:
        hours = entry["time_set"]["hours_by_weekday"].get(weekday, 0.0)
        return {"working": hours > 0, "hours": hours, "configured": True, "shift": entry["shift"],
                "source": "sspot_typical", "reason": "beyond the SSPOT calendar: its typical week"
                if hours > 0 else "beyond the SSPOT calendar: off in its typical week"}

    hours = entry["time_set"]["hours_by_weekday"].get(weekday, 0.0)
    rotation = entry.get("rotation")
    if rotation:
        anchor = rotation.get("anchor_monday")
        weeks = len(rotation["weeks"]) or 1
        cycle_week = 0
        if anchor:
            try:
                anchor_day = date.fromisoformat(anchor[:10])
                anchor_monday = anchor_day - timedelta(days=anchor_day.weekday())
                this_monday = day - timedelta(days=weekday)
                cycle_week = ((this_monday - anchor_monday).days // 7) % weeks
            except (ValueError, TypeError):
                cycle_week = 0
        week = rotation["weeks"][cycle_week]
        if not week["worked"][weekday]:
            return {"working": False, "hours": 0.0, "configured": True,
                    "shift": entry["shift"], "cycle_week": cycle_week,
                    "reason": "rostered off"}
        return {"working": hours > 0, "hours": hours, "configured": True,
                "shift": entry["shift"], "cycle_week": cycle_week,
                "start_time": entry["time_set"]["hours_by_weekday"] and
                              next((d["start_time"] for d in entry["time_set"]["days"]
                                    if d["weekday"] == weekday), None),
                "reason": None if hours > 0 else "no times for this weekday"}
    return {"working": hours > 0, "hours": hours, "configured": True,
            "shift": entry["shift"],
            "reason": None if hours > 0 else "no times for this weekday"}


def shift_code_hours_between(code, start, end, codes=None):
    """Paid hours and working days for one code across a date range,
    both ends included."""
    codes = codes if codes is not None else get_shift_codes()
    hours, days, assumed = 0.0, 0, False
    cursor = start
    while cursor <= end:
        day = shift_code_day(code, cursor, codes=codes)
        if not day["configured"]:
            assumed = True
        if day["working"]:
            days += 1
            hours += day["hours"]
        cursor += timedelta(days=1)
    return {"hours": round(hours, 2), "days": days, "assumed": assumed}


def shift_coverage():
    """How much of the workforce is on a code the console understands.

    The number that says how far to trust everything built on top: a
    capacity figure drawn mostly from the fallback is a guess wearing a
    decimal point."""
    seen = seen_shift_codes()
    codes = get_shift_codes()
    configured = {c["code"] for c in codes if c.get("time_set")}
    from_sspot = {c["code"] for c in codes if c.get("source") == "sspot"}
    spans = [(c["sspot"]["first_day"], c["sspot"]["last_day"]) for c in codes if c.get("sspot")]
    with_breaks = any(c["sspot"]["breaks"] for c in codes if c.get("sspot") and c["code"] in seen)
    # SSPOT schedules operations only. RME, IT, HR, facilities and most of
    # management run codes of their own that it never lists, so once a
    # calendar is loaded a code it does not know — and nobody has set by
    # hand — is another function's, not a gap. Counted as gaps, they held
    # the site at 95% and named a page of maintenance codes as "not
    # mapped". Their roles are shown so an operations code that SSPOT
    # really is missing can be spotted, and set by hand.
    other = set(seen) - configured if spans else set()
    roles = shift_code_roles(other) if other else {}
    ops = {code: n for code, n in seen.items() if code not in other}
    total_people = sum(ops.values())
    covered = sum(n for code, n in ops.items() if code in configured)
    titles = Counter()
    for code in other:
        titles.update(roles.get(code) or {})
    return {
        "codes_from_sspot": len(from_sspot & set(seen)), "codes_by_hand": len((configured - from_sspot) & set(seen)),
        "sspot_first": min((a for a, _b in spans), default=None), "sspot_last": max((b for _a, b in spans), default=None),
        "codes_seen": len(ops), "codes_configured": len(configured & set(ops)),
        "codes_unconfigured": sorted(set(ops) - configured),
        "people": total_people, "people_covered": covered,
        "pct": round(100 * covered / total_people, 1) if total_people else None,
        "other_codes": sorted(other), "other_people": sum(seen[c] for c in other),
        "other_roles": roles, "other_titles": titles.most_common(5), "sspot_breaks": with_breaks,
    }


@request_memoize
def shift_code_roles(codes):
    """{code: {job title: people}} from the roster, active people only."""
    wanted = {(c or "").strip().upper() for c in codes}
    conn = get_db()
    try:
        rows = conn.execute("SELECT shift_pattern, job_title, status FROM employee_roster "
                            "WHERE shift_pattern IS NOT NULL AND shift_pattern <> ''").fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    roles = defaultdict(Counter)
    for r in rows:
        code = (r["shift_pattern"] or "").strip().upper()
        if code in wanted and (r["status"] or "active").strip().lower() == "active":
            roles[code][(r["job_title"] or "No title").strip()] += 1
    return {code: dict(counter) for code, counter in roles.items()}


# ------------------------------------------------------- the plan ----

def get_process_plans():
    """The performance target per process path: the rate the process is
    planned to run at. {(process, shift): row}, plus {(process, None)}
    for a plan that covers every shift."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM process_plan ORDER BY process, shift").fetchall()
    conn.close()
    return {(r["process"], r["shift"]): dict(r) for r in rows}


def set_process_plan(process, shift, plan_rate, note=None, updated_by=None):
    process = (process or "").strip()
    if not process:
        return
    shift = shift if shift in SHIFTS else ""
    conn = get_db()
    conn.execute(
        """INSERT INTO process_plan (process, shift, plan_rate, note, updated_by, updated_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT (process, shift) DO UPDATE SET
             plan_rate=excluded.plan_rate, note=excluded.note,
             updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (process, shift, _as_number(plan_rate), (note or "").strip() or None, updated_by, _now()))
    conn.commit()
    conn.close()


def plan_rate_for(process, shift, plans=None):
    """The planned rate for a path: its own, else the process-wide one,
    else nothing — and nothing means the page says "no plan" rather
    than inventing one."""
    plans = plans if plans is not None else get_process_plans()
    for key in ((process, shift), (process, ""), (process, None)):
        row = plans.get(key)
        if row and row.get("plan_rate"):
            return row["plan_rate"]
    return None

# ====================================================================
# Cross-Training Insights
#
# Three things the rest of the cross-training pages cannot answer,
# because each needs history and the live tables keep none:
#
#   * what the targets used to be, who changed them and why. The
#     standards and internal targets are edited in place, so before
#     this the only record of a change was that the number was
#     different;
#   * how the trained population moved. xt_hours is a full-replace
#     census — every upload deletes the last one — so a rollup of each
#     upload is kept here, small enough to keep for years;
#   * how much work each process actually did, which lives in no export
#     this console has ever been given, so it gets a table and an
#     importer of its own and the page says plainly when it is empty.
#
# The recommendation engine on top of these lives in application.py;
# everything here is storage and arithmetic over stored rows.
# ====================================================================

XT_PERIODS = {"week": "Week", "month": "Month", "quarter": "Quarter"}


def period_key(day, period):
    """The bucket one date falls in: '2026-W47', '2026-11' or '2026-Q4'.

    Weeks are ISO weeks, so a week belongs to whichever year holds its
    Thursday — which is why the year here comes from isocalendar() and
    not from the date itself."""
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day[:10])
        except ValueError:
            return None
    if not day:
        return None
    if period == "week":
        iso = day.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    if period == "month":
        return f"{day.year}-{day.month:02d}"
    if period == "quarter":
        return f"{day.year}-Q{(day.month - 1) // 3 + 1}"
    return None


def period_label(key):
    """A bucket key as a person would say it."""
    if not key:
        return "Undated"
    if "-W" in key:
        year, week = key.split("-W")
        start = date.fromisocalendar(int(year), int(week), 1)
        return f"w/c {start.strftime('%d %b %Y')}"
    if "-Q" in key:
        return key.replace("-", " ")
    try:
        year, month = key.split("-")
        return date(int(year), int(month), 1).strftime("%B %Y")
    except ValueError:
        return key


def period_start(key):
    """The first day of a bucket, for sorting and for date arithmetic."""
    if not key:
        return None
    try:
        if "-W" in key:
            year, week = key.split("-W")
            return date.fromisocalendar(int(year), int(week), 1)
        if "-Q" in key:
            year, quarter = key.split("-Q")
            return date(int(year), (int(quarter) - 1) * 3 + 1, 1)
        year, month = key.split("-")
        return date(int(year), int(month), 1)
    except (ValueError, TypeError):
        return None


def recent_periods(period, count, today=None):
    """The last `count` buckets ending with the one we are in, oldest
    first. Built by walking back from today rather than from whatever
    the data happens to contain, so a period with nothing in it shows as
    a period with nothing in it."""
    today = today or date.today()
    keys = []
    cursor = today
    while len(keys) < count:
        key = period_key(cursor, period)
        if key and key not in keys:
            keys.append(key)
        start = period_start(key)
        if not start:
            break
        cursor = start - timedelta(days=1)
    return list(reversed(keys))


# -------------------------------------------------- target changes ----

# Which fields are worth a line in the log, and what to call them. A
# target moving is the point of the log; a label being corrected is
# noise next to it but still belongs in the record, so both are kept and
# the page separates them.
XT_CHANGE_FIELDS = {
    "target": "Target process",
    "pct_early": "Early %",
    "pct_late": "Late %",
    "pct_night": "Night %",
    "target_early": "Early target",
    "target_late": "Late target",
    "target_night": "Night target",
    "label": "Name",
    "source": "Source departments",
    "group": "Group",
    "source_dept": "Source department",
    "target_process": "Target process",
    "created": "Created",
    "removed": "Removed",
}
XT_NUMERIC_CHANGE_FIELDS = {"pct_early", "pct_late", "pct_night",
                            "target_early", "target_late", "target_night"}


def _as_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def record_xt_target_changes(entries, changed_by=None, note=None, batch=None):
    """Write one save's worth of target changes to the log.

    `entries` are dicts of {kind, scenario, target_id, target_key,
    label, field, old_value, new_value}. Entries whose value did not
    actually move are dropped here rather than at every call site, so a
    Save-all button that rewrites forty unchanged rows logs nothing.

    One note covers one save, because that is how a person writes one:
    they change three targets for one reason. The note is stored against
    every row of the batch so a row can be read on its own, and the
    batch id groups them back together on the page."""
    batch = batch or uuid.uuid4().hex[:12]
    now = _now()
    note = (note or "").strip() or None
    written = []
    for entry in entries or []:
        old_value = entry.get("old_value")
        new_value = entry.get("new_value")
        old_text = "" if old_value is None else str(old_value)
        new_text = "" if new_value is None else str(new_value)
        field = entry.get("field")
        if field not in ("created", "removed") and old_text == new_text:
            continue
        old_number, new_number = _as_number(old_value), _as_number(new_value)
        delta = (new_number - old_number) if (old_number is not None and new_number is not None) else None
        written.append((now, changed_by, batch, entry.get("kind") or "standard",
                        entry.get("scenario"), entry.get("target_id"),
                        entry.get("target_key"), entry.get("label"),
                        field, old_text or None, new_text or None, delta, note))
    if not written:
        return {"stored": 0, "batch": batch}
    conn = get_db()
    cur = conn.cursor()
    for row in written:
        cur.execute(
            """INSERT INTO xt_target_changes
               (changed_at, changed_by, batch, kind, scenario, target_id, target_key,
                label, field, old_value, new_value, delta, note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", row)
    conn.commit()
    conn.close()
    return {"stored": len(written), "batch": batch}


def set_xt_change_note(batch, note, changed_by=None):
    """Attach or correct the reason on an already-saved batch.

    Because the note is the part people forget in the moment and want
    back when the quarter is reviewed, and a log you cannot annotate
    afterwards is a log nobody annotates."""
    conn = get_db()
    conn.execute("UPDATE xt_target_changes SET note=? WHERE batch=?",
                 ((note or "").strip() or None, batch))
    conn.commit()
    conn.close()


def get_xt_target_changes(since=None, limit=2000):
    """The target change log, newest first."""
    conn = get_db()
    if since:
        rows = conn.execute(
            "SELECT * FROM xt_target_changes WHERE changed_at >= ? "
            "ORDER BY changed_at DESC, id DESC LIMIT ?", (since, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM xt_target_changes ORDER BY changed_at DESC, id DESC LIMIT ?",
            (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ------------------------------------------- the trained population ----

def record_xt_rollup(conn, filename=None, taken_by=None):
    """Keep a compact census of the cross-training table as it stands.

    Called at the end of every xt_hours import, because that import
    deletes everything that came before it: without this there is no way
    to answer "did we gain or lose trained people this month", which is
    the first question anyone asks of a training programme.

    Counts, not people. One upload is at most a few hundred rows here
    where the source is tens of thousands, so years of them cost less
    than one census and the question this answers — how many, where,
    trained and current — is a counting question."""
    cur = conn.cursor()
    if filename == FCLM_HOURS_FILENAME:
        # Rebuilt from FCLM after every sync, which during a backfill is
        # every few minutes: one census a day — the day's latest — is the
        # movement Insights measures, and dozens would bury it.
        today = _now()[:10]
        old = [r["id"] for r in conn.execute(
            "SELECT id FROM xt_rollup_snapshots WHERE filename = ? AND taken_at >= ?",
            (filename, today)).fetchall()]
        for snapshot in old:
            conn.execute("DELETE FROM xt_rollup_counts WHERE snapshot_id = ?", (snapshot,))
            conn.execute("DELETE FROM xt_rollup_snapshots WHERE id = ?", (snapshot,))
    cur.execute(
        "INSERT INTO xt_rollup_snapshots (taken_at, filename, row_count, taken_by) "
        "VALUES (?,?,?,?)",
        (_now(), filename, 0, taken_by))
    snapshot_id = cur.lastrowid
    rows = conn.execute(
        "SELECT fclm_mapped AS department, merged_function AS process, shift, "
        "       trained_status, proficiency_status, COUNT(*) AS n "
        "FROM xt_hours "
        "GROUP BY fclm_mapped, merged_function, shift, trained_status, proficiency_status"
    ).fetchall()
    total = 0
    for r in rows:
        total += r["n"]
        cur.execute(
            "INSERT INTO xt_rollup_counts (snapshot_id, department, process, shift, "
            "trained_status, proficiency_status, n) VALUES (?,?,?,?,?,?,?)",
            (snapshot_id, r["department"], r["process"], r["shift"],
             r["trained_status"], r["proficiency_status"], r["n"]))
    cur.execute("UPDATE xt_rollup_snapshots SET row_count=? WHERE id=?", (total, snapshot_id))
    return snapshot_id


def get_xt_rollup_snapshots(since=None):
    """Every stored census, oldest first, with its counts attached."""
    conn = get_db()
    if since:
        snaps = conn.execute(
            "SELECT * FROM xt_rollup_snapshots WHERE taken_at >= ? ORDER BY taken_at",
            (since,)).fetchall()
    else:
        snaps = conn.execute(
            "SELECT * FROM xt_rollup_snapshots ORDER BY taken_at").fetchall()
    snaps = [dict(s) for s in snaps]
    if not snaps:
        conn.close()
        return []
    ids = [s["id"] for s in snaps]
    counts = conn.execute(
        f"SELECT * FROM xt_rollup_counts WHERE snapshot_id IN ({','.join('?' * len(ids))})",
        ids).fetchall()
    conn.close()
    by_snapshot = {}
    for c in counts:
        by_snapshot.setdefault(c["snapshot_id"], []).append(dict(c))
    for snap in snaps:
        snap["counts"] = by_snapshot.get(snap["id"], [])
    return snaps


# ----------------------------------------------- volume per process ----

# What the importer reads. Spelled out because no export the console has
# been given carries this yet — the shape is this app's, so it has to be
# stated somewhere a person can read it, and the Insights tab prints
# exactly these names.
PROCESS_VOLUME_COLUMNS = [
    ("date", "The day the work was done — YYYY-MM-DD, or anything Excel writes as a date."),
    ("shift", "early / late / night, or the D / L / N shift-code prefix this site already uses."),
    ("process", "The process name as the cross-training data spells it, e.g. Pick or Stow Each Nike."),
    ("units", "Units processed — whatever this site counts that process in."),
    ("hours", "Paid hours worked on that process that day. Optional, but the recommendations need it."),
    ("plan_rate", "The rate that day was planned to run at, in units an hour. Optional — a plan "
                  "set per process on the Cross Learning Model tab is used where the file has none."),
    ("plan_hours", "The hours that volume was planned to take. Optional; it is derived from the "
                   "planned rate when absent."),
    ("fc", "Optional, for a multi-site file."),
]


def _volume_shift(value):
    """The three shift names, from any of the spellings this site uses."""
    text = (value or "").strip().lower()
    if not text:
        return None
    if text in SHIFTS:
        return text
    first = text[0].upper()
    return {"D": "early", "L": "late", "N": "night",
            "E": "early", "S": "late"}.get(first)


def _volume_date(value):
    """A date from the handful of shapes a spreadsheet exports."""
    text = (value or "").strip()
    if not text:
        return None
    text = text.replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%m-%d-%Y", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(text[:len(fmt) + 4].strip(), fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def ingest_process_volume_csv(file_bytes, filename, uploaded_by=None):
    """Load processed volume per process, per shift, per day.

    Not a full replace, unlike the other imports here: this is a
    history, and a file covering last week must not delete the week
    before it. A row for a day and process already loaded replaces that
    row, so re-uploading a corrected file does the right thing."""
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    loaded, skipped = 0, 0
    for raw in reader:
        row = _ci_row(raw)
        work_date = _volume_date(row.get("date") or row.get("work_date") or row.get("day"))
        shift = _volume_shift(row.get("shift"))
        process = _clean(row.get("process") or row.get("merged function") or row.get("function"))
        if not work_date or not shift or not process:
            skipped += 1
            continue
        units = _as_number(row.get("units") or row.get("volume") or row.get("quantity"))
        hours = _as_number(row.get("hours") or row.get("paid hours") or row.get("paid_hours"))
        plan_rate = _as_number(row.get("plan_rate") or row.get("plan rate")
                               or row.get("planned rate") or row.get("target rate"))
        plan_hours = _as_number(row.get("plan_hours") or row.get("plan hours")
                                or row.get("planned hours"))
        plan_units = _as_number(row.get("plan_units") or row.get("plan units")
                                or row.get("planned units") or row.get("planned volume"))
        department = _clean(row.get("department") or row.get("home department")
                            or row.get("fclm mapped"))
        # Either side of the plan implies the other: a planned rate over
        # the volume is the planned hours, and vice versa. Storing both
        # means the page never has to re-derive it and get it subtly
        # different from the file.
        if plan_rate and not plan_hours and units:
            plan_hours = round(units / plan_rate, 2)
        if plan_hours and not plan_rate and units:
            plan_rate = round(units / plan_hours, 2)
        # Never NULL: the unique key below includes fc, and in SQL one
        # NULL does not equal another, so a file without an fc column
        # would insert a fresh duplicate on every re-upload instead of
        # replacing the day it covers.
        fc = _clean(row.get("fc")) or get_current_site()
        cur.execute(
            """INSERT INTO process_volume (fc, work_date, shift, process, units, hours,
                                           plan_rate, plan_hours, plan_units, department,
                                           source, uploaded_by, uploaded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT (fc, work_date, shift, process) DO UPDATE SET
                 units=excluded.units, hours=excluded.hours,
                 plan_rate=excluded.plan_rate, plan_hours=excluded.plan_hours,
                 plan_units=excluded.plan_units, department=excluded.department,
                 source=excluded.source,
                 uploaded_by=excluded.uploaded_by, uploaded_at=excluded.uploaded_at""",
            (fc, work_date, shift, process, units, hours, plan_rate, plan_hours,
             plan_units, department, filename, uploaded_by, now))
        loaded += 1
    cur.execute(
        "INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
        (filename, "process_volume", now, loaded))
    conn.commit()
    conn.close()
    return {"loaded": loaded, "skipped": skipped}


def get_process_volume(since=None):
    """Volume rows, oldest first."""
    conn = get_db()
    if since:
        rows = conn.execute(
            "SELECT * FROM process_volume WHERE work_date >= ? ORDER BY work_date", (since,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM process_volume ORDER BY work_date").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def process_volume_coverage():
    """What the volume table holds, for a page that has to say whether
    it can answer the question being asked of it."""
    conn = get_db()
    row = conn.execute(
        "SELECT COUNT(*) AS rows, MIN(work_date) AS first_day, MAX(work_date) AS last_day, "
        "COUNT(DISTINCT process) AS processes, "
        "SUM(CASE WHEN hours IS NULL THEN 1 ELSE 0 END) AS without_hours, "
        "SUM(CASE WHEN plan_rate IS NULL THEN 1 ELSE 0 END) AS without_plan "
        "FROM process_volume").fetchone()
    conn.close()
    return dict(row) if row else {"rows": 0}


# ------------------------------------------------ what training costs ----

# Defaults, not facts: a site sets its own on the Definitions tab. They
# are here so the cost side of a recommendation says something from the
# first day rather than nothing until somebody fills a form in.
# Forty hours: SCN2's real figure for taking someone from untrained to
# Proficient on a process, the cost the user asked every standard to carry.
XT_DEFAULT_TRAIN_HOURS = 40.0
XT_DEFAULT_HOURLY_COST = 20.0
XT_DEFAULT_SHIFT_HOURS = 9.5
# Trained people are not all available at once: holidays, absence, the
# other process they are also trained on. The pool has to be bigger than
# the heads needed on shift, and this is by how much.
XT_DEFAULT_COVER_FACTOR = 1.3


def get_xt_training_costs():
    """Per-process training hours, by process name."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM xt_training_costs ORDER BY process").fetchall()
    conn.close()
    return {r["process"]: dict(r) for r in rows}


def set_xt_training_cost(process, train_hours, note=None, updated_by=None):
    process = (process or "").strip()
    if not process:
        return
    conn = get_db()
    conn.execute(
        """INSERT INTO xt_training_costs (process, train_hours, note, updated_by, updated_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT (process) DO UPDATE SET
             train_hours=excluded.train_hours, note=excluded.note,
             updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (process, _as_number(train_hours), (note or "").strip() or None, updated_by, _now()))
    conn.commit()
    conn.close()


def get_xt_cost_model():
    """The numbers the recommendations are priced with."""
    def setting(key, fallback):
        value = _as_number(get_app_setting(key))
        return value if value and value > 0 else fallback

    return {
        "hourly_cost": setting("xt_training_hourly_cost", XT_DEFAULT_HOURLY_COST),
        "shift_hours": setting("xt_shift_hours", XT_DEFAULT_SHIFT_HOURS),
        "cover_factor": setting("xt_cover_factor", XT_DEFAULT_COVER_FACTOR),
        "default_train_hours": setting("xt_default_train_hours", XT_DEFAULT_TRAIN_HOURS),
        "per_process": get_xt_training_costs(),
    }

@request_memoize
def xt_process_home_departments():
    """Each process's 'home' department: whichever fclm_mapped is most
    common among the people who do it.

    There is no authoritative process-to-department table in this app,
    so this is derived from the data rather than guessed. Shared by the
    Retention tab and the Cross Learning Model, which both need to tell
    "this is their own department" from "they were cross-trained in"."""
    conn = get_db()
    rows = conn.execute(
        "SELECT fclm_mapped, merged_function, COUNT(*) AS n FROM xt_hours "
        "WHERE fclm_mapped IS NOT NULL AND merged_function IS NOT NULL "
        "GROUP BY fclm_mapped, merged_function").fetchall()
    conn.close()
    counts = {}
    for r in rows:
        counts.setdefault(r["merged_function"], {})[r["fclm_mapped"]] = r["n"]
    return {process: max(by_dept, key=by_dept.get) for process, by_dept in counts.items()}


def get_xt_retention_report():
    """The Retention tab's data: for every shift, every process's
    empirically-determined 'home' department (whichever fclm_mapped is
    most common among everyone who does that process — there's no
    single authoritative process-to-department table in this app, so
    this is derived from the data itself rather than guessed), and
    within each department, every non-Lapsed associate with a
    projected expiry, split into Home (their own fclm_mapped matches
    that department) vs XT/cross-trained (it doesn't). Each record
    carries its own days-until-expiry so the page can recompute counts
    entirely client-side as the day-window input changes.
    Returns {shift: {department: {"home": [...], "xt": [...]}}}."""
    conn = get_db()
    threshold_days = get_xt_proficiency_expiry_days()

    all_rows = conn.execute(
        "SELECT employee_login, full_name, fclm_mapped, merged_function, proficiency_status, shift, last_date_on_process "
        "FROM xt_hours WHERE proficiency_status IS NOT NULL AND fclm_mapped IS NOT NULL AND merged_function IS NOT NULL"
    ).fetchall()

    process_dept_counts = {}
    for r in all_rows:
        process_dept_counts.setdefault(r["merged_function"], {}).setdefault(r["fclm_mapped"], 0)
        process_dept_counts[r["merged_function"]][r["fclm_mapped"]] += 1
    process_home = {p: max(counts, key=counts.get) for p, counts in process_dept_counts.items()}

    grid = {s: {} for s in SHIFTS}
    for r in all_rows:
        shift = r["shift"]
        if shift not in grid:
            continue
        expiry_date, days_until = compute_xt_expiry(r["last_date_on_process"], r["proficiency_status"], threshold_days)
        if days_until is None:
            continue
        home_dept = process_home.get(r["merged_function"])
        if not home_dept:
            continue
        bucket = "home" if r["fclm_mapped"] == home_dept else "xt"
        dept_entry = grid[shift].setdefault(home_dept, {"home": [], "xt": []})
        dept_entry[bucket].append({
            "login": r["employee_login"], "name": r["full_name"] or r["employee_login"],
            "process": r["merged_function"], "days_until": days_until,
        })
    conn.close()
    return grid


def get_xt_home_departments():
    """Every distinct home department (fclm_mapped) seen in the
    hours-on-function data — for the department picker on the Associate
    Directory."""
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT fclm_mapped FROM xt_hours WHERE fclm_mapped IS NOT NULL ORDER BY fclm_mapped"
    ).fetchall()
    conn.close()
    return [r["fclm_mapped"] for r in rows]


def get_xt_processes():
    """Every distinct process (merged_function) seen in the
    hours-on-function data — for the source/target pickers on the
    Cross-Training Definitions 'add a new path' form."""
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT merged_function FROM xt_hours WHERE merged_function IS NOT NULL ORDER BY merged_function"
    ).fetchall()
    conn.close()
    return [r["merged_function"] for r in rows]


def get_xt_employees_by_department(department, limit=200):
    """Every employee whose home department (fclm_mapped) matches, each
    carrying their full function profile — the department-wide lookup on
    the Associate Directory."""
    department = (department or "").strip()
    if not department:
        return []
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT employee_login FROM xt_hours WHERE fclm_mapped=? ORDER BY employee_login LIMIT ?",
        (department, limit),
    ).fetchall()
    conn.close()
    logins = [r["employee_login"] for r in rows]
    return _xt_employee_profiles(logins)


def get_items(section=None, am_login=None, fc=None, employee_login=None):
    # Empty list means "scoped to nobody" (e.g. a trainer with no AMs
    # assigned yet) — short-circuit rather than emitting invalid SQL
    # ("IN ()") or, worse, silently matching everything.
    if isinstance(section, (list, tuple)) and len(section) == 0:
        return []
    if isinstance(am_login, (list, tuple)) and len(am_login) == 0:
        return []
    if isinstance(employee_login, (list, tuple)) and len(employee_login) == 0:
        return []

    rows = _items_if_worthwhile(section)
    if rows is not None:
        return _items_from_rows(rows, am_login, employee_login, fc)

    conn = get_db()
    q = "SELECT * FROM tracked_items WHERE 1=1"
    params = []
    if section:
        if isinstance(section, (list, tuple)):
            q += f" AND section IN ({','.join('?' * len(section))})"
            params.extend(section)
        else:
            q += " AND section = ?"
            params.append(section)
    if am_login:
        if isinstance(am_login, (list, tuple)):
            q += f" AND am_login IN ({','.join('?' * len(am_login))})"
            params.extend(am_login)
        else:
            q += " AND am_login = ?"
            params.append(am_login)
    if employee_login:
        if isinstance(employee_login, (list, tuple)):
            q += f" AND employee_login IN ({','.join('?' * len(employee_login))})"
            params.extend(employee_login)
        else:
            q += " AND employee_login = ?"
            params.append(employee_login)
    if fc:
        q += " AND fc = ?"
        params.append(fc)
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _items_if_worthwhile(section):
    """Every tracked item in these sections, read once.

    The Safety ranking asks for one section's items once per manager,
    and those scopes overlap — an OM's rows are also their AMs' rows —
    so forty-four queries move more of the table than reading the
    section whole does, and pay forty-four round trips for it.

    Keyed on the sections asked for rather than loading the table,
    because a page wanting one section should not drag in nine others.
    Only when a section is given: an unfiltered get_items is rare and
    is the one case where reading everything would be a real cost."""
    if not section:
        return None
    sections = tuple(sorted(section)) if isinstance(section, (list, tuple)) else (section,)

    def load():
        conn = get_db()
        rows = conn.execute(
            f"SELECT * FROM tracked_items WHERE section IN ({','.join('?' * len(sections))})",
            list(sections)).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    return bulk_read_after(("items", sections), load)


def _items_from_rows(rows, am_login, employee_login, fc):
    """get_items()'s answer from already-read rows. Every filter is
    applied exactly as the SQL applies it, and every row handed back is
    a fresh dict — callers annotate what they are given, and these rows
    are shared for the rest of the request."""
    if am_login:
        wanted_ams = (set(am_login) if isinstance(am_login, (list, tuple)) else {am_login})
    else:
        wanted_ams = None
    if employee_login:
        wanted_emps = (set(employee_login) if isinstance(employee_login, (list, tuple))
                       else {employee_login})
    else:
        wanted_emps = None
    out = []
    for row in rows:
        if wanted_ams is not None and row["am_login"] not in wanted_ams:
            continue
        if wanted_emps is not None and row["employee_login"] not in wanted_emps:
            continue
        if fc and row["fc"] != fc:
            continue
        out.append(dict(row))
    return out


# Sections that represent an individual's own training/compliance record
# (as opposed to staffing/coverage metrics about their team) — what "My
# Trainings" on the AM Overview pulls from, matched on employee_login
# rather than am_login.
PERSONAL_TRAINING_SECTIONS = ["compliance_safety", "planning_compliance", "planning_de_tech", "planning_indirect_roles", "planning_bts"]


def get_my_trainings(employee_login, fc=None):
    """Every training/compliance record belonging to this person themselves
    (an AM or Team Lead's own requirements) — not their team's data."""
    items = get_items(section=PERSONAL_TRAINING_SECTIONS, employee_login=employee_login, fc=fc)
    today = date.today()
    for it in items:
        it["days_to_due"] = None
        if it.get("due_date"):
            try:
                d = datetime.strptime(it["due_date"][:10], "%Y-%m-%d").date()
                it["days_to_due"] = (d - today).days
            except ValueError:
                pass
    # Most urgent first: overdue/soonest due dates, then no-due-date items last.
    items.sort(key=lambda r: (r["days_to_due"] if r["days_to_due"] is not None else 999999))
    return items


def status_bucket(status):
    if status in STATUS_OK:
        return "ok"
    if status in STATUS_RISK:
        return "risk"
    return "gap"


def scorecard(section_list, am_login=None, fc=None):
    """Roll counts of ok/risk/gap up for a set of sections.

    Counts in SQL rather than pulling the rows back and counting them in
    Python: only `status` is ever looked at here, so a grouped count
    returns a handful of rows where SELECT * returned one per tracked
    item. That matters because this is the single hottest query in the
    app — every scorecard tile is one call, and a ranking page makes one
    per manager per metric, so the old version shipped tens of thousands
    of full rows across the wire to render one page.

    Served by idx_ti_am_section (am_login, section), which exists
    because this filters on both together — the separate
    single-column indexes can each serve only one half, leaving the
    other as a filter over everything that matched.
    """
    # Same "scoped to nobody" short-circuits as get_items — an empty
    # scope list must mean no rows, never "IN ()" and never everything.
    if isinstance(section_list, (list, tuple)) and len(section_list) == 0:
        return {"ok": 0, "risk": 0, "gap": 0, "total": 0, "pct_ok": None}
    if isinstance(am_login, (list, tuple)) and len(am_login) == 0:
        return {"ok": 0, "risk": 0, "gap": 0, "total": 0, "pct_ok": None}

    q = "SELECT status, COUNT(*) AS n FROM tracked_items WHERE 1=1"
    params = []
    if section_list:
        if isinstance(section_list, (list, tuple)):
            q += f" AND section IN ({','.join('?' * len(section_list))})"
            params.extend(section_list)
        else:
            q += " AND section = ?"
            params.append(section_list)
    if am_login:
        if isinstance(am_login, (list, tuple)):
            q += f" AND am_login IN ({','.join('?' * len(am_login))})"
            params.extend(am_login)
        else:
            q += " AND am_login = ?"
            params.append(am_login)
    if fc:
        q += " AND fc = ?"
        params.append(fc)
    q += " GROUP BY status"

    counts = _scorecard_counts_if_worthwhile()
    if counts is not None:
        return _scorecard_from_counts(counts, section_list, am_login, fc)

    conn = get_db()
    rows = conn.execute(q, params).fetchall()
    conn.close()

    out = {"ok": 0, "risk": 0, "gap": 0, "total": 0}
    for r in rows:
        n = r["n"]
        out[status_bucket(r["status"])] += n
        out["total"] += n
    out["pct_ok"] = round(100 * out["ok"] / out["total"], 1) if out["total"] else None
    return out


# How many times a request has to ask the same narrow question before
# reading the whole table once becomes the cheaper way to answer it.
#
# One call is one indexed lookup and is hard to beat. A ranking page
# makes two hundred, and on RDS each of those is a network round trip,
# so two hundred lookups cost far more than one scan that answers all of
# them at once. Neither number is right for the other page, so the first
# few calls take the targeted query and anything past this switches over
# for the rest of the request. A page that asks twice never pays for the
# scan; a page that asks two hundred times pays for it once.
BULK_READ_AFTER = 8


def bulk_read_after(name, loader, threshold=None):
    """The whole-table read for `name`, once this request has asked
    often enough to earn it; None while the targeted query is still the
    better buy.

    Both the call count and the loaded rows live in the request memo, so
    a write through a request-scoped connection drops them along with
    everything else and the next call reads fresh rows (see
    _invalidate_request_memo). Outside a request scope there is no
    counting and no bulk read at all, so a script keeps the exact
    behaviour it had."""
    scope = _scope()
    if scope is None:
        return None
    # Read at call time, not bound at import, so a test can force either
    # path and an operator can turn the switch off entirely.
    if threshold is None:
        threshold = BULK_READ_AFTER
    memo = scope["memo"]
    rows_key = ("__bulk_rows__", name)
    cached = memo.get(rows_key)
    if cached is not None:
        return cached
    calls_key = ("__bulk_calls__", name)
    calls = memo.get(calls_key, 0) + 1
    memo[calls_key] = calls
    if calls <= threshold:
        return None
    loaded = loader()
    memo[rows_key] = loaded
    return loaded


def _scorecard_counts_if_worthwhile():
    def load():
        conn = get_db()
        rows = conn.execute(
            "SELECT fc, am_login, section, status, COUNT(*) AS n FROM tracked_items "
            "GROUP BY fc, am_login, section, status").fetchall()
        conn.close()
        return [(r["fc"], r["am_login"], r["section"], r["status"], r["n"]) for r in rows]

    return bulk_read_after("scorecard", load)


def _scorecard_from_counts(counts, section_list, am_login, fc):
    """scorecard()'s answer, from the grouped counts rather than a query.

    Every filter is applied exactly as the SQL applies it — sections and
    am_logins compared as given, case and all, and a falsy filter
    meaning "no filter" rather than "nothing" — because this and the
    query above have to agree on every page, not merely on average."""
    if section_list:
        wanted_sections = (set(section_list) if isinstance(section_list, (list, tuple))
                           else {section_list})
    else:
        wanted_sections = None
    if am_login:
        wanted_ams = (set(am_login) if isinstance(am_login, (list, tuple))
                      else {am_login})
    else:
        wanted_ams = None

    out = {"ok": 0, "risk": 0, "gap": 0, "total": 0}
    for row_fc, row_am, section, status, n in counts:
        if wanted_sections is not None and section not in wanted_sections:
            continue
        if wanted_ams is not None and row_am not in wanted_ams:
            continue
        if fc and row_fc != fc:
            continue
        out[status_bucket(status)] += n
        out["total"] += n
    out["pct_ok"] = round(100 * out["ok"] / out["total"], 1) if out["total"] else None
    return out


def all_ams():
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT am_login FROM tracked_items WHERE am_login IS NOT NULL ORDER BY am_login"
    ).fetchall()
    conn.close()
    return [r["am_login"] for r in rows]


def all_fcs():
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT fc FROM tracked_items WHERE fc IS NOT NULL ORDER BY fc"
    ).fetchall()
    conn.close()
    return [r["fc"] for r in rows]


def data_freshness():
    conn = get_db()
    row = conn.execute("SELECT MAX(uploaded_at) as ts, SUM(row_count) as n FROM uploads").fetchone()
    conn.close()
    return dict(row) if row else {"ts": None, "n": 0}


DATA_STALE_AFTER_DAYS = 8


def get_upload_status_by_section(sections):
    """For each of the given sections: last upload time, total rows last
    imported, and whether it's stale (no upload in DATA_STALE_AFTER_DAYS)
    — OLR needs a fresh weekly snapshot to track WoW accurately, so a
    section that's gone quiet needs to be visibly flagged, not just
    silently missing."""
    conn = get_db()
    out = []
    now = datetime.utcnow()
    for key in sections:
        last_upload = conn.execute(
            "SELECT filename, uploaded_at, row_count FROM uploads WHERE section=? ORDER BY uploaded_at DESC LIMIT 1",
            (key,),
        ).fetchone()
        ts = last_upload["uploaded_at"] if last_upload else None
        stale = True
        days_ago = None
        if ts:
            try:
                uploaded_dt = datetime.fromisoformat(ts)
                days_ago = (now - uploaded_dt).days
                stale = days_ago > DATA_STALE_AFTER_DAYS
            except ValueError:
                pass
        out.append({
            "section": key, "label": SECTIONS.get(key, key),
            "last_uploaded_at": ts, "last_filename": last_upload["filename"] if last_upload else None,
            "last_row_count": last_upload["row_count"] if last_upload else None,
            "days_ago": days_ago, "stale": stale,
        })
    conn.close()
    return out


def reset_section(section):
    conn = get_db()
    _release_items(conn.cursor(), "section = ?", [section])
    conn.execute("DELETE FROM tracked_items WHERE section = ?", (section,))
    conn.commit()
    conn.close()


# ------------------------------------------------------------ escalations --

def add_escalation(category, fc, description, severity, raised_by):
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO escalations (category, fc, description, severity, status, raised_by, created_at)
           VALUES (?,?,?,?, 'Open', ?, ?)""",
        (category, fc, description, severity, raised_by, _now()),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def resolve_escalation(escalation_id):
    conn = get_db()
    conn.execute(
        "UPDATE escalations SET status='Resolved', resolved_at=? WHERE id=?",
        (_now(), escalation_id),
    )
    conn.commit()
    conn.close()


def get_escalations(status=None):
    conn = get_db()
    if status:
        rows = conn.execute(
            "SELECT * FROM escalations WHERE status=? ORDER BY created_at DESC", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM escalations ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_escalation(escalation_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM escalations WHERE id=?", (escalation_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# ------------------------------------------------- record escalations -----
# Phase 1: the record's own AM. Phase 2: that AM's direct manager
# (user_roles.reports_to). Phase 3: automatically walks the rest of the
# chain looking for whoever holds the senior-ops position — matched by
# role ('som') OR a fuzzy match against their free-text job title, since
# real titles vary ("Sr Ops Manager", "Snr Operations", "Senior
# Operations Manager", with or without an "Interim"/"Acting" prefix). If
# nothing in the chain reads as senior ops, it looks for a General
# Manager / Site Lead title instead. If neither title turns up anywhere
# (the org chart isn't filled in that far), it falls back to a
# broadcast to everyone holding the SOM role, so an escalation never
# just vanishes into a dead end.
ESCALATION_MAX_PHASE = 3

# The general "Log Escalation" ticket system (Trainer Overview) — distinct
# from the record_escalations auto-phase-routing above: here a trainer
# manually picks the category(ies), optionally attaches specific records,
# and assigns a specific manager, rather than the system auto-walking the
# reports_to chain. section is None for 'Other', which takes a free-text
# description instead of a record picker.
ESCALATION_TICKET_CATEGORIES = [
    ("safety_compliance", "Safety Compliance", "compliance_safety"),
    ("indirect_roles", "Indirect Roles", "planning_indirect_roles"),
    ("bts", "BTS", "planning_bts"),
    ("cross_training", "Cross Training", "staffing_xt"),
    ("instructor_mgmt", "Instructor Management", "staffing_instructor"),
    ("de_tech", "DE Tech", "planning_de_tech"),
    ("other", "Other", None),
]
ESCALATION_TICKET_CATEGORY_MAP = {key: (label, section) for key, label, section in ESCALATION_TICKET_CATEGORIES}

_SENIOR_OPS_SENIORITY_RE = re.compile(r"\b(sr|snr|senior)\b")
_SENIOR_OPS_OPS_RE = re.compile(r"\b(ops|operations|operation)\b")
_INTERIM_PREFIX_RE = re.compile(r"\b(interim|acting)\b")


def _normalize_title(title):
    t = (title or "").lower()
    t = _INTERIM_PREFIX_RE.sub(" ", t)
    t = re.sub(r"[^a-z ]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _is_senior_ops_title(title):
    t = _normalize_title(title)
    return bool(t) and bool(_SENIOR_OPS_SENIORITY_RE.search(t)) and bool(_SENIOR_OPS_OPS_RE.search(t))


def _is_gm_or_site_lead_title(title):
    t = _normalize_title(title)
    return bool(t) and ("general manager" in t or "site lead" in t or "site leader" in t)


def get_manager_of(login):
    if not login:
        return None
    conn = get_db()
    row = conn.execute("SELECT reports_to FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    return row["reports_to"] if row and row["reports_to"] else None


def _find_by_title(start_login, matcher):
    """Walks the reports_to chain starting at start_login (inclusive),
    returning the first login whose role/title satisfies matcher(role,
    title), or None if the chain ends (or cycles) without a match."""
    conn = get_db()
    cur = start_login
    seen = set()
    result = None
    for _ in range(15):  # safety cap against a cyclical reports_to chain
        if not cur or cur in seen:
            break
        seen.add(cur)
        row = conn.execute("SELECT role, title, reports_to FROM user_roles WHERE login=?", (cur,)).fetchone()
        if row and matcher(row["role"], row["title"]):
            result = cur
            break
        cur = row["reports_to"] if row and row["reports_to"] else None
    conn.close()
    return result


def find_senior_ops_for_login(login):
    """The automatic senior-ops lookup: walks the chain above (and
    including) login, matching role=='som' or a fuzzy senior-ops title."""
    return _find_by_title(login, lambda role, title: role == "som" or _is_senior_ops_title(title))


def find_gm_or_site_lead_for_login(login):
    """Fallback lookup when no senior-ops title is found — General
    Manager / Site Lead, matched purely on title since there's no
    dedicated role for it."""
    return _find_by_title(login, lambda role, title: _is_gm_or_site_lead_title(title))


# ------------------------------------------- role auto-detection ---------
# Builds role assignments automatically from org_map (populated by every
# CSV import — most usefully Safety Training Compliance, which is the only
# one that captures a Job Title — with employee_login, am_login as their
# supervisor, and role_title). Every login's OWN title is scanned directly
# first (so an Operations Manager or Senior Operations Manager is found
# even if no Area Manager's supervisor chain happens to reach them);
# reports_to is then wired up for anyone whose supervisor was also
# detected. If a detected Area Manager's supervisor has no title data of
# their own at all (common — OMs/SOMs don't always get an individual
# compliance record the way associates and AMs do), they're still assumed
# to be the Operations Manager purely from being on record as that AM's
# supervisor — flagged as unconfirmed via title_confirmed=False, since
# that's a weaker signal than an actual title match.

def _title_has_area_manager(title):
    return "area manager" in (title or "").lower()


def _title_has_operations_manager_non_senior(title):
    t = (title or "").lower()
    has_ops_manager = "operations manager" in t or "ops manager" in t
    return has_ops_manager and not _is_senior_ops_title(title)


def _title_has_trainer(title):
    return "trainer" in (title or "").lower()


def _title_has_team_lead(title):
    t = (title or "").lower()
    # "Operations Lead" is the equivalent shop-floor lead title in the
    # real compliance export (Amazon FC-speak) — "Team Lead" itself
    # doesn't appear as a literal Business Title at all in that data.
    return "team lead" in t or "teamlead" in t or "operations lead" in t or "ops lead" in t


def _title_has_learning_manager(title):
    return "learning manager" in (title or "").lower()


# ------------------------------------------------- Indirect Role engine ---
# Faithful port of the source workbook's GenerateIROverview_v10 macro. Buckets
# are the same 3-way split the VBA uses: 0 = Trained w/ Practice (the goal),
# 1 = Trained, No Practice, 2 = Not Trained (but may show practice/progress).
IR_BUCKET_TRAINED, IR_BUCKET_NO_PRACTICE, IR_BUCKET_GAP = 0, 1, 2


def _ir_matches(val, filt):
    """Exact match against one or more '|'-separated allowed values; a
    blank or '*' filter accepts anything."""
    if not filt or filt == "*":
        return True
    return val in [p.strip() for p in filt.split("|")]


def _ir_has_earned(row):
    """Matches the source workbook's HasEarned exactly: case-insensitive
    'earned' status, OR — if the status field doesn't literally say that
    — a valid-looking earned date counts too (VBA's IsDate check). The
    real export uses lowercase 'earned', which is why this needs to be
    case-insensitive rather than an exact match."""
    status = (row.get("certificate_status") or "").strip().lower()
    if status == "earned":
        return True
    ed = (row.get("certificate_earned_date") or "").strip()
    if not ed:
        return False
    for fmt in ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%d.%m.%Y", "%B %d, %Y"):
        try:
            datetime.strptime(ed, fmt)
            return True
        except ValueError:
            continue
    return bool(re.search(r"\d", ed))  # permissive fallback, mirrors IsDate's leniency


def _ir_matches2(val, filt, mode):
    """Like _ir_matches, but mode can force substring matching ('substr')
    or accept-anything ('any') instead of exact."""
    m = (mode or "").strip().lower()
    if m == "any" or not filt or filt == "*":
        return True
    parts = [p.strip() for p in filt.split("|")]
    if m == "substr":
        return any(p and p.lower() in (val or "").lower() for p in parts)
    return val in parts


def _ir_enrich_rows(rows, area_id_by_login):
    """Fills in shift/area/home_process on each row from its raw
    shift_pattern code and the roster-derived management area id, using
    the embedded Helper lookup tables above — this is exactly what lets
    ir_dashboard/ir_umbrella/ir_learn uploads be raw data only, with no
    Shift/Area/Home Process columns required."""
    for r in rows:
        letter = IR_HELPER_SHIFT_PATTERNS.get(r.get("shift_pattern"))
        r["shift"] = _ir_shift(letter)
        area_id = area_id_by_login.get(r.get("login"))
        home_process, area = IR_HELPER_AREA_BY_ID.get(area_id, (None, None))
        r["area"] = area
        r["home_process"] = home_process
    return rows


@request_memoize
def compute_ir_overview(include_members=False):
    """Runs the whole Indirect Role coverage computation over whatever's
    currently in ir_dashboard/ir_umbrella/ir_learn/ir_roster, and returns
    it shaped for the report page: a list of sections, each with its
    roles, each role carrying an early/late/night breakdown of
    {target, trained, gap_to_target, no_practice, not_trained, pct}."""
    cfg_rows = get_ir_role_config_rows()
    conn = get_db()
    ir_rows = [dict(r) for r in conn.execute("SELECT * FROM ir_dashboard").fetchall()]
    umb_rows = [dict(r) for r in conn.execute("SELECT * FROM ir_umbrella").fetchall()]
    learn_rows = [dict(r) for r in conn.execute("SELECT * FROM ir_learn").fetchall()]
    roster_rows = conn.execute("SELECT login, management_area_id FROM ir_roster").fetchall()
    a20_logins = {r["login"] for r in conn.execute(
        "SELECT DISTINCT login FROM ir_roster WHERE management_area_id=\'20\'"
    ).fetchall()}
    conn.close()

    area_id_by_login = {}
    for r in roster_rows:
        try:
            area_id_by_login[r["login"]] = int(r["management_area_id"])
        except (TypeError, ValueError):
            pass
    ir_rows = _ir_enrich_rows(ir_rows, area_id_by_login)
    umb_rows = _ir_enrich_rows(umb_rows, area_id_by_login)
    learn_rows = _ir_enrich_rows(learn_rows, area_id_by_login)

    SHIFT_IDX = {"early": 0, "late": 1, "night": 2}
    IR_TRAINED_STATUSES = {"Trained with practice", "Newly Trained"}

    # res[role_config_id][shift_idx][bucket] = count
    # people[role_config_id][shift_idx][bucket] = [{login, full_name, detail}, ...]
    res = {}
    people = {}

    def bump(key, shift, bucket, login=None, full_name=None, detail=None, n=1,
             manager_login=None, hours=None, department=None):
        if shift not in SHIFT_IDX:
            return
        si = SHIFT_IDX[shift]
        cell = res.setdefault(key, [[0, 0, 0], [0, 0, 0], [0, 0, 0]])
        cell[si][bucket] += n
        if login:
            plist = people.setdefault(key, [[[], [], []], [[], [], []], [[], [], []]])
            plist[si][bucket].append({
                "login": login, "full_name": full_name, "detail": detail,
                "manager_login": manager_login, "hours": hours, "department": department,
            })

    # Pre-index: E-Pump Truck holders (for the Water Spider dependency)
    epump_logins = {r["login"] for r in umb_rows
                     if r["certificate_title"] == "EUCF_NTU_ALL_Electric Pump Truck" and _ir_has_earned(r)}
    # Pre-index: Ergo/Robotic IR roles + TSO Learn completion, for TSO_KOMBI
    ergo_keys, robotic_keys = set(), set()
    for r in ir_rows:
        if r["indirect_role_status"] in ("Trained with practice", "Newly Trained") and r["shift"]:
            k = (r["login"], r["shift"])
            if r["indirect_role"] == "Ergo Pack machine operator":
                ergo_keys.add(k)
            if r["indirect_role"] == "Robotic palletize operator":
                robotic_keys.add(k)
    tso_learn_keys = {(r["login"], r["shift"]) for r in learn_rows
                       if r["shift"] and "completed" in (r["status"] or "").lower()
                       and (r["training_name"] or "").strip().lower() == "scn2 ship tso pmvs"}
    # login -> {full_name, manager_login, department}, for the branches
    # (Jambuster, TSO) that only carry a bare login in their working sets
    # and need this extra detail for the drill-down.
    info_by_login = {}
    for r in ir_rows + umb_rows + learn_rows:
        if r["login"] and r["login"] not in info_by_login and r.get("full_name"):
            info_by_login[r["login"]] = {
                "full_name": r["full_name"], "manager_login": r.get("manager_login"), "department": r.get("home_process"),
            }
    name_by_login = {k: v["full_name"] for k, v in info_by_login.items()}

    for cfg_row in cfg_rows:
        idx = cfg_row["id"]; section = cfg_row["section"]; role = cfg_row["role"]; src = cfg_row["src_type"]
        area = cfg_row["area"] or ""; hp = cfg_row["home_process"] or ""; vals = cfg_row["match_vals"] or ""
        es, ls, ns = cfg_row["es"], cfg_row["ls"], cfg_row["ns"]; special = cfg_row["special"] or ""
        key = (idx, section, role)
        val_list = vals.split("|")

        if src == "IR":
            seen_ir = set()
            for r in ir_rows:
                if not r["login"] or not r["shift"] or r["indirect_role"] != val_list[0]:
                    continue
                if not _ir_matches(r["area"] or "", area) or not _ir_matches(r["home_process"] or "", hp):
                    continue
                status = r["indirect_role_status"]
                if status in IR_TRAINED_STATUSES:
                    bucket = IR_BUCKET_TRAINED
                elif status == "Trained but no practice":
                    bucket = IR_BUCKET_NO_PRACTICE
                elif status == "Not trained but with practice":
                    bucket = IR_BUCKET_GAP
                else:
                    continue
                if special == "WATERSPIDER" and hp in ("Pack Singles", "Pack Multis"):
                    if bucket == IR_BUCKET_TRAINED and r["login"] not in epump_logins:
                        bucket = IR_BUCKET_GAP  # trained on the role but no E-Pump cert -> doesn't count as fully covered
                # A person only ever counts once per role/shift/bucket —
                # duplicate export rows for the same person (a renewed
                # record, a re-export) must never inflate the count.
                dk = (r["login"], r["shift"], bucket)
                if dk in seen_ir:
                    continue
                seen_ir.add(dk)
                bump(key, r["shift"], bucket, login=r["login"], full_name=r["full_name"], detail=status,
                     manager_login=r.get("manager_login"), hours=r.get("hours_90"), department=r.get("home_process"))

        elif src == "UMB":
            dedup = set()
            for r in umb_rows:
                if not r["shift"] or not _ir_matches2(r["area"] or "", area, None) or not _ir_matches(r["home_process"] or "", hp):
                    continue
                if r["certificate_title"] != val_list[0] or not _ir_has_earned(r):
                    continue
                # Same principle as the IR branch above: a person counts
                # once, no matter how many qualifying certificate rows
                # they have (multiple issues/renewals are common in the
                # real Umbrella export). This is now unconditional, not
                # only when the role happened to be flagged DEDUP.
                dk = (r["login"], r["shift"])
                if dk in dedup:
                    continue
                dedup.add(dk)
                bump(key, r["shift"], IR_BUCKET_TRAINED, login=r["login"], full_name=r["full_name"], detail=r["certificate_title"],
                     manager_login=r.get("manager_login"), department=r.get("home_process"))

        elif src == "LEARN":
            # Grouped per person (not per matching row): a role listing
            # more than one required training (e.g. CPT Auditor's DE/EN
            # PMVs, Loader's loader/loading patterns) only counts someone
            # as trained once they've COMPLETED every one of them, not
            # just any single one. A role with only one required value
            # behaves exactly as before — this only changes outcomes for
            # multi-value roles.
            required_values = val_list
            required_set = set(required_values)
            by_person = {}
            for r in learn_rows:
                if not r["shift"] or not r["login"]:
                    continue
                tn = (r["training_name"] or "")
                matched = None
                for v in required_values:
                    if v.startswith("SUBSTR:"):
                        if v[7:].lower() in tn.lower():
                            matched = v
                            break
                    elif tn == v:
                        matched = v
                        break
                if matched is None:
                    continue
                status = (r["status"] or "").lower()
                is_completed = "completed" in status
                is_gap_status = any(s in status for s in ("registered", "in_progress", "missing"))
                if not is_completed and not is_gap_status:
                    continue  # unrecognized status — ignore this row entirely
                pkey = (r["login"], r["shift"])
                entry = by_person.setdefault(pkey, {
                    "full_name": r["full_name"], "manager_login": r.get("manager_login"),
                    "department": r.get("home_process"), "completed": set(), "any_recognized": False,
                })
                entry["any_recognized"] = True
                if is_completed:
                    entry["completed"].add(matched)

            dedup = set()
            is_dedup = special.upper() == "DEDUP"
            for (login, shift), info in by_person.items():
                if not info["any_recognized"]:
                    continue
                if info["completed"] >= required_set:
                    bucket = IR_BUCKET_TRAINED
                    detail = "Completed" if len(required_set) == 1 else f"Completed all {len(required_set)} required trainings"
                else:
                    bucket = IR_BUCKET_GAP
                    if len(required_set) > 1 and info["completed"]:
                        detail = f"Missing {len(required_set) - len(info['completed'])} of {len(required_set)} required trainings"
                    else:
                        detail = "Not completed"
                if is_dedup:
                    dk = (login, shift, bucket)
                    if dk in dedup:
                        continue
                    dedup.add(dk)
                bump(key, shift, bucket, login=login, full_name=info["full_name"], detail=detail,
                     manager_login=info["manager_login"], department=info["department"])

        elif src == "PT":
            dedup = set()
            is_pt_list = special == "PT_LIST"
            for r in umb_rows:
                if not r["shift"] or not _ir_has_earned(r):
                    continue
                title = r["certificate_title"] or ""
                if is_pt_list:
                    if not _ir_matches(r["area"] or "", area) or not _ir_matches(r["home_process"] or "", hp):
                        continue
                    if title not in val_list:
                        continue
                    person = r["login"] or r["full_name"] or ""
                    dk = (person, r["shift"])
                else:
                    if not _ir_matches(r["home_process"] or "", hp) or not title.startswith("EUCF_NTU_PT_"):
                        continue
                    dk = (r["login"], r["shift"])
                if dk in dedup:
                    continue
                dedup.add(dk)
                bump(key, r["shift"], IR_BUCKET_TRAINED, login=r["login"] or dk[0], full_name=r["full_name"], detail=title,
                     manager_login=r.get("manager_login"), department=r.get("home_process"))

        elif src in ("JAMIB", "JAMPS"):
            is_ib = src == "JAMIB"
            pre, jam, ex = set(), set(), set()
            for r in ir_rows:
                if not r["login"] or r["login"] in a20_logins or not r["shift"]:
                    continue
                sti = {"Trained with practice": 0, "Newly Trained": 0, "Trained but no practice": 1}.get(r["indirect_role_status"], -1)
                kk = (r["login"], r["shift"])
                if is_ib:
                    if r["area"] == "IB" and r["indirect_role"] in ("Indoor Marshall", "Dock Clerk", "Amnesty Floor Monitor") and 0 <= sti <= 1:
                        pre.add(kk)
                else:
                    if r["area"] == "PRE-SLAM" and r["home_process"] in ("PRE-SLAM", "Pack Singles", "Chutings") \
                            and r["indirect_role"] in ("SLAM Operator", "Pack PG") and 0 <= sti <= 1:
                        pre.add(kk)
            for r in umb_rows:
                if not r["login"] or r["login"] in a20_logins or not r["shift"] or not _ir_has_earned(r):
                    continue
                ct = r["certificate_title"] or ""
                kk = (r["login"], r["shift"])
                if ct == "EUCF_ILT_ALL_Jambuster_Plus Exemption":
                    ex.add(kk)
                if is_ib:
                    if ct == "EUCF_NTU_AMB_Receive" and r["area"] == "IB":
                        pre.add(kk)
                    if ct == "EUCF_ILT_ALL_Jambuster_Plus" and r["area"] == "IB":
                        jam.add(kk)
                else:
                    if ct in ("EUCF_ALL_AFE Induct", "EUCF_ILT_ARS_AFE Rebin", "EUCF_ILT_Smart Pac Paper", "EUCF_ALL_Pack Process Guide"):
                        pre.add(kk)
                    if ct == "EUCF_ILT_ALL_Jambuster_Plus" and (r["area"] == "PRE-SLAM" or kk in pre):
                        jam.add(kk)
            no_prereq = {k for k in jam if k not in pre and k not in ex}
            for kk in pre:
                if kk in ex:
                    continue
                bump(key, kk[1], IR_BUCKET_TRAINED if kk in jam else IR_BUCKET_GAP,
                     login=kk[0], full_name=name_by_login.get(kk[0]), detail="Jambuster",
                     manager_login=info_by_login.get(kk[0], {}).get("manager_login"),
                     department=info_by_login.get(kk[0], {}).get("department"))
            for kk in no_prereq:
                bump(key, kk[1], IR_BUCKET_NO_PRACTICE, login=kk[0], full_name=name_by_login.get(kk[0]), detail="No prereq",
                     manager_login=info_by_login.get(kk[0], {}).get("manager_login"),
                     department=info_by_login.get(kk[0], {}).get("department"))

    # TSO_KOMBI: needs Ergo AND Robotic IR-trained AND Learn "SCN2 Ship TSO PMVs" completed
    for cfg_row in cfg_rows:
        idx = cfg_row["id"]; section = cfg_row["section"]; role = cfg_row["role"]; src = cfg_row["src_type"]
        area = cfg_row["area"] or ""; hp = cfg_row["home_process"] or ""; vals = cfg_row["match_vals"] or ""
        es, ls, ns = cfg_row["es"], cfg_row["ls"], cfg_row["ns"]; special = cfg_row["special"] or ""
        if special != "TSO_KOMBI":
            continue
        key = (idx, section, role)
        for kk in tso_learn_keys:
            if kk in ergo_keys and kk in robotic_keys:
                bump(key, kk[1], IR_BUCKET_TRAINED, login=kk[0], full_name=name_by_login.get(kk[0]), detail="TSO",
                     manager_login=info_by_login.get(kk[0], {}).get("manager_login"),
                     department=info_by_login.get(kk[0], {}).get("department"))

    # ---- shape into section/role/shift rows with target comparison ----
    sections = {}
    for cfg_row in cfg_rows:
        idx = cfg_row["id"]; section = cfg_row["section"]; role = cfg_row["role"]; src = cfg_row["src_type"]
        area = cfg_row["area"] or ""; hp = cfg_row["home_process"] or ""; vals = cfg_row["match_vals"] or ""
        es, ls, ns = cfg_row["es"], cfg_row["ls"], cfg_row["ns"]; special = cfg_row["special"] or ""
        key = (idx, section, role)
        cell = res.get(key, [[0, 0, 0], [0, 0, 0], [0, 0, 0]])
        plist = people.get(key)
        targets = [es, ls, ns]
        shift_data = []
        for si, shift_name in enumerate(["early", "late", "night"]):
            target = targets[si]
            trained, no_practice, gap = cell[si]
            # Two distinct questions get answered separately here:
            # headcount ("do we have enough bodies doing this role at
            # all" — total_trained counts no-practice people too, since
            # they ARE doing the role, just need more reps) and
            # compliance ("of the people we know about, how many are
            # actually fully ready" — pct below, unaffected by this).
            total_trained = trained + no_practice
            gap_to_target = max(0, target - total_trained) if target > 0 else 0
            # Compliance answers "is this role+shift actually covered by
            # ready people", which is two failures at once: people who
            # are known but not ready, and people the target asks for who
            # do not exist yet. Only trained-with-practice counts toward
            # it, and the denominator is the larger of who we know about
            # and what the target asks for — so a role with 11 ready
            # against a target of 12 reads 92%, not 100%. Scoring it on
            # known people alone made an unmet target invisible and put
            # "11 / 12" next to "100%".
            total_people = trained + no_practice + gap
            denominator = max(total_people, target or 0)
            if denominator > 0:
                pct = round(100 * trained / denominator)
            else:
                pct = None  # no target, nobody tracked — nothing to report
            entry = {
                "shift": shift_name, "target": target, "trained": trained, "total_trained": total_trained,
                "gap_to_target": gap_to_target, "no_practice": no_practice, "not_trained": gap, "pct": pct,
            }
            if include_members:
                bucket_lists = plist[si] if plist else [[], [], []]
                entry["members"] = {
                    "trained": bucket_lists[IR_BUCKET_TRAINED],
                    "no_practice": bucket_lists[IR_BUCKET_NO_PRACTICE],
                    "not_trained": bucket_lists[IR_BUCKET_GAP],
                }
            shift_data.append(entry)
        sections.setdefault(section, []).append({
            "id": idx, "role": role, "src_type": src, "special": special, "home_process": hp, "shifts": shift_data,
        })
    return [{"section": s, "roles": roles} for s, roles in sections.items()]


def summarize_ir_overview(overview):
    """Roll-up stats for the Indirect Roles Overview header: how many
    roles are actually tracked, how many of THOSE roles are fully on
    target (every shift with a target set is at healthy compliance —
    not just headcount-met), the overall pooled compliance % across
    every role and shift combined, and how many people still need
    training or practice hours somewhere to reach 100%."""
    roles_tracked = 0
    roles_on_target = 0
    total_trained_wp = 0
    total_people = 0
    people_needing_action = 0
    section_stats = {}
    risk_groups = {}
    for sec in overview:
        section_on_target = 0
        for role in sec["roles"]:
            roles_tracked += 1
            targeted_shifts = [s for s in role["shifts"] if s["target"] > 0]
            if targeted_shifts and all(s["pct"] is not None and s["pct"] >= 95 for s in targeted_shifts):
                roles_on_target += 1
                section_on_target += 1
            for s in role["shifts"]:
                total_trained_wp += s["trained"]
                # Pooled the same way as the per-shift percentage, and
                # per row rather than on the totals: summing people and
                # targets separately would let one over-staffed role hide
                # another's shortfall.
                total_people += max(s["trained"] + s["no_practice"] + s["not_trained"],
                                    s["target"] or 0)
                action_count = s["no_practice"] + s["not_trained"]
                people_needing_action += action_count
                if s["target"] > 0 and action_count > 0:
                    key = (sec["section"], s["shift"])
                    risk = risk_groups.setdefault(key, {
                        "section": sec["section"], "shift": s["shift"],
                        "people_needing_action": 0, "affected_roles": 0,
                    })
                    risk["people_needing_action"] += action_count
                    risk["affected_roles"] += 1
        section_stats[sec["section"]] = {
            "roles": len(sec["roles"]),
            "roles_on_target": section_on_target,
        }
    overall_pct = round(100 * total_trained_wp / total_people) if total_people > 0 else None
    priority = max(
        risk_groups.values(),
        key=lambda item: (item["people_needing_action"], item["affected_roles"]),
        default=None,
    )
    return {
        "roles_tracked": roles_tracked, "roles_on_target": roles_on_target,
        "overall_pct": overall_pct, "people_needing_action": people_needing_action,
        "section_stats": section_stats, "priority": priority,
    }


def get_role_detection_proposals():
    """Returns a list of {login, role, title, reports_to, full_name,
    title_confirmed} proposals. Doesn't write anything — see
    apply_detected_roles for that."""
    conn = get_db()
    rows = conn.execute(
        "SELECT employee_login, am_login, role_title, full_name FROM org_map WHERE role_title IS NOT NULL"
    ).fetchall()
    conn.close()
    by_login = {r["employee_login"]: dict(r) for r in rows}

    proposals = {}

    def propose(login, role, title, full_name, confirmed=True):
        if login in proposals:
            return
        proposals[login] = {
            "login": login, "role": role, "title": title, "reports_to": None,
            "full_name": full_name, "title_confirmed": confirmed,
        }

    # Pass 1 — direct title match, independent of anyone's supervisor
    # chain: this is what catches an OM/SOM/Trainer/Team Lead/Learning
    # Manager who has their own compliance record, even if no detected AM
    # happens to report to them.
    for login, info in by_login.items():
        title = info["role_title"]
        if _title_has_area_manager(title):
            propose(login, "am", title, info["full_name"])
        elif _is_senior_ops_title(title):
            propose(login, "som", title, info["full_name"])
        elif _title_has_operations_manager_non_senior(title):
            propose(login, "om", title, info["full_name"])
        elif _title_has_learning_manager(title):
            propose(login, "learning_manager", title, info["full_name"])
        elif _title_has_trainer(title):
            propose(login, "trainer", title, info["full_name"])
        elif _title_has_team_lead(title):
            propose(login, "team_lead", title, info["full_name"])

    # Pass 2 — wire up reports_to for every detected AM (to their OM) and
    # detected OM (to their SOM), using each one's am_login (supervisor)
    # from org_map. If the supervisor wasn't caught by Pass 1's direct
    # title match (no title data of their own), an AM's supervisor is
    # still assumed to be the OM from the hierarchy relationship alone —
    # a weaker, unconfirmed signal, so it's flagged as such. The same
    # assumption is NOT made for SOM: mislabeling someone "Senior
    # Operations Manager" with zero title evidence is a bigger overreach
    # than assuming plain "Operations Manager", so an OM's supervisor
    # only becomes a SOM proposal when their own title actually confirms
    # it (from Pass 1).
    for login, info in list(by_login.items()):
        if login not in proposals or proposals[login]["role"] != "am":
            continue
        supervisor_login = info["am_login"]
        if not supervisor_login:
            continue
        if supervisor_login in proposals and proposals[supervisor_login]["role"] == "om":
            proposals[login]["reports_to"] = supervisor_login
        elif supervisor_login not in proposals:
            sup_info = by_login.get(supervisor_login)
            propose(supervisor_login, "om", sup_info["role_title"] if sup_info else None,
                    sup_info["full_name"] if sup_info else None, confirmed=False)
            proposals[login]["reports_to"] = supervisor_login

    for login, info in list(by_login.items()):
        if login not in proposals or proposals[login]["role"] != "om":
            continue
        supervisor_login = info["am_login"]
        if not supervisor_login:
            continue
        if supervisor_login in proposals and proposals[supervisor_login]["role"] == "som":
            proposals[login]["reports_to"] = supervisor_login

    # Pass 3 — for anyone still without a reports_to (Trainers, Team
    # Leads, Learning Managers, or an AM/OM whose chain wasn't otherwise
    # confirmed), fill in their raw supervisor login from org_map as-is.
    # This one doesn't require the supervisor to have a detected role
    # themselves — it's just recording who the data says they report to,
    # which is useful even if that person isn't (yet) a user of this app.
    for login, info in by_login.items():
        if login not in proposals or proposals[login]["reports_to"]:
            continue
        supervisor_login = info["am_login"]
        if supervisor_login and supervisor_login != login:
            proposals[login]["reports_to"] = supervisor_login

    return list(proposals.values())


AUTO_DETECT_MARKER = "auto-detect"


def get_shift_from_own_record(login):
    """The login's own most-recent compliance_safety record's shift —
    already decoded from their raw Shift Pattern (D/L/N prefix -> early/
    late/night) at CSV ingest time. Used for direct shift auto-fill on
    detected AM/Team Lead/Trainer accounts — a more direct signal than
    inferring from their reports, since it's their own shift, not a
    majority vote of someone else's."""
    conn = get_db()
    row = conn.execute(
        "SELECT shift FROM tracked_items WHERE employee_login=? AND section='compliance_safety' AND shift IS NOT NULL ORDER BY updated_at DESC LIMIT 1",
        (login,),
    ).fetchone()
    conn.close()
    return row["shift"] if row else None


def _apply_shift_fill(login):
    """Auto-fills shift for a detected AM/Team Lead/Trainer directly from
    their own compliance record's shift pattern (D=early/L=late/N=night)
    — never overwrites a shift already set, by hand or a previous run."""
    conn = get_db()
    row = conn.execute("SELECT shift FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    if row and row["shift"]:
        return
    shift = get_shift_from_own_record(login)
    if shift:
        conn = get_db()
        conn.execute("UPDATE user_roles SET shift=COALESCE(shift, ?) WHERE login=?", (shift, login))
        conn.commit()
        conn.close()


def get_department_from_own_ir_roster(login):
    """This login's own department, derived the same way the Indirect
    Role engine derives Area/Home Process for anyone else: their
    Management Area ID from the employeeList-SCN2 (ir_roster) upload,
    mapped through the same embedded Helper table used there. Far more
    direct than inferring department from a majority vote of their
    reports' Cross-Training hours — and doesn't depend on that separate
    upload existing at all, just the roster one."""
    conn = get_db()
    row = conn.execute("SELECT management_area_id FROM ir_roster WHERE login=?", (login,)).fetchone()
    conn.close()
    if not row or not row["management_area_id"]:
        return None
    try:
        area_id = int(row["management_area_id"])
    except (TypeError, ValueError):
        return None
    home_process, area = IR_HELPER_AREA_BY_ID.get(area_id, (None, None))
    return home_process


def _apply_am_profile_fill(login):
    """Auto-fills department for a detected Area Manager. Tries their
    own Management Area ID from the roster upload first (see
    get_department_from_own_ir_roster) — falls back to the older,
    weaker inference (majority department among their direct reports'
    Cross-Training hours) only if that roster data isn't available.
    Only ever fills in a blank. Shift is filled separately via
    _apply_shift_fill (the AM's own compliance record)."""
    conn = get_db()
    row = conn.execute("SELECT department FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    if row and row["department"]:
        return  # already set — nothing to fill
    department = get_department_from_own_ir_roster(login)
    if not department:
        profile = suggest_am_profile(login)
        department = profile.get("department")
    if department:
        department = normalize_department(department)
        conn = get_db()
        conn.execute("UPDATE user_roles SET department=COALESCE(department, ?) WHERE login=?", (department, login))
        conn.commit()
        conn.close()


def apply_detected_roles(assigned_by):
    """Applies every proposal from get_role_detection_proposals(): assigns
    the detected role + title (and full name, if not already set) to
    each login, and wires up reports_to wherever the chain was
    confirmed.

    Never touches a role an admin assigned by hand (assigned_by isn't the
    AUTO_DETECT_MARKER). But a role THIS function assigned previously is
    fair game to correct on a later run — re-detecting a different role
    for that login updates it, and a login that no longer matches
    anything at all (stale evidence, or a bug like matching the wrong
    title field) gets its auto-assigned role revoked back to pending,
    rather than leaving a wrong assignment permanently stuck just
    because "they already have a role."

    Returns counts for the confirmation message."""
    proposals = get_role_detection_proposals()
    proposals_by_login = {p["login"]: p for p in proposals}
    counts = {"am": 0, "om": 0, "som": 0, "trainer": 0, "team_lead": 0, "learning_manager": 0,
              "reports_to": 0, "unconfirmed_om": 0, "corrected": 0, "revoked": 0}
    conn = get_db()
    existing = {
        r["login"]: {"role": r["role"], "assigned_by": r["assigned_by"]}
        for r in conn.execute("SELECT login, role, assigned_by FROM user_roles").fetchall()
    }
    conn.close()

    for p in proposals:
        ex = existing.get(p["login"])
        if ex is None:
            set_user_role(p["login"], p["role"], assigned_by=AUTO_DETECT_MARKER, full_name=p["full_name"], title=p["title"])
            counts[p["role"]] += 1
            if p["role"] == "om" and not p["title_confirmed"]:
                counts["unconfirmed_om"] += 1
            if p["role"] == "am":
                _apply_am_profile_fill(p["login"])
            if p["role"] in ("am", "team_lead", "trainer"):
                _apply_shift_fill(p["login"])
        elif ex["assigned_by"] == AUTO_DETECT_MARKER:
            if ex["role"] != p["role"]:
                set_user_role(p["login"], p["role"], assigned_by=AUTO_DETECT_MARKER, full_name=p["full_name"], title=p["title"])
                counts["corrected"] += 1
            elif p["title"]:
                set_title(p["login"], p["title"])
            if p["role"] == "am":
                _apply_am_profile_fill(p["login"])
            if p["role"] in ("am", "team_lead", "trainer"):
                _apply_shift_fill(p["login"])
        elif p["title"]:
            set_title(p["login"], p["title"])
        if p["reports_to"]:
            set_reports_to(p["login"], p["reports_to"])
            counts["reports_to"] += 1

    # Anything this tool assigned before that no longer matches any
    # current proposal (data changed, or a matching bug got fixed) loses
    # its auto-assigned role rather than staying wrong forever.
    for login, ex in existing.items():
        if ex["assigned_by"] == AUTO_DETECT_MARKER and login not in proposals_by_login:
            revoke_user_role(login)
            counts["revoked"] += 1

    # Every detected Trainer needs a matching row in the separate
    # trainers table (get_trainers() requires it) to actually function
    # as a trainer elsewhere in the app — set_user_role alone doesn't
    # create that, and without it a newly-detected trainer wouldn't even
    # show up as an option in the AM-to-trainer assignment dropdown.
    # Deliberately NOT auto-assigning any AMs to them — that's a manual
    # step now.
    for p in proposals:
        if p["role"] == "trainer":
            add_trainer(p["login"], p["full_name"])

    # A final pass for Team Lead department sync: within the loop above,
    # set_reports_to() already syncs each Team Lead's department the
    # moment their reports_to is set — but if their AM's OWN department
    # got filled later in the same run (proposals aren't guaranteed to
    # process AMs before their Team Leads), that sync would have found
    # nothing to copy yet. Re-running it now, once everyone's department
    # is settled, catches those regardless of processing order.
    for p in proposals:
        if p["role"] == "team_lead":
            sync_team_lead_department(p["login"])

    return counts


def _escalation_target_for_phase(am_login, phase):
    """Returns (target_login, target_role) for a given phase. target_role
    is only set (and target_login left None) for the last-resort
    broadcast-to-SOMs fallback, when the chain has no one titled senior
    ops OR GM/Site Lead at all."""
    if phase == 1:
        return am_login, None
    if phase == 2:
        return get_manager_of(am_login), None
    # phase 3 — auto-find the senior ops (or GM/Site Lead) above this AM.
    start = get_manager_of(am_login) or am_login
    senior = find_senior_ops_for_login(start)
    if senior:
        return senior, None
    gm = find_gm_or_site_lead_for_login(start)
    if gm:
        return gm, None
    return None, "som"


def escalate_records(tracked_item_ids, escalated_by):
    """Escalates each given tracked_item: creates a fresh phase-1
    escalation if none exists yet, or bumps an existing open one to the
    next phase (capped at ESCALATION_MAX_PHASE). Returns a summary dict
    so the caller can report what happened."""
    conn = get_db()
    created, bumped, at_max, no_am = 0, 0, 0, 0
    now = _now()
    for tid in tracked_item_ids:
        item = conn.execute("SELECT * FROM tracked_items WHERE id=?", (tid,)).fetchone()
        if not item:
            continue
        am_login = item["am_login"]
        existing = conn.execute(
            "SELECT * FROM record_escalations WHERE tracked_item_id=?", (tid,)
        ).fetchone()
        if existing and existing["status"] == "open":
            if existing["phase"] >= ESCALATION_MAX_PHASE:
                at_max += 1
                continue
            next_phase = existing["phase"] + 1
            target_login, target_role = _escalation_target_for_phase(am_login, next_phase)
            conn.execute(
                "UPDATE record_escalations SET phase=?, target_login=?, target_role=?, escalated_by=?, escalated_at=? WHERE id=?",
                (next_phase, target_login, target_role, escalated_by, now, existing["id"]),
            )
            bumped += 1
        else:
            if not am_login:
                no_am += 1
                continue
            target_login, target_role = _escalation_target_for_phase(am_login, 1)
            conn.execute(
                """INSERT INTO record_escalations (tracked_item_id, phase, target_login, target_role, status, escalated_by, escalated_at)
                   VALUES (?,1,?,?,'open',?,?)
                   ON CONFLICT(tracked_item_id) DO UPDATE SET
                       phase=1, target_login=excluded.target_login, target_role=excluded.target_role,
                       status='open', escalated_by=excluded.escalated_by, escalated_at=excluded.escalated_at,
                       resolved_by=NULL, resolved_at=NULL""",
                (tid, target_login, target_role, escalated_by, now),
            )
            created += 1
    conn.commit()
    conn.close()
    return {"created": created, "bumped": bumped, "at_max": at_max, "no_am": no_am}


def resolve_record_escalation(escalation_id, resolved_by):
    conn = get_db()
    conn.execute(
        "UPDATE record_escalations SET status='resolved', resolved_by=?, resolved_at=? WHERE id=?",
        (resolved_by, _now(), escalation_id),
    )
    conn.commit()
    conn.close()


def get_record_escalations_for_target(login=None, role=None, status="open"):
    """Escalations aimed at a specific manager login, or broadcast to a
    role (the phase-3 SOM fallback) — each with its tracked_item's
    details joined in, for a dashboard panel or the Escalations tab."""
    conn = get_db()
    q = """SELECT re.*, ti.employee_login, ti.full_name, ti.fc, ti.am_login, ti.subcategory,
                  ti.status as item_status, ti.due_date, ti.section
           FROM record_escalations re JOIN tracked_items ti ON ti.id = re.tracked_item_id WHERE 1=1"""
    params = []
    if status:
        q += " AND re.status=?"
        params.append(status)
    if login and role:
        q += " AND (re.target_login=? OR re.target_role=?)"
        params += [login, role]
    elif login:
        q += " AND re.target_login=?"
        params.append(login)
    elif role:
        q += " AND re.target_role=?"
        params.append(role)
    q += " ORDER BY re.phase DESC, re.escalated_at DESC"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_open_record_escalations():
    conn = get_db()
    rows = conn.execute(
        """SELECT re.*, ti.employee_login, ti.full_name, ti.fc, ti.am_login, ti.subcategory,
                  ti.status as item_status, ti.due_date, ti.section
           FROM record_escalations re JOIN tracked_items ti ON ti.id = re.tracked_item_id
           WHERE re.status='open' ORDER BY re.phase DESC, re.escalated_at DESC"""
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_my_escalations(login):
    """Every open escalation — record escalations and Log Escalation
    tickets both — where this login is either who it's about (am_login /
    concerning_manager) or who it's currently assigned to (target_login).
    For an individual's own Overview panel — 'concerning them or
    assigned to them' — broader than the hierarchy-scoped visibility
    used on the Escalations reporting tab, since this is specifically
    theirs, not their whole team's. Each row carries a due date: the
    underlying compliance item's due date for a record escalation, or
    the ticket's own due date for a Log Escalation ticket."""
    conn = get_db()
    record_rows = conn.execute(
        """SELECT re.*, ti.employee_login, ti.full_name, ti.fc, ti.am_login, ti.subcategory,
                  ti.status as item_status, ti.due_date, ti.section
           FROM record_escalations re JOIN tracked_items ti ON ti.id = re.tracked_item_id
           WHERE re.status='open' AND (ti.am_login=? OR re.target_login=?)
           ORDER BY re.phase DESC, re.escalated_at DESC""",
        (login, login),
    ).fetchall()
    ticket_rows = conn.execute(
        "SELECT * FROM escalation_tickets WHERE status='open' AND (concerning_manager=? OR target_login=?) ORDER BY created_at DESC",
        (login, login),
    ).fetchall()
    conn.close()
    return {"record_escalations": [dict(r) for r in record_rows], "tickets": [dict(r) for r in ticket_rows]}


def get_visible_record_escalations(scope, include_som_broadcast, status="open"):
    """scope=None means unrestricted (admin-tier or a GM/Site Lead title —
    sees every escalation). Otherwise scope is the list of logins this
    viewer is allowed to see (themselves + everyone under them in the
    reports_to tree) — include_som_broadcast additionally surfaces the
    phase-3 broadcast-to-SOMs escalations for an actual SOM-role viewer,
    since those have no single target_login to match against scope."""
    conn = get_db()
    q = """SELECT re.*, ti.employee_login, ti.full_name, ti.fc, ti.am_login, ti.subcategory,
                  ti.status as item_status, ti.due_date, ti.section
           FROM record_escalations re JOIN tracked_items ti ON ti.id = re.tracked_item_id WHERE re.status=?"""
    params = [status]
    if scope is not None:
        placeholders = ",".join("?" * len(scope)) if scope else "NULL"
        cond = f"re.target_login IN ({placeholders})"
        cond_params = list(scope)
        if include_som_broadcast:
            cond += " OR re.target_role='som'"
        q += f" AND ({cond})"
        params += cond_params
    q += " ORDER BY re.phase DESC, re.escalated_at DESC"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_user_title(login):
    conn = get_db()
    row = conn.execute("SELECT title FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    return row["title"] if row else None


def compute_escalation_stage(target_login):
    """Human-readable org level for the manager an escalation ticket is
    assigned to — shown as the ticket's 'stage'. Derived from role first,
    falling back to a fuzzy title match for people using SOM-equivalent
    or GM/Site Lead titles without the matching formal role."""
    role = get_effective_role_for_login(target_login)
    title = get_user_title(target_login)
    if role == "am":
        return "Area Manager"
    if role == "om":
        return "Operations Manager"
    if role == "som" or _is_senior_ops_title(title):
        return "Senior Operations"
    if _is_gm_or_site_lead_title(title):
        return "General Manager / Site Lead"
    return title or (role.replace("_", " ").title() if role else "Unassigned")


def get_escalation_assignable_managers():
    """Every AM/OM/SOM, for the 'assign to' dropdown on the Log Escalation
    page — each carrying the same stage label the created ticket will
    show, so the picker itself previews where the ticket will land."""
    conn = get_db()
    rows = conn.execute(
        "SELECT login, role, title, full_name FROM user_roles WHERE role IN ('am','om','som') ORDER BY role, login"
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        out.append({
            "login": r["login"], "role": r["role"], "title": r["title"], "full_name": r["full_name"],
            "stage": compute_escalation_stage(r["login"]),
        })
    return out


def generate_ticket_number():
    year = datetime.now().year
    conn = get_db()
    row = conn.execute(
        "SELECT COUNT(*) as n FROM escalation_tickets WHERE ticket_number LIKE ?", (f"ESC-{year}-%",)
    ).fetchone()
    conn.close()
    seq = (row["n"] if row else 0) + 1
    return f"ESC-{year}-{seq:04d}"


def create_escalation_ticket(categories, description, concerning_manager, assignee, records_by_category, created_by):
    """categories: list of category keys (db.ESCALATION_TICKET_CATEGORIES).
    records_by_category: {category_key: [tracked_item_id, ...]} for any
    category the trainer optionally attached specific records to.
    concerning_manager is who the escalation is about (fixed for the
    ticket's lifetime — the anchor for who's allowed to view/comment on
    it); assignee is who currently owns actioning it, and can be a
    different person from the start. Every new ticket starts at Phase 1
    regardless. Returns the new ticket number."""
    stage = compute_escalation_stage(assignee)
    conn = get_db()
    ticket_id = None
    for _attempt in range(5):
        ticket_number = generate_ticket_number()
        try:
            cur = conn.execute(
                """INSERT INTO escalation_tickets
                       (ticket_number, categories, description, target_login, concerning_manager,
                        phase, stage, status, created_by, created_at)
                   VALUES (?,?,?,?,?,1,?,'open',?,?)""",
                (ticket_number, ",".join(categories), description, assignee, concerning_manager,
                 stage, created_by, _now()),
            )
            ticket_id = cur.lastrowid
            break
        except Exception:
            continue  # ticket number collision (rare) — try the next sequence number
    if ticket_id is None:
        conn.close()
        raise RuntimeError("Could not generate a unique escalation ticket number")
    for cat_key, item_ids in (records_by_category or {}).items():
        for tid in item_ids:
            conn.execute(
                "INSERT INTO escalation_ticket_records (ticket_id, tracked_item_id, category) VALUES (?,?,?)",
                (ticket_id, tid, cat_key),
            )
    conn.commit()
    conn.close()
    return ticket_number


def set_escalation_tickety_sync(ticket_number, tickety_ticket_id, error):
    """Records the result of trying to mirror this ticket into Tickety —
    either the real Tickety ticket id on success, or the error on
    failure, so it's visible on the ticket rather than silently lost."""
    conn = get_db()
    conn.execute(
        "UPDATE escalation_tickets SET tickety_ticket_id=?, tickety_sync_error=? WHERE ticket_number=?",
        (tickety_ticket_id, error, ticket_number),
    )
    conn.commit()
    conn.close()


def get_escalation_tickets(scope=None, status=None):
    """scope=None means unrestricted (admin-tier or GM/Site Lead) — every
    ticket. Otherwise only tickets whose concerning_manager is someone in
    scope (themselves, or an ancestor of theirs in the reports_to tree —
    i.e. the concerning manager, their manager, and skip-level managers
    all see it, exactly as the manager they're concerned about is either
    the viewer or a descendant of the viewer)."""
    conn = get_db()
    q = "SELECT * FROM escalation_tickets WHERE 1=1"
    params = []
    if status:
        q += " AND status=?"
        params.append(status)
    if scope is not None:
        placeholders = ",".join("?" * len(scope)) if scope else "NULL"
        q += f" AND concerning_manager IN ({placeholders})"
        params += list(scope)
    q += " ORDER BY created_at DESC"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    conn.close()
    return rows


def get_escalation_ticket(ticket_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM escalation_tickets WHERE id=?", (ticket_id,)).fetchone()
    if not row:
        conn.close()
        return None
    ticket = dict(row)
    # LEFT JOIN: a record that has since left the data is detached from
    # the ticket but kept on it as it was (see _release_items).
    rec_rows = conn.execute(
        """SELECT etr.category as ticket_category, etr.snap_employee_login, etr.snap_full_name, etr.snap_fc,
                  etr.snap_subcategory, etr.snap_status, etr.snap_due_date, etr.removed_at, ti.*
           FROM escalation_ticket_records etr
           LEFT JOIN tracked_items ti ON ti.id = etr.tracked_item_id WHERE etr.ticket_id=?""",
        (ticket_id,),
    ).fetchall()
    comment_rows = conn.execute(
        "SELECT * FROM escalation_ticket_comments WHERE ticket_id=? ORDER BY posted_at ASC", (ticket_id,)
    ).fetchall()
    conn.close()
    records = []
    for r in rec_rows:
        rec = dict(r)
        if rec.get("id") is None:
            for col in ("employee_login", "full_name", "fc", "subcategory", "status", "due_date"):
                rec[col] = rec.get("snap_" + col)
        records.append(rec)
    ticket["records"] = records
    ticket["comments"] = [dict(r) for r in comment_rows]
    ticket["category_list"] = [c for c in (ticket["categories"] or "").split(",") if c]
    return ticket


def resolve_escalation_ticket(ticket_id, resolved_by):
    conn = get_db()
    conn.execute(
        "UPDATE escalation_tickets SET status='resolved', resolved_by=?, resolved_at=? WHERE id=?",
        (resolved_by, _now(), ticket_id),
    )
    conn.commit()
    conn.close()


def escalate_ticket_phase(ticket_id, new_target_login, escalated_by):
    """Trainer-only action: bumps the ticket to the next phase (capped at
    ESCALATION_MAX_PHASE) and reassigns target_login to a different
    manager. concerning_manager — and therefore who can view/comment on
    it — is unchanged; only who currently owns actioning it changes."""
    conn = get_db()
    row = conn.execute("SELECT phase FROM escalation_tickets WHERE id=?", (ticket_id,)).fetchone()
    if not row:
        conn.close()
        return False
    if row["phase"] >= ESCALATION_MAX_PHASE:
        conn.close()
        return False
    next_phase = row["phase"] + 1
    stage = compute_escalation_stage(new_target_login)
    conn.execute(
        "UPDATE escalation_tickets SET phase=?, target_login=?, stage=? WHERE id=?",
        (next_phase, new_target_login, stage, ticket_id),
    )
    conn.commit()
    conn.close()
    return True


def add_escalation_comment(ticket_id, comment, comment_type, posted_by):
    conn = get_db()
    conn.execute(
        "INSERT INTO escalation_ticket_comments (ticket_id, comment, comment_type, posted_by, posted_at) VALUES (?,?,?,?,?)",
        (ticket_id, comment, comment_type, posted_by, _now()),
    )
    conn.commit()
    conn.close()


LDOC_SYSTEM_NAME = "LDOC"


def set_escalation_ticket_due_date(ticket_id, due_date, set_by):
    """Sets (or clears) a ticket's due date and posts an automatic
    system update announcing it, from the app's own identity (LDOC) —
    e.g. 'Due date has been set for Thursday.' Clearing it (due_date=
    None) doesn't post an update; there's nothing to announce."""
    conn = get_db()
    conn.execute("UPDATE escalation_tickets SET due_date=? WHERE id=?", (due_date, ticket_id))
    conn.commit()
    conn.close()
    if due_date:
        try:
            weekday = datetime.strptime(due_date, "%Y-%m-%d").strftime("%A")
            msg = f"Due date has been set for {weekday}."
        except ValueError:
            msg = f"Due date has been set for {due_date}."
        add_escalation_comment(ticket_id, msg, "system", posted_by=LDOC_SYSTEM_NAME)


def ensure_due_today_reminders():
    """Scans every open ticket with a due date on or before today and,
    for any that hasn't already gotten today's LDOC reminder, posts one
    — 'Due date is today please review' the day it's actually due, or a
    plain still-overdue note on any day after. Safe to call repeatedly
    (called whenever the Updates page loads) since it only ever posts
    once per ticket per calendar day — the LIKE filter is scoped to
    reminder-type messages specifically, so it can't collide with the
    differently-worded 'due date has been set' announcement above."""
    today = date.today().isoformat()
    conn = get_db()
    rows = conn.execute(
        "SELECT id, due_date FROM escalation_tickets WHERE status='open' AND due_date IS NOT NULL AND due_date <= ?",
        (today,),
    ).fetchall()
    for row in rows:
        ticket_id = row["id"]
        already = conn.execute(
            "SELECT 1 FROM escalation_ticket_comments WHERE ticket_id=? AND posted_by=? "
            "AND comment_type='system' AND substr(posted_at,1,10)=? AND comment LIKE ?",
            (ticket_id, LDOC_SYSTEM_NAME, today, "Due date is%"),
        ).fetchone()
        if already:
            continue
        if row["due_date"] == today:
            msg = "Due date is today please review"
        else:
            msg = f"Due date was {row['due_date']} — still needs review."
        conn.execute(
            "INSERT INTO escalation_ticket_comments (ticket_id, comment, comment_type, posted_by, posted_at) VALUES (?,?,?,?,?)",
            (ticket_id, msg, "system", LDOC_SYSTEM_NAME, _now()),
        )
    conn.commit()
    conn.close()


def get_all_escalation_updates(unreviewed_only=False):
    """Every comment/verification-request across every ticket, newest
    first — the Trainer Overview 'Updates' page. Joined with the ticket's
    number/stage/concerning manager so a trainer doesn't need to open the
    ticket just to see what it's about."""
    conn = get_db()
    q = """SELECT c.*, t.ticket_number, t.stage, t.concerning_manager, t.categories, t.status as ticket_status
           FROM escalation_ticket_comments c JOIN escalation_tickets t ON t.id = c.ticket_id"""
    params = []
    if unreviewed_only:
        q += " WHERE c.reviewed=0"
    q += " ORDER BY c.posted_at DESC"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    conn.close()
    return rows


def mark_escalation_comment_reviewed(comment_id, reviewed_by):
    conn = get_db()
    conn.execute(
        "UPDATE escalation_ticket_comments SET reviewed=1, reviewed_by=?, reviewed_at=? WHERE id=?",
        (reviewed_by, _now(), comment_id),
    )
    conn.commit()
    conn.close()


def get_effective_role_for_login(login):
    conn = get_db()
    row = conn.execute("SELECT role FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    return row["role"] if row else None


def find_senior_for_am(am_login):
    """Same automatic senior-ops lookup used for Phase 3 escalation
    targeting, applied here to group the Escalations reporting tab —
    returns None (the 'Other' bucket) if the chain has nobody titled
    senior ops (role 'som' or a fuzzy-matched title)."""
    return find_senior_ops_for_login(am_login)


def get_all_seniors():
    """Every account that's an actual senior — role 'som', or a title
    that fuzzy-matches General Manager / Site Lead — regardless of
    whether they currently have any open escalations. This is the base
    list the Escalations reporting tab now enumerates from, so a senior
    with zero escalations still shows a card instead of being invisible."""
    conn = get_db()
    rows = conn.execute("SELECT login, role, title, full_name FROM user_roles").fetchall()
    conn.close()
    seniors, seen = [], set()
    for r in rows:
        if r["login"] in seen:
            continue
        if r["role"] == "som" or _is_gm_or_site_lead_title(r["title"]):
            seniors.append({"login": r["login"], "role": r["role"], "title": r["title"], "full_name": r["full_name"]})
            seen.add(r["login"])
    return seniors


def get_escalation_summary_by_senior():
    """Every Senior Operations Manager and General Manager/Site Lead
    account, each with the Phase 1/2/3 counts of every open escalation —
    record escalations AND Log Escalation tickets both — assigned to
    them or anywhere in their direct-or-indirect reporting tree. An
    'Other' bucket catches anything whose chain doesn't resolve up to a
    configured senior at all."""
    seniors = get_all_seniors()
    by_senior = {}
    for s in seniors:
        scope = {s["login"]} | set(get_descendant_ams(s["login"]).keys())
        by_senior[s["login"]] = {
            "senior_login": s["login"], "senior_name": s["full_name"], "senior_title": s["title"],
            "phase_1": 0, "phase_2": 0, "phase_3": 0, "total": 0,
            "record_escalations": [], "tickets": [], "_scope": scope,
        }
    other = {
        "senior_login": "other", "senior_name": None, "senior_title": None,
        "phase_1": 0, "phase_2": 0, "phase_3": 0, "total": 0,
        "record_escalations": [], "tickets": [],
    }

    def place(item, login_field, list_field):
        target_login = item[login_field]
        for bucket in by_senior.values():
            if target_login in bucket["_scope"]:
                bucket[f"phase_{item['phase']}"] += 1
                bucket["total"] += 1
                bucket[list_field].append(item)
                return
        other[f"phase_{item['phase']}"] += 1
        other["total"] += 1
        other[list_field].append(item)

    for e in get_all_open_record_escalations():
        place(e, "am_login", "record_escalations")
    for t in get_escalation_tickets(status="open"):
        place(t, "concerning_manager", "tickets")

    result = list(by_senior.values())
    for b in result:
        del b["_scope"]
    result.append(other)
    return result


def get_phase_3_escalations():
    """Every open Phase 3 escalation, both types, org-wide — the highest
    tier, so this is the dedicated 'needs senior attention now' overview
    on the Escalations reporting tab."""
    return {
        "record_escalations": [e for e in get_all_open_record_escalations() if e["phase"] == 3],
        "tickets": [t for t in get_escalation_tickets(status="open") if t["phase"] == 3],
    }


# --------------------------------------------------------- trainer metrics -

def add_trainer_metric(trainer_login, full_name, fc, metric_name, metric_value, period):
    conn = get_db()
    conn.execute(
        """INSERT INTO trainer_metrics (trainer_login, full_name, fc, metric_name, metric_value, period, updated_at)
           VALUES (?,?,?,?,?,?,?)""",
        (trainer_login, full_name, fc, metric_name, metric_value, period, _now()),
    )
    conn.commit()
    conn.close()


def get_trainer_metrics(period=None):
    conn = get_db()
    if period:
        rows = conn.execute(
            "SELECT * FROM trainer_metrics WHERE period=? ORDER BY trainer_login, metric_name", (period,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM trainer_metrics ORDER BY period DESC, trainer_login").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ------------------------------------------------------------ ops structure

def add_ops_role(role_title, person_name, reports_to, scope_note, sort_order=0):
    conn = get_db()
    conn.execute(
        """INSERT INTO ops_structure (role_title, person_name, reports_to, scope_note, sort_order)
           VALUES (?,?,?,?,?)""",
        (role_title, person_name, reports_to, scope_note, sort_order),
    )
    conn.commit()
    conn.close()


def get_ops_structure():
    conn = get_db()
    rows = conn.execute("SELECT * FROM ops_structure ORDER BY sort_order, role_title").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_ops_role(role_id):
    conn = get_db()
    conn.execute("DELETE FROM ops_structure WHERE id=?", (role_id,))
    conn.commit()
    conn.close()


# ------------------------------------------------------ L&D Management ----
# Shift-based weekly training plans (Early / Late / Night), the trainings
# catalogue behind them (L&D Settings), and the compliance-driven
# recommendation engine that feeds both the shift boards and the AM Overview.

def week_start_for(anchor=None):
    """Sunday (ISO date string) of the week containing `anchor` (an ISO
    date string, or today if omitted)."""
    if anchor:
        try:
            d = datetime.strptime(anchor[:10], "%Y-%m-%d").date()
        except ValueError:
            d = date.today()
    else:
        d = date.today()
    # Python's weekday(): Mon=0..Sun=6. We want weeks starting Sunday.
    offset = (d.weekday() + 1) % 7
    sunday = d.fromordinal(d.toordinal() - offset)
    return sunday.isoformat()


def week_dates(week_start):
    d = datetime.strptime(week_start, "%Y-%m-%d").date()
    return [d.fromordinal(d.toordinal() + i).isoformat() for i in range(7)]


def iso_calendar_week(week_start):
    """The 'CWnn' label for a Sunday-anchored week_start — uses the
    Thursday of that week to resolve the ISO week number, since ISO
    8601 weeks are Monday-anchored and the Sunday/Monday boundary would
    otherwise occasionally put week_start's own date in the wrong ISO
    week right at a year boundary."""
    d = datetime.strptime(week_start, "%Y-%m-%d").date()
    thursday = d.fromordinal(d.toordinal() + 4)
    return f"CW{thursday.isocalendar()[1]:02d}"


def adjacent_week(week_start, delta_weeks):
    d = datetime.strptime(week_start, "%Y-%m-%d").date()
    return d.fromordinal(d.toordinal() + 7 * delta_weeks).isoformat()


def calendar_week_label(week_start):
    """Friendly calendar-week label — 'Week 33 · Aug 9–15, 2026' — for a
    Sunday-start week_start string. Uses the week's Wednesday to derive
    the ISO week number so it stays stable even though our weeks start
    Sunday rather than the ISO Monday."""
    d = datetime.strptime(week_start, "%Y-%m-%d").date()
    end = d.fromordinal(d.toordinal() + 6)
    week_num = d.fromordinal(d.toordinal() + 3).isocalendar()[1]
    if d.month == end.month:
        span = f"{d.strftime('%b %-d')}\u2013{end.strftime('%-d, %Y')}"
    else:
        span = f"{d.strftime('%b %-d')} \u2013 {end.strftime('%b %-d, %Y')}"
    return f"Week {week_num} \u00b7 {span}"


# --------------------------------------------------------- trainings ------

def add_training(name, category, validity_note):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO trainings (name, category, validity_note, active, created_at) VALUES (?,?,?,1,?)",
        (name, category, validity_note, _now()),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def get_trainings(active_only=False):
    conn = get_db()
    q = "SELECT * FROM trainings"
    if active_only:
        q += " WHERE active=1"
    rows = conn.execute(q + " ORDER BY name").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_training_active(training_id, active):
    conn = get_db()
    conn.execute("UPDATE trainings SET active=? WHERE id=?", (1 if active else 0, training_id))
    conn.commit()
    conn.close()


def update_training(training_id, name, category, validity_note):
    conn = get_db()
    conn.execute(
        "UPDATE trainings SET name=?, category=?, validity_note=? WHERE id=?",
        (name, category, validity_note, training_id),
    )
    conn.commit()
    conn.close()


# ------------------------------------------- training <-> compliance topics
# Which Detailed Topics (from Safety Training Compliance) or DE Tech
# exceptions a given Training session actually serves. Drives both the
# "needs this training" panel and the fit-check when someone's added.

def get_available_topics():
    """Every topic a training can be linked to: Safety Compliance's
    Detailed Topics (from whatever data is loaded) plus the two DE Tech
    exceptions — each tagged with its section so ambiguous topic names
    across sections never collide."""
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT subcategory FROM tracked_items WHERE section='compliance_safety' AND subcategory IS NOT NULL ORDER BY subcategory"
    ).fetchall()
    conn.close()
    topics = [{"section": "compliance_safety", "topic": r["subcategory"]} for r in rows]
    topics += [{"section": "planning_de_tech", "topic": t} for t in DE_TECH_CENTRALLY_SCHEDULED]
    return topics


def set_training_topics(training_id, links):
    """links: list of (section, topic) tuples — replaces whatever was
    linked before."""
    conn = get_db()
    conn.execute("DELETE FROM training_topic_links WHERE training_id=?", (training_id,))
    for section, topic in links:
        conn.execute(
            "INSERT INTO training_topic_links (training_id, section, topic) VALUES (?,?,?) ON CONFLICT (training_id, section, topic) DO NOTHING",
            (training_id, section, topic),
        )
    conn.commit()
    conn.close()


def get_training_topics(training_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT section, topic FROM training_topic_links WHERE training_id=? ORDER BY topic",
        (training_id,),
    ).fetchall()
    conn.close()
    return [(r["section"], r["topic"]) for r in rows]


def check_attendee_fit(training_id, employee_login):
    """Does adding this associate to this training actually make sense,
    given what the training is linked to serve? Three outcomes:
    - No topics linked at all -> nothing to check, silently fine.
    - Associate has an open (gap/risk) record for a linked topic -> fine.
    - Associate's only record(s) for linked topics are already compliant
      -> a soft warning (they might not need it).
    - Associate has NO record at all for any linked topic -> a mismatch:
      this training doesn't appear to serve anything they actually need."""
    topics = get_training_topics(training_id)
    if not topics:
        return {"warning": None, "mismatch": False, "reason": None}

    sections = sorted({s for s, _ in topics})
    topic_set = set(topics)
    rows = get_items(section=sections, employee_login=employee_login)
    rows = [r for r in rows if (r["section"], r.get("subcategory")) in topic_set]

    if not rows:
        topic_names = ", ".join(t for _, t in topics)
        return {
            "warning": None,
            "mismatch": True,
            "reason": f"No record shows this associate needs any of: {topic_names}.",
        }

    gap_rows = [r for r in rows if status_bucket(r["status"]) in ("risk", "gap")]
    if gap_rows:
        return {"warning": None, "mismatch": False, "reason": None}

    compliant = rows[0]
    due = compliant.get("due_date")
    msg = f"This associate might not need this training — already compliant on '{compliant.get('subcategory')}'"
    msg += f", valid until {due}." if due else "."
    return {"warning": msg, "mismatch": False, "reason": None}


# ------------------------------------------------------ training slots ----

def add_training_slot(shift, week_start, day_index, training_id, start_time,
                       capacity, instructor, room, notes, created_by, status="approved", target_topic=None, metric_key=None):
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO training_slots
           (shift, week_start, day_index, training_id, start_time, capacity,
            instructor, room, notes, created_by, created_at, status, target_topic, metric_key)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (shift, week_start, day_index, training_id or None, start_time,
         capacity or None, instructor, room, notes, created_by, _now(), status, target_topic, metric_key),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def generate_trainer_draft(metric_key, shift, week_start, created_by, capacity=8, min_capacity=None):
    """Builds a DRAFT weekly plan for one Trainer-planned metric (see
    TRAINER_PLANNED_METRICS — Safety Compliance in full, or DE Tech's
    two centrally-scheduled topics) for one shift — groups everyone
    currently overdue/gapped on each topic into slots of up to
    `capacity` people, spread round-robin across Monday-Friday so no
    single day is overloaded. A chunk smaller than min_capacity (see
    get_trainer_draft_min_capacity) is NOT turned into its own slot —
    running a session for one or two people isn't worth an instructor's
    time, so those people stay unscheduled and get picked up
    automatically the next time this runs, once enough of them have
    accumulated. Each slot is linked to the trainings catalog entry
    covering its topic when one exists (see find_training_id_for_topic),
    so it shows a real name instead of 'Untitled training.' No
    start_time is set — that's deliberately left for the Trainer to
    decide during review (see approve_draft_slot). Only ever adds new
    draft slots for people not already scheduled somewhere this
    week/shift (draft or approved) — re-running this after a Trainer
    has already started editing a previous draft, or after new people
    become overdue mid-week, adds only the new gaps rather than
    duplicating anyone. Discarding an unwanted previous draft is a
    separate, explicit action.
    Returns (created_slot_ids, held_back_count) — held_back_count is how
    many people were left unscheduled for being under min_capacity."""
    min_capacity = get_trainer_draft_min_capacity() if min_capacity is None else min_capacity
    sections, topic_filter = TRAINER_PLANNED_METRICS[metric_key]
    people = get_trainer_planned_gaps(sections, topic_filter=topic_filter).get(shift, [])
    if not people:
        return [], 0

    # Exclude anyone already scheduled (draft or approved) this week/shift
    # — otherwise re-running this after new people become overdue would
    # duplicate everyone already in a slot from the first run.
    conn = get_db()
    already_scheduled = {
        r["employee_login"] for r in conn.execute(
            """SELECT DISTINCT sa.employee_login FROM slot_attendees sa
               JOIN training_slots ts ON ts.id = sa.slot_id
               WHERE ts.week_start=? AND ts.shift=?""",
            (week_start, shift),
        ).fetchall()
    }
    conn.close()
    people = [p for p in people if p["employee_login"] not in already_scheduled]
    if not people:
        return [], 0

    by_topic = {}
    for p in people:
        by_topic.setdefault(p["topic"], []).append(p)

    created_slot_ids = []
    held_back_count = 0
    day_cursor = 0
    for topic, topic_people in sorted(by_topic.items()):
        training_id = find_training_id_for_topic(sections, topic)
        for i in range(0, len(topic_people), capacity):
            chunk = topic_people[i:i + capacity]
            if len(chunk) < min_capacity:
                held_back_count += len(chunk)
                continue
            day_index = day_cursor % 5  # Monday-Friday only, by default
            day_cursor += 1
            slot_id = add_training_slot(
                shift=shift, week_start=week_start, day_index=day_index,
                training_id=training_id, start_time=None, capacity=capacity,
                instructor=None, room=None,
                notes=f"Auto-generated draft — {len(chunk)} associate(s) overdue on {topic}",
                created_by=created_by, status="draft", target_topic=topic, metric_key=metric_key,
            )
            created_slot_ids.append(slot_id)
            conn = get_db()
            for person in chunk:
                conn.execute(
                    """INSERT INTO slot_attendees (slot_id, employee_login, full_name, fc, added_by, added_at)
                       VALUES (?,?,?,?,?,?)""",
                    (slot_id, person["employee_login"], person["full_name"], None, created_by, _now()),
                )
            conn.commit()
            conn.close()
    return created_slot_ids, held_back_count



def get_draft_training_slots(week_start, shift=None, metric_key=None):
    """Draft (not yet Trainer-approved) slots for a week, same shape as
    get_training_slots — for the Trainer review screen. Pass metric_key
    to narrow to one Trainer-planned metric (e.g. 'safety_compliance'
    vs 'de_tech') so each metric's review section only shows its own
    drafts."""
    conn = get_db()
    q = """SELECT ts.* FROM training_slots ts WHERE ts.week_start=? AND ts.status='draft'"""
    params = [week_start]
    if shift:
        q += " AND ts.shift=?"
        params.append(shift)
    if metric_key:
        q += " AND ts.metric_key=?"
        params.append(metric_key)
    q += " ORDER BY ts.day_index, ts.id"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    for r in rows:
        r["attendees"] = [dict(a) for a in conn.execute(
            "SELECT * FROM slot_attendees WHERE slot_id=? ORDER BY full_name", (r["id"],)
        ).fetchall()]
    conn.close()
    return rows


def approve_draft_slot(slot_id, start_time, approved_by, instructor=None, capacity=None, room=None):
    """A Trainer approving one draft slot — requires the actual time to
    be set (the one piece of this the algorithm deliberately leaves
    blank), and flips it from 'draft' to 'approved' so it becomes
    visible everywhere a normal training slot is (the Weekly Training
    Plan board, and any Area Manager-facing view of available Trainer
    slots). Who approved it is tracked separately in approved_by — it
    must never overwrite instructor, which is a different person (the
    actual Ambassador/instructor running the session, if the Trainer
    sets one), not whoever clicked Approve."""
    if not (start_time or "").strip():
        raise ValueError("A start time is required to approve a slot.")
    conn = get_db()
    sets = ["status='approved'", "start_time=?", "approved_by=?"]
    params = [start_time.strip(), approved_by]
    if instructor is not None:
        sets.append("instructor=?")
        params.append(instructor or None)
    if capacity is not None:
        sets.append("capacity=?")
        params.append(capacity)
    if room is not None:
        sets.append("room=?")
        params.append(room or None)
    params.append(slot_id)
    conn.execute(
        f"UPDATE training_slots SET {', '.join(sets)} WHERE id=? AND status='draft'",
        params,
    )
    conn.commit()
    conn.close()


def discard_draft_slot(slot_id):
    """Removes one draft slot (and its attendees) entirely — for a
    Trainer who edits a draft down to nothing useful, e.g. splitting an
    over-full slot by discarding it and creating two smaller ones by
    hand instead."""
    conn = get_db()
    conn.execute("DELETE FROM slot_attendees WHERE slot_id=?", (slot_id,))
    conn.execute("DELETE FROM training_slots WHERE id=? AND status='draft'", (slot_id,))
    conn.commit()
    conn.close()


def get_training_slots(week_start, shift=None):
    """Slots for a week (optionally one shift), each with its training name
    and its enrolled attendees attached. Only ever returns 'approved'
    slots — a Trainer's still-in-review draft must never show up on the
    normal Weekly Training Plan board or any Area Manager-facing view;
    see get_draft_training_slots for the Trainer's own review screen."""
    conn = get_db()
    q = """SELECT ts.*, t.name as training_name, t.category as training_category
           FROM training_slots ts LEFT JOIN trainings t ON t.id = ts.training_id
           WHERE ts.week_start = ? AND ts.status = 'approved'"""
    params = [week_start]
    if shift:
        q += " AND ts.shift = ?"
        params.append(shift)
    rows = conn.execute(q + " ORDER BY ts.day_index, ts.start_time", params).fetchall()
    slots = [dict(r) for r in rows]
    if slots:
        ids = [s["id"] for s in slots]
        att_rows = conn.execute(
            f"SELECT * FROM slot_attendees WHERE slot_id IN ({','.join('?'*len(ids))}) ORDER BY full_name",
            ids,
        ).fetchall()
        by_slot = {}
        for r in att_rows:
            by_slot.setdefault(r["slot_id"], []).append(dict(r))
        for s in slots:
            s["attendees"] = by_slot.get(s["id"], [])
    conn.close()
    return slots


def get_training_slot(slot_id):
    conn = get_db()
    row = conn.execute(
        """SELECT ts.*, t.name as training_name FROM training_slots ts
           LEFT JOIN trainings t ON t.id = ts.training_id WHERE ts.id=?""",
        (slot_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def edit_training_slot(slot_id, training_id=None, start_time=None, capacity=None, instructor=None, room=None, notes=None):
    """Updates an existing slot's own details in place — any argument
    left as None is left unchanged, so a caller only needs to pass the
    fields actually being edited. Works on a slot in any status
    (draft or approved); editing a draft this way is a valid
    alternative to discarding and letting the next generator run
    recreate it."""
    conn = get_db()
    sets, params = [], []
    if training_id is not None:
        sets.append("training_id=?"); params.append(training_id or None)
    if start_time is not None:
        sets.append("start_time=?"); params.append(start_time or None)
    if capacity is not None:
        sets.append("capacity=?"); params.append(capacity or None)
    if instructor is not None:
        sets.append("instructor=?"); params.append(instructor or None)
    if room is not None:
        sets.append("room=?"); params.append(room or None)
    if notes is not None:
        sets.append("notes=?"); params.append(notes or None)
    if not sets:
        conn.close()
        return
    params.append(slot_id)
    conn.execute(f"UPDATE training_slots SET {', '.join(sets)} WHERE id=?", params)
    conn.commit()
    conn.close()


def delete_training_slot(slot_id):
    conn = get_db()
    conn.execute("DELETE FROM slot_attendees WHERE slot_id=?", (slot_id,))
    conn.execute("DELETE FROM training_slots WHERE id=?", (slot_id,))
    conn.commit()
    conn.close()


def add_slot_attendee(slot_id, employee_login, full_name, fc, added_by, flagged=False, flag_reason=None):
    """Returns (attendee_id, was_new) — was_new is False when this person
    was already enrolled in this exact slot, so callers can avoid drawing
    a second chip/row for a no-op duplicate add (the actual bug behind
    'double enrol doesn't show until refresh': the DB correctly ignored
    the duplicate, but the UI didn't know that and drew a phantom chip
    anyway)."""
    conn = get_db()
    existing = conn.execute(
        "SELECT id FROM slot_attendees WHERE slot_id=? AND employee_login=?",
        (slot_id, employee_login),
    ).fetchone()
    if existing:
        conn.close()
        return existing["id"], False
    conn.execute(
        """INSERT INTO slot_attendees
           (slot_id, employee_login, full_name, fc, added_by, added_at, flagged, flag_reason)
           VALUES (?,?,?,?,?,?,?,?)""",
        (slot_id, employee_login, full_name, fc, added_by, _now(), 1 if flagged else 0, flag_reason),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM slot_attendees WHERE slot_id=? AND employee_login=?",
        (slot_id, employee_login),
    ).fetchone()
    conn.close()
    return (row["id"] if row else None), True


def get_planned_lookup(week_start):
    """(employee_login, section, topic) -> {attendee_id, day_index,
    start_time, flagged, flag_reason} for everyone already enrolled
    somewhere this week in a slot whose training serves that topic.

    This is the single source of truth 'planned' state everywhere reads
    from — the AM Overview needs-list, the Safety Compliance drill-down,
    and a slot's own needs-training panel all key off the same lookup, so
    enrolling someone from any one of them is immediately reflected in
    all the others (previously each screen had its own bespoke check, so
    an enrolment made in one place silently didn't show up in another
    until a full page reload)."""
    conn = get_db()
    rows = conn.execute(
        """SELECT sa.id as attendee_id, sa.employee_login, ts.day_index, ts.start_time,
                  sa.flagged, sa.flag_reason, ttl.section, ttl.topic
           FROM slot_attendees sa
           JOIN training_slots ts ON ts.id = sa.slot_id
           JOIN training_topic_links ttl ON ttl.training_id = ts.training_id
           WHERE ts.week_start = ?""",
        (week_start,),
    ).fetchall()
    conn.close()
    lookup = {}
    for r in rows:
        key = (r["employee_login"], r["section"], r["topic"])
        lookup[key] = {
            "attendee_id": r["attendee_id"], "day_index": r["day_index"], "start_time": r["start_time"],
            "flagged": bool(r["flagged"]), "flag_reason": r["flag_reason"],
        }
    return lookup


def attach_planned_state(items, week_start, lookup=None):
    """Enriches a list of tracked_items-like dicts (each needs employee_login,
    section, subcategory) with planned_* fields from get_planned_lookup."""
    lookup = lookup if lookup is not None else get_planned_lookup(week_start)
    for it in items:
        key = (it.get("employee_login"), it.get("section"), it.get("subcategory"))
        p = lookup.get(key)
        it["planned_attendee_id"] = p["attendee_id"] if p else None
        it["planned_day_index"] = p["day_index"] if p else None
        it["planned_start_time"] = p["start_time"] if p else None
        it["planned_flagged"] = p["flagged"] if p else False
        it["planned_flag_reason"] = p["flag_reason"] if p else None
    return items


def get_needs_training_for_slot(slot_id, scope_am=None, scope_shift=None, within_days=60):
    """Associates who need the training a given slot is offering, most
    overdue first, capped to a 60-day-out horizon. Scoped either to one
    manager's own team (scope_am) or to a whole shift regardless of
    manager (scope_shift) — never both. Each result also carries whether
    they're already scheduled somewhere this week for this same training,
    and if so, whether that placement was flagged."""
    slot = get_training_slot(slot_id)
    if not slot or not slot.get("training_id"):
        return []
    topics = get_training_topics(slot["training_id"])
    if not topics:
        return []

    sections = sorted({s for s, _ in topics})
    topic_set = set(topics)
    today = date.today()
    horizon_days = within_days

    rows = get_items(section=sections, am_login=scope_am)
    if scope_shift:
        rows = [r for r in rows if r.get("shift") == scope_shift]
    rows = [r for r in rows if (r["section"], r.get("subcategory")) in topic_set]

    out = []
    for r in rows:
        if status_bucket(r["status"]) not in ("risk", "gap"):
            continue
        days = None
        if r.get("due_date"):
            try:
                d = datetime.strptime(r["due_date"][:10], "%Y-%m-%d").date()
                days = (d - today).days
            except ValueError:
                days = None
        if days is not None and days > horizon_days:
            continue
        r = dict(r)
        r["days_to_due"] = days
        out.append(r)
    out.sort(key=lambda r: (r["days_to_due"] if r["days_to_due"] is not None else 999999))

    return attach_planned_state(out, slot["week_start"])


def get_planned_calendar(week_start, am_login=None):
    """Sun–Sat view of who's planned into what this week — the AM Overview
    Planning tab's calendar. Scoped to one manager's own associates via a
    join against org_map (which is where an associate's am_login actually
    lives — slot_attendees itself doesn't store it), or org-wide if no
    am_login is given (OM/SOM/admin with nothing picked)."""
    conn = get_db()
    q = """SELECT ts.day_index, ts.start_time, ts.shift, ts.training_id,
                  t.name as training_name, sa.employee_login, sa.full_name,
                  sa.flagged, sa.flag_reason, om.am_login
           FROM training_slots ts
           LEFT JOIN trainings t ON t.id = ts.training_id
           JOIN slot_attendees sa ON sa.slot_id = ts.id
           LEFT JOIN org_map om ON om.employee_login = sa.employee_login
           WHERE ts.week_start = ?"""
    params = [week_start]
    if am_login:
        if isinstance(am_login, (list, tuple)):
            q += f" AND om.am_login IN ({','.join('?' * len(am_login))})"
            params.extend(am_login)
        else:
            q += " AND om.am_login = ?"
            params.append(am_login)
    rows = conn.execute(q + " ORDER BY ts.day_index, ts.start_time", params).fetchall()
    conn.close()

    calendar = {i: {} for i in range(7)}
    for r in rows:
        day = calendar[r["day_index"]]
        key = (r["training_id"], r["start_time"], r["shift"])
        session = day.setdefault(key, {
            "training_name": r["training_name"] or "Untitled training",
            "start_time": r["start_time"],
            "shift": r["shift"],
            "attendees": [],
        })
        session["attendees"].append({
            "employee_login": r["employee_login"],
            "full_name": r["full_name"],
            "flagged": bool(r["flagged"]),
            "flag_reason": r["flag_reason"],
        })
    return {day: sorted(sessions.values(), key=lambda s: s["start_time"] or "") for day, sessions in calendar.items()}


def remove_slot_attendee(attendee_id):
    conn = get_db()
    conn.execute("DELETE FROM slot_attendees WHERE id=?", (attendee_id,))
    conn.commit()
    conn.close()


def remove_slot_attendee_by_login(slot_id, employee_login):
    """Same as remove_slot_attendee, but keyed by (slot_id, login) rather
    than the attendee row's own id — for the draft-review screen, where
    the login is what's already on hand from the roster list."""
    conn = get_db()
    conn.execute(
        "DELETE FROM slot_attendees WHERE slot_id=? AND employee_login=?",
        (slot_id, employee_login),
    )
    conn.commit()
    conn.close()


# ------------------------------------------------- compliance gaps / recs -

def get_compliance_gaps(am_login=None, fc=None, limit=None, week_start=None):
    """Associates with an at-risk or gapped record in something L&D
    actually schedules via the Weekly Training Plan — Safety Compliance,
    plus the two DE Tech trainings that are centrally offered despite DE
    Tech generally being the managers' own responsibility on the floor.
    Most urgent (soonest/most-overdue expiry) first. Pass week_start to
    also get each item's planned_* fields (see attach_planned_state) so
    UIs built on this can show "Planned for X" instead of a raw due date
    for anyone already enrolled somewhere this week."""
    items = get_items(section="compliance_safety", am_login=am_login, fc=fc)
    de_tech_items = [
        it for it in get_items(section="planning_de_tech", am_login=am_login, fc=fc)
        if it.get("subcategory") in DE_TECH_CENTRALLY_SCHEDULED
    ]
    items = items + de_tech_items
    today = date.today()
    out = []
    for it in items:
        if status_bucket(it["status"]) not in ("risk", "gap"):
            continue
        days = None
        if it.get("due_date"):
            try:
                d = datetime.strptime(it["due_date"][:10], "%Y-%m-%d").date()
                days = (d - today).days
            except ValueError:
                days = None
        it = dict(it)
        it["days_to_expiry"] = days
        out.append(it)
    out.sort(key=lambda r: (r["days_to_expiry"] if r["days_to_expiry"] is not None else 999999))
    if limit:
        out = out[:limit]
    if week_start:
        attach_planned_state(out, week_start)
    return out


def get_recommended_for_week(week_start, am_login=None, fc=None, top_n=15):
    """Compliance gaps not yet enrolled in any slot this week for a matching
    topic — i.e. who L&D should actually plan this week to stay compliant."""
    gaps = get_compliance_gaps(am_login=am_login, fc=fc)
    conn = get_db()
    rows = conn.execute(
        """SELECT sa.employee_login, t.name as training_name
           FROM slot_attendees sa
           JOIN training_slots ts ON ts.id = sa.slot_id
           LEFT JOIN trainings t ON t.id = ts.training_id
           WHERE ts.week_start = ?""",
        (week_start,),
    ).fetchall()
    conn.close()
    scheduled = {(r["employee_login"], (r["training_name"] or "").strip().lower()) for r in rows}
    recs = [
        g for g in gaps
        if (g["employee_login"], (g.get("subcategory") or "").strip().lower()) not in scheduled
    ]
    return recs[:top_n]


def get_weekly_training_recommendations(week_start, fc=None, top_n=5):
    """Per shift, which trainings L&D should offer that week — ranked by
    how many people currently have an open (gap/risk) record for it,
    excluding anything already scheduled that week for that shift. Each
    recommendation also breaks down how many of those people are already
    expired/not compliant vs. still within the 60-day runway."""
    gaps = get_compliance_gaps(fc=fc)
    groups = {}
    for g in gaps:
        shift = g.get("shift")
        if not shift:
            continue
        key = (shift, g.get("subcategory"))
        grp = groups.setdefault(key, {"employees": set(), "expired": 0, "due_60": 0, "no_date": 0})
        if g["employee_login"] in grp["employees"]:
            continue
        grp["employees"].add(g["employee_login"])
        days = g.get("days_to_expiry")
        if days is None:
            grp["no_date"] += 1
        elif days < 0:
            grp["expired"] += 1
        elif days <= 60:
            grp["due_60"] += 1

    conn = get_db()
    rows = conn.execute(
        """SELECT ts.shift, t.name as training_name
           FROM training_slots ts LEFT JOIN trainings t ON t.id = ts.training_id
           WHERE ts.week_start = ?""",
        (week_start,),
    ).fetchall()
    conn.close()
    scheduled = {(r["shift"], (r["training_name"] or "").strip().lower()) for r in rows}

    recs = {}
    for shift_key in SHIFTS:
        shift_items = [
            {
                "training": topic,
                "open_count": len(grp["employees"]),
                "expired_count": grp["expired"],
                "due_60_count": grp["due_60"],
                "no_date_count": grp["no_date"],
            }
            for (shift, topic), grp in groups.items()
            if shift == shift_key and (shift_key, (topic or "").strip().lower()) not in scheduled
        ]
        shift_items.sort(key=lambda r: -r["open_count"])
        recs[shift_key] = shift_items[:top_n]
    return recs


# ---------------------------------------------------- trainers / AM assignment ----
# Trainers are L&D's own org (an external consulting function relative to
# Operations). Each trainer is responsible for a set of Area Managers, who
# sit in the separate Operations org (AM / OM / Senior OM). This mapping
# drives the Trainer Overview roll-up.

def add_trainer(login, full_name):
    conn = get_db()
    conn.execute(
        "INSERT INTO trainers (login, full_name, created_at) VALUES (?,?,?) "
        "ON CONFLICT(login) DO UPDATE SET full_name=excluded.full_name",
        (login, full_name, _now()),
    )
    conn.commit()
    conn.close()


def delete_trainer(login):
    conn = get_db()
    conn.execute("DELETE FROM trainer_am_assignments WHERE trainer_login=?", (login,))
    conn.execute("DELETE FROM trainers WHERE login=?", (login,))
    conn.commit()
    conn.close()


def get_trainers():
    """Only ever returns logins that currently hold the Trainer role — a
    role revoke or change to something else quietly drops them from this
    roster (and from being assignable) without deleting their historical
    trainers-table row or past AM assignments."""
    conn = get_db()
    rows = conn.execute(
        """SELECT t.login, t.full_name FROM trainers t
           JOIN user_roles ur ON ur.login = t.login AND ur.role = 'trainer'
           ORDER BY t.login"""
    ).fetchall()
    trainers = [dict(r) for r in rows]
    for t in trainers:
        t["ams"] = get_ams_for_trainer(t["login"])
    conn.close()
    return trainers


def get_all_assigned_ams():
    """Every AM login that has ANY trainer at all, across the whole roster
    — used to compute who's still uncovered."""
    conn = get_db()
    rows = conn.execute("SELECT DISTINCT am_login FROM trainer_am_assignments").fetchall()
    conn.close()
    return {r["am_login"] for r in rows}


# ------------------------------------------------------ ambassadors -------

def add_ambassador(department, shift, login, full_name, added_by, is_process=True, is_indirect_roles=False):
    department = normalize_department(department)
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO ambassadors (department, shift, login, full_name, active, added_by, added_at,
                                     is_process_ambassador, is_indirect_roles_ambassador)
           VALUES (?,?,?,?,1,?,?,?,?)""",
        (department, shift, login.strip(), (full_name or "").strip() or None, added_by, _now(),
         1 if is_process else 0, 1 if is_indirect_roles else 0),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def set_ambassador_types(ambassador_id, is_process, is_indirect_roles):
    conn = get_db()
    conn.execute(
        "UPDATE ambassadors SET is_process_ambassador=?, is_indirect_roles_ambassador=? WHERE id=?",
        (1 if is_process else 0, 1 if is_indirect_roles else 0, ambassador_id),
    )
    conn.commit()
    conn.close()


def get_ambassador_indirect_roles(ambassador_id):
    """The specific Indirect Roles this ambassador is set up to train —
    each with the role's section/label from ir_role_config, since a bare
    ID isn't meaningful to show anyone."""
    conn = get_db()
    rows = conn.execute(
        """SELECT air.ir_role_config_id as role_id, irc.section, irc.role
           FROM ambassador_indirect_roles air
           JOIN ir_role_config irc ON irc.id = air.ir_role_config_id
           WHERE air.ambassador_id=? ORDER BY irc.section, irc.role""",
        (ambassador_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_ambassador_indirect_roles(ambassador_id, role_config_ids, assigned_by):
    """Replaces the full set of Indirect Roles this ambassador trains —
    the assignment UI resubmits the whole selection each time, matching
    how every other multi-select assignment in this app works."""
    conn = get_db()
    conn.execute("DELETE FROM ambassador_indirect_roles WHERE ambassador_id=?", (ambassador_id,))
    now = _now()
    for role_id in role_config_ids:
        conn.execute(
            "INSERT INTO ambassador_indirect_roles (ambassador_id, ir_role_config_id, assigned_by, assigned_at) VALUES (?,?,?,?)",
            (ambassador_id, role_id, assigned_by, now),
        )
    conn.commit()
    conn.close()


def get_indirect_roles_ambassadors(department=None, shift=None):
    """Every active ambassador flagged as an Indirect Roles ambassador,
    with the specific roles each is set up to train — the data behind
    the 'Indirect Roles Ambassadors' tab. Optionally narrowed to one
    department and/or shift."""
    conn = get_db()
    q = "SELECT * FROM ambassadors WHERE active=1 AND is_indirect_roles_ambassador=1"
    params = []
    if department:
        q += " AND department=?"
        params.append(normalize_department(department))
    if shift:
        q += " AND shift=?"
        params.append(shift)
    q += " ORDER BY department, full_name, login"
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    conn.close()
    for a in rows:
        a["ir_roles"] = get_ambassador_indirect_roles(a["id"])
    return rows


def get_xt_employee_name(login):
    """Most recent known full name for a login, from the hours-on-function
    data — used to auto-fill the Add Ambassador form as soon as a login
    matching someone in that data is typed in."""
    login = (login or "").strip()
    if not login:
        return None
    conn = get_db()
    row = conn.execute(
        "SELECT full_name FROM xt_hours WHERE lower(employee_login)=? AND full_name IS NOT NULL "
        "ORDER BY updated_at DESC LIMIT 1",
        (login.lower(),),
    ).fetchone()
    conn.close()
    return row["full_name"] if row else None


def get_ambassador_process_hours(login, department):
    """This ambassador's last-60-day hours on each process tracked for
    their department (ambassador_process_definitions, admin-editable via
    Ambassador Definitions) — a process they were never trained on at
    all shows as 0, not missing, so it's flagged the same as a too-low
    number. Returns [] for a department with no processes defined."""
    processes = get_ambassador_processes_by_department().get(normalize_department(department))
    if not processes or not login:
        return []
    conn = get_db()
    placeholders = ",".join("?" * len(processes))
    rows = conn.execute(
        f"""SELECT merged_function, hours_60 FROM xt_hours
            WHERE lower(employee_login)=? AND lower(merged_function) IN ({placeholders})""",
        [login.strip().lower()] + [p.lower() for p in processes],
    ).fetchall()
    conn.close()
    by_lower = {}
    for r in rows:
        key = r["merged_function"].lower()
        by_lower[key] = (by_lower.get(key) or 0) + (r["hours_60"] or 0)
    out = []
    for p in processes:
        hrs = by_lower.get(p.lower())
        threshold = ambassador_process_threshold(p)
        out.append({
            "process": p,
            "hours_60": hrs,
            "required_hours": threshold,
            "flagged": hrs is None or hrs < threshold,
        })
    return out


def get_ambassador_readiness_summary(department, shift):
    """Whether each active ambassador in this department+shift has
    reached 20 hours on EVERY one of their tracked processes.
    An ambassador whose department has no tracked process list
    (AMBASSADOR_DEPT_PROCESSES has no entry — Ship Dock, ICQA) isn't
    counted either way, since there's nothing to check them against.
    Each ambassador carries their own meeting attendance record, and the
    summary carries the department+shift's pooled average attendance
    rate (attended / recorded meetings, across everyone with at least
    one recorded meeting). Scoped to Process Ambassadors specifically,
    same reasoning as get_ambassador_gap_summary — this is about
    process-training readiness."""
    department = normalize_department(department)
    roster = get_ambassadors(shift, department=department, ambassador_type="process")
    ambassadors = roster.get(department, [])
    ready, not_ready = [], []
    total_attended = total_meetings = 0
    for a in ambassadors:
        procs = a.get("process_hours") or get_ambassador_process_hours(a["login"], department)
        if not procs:
            continue
        a = dict(a)
        a["processes"] = procs
        attendance = get_ambassador_attendance_summary(a["id"])
        a["attendance"] = attendance
        total_attended += attendance["attended"]
        total_meetings += attendance["total"]
        if all(not p["flagged"] for p in procs):
            ready.append(a)
        else:
            not_ready.append(a)
    avg_attendance_pct = round(100 * total_attended / total_meetings) if total_meetings > 0 else None
    return {
        "ready": ready, "not_ready": not_ready, "total": len(ready) + len(not_ready),
        "avg_attendance_pct": avg_attendance_pct,
    }


def delist_ambassador(ambassador_id, delisted_by):
    """Soft-delist — keeps the row (and any meeting attendance history
    tied to it) rather than deleting it outright."""
    conn = get_db()
    conn.execute(
        "UPDATE ambassadors SET active=0, delisted_by=?, delisted_at=? WHERE id=?",
        (delisted_by, _now(), ambassador_id),
    )
    conn.commit()
    conn.close()


def relist_ambassador(ambassador_id, added_by):
    conn = get_db()
    conn.execute(
        "UPDATE ambassadors SET active=1, delisted_by=NULL, delisted_at=NULL, added_by=?, added_at=? WHERE id=?",
        (added_by, _now(), ambassador_id),
    )
    conn.commit()
    conn.close()


def get_ambassador_targets():
    """department -> {shift: target}, for the Definitions page's editable
    table — every department/shift combo always has a row after seeding,
    so this is never sparse."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM ambassador_targets").fetchall()
    conn.close()
    out = {d: {} for d in AMBASSADOR_DEPARTMENTS}
    for r in rows:
        out.setdefault(r["department"], {})[r["shift"]] = r["target"]
    return out


def bulk_set_ambassador_targets(rows):
    """rows: list of (department, shift, target) — the Definitions
    page\'s single \'Save all changes\' button writes every cell in one
    call."""
    conn = get_db()
    for department, shift, target in rows:
        conn.execute(
            "INSERT INTO ambassador_targets (department, shift, target) VALUES (?,?,?) "
            "ON CONFLICT (department, shift) DO UPDATE SET target=excluded.target",
            (department, shift, target),
        )
    conn.commit()
    conn.close()


@request_memoize
def get_ambassador_gap_summary(shift):
    """Every department's current active Process-Ambassador headcount
    vs its target for this shift, plus the gap (current - target;
    negative = short). The gap-summary strip under the shift toggle,
    and the basis for the Ambassador Availability scorecard tile —
    scoped to Process Ambassadors specifically, since this target is
    about process-training coverage; an Indirect-Roles-only ambassador
    doesn't count toward it. Ambassador rows stored under an informal
    department alias (Chutings, IC/QA/CS, ...) still get counted
    toward their canonical department here."""
    conn = get_db()
    counts = {}
    for r in conn.execute(
        "SELECT department, COUNT(*) as n FROM ambassadors WHERE shift=? AND active=1 AND is_process_ambassador=1 GROUP BY department", (shift,)
    ).fetchall():
        canonical = normalize_department(r["department"])
        counts[canonical] = counts.get(canonical, 0) + r["n"]
    targets = {r["department"]: r["target"] for r in conn.execute(
        "SELECT department, target FROM ambassador_targets WHERE shift=?", (shift,)
    ).fetchall()}
    conn.close()
    out = []
    for d in AMBASSADOR_DEPARTMENTS:
        current = counts.get(d, 0)
        target = targets.get(d, 0)
        out.append({"department": d, "shift": shift, "current": current, "target": target, "gap": current - target})
    return out


def get_ambassador_attendance_summary(ambassador_id):
    """\'attended X of Y recorded meetings\' for one ambassador — the
    Meeting Attendance column on the Ambassador Availability drill-down."""
    conn = get_db()
    rows = conn.execute(
        "SELECT attended FROM ambassador_meeting_attendance WHERE ambassador_id=? ORDER BY recorded_at DESC",
        (ambassador_id,),
    ).fetchall()
    conn.close()
    total = len(rows)
    attended = sum(1 for r in rows if r["attended"])
    return {"attended": attended, "total": total}


def get_ambassadors(shift, department=None, active_only=True, ambassador_type=None):
    """Ambassador roster for a shift, grouped by department (in the
    fixed AMBASSADOR_DEPARTMENTS order) — each entry the list of
    ambassadors for that department. department is normalized before
    querying, and matches against every known alias of it too (an
    ambassador stored under an informal name like 'Chutings' still
    needs to show up when someone asks for 'AFE'). ambassador_type
    narrows to 'process' or 'indirect_roles' — an ambassador can be
    both, so this only excludes someone who is genuinely neither."""
    raw = _ambassadors_by_department(shift, department, active_only, ambassador_type)
    # A fresh copy per caller: the read behind it is memoized for the
    # request (the ranking page asks for the same shift and department
    # once per manager) and the Ambassador cards annotate what they are
    # given.
    return {dept: [dict(a) for a in people] for dept, people in raw.items()}


@request_memoize
def _ambassadors_by_department(shift, department=None, active_only=True, ambassador_type=None):
    conn = get_db()
    hp_group = department_group(normalize_department(department)) if department else None
    q = "SELECT * FROM ambassadors WHERE shift=?"
    params = [shift]
    if hp_group:
        q += f" AND department IN ({','.join('?' * len(hp_group))})"
        params += list(hp_group)
    if active_only:
        q += " AND active=1"
    if ambassador_type == "process":
        q += " AND is_process_ambassador=1"
    elif ambassador_type == "indirect_roles":
        q += " AND is_indirect_roles_ambassador=1"
    q += " ORDER BY department, full_name, login"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    by_dept = {d: [] for d in AMBASSADOR_DEPARTMENTS}
    for r in rows:
        a = dict(r)
        a["process_hours"] = get_ambassador_process_hours(a["login"], a["department"])
        by_dept.setdefault(normalize_department(a["department"]), []).append(a)
    return by_dept


def get_ambassadors_for_departments(shift, departments, active_only=True):
    """Flat list (not grouped) of active ambassadors across a set of
    departments for one shift — what a combined meeting group needs."""
    conn = get_db()
    placeholders = ",".join("?" * len(departments))
    q = f"SELECT * FROM ambassadors WHERE shift=? AND department IN ({placeholders})"
    params = [shift] + list(departments)
    if active_only:
        q += " AND active=1"
    q += " ORDER BY department, full_name, login"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_ambassador(ambassador_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM ambassadors WHERE id=?", (ambassador_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_or_create_ambassador_meeting(week_start, shift, group_key, created_by):
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM ambassador_meetings WHERE week_start=? AND shift=? AND group_key=?",
        (week_start, shift, group_key),
    ).fetchone()
    if row:
        conn.close()
        return row["id"]
    cur = conn.execute(
        "INSERT INTO ambassador_meetings (week_start, shift, group_key, created_by, created_at, status) VALUES (?,?,?,?,?,'held')",
        (week_start, shift, group_key, created_by, _now()),
    )
    meeting_id = cur.lastrowid
    conn.commit()
    conn.close()
    return meeting_id


def get_ambassador_meeting_roster(week_start, shift, group_key):
    """Every active ambassador in this meeting group's departments (for
    this shift), each carrying their attendance row for this specific
    week if one's been recorded yet — the shape the attendance-marking
    UI needs. Doesn't write anything; the meeting row itself is only
    created when attendance, notes, cancellation, or a document is
    actually saved."""
    label, depts = AMBASSADOR_MEETING_GROUP_MAP[group_key]
    ambassadors = get_ambassadors_for_departments(shift, depts)
    conn = get_db()
    meeting_row = conn.execute(
        "SELECT * FROM ambassador_meetings WHERE week_start=? AND shift=? AND group_key=?",
        (week_start, shift, group_key),
    ).fetchone()
    attendance_by_amb = {}
    meeting = None
    documents = []
    if meeting_row:
        meeting = dict(meeting_row)
        rows = conn.execute(
            "SELECT * FROM ambassador_meeting_attendance WHERE meeting_id=?", (meeting["id"],)
        ).fetchall()
        attendance_by_amb = {r["ambassador_id"]: dict(r) for r in rows}
        doc_rows = conn.execute(
            "SELECT * FROM ambassador_meeting_documents WHERE meeting_id=? ORDER BY uploaded_at DESC", (meeting["id"],)
        ).fetchall()
        documents = [dict(r) for r in doc_rows]
    conn.close()
    for a in ambassadors:
        a["attendance"] = attendance_by_amb.get(a["id"])
    return {
        "label": label, "departments": depts, "meeting": meeting,
        "meeting_id": meeting["id"] if meeting else None,
        "status": meeting["status"] if meeting else "held",
        "ambassadors": ambassadors, "documents": documents,
    }


def set_ambassador_attendance(week_start, shift, group_key, ambassador_id, attendance_status, notes, recorded_by):
    ambassador = get_ambassador(ambassador_id)
    if not ambassador:
        return
    meeting_id = get_or_create_ambassador_meeting(week_start, shift, group_key, recorded_by)
    conn = get_db()
    conn.execute(
        """INSERT INTO ambassador_meeting_attendance
               (meeting_id, ambassador_id, login, full_name, department, attended, attendance_status, notes, recorded_by, recorded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(meeting_id, ambassador_id) DO UPDATE SET
               attended=excluded.attended, attendance_status=excluded.attendance_status, notes=excluded.notes,
               recorded_by=excluded.recorded_by, recorded_at=excluded.recorded_at""",
        (meeting_id, ambassador_id, ambassador["login"], ambassador["full_name"], ambassador["department"],
         1 if attendance_status == "present" else 0, attendance_status, notes, recorded_by, _now()),
    )
    conn.commit()
    conn.close()


def set_ambassador_meeting_notes(week_start, shift, group_key, notes, marked_by):
    meeting_id = get_or_create_ambassador_meeting(week_start, shift, group_key, marked_by)
    conn = get_db()
    conn.execute("UPDATE ambassador_meetings SET notes=?, marked_by=?, marked_at=? WHERE id=?",
                 (notes, marked_by, _now(), meeting_id))
    conn.commit()
    conn.close()


def set_ambassador_meeting_status(week_start, shift, group_key, status, reason, marked_by):
    """status is 'held' (reopen/normal), 'cancelled' (reason required by
    the route layer), or 'biweekly_skip' (no meeting this week under a
    biweekly cadence — reason optional)."""
    meeting_id = get_or_create_ambassador_meeting(week_start, shift, group_key, marked_by)
    conn = get_db()
    conn.execute(
        "UPDATE ambassador_meetings SET status=?, cancel_reason=?, marked_by=?, marked_at=? WHERE id=?",
        (status, reason if status == "cancelled" else (reason or None), marked_by, _now(), meeting_id),
    )
    conn.commit()
    conn.close()


def add_ambassador_meeting_document(week_start, shift, group_key, stored_filename, original_name, content_type, uploaded_by):
    meeting_id = get_or_create_ambassador_meeting(week_start, shift, group_key, uploaded_by)
    conn = get_db()
    conn.execute(
        """INSERT INTO ambassador_meeting_documents
               (meeting_id, stored_filename, original_name, content_type, uploaded_by, uploaded_at)
           VALUES (?,?,?,?,?,?)""",
        (meeting_id, stored_filename, original_name, content_type, uploaded_by, _now()),
    )
    conn.commit()
    conn.close()


def get_ambassador_meeting_document(doc_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM ambassador_meeting_documents WHERE id=?", (doc_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_ambassador_meeting_document(doc_id):
    doc = get_ambassador_meeting_document(doc_id)
    if not doc:
        return None
    conn = get_db()
    conn.execute("DELETE FROM ambassador_meeting_documents WHERE id=?", (doc_id,))
    conn.commit()
    conn.close()
    return doc


def get_ambassador_attendance_report(shift=None, limit=60):
    """Every meeting record that's had any activity (attendance, notes,
    cancellation, or a biweekly mark) — most recent first — with an
    attendance tally per status. This intentionally only lists meetings
    that actually have a row; a week/group nobody has touched yet simply
    doesn't appear rather than being synthesized as a blank entry."""
    conn = get_db()
    q = "SELECT * FROM ambassador_meetings"
    params = []
    if shift:
        q += " WHERE shift=?"
        params.append(shift)
    q += " ORDER BY week_start DESC, shift, group_key LIMIT ?"
    params.append(limit)
    meetings = [dict(r) for r in conn.execute(q, params).fetchall()]
    for m in meetings:
        label, depts = AMBASSADOR_MEETING_GROUP_MAP.get(m["group_key"], (m["group_key"], []))
        m["group_label"] = label
        att_rows = conn.execute(
            "SELECT attendance_status, COUNT(*) as n FROM ambassador_meeting_attendance WHERE meeting_id=? GROUP BY attendance_status",
            (m["id"],),
        ).fetchall()
        counts = {key: 0 for key, _ in AMBASSADOR_ATTENDANCE_STATUSES}
        for r in att_rows:
            if r["attendance_status"] in counts:
                counts[r["attendance_status"]] = r["n"]
        m["attendance_counts"] = counts
        m["attendance_total"] = sum(counts.values())
        doc_count = conn.execute(
            "SELECT COUNT(*) as n FROM ambassador_meeting_documents WHERE meeting_id=?", (m["id"],)
        ).fetchone()["n"]
        m["document_count"] = doc_count
    conn.close()
    return meetings


def get_ambassador_hours_report():
    """For every department that has a tracked process list, per shift:
    the active ambassador roster and how many of them have at least one
    process under the flag threshold — the shape the Ambassador Hours
    reporting tab needs to highlight problem department/shift
    combinations at a glance."""
    report = []
    for dept, processes in get_ambassador_processes_by_department().items():
        for shift_key, shift_label in SHIFTS.items():
            ambassadors = get_ambassadors(shift_key, department=dept)[dept]
            flagged = [a for a in ambassadors if any(p["flagged"] for p in a["process_hours"])]
            report.append({
                "department": dept, "shift": shift_key, "shift_label": shift_label,
                "processes": processes, "total": len(ambassadors),
                "flagged_ambassadors": flagged, "flagged_count": len(flagged),
            })
    return report


def get_ambassador_hours_overview():
    """Ambassador Hours matrix, arranged by department and shift.

    Every active Process Ambassador is assigned exactly one status from their
    lowest tracked process: On Target (20h+), At Risk (10–19.9h), or Critical
    (under 10h, including zero). The same three-state model is used by every
    roll-up so totals and individual rows cannot disagree.
    """
    severity_rank = {"critical": 2, "at_risk": 1, "on_target": 0}
    severity_labels = {
        "critical": "Critical",
        "at_risk": "At Risk",
        "on_target": "On Target",
    }

    def risk_for(hours, required):
        if hours < 10:
            return "critical"
        if hours < required:
            return "at_risk"
        return "on_target"

    departments = []
    all_ambassadors = []
    monitored_count = 0
    status_counts = {"on_target": 0, "at_risk": 0, "critical": 0}
    targets_by_department = get_ambassador_targets()
    overall_credited_hours = 0.0
    overall_required_hours = 0.0
    dept_processes = get_ambassador_processes_by_department()

    for department in AMBASSADOR_DEPARTMENTS:
        department_data = {
            "department": department,
            "shifts": {},
            "total": 0,
            "target": 0,
            "flagged_count": 0,
            "zero_count": 0,
            "severity": "on_target",
            "status_counts": {"on_target": 0, "at_risk": 0, "critical": 0},
            "credited_hours": 0.0,
            "required_hours": 0.0,
            "no_processes_defined": normalize_department(department) not in dept_processes,
        }

        for shift_key, shift_label in SHIFTS.items():
            target = int(targets_by_department.get(department, {}).get(shift_key) or 0)
            ambassadors = get_ambassadors(
                shift_key,
                department=department,
                ambassador_type="process",
            )[department]
            shift_ambassadors = []
            shift_severity = "on_target"
            shift_zero_count = 0
            shift_status_counts = {"on_target": 0, "at_risk": 0, "critical": 0}
            shift_credited_hours = 0.0
            shift_required_hours = 0.0

            for ambassador in ambassadors:
                monitored_count += 1
                process_rows = []
                for process in ambassador.get("process_hours") or []:
                    hours = float(process.get("hours_60") or 0)
                    required = float(process.get("required_hours") or AMBASSADOR_HOURS_FLAG_THRESHOLD)
                    gap = max(0.0, required - hours)
                    credited_hours = min(max(0.0, hours), required)
                    severity = risk_for(hours, required)
                    process_rows.append({
                        "process": process.get("process"),
                        "hours": round(hours, 2),
                        "required_hours": round(required, 2),
                        "gap": round(gap, 2),
                        "credited_hours": round(credited_hours, 2),
                        "progress_pct": round(min(100, (hours / required * 100) if required else 100), 1),
                        "severity": severity,
                        "severity_label": severity_labels[severity],
                    })
                    shift_credited_hours += credited_hours
                    shift_required_hours += required

                if not process_rows:
                    continue

                process_rows.sort(key=lambda p: (-p["gap"], p["hours"], p["process"] or ""))
                worst = process_rows[0]
                low_processes = [p for p in process_rows if p["severity"] != "on_target"]
                has_zero = any(p["hours"] <= 0 for p in process_rows)
                shift_zero_count += 1 if has_zero else 0
                shift_status_counts[worst["severity"]] += 1
                status_counts[worst["severity"]] += 1
                shift_severity = max(
                    (shift_severity, worst["severity"]),
                    key=lambda level: severity_rank[level],
                )
                row = {
                    "id": ambassador.get("id"),
                    "login": ambassador.get("login") or "",
                    "full_name": ambassador.get("full_name") or ambassador.get("login") or "Unknown",
                    "department": department,
                    "shift": shift_key,
                    "shift_label": shift_label,
                    "processes": process_rows,
                    "low_processes": low_processes,
                    "worst_process": worst,
                    "max_gap": worst["gap"],
                    "min_hours": worst["hours"],
                    "severity": worst["severity"],
                    "severity_label": worst["severity_label"],
                    "has_zero": has_zero,
                }
                shift_ambassadors.append(row)
                all_ambassadors.append(row)

            shift_ambassadors.sort(
                key=lambda a: (-severity_rank[a["severity"]], -a["max_gap"], a["full_name"].lower(), a["login"].lower())
            )
            total = len(shift_ambassadors)
            flagged_count = shift_status_counts["critical"] + shift_status_counts["at_risk"]
            practice_health_pct = round(100 * shift_credited_hours / shift_required_hours) if shift_required_hours else None
            shift_data = {
                "shift": shift_key,
                "shift_label": shift_label,
                "total": total,
                "target": target,
                "flagged_count": flagged_count,
                "flag_rate": round((flagged_count / total * 100) if total else 0),
                "zero_count": shift_zero_count,
                "severity": shift_severity,
                "severity_label": severity_labels[shift_severity],
                "status_counts": shift_status_counts,
                "credited_hours": round(shift_credited_hours, 1),
                "required_hours": round(shift_required_hours, 1),
                "practice_health_pct": practice_health_pct,
                "practice_health_met": practice_health_pct is not None and practice_health_pct >= AMBASSADOR_PRACTICE_HEALTH_TARGET,
                "ambassadors": shift_ambassadors,
                "flagged_ambassadors": [a for a in shift_ambassadors if a["severity"] != "on_target"],
            }
            department_data["shifts"][shift_key] = shift_data
            department_data["total"] += total
            department_data["target"] += target
            department_data["credited_hours"] += shift_credited_hours
            department_data["required_hours"] += shift_required_hours
            overall_credited_hours += shift_credited_hours
            overall_required_hours += shift_required_hours
            department_data["flagged_count"] += flagged_count
            department_data["zero_count"] += shift_zero_count
            department_data["severity"] = max(
                (department_data["severity"], shift_severity),
                key=lambda level: severity_rank[level],
            )
            for status, count in shift_status_counts.items():
                department_data["status_counts"][status] += count

        department_data["flag_rate"] = round(
            (department_data["flagged_count"] / department_data["total"] * 100)
            if department_data["total"] else 0
        )
        department_data["severity_label"] = severity_labels[department_data["severity"]]
        department_data["credited_hours"] = round(department_data["credited_hours"], 1)
        department_data["required_hours"] = round(department_data["required_hours"], 1)
        department_data["practice_health_pct"] = (
            round(100 * department_data["credited_hours"] / department_data["required_hours"])
            if department_data["required_hours"] else None
        )
        department_data["practice_health_met"] = (
            department_data["practice_health_pct"] is not None
            and department_data["practice_health_pct"] >= AMBASSADOR_PRACTICE_HEALTH_TARGET
        )
        departments.append(department_data)

    flagged_count = status_counts["critical"] + status_counts["at_risk"]
    zero_count = sum(1 for ambassador in all_ambassadors if ambassador["has_zero"])
    overall_practice_health_pct = (
        round(100 * overall_credited_hours / overall_required_hours)
        if overall_required_hours else None
    )

    candidates = [
        shift
        for department in departments
        for shift in department["shifts"].values()
        if shift["flagged_count"]
    ]
    priority = None
    if candidates:
        priority_shift = max(
            candidates,
            key=lambda row: (
                row["status_counts"]["critical"], row["flagged_count"],
                row["flag_rate"], row["zero_count"], row["total"],
            ),
        )
        priority_department = next(
            department for department in departments
            if priority_shift["shift"] in department["shifts"]
            and department["shifts"][priority_shift["shift"]] is priority_shift
        )
        priority = {
            "department": priority_department["department"],
            "shift": priority_shift["shift"],
            "shift_label": priority_shift["shift_label"],
            "flagged_count": priority_shift["flagged_count"],
            "total": priority_shift["total"],
            "flag_rate": priority_shift["flag_rate"],
            "zero_count": priority_shift["zero_count"],
            "critical_count": priority_shift["status_counts"]["critical"],
            "at_risk_count": priority_shift["status_counts"]["at_risk"],
        }

    return {
        "target_hours": AMBASSADOR_HOURS_FLAG_THRESHOLD,
        "departments": departments,
        "department_names": [department["department"] for department in departments],
        "monitored_count": monitored_count,
        "flagged_count": flagged_count,
        "zero_count": zero_count,
        "critical_count": status_counts["critical"],
        "at_risk_count": status_counts["at_risk"],
        "on_target_count": status_counts["on_target"],
        "under_ten_count": status_counts["critical"],
        "meeting_standard_count": status_counts["on_target"],
        "status_counts": status_counts,
        "practice_health": {
            "pct": overall_practice_health_pct,
            "credited_hours": round(overall_credited_hours, 1),
            "required_hours": round(overall_required_hours, 1),
            "target_pct": AMBASSADOR_PRACTICE_HEALTH_TARGET,
            "meets_target": (
                overall_practice_health_pct is not None
                and overall_practice_health_pct >= AMBASSADOR_PRACTICE_HEALTH_TARGET
            ),
        },
        "priority": priority,
    }


def get_ambassador_hours_summary_cards():
    """The 3-card rollup for the Ambassador Hours reporting tab — each
    card combines every department in its group across all three
    shifts, rather than one small card per department+shift the way
    get_ambassador_hours_report does."""
    cards = []
    dept_processes = get_ambassador_processes_by_department()
    for key, label, depts in AMBASSADOR_REPORT_CARD_GROUPS:
        total = 0
        flagged_ambassadors = []
        for dept in depts:
            if dept not in dept_processes:
                continue
            for shift_key, shift_label in SHIFTS.items():
                ambassadors = get_ambassadors(shift_key, department=dept)[dept]
                total += len(ambassadors)
                for a in ambassadors:
                    if any(p["flagged"] for p in a["process_hours"]):
                        a2 = dict(a)
                        a2["department"] = dept
                        a2["shift_label"] = shift_label
                        flagged_ambassadors.append(a2)
        cards.append({
            "key": key, "label": label, "departments": depts,
            "total": total, "flagged_count": len(flagged_ambassadors),
            "flagged_ambassadors": flagged_ambassadors,
        })
    return cards


def get_ambassador_attendance_summary_cards():
    """The 3-card rollup for the Ambassador Attendance reporting tab —
    every meeting across every shift, pooled per card group: how many
    were actually held vs cancelled/skipped, and a pooled attendance
    rate (present / everyone recorded)."""
    group_key_to_card = {}
    for card_key, _card_label, card_depts in AMBASSADOR_REPORT_CARD_GROUPS:
        for mg_key, _mg_label, mg_depts in AMBASSADOR_MEETING_GROUPS:
            if set(mg_depts) & set(card_depts):
                group_key_to_card[mg_key] = card_key

    conn = get_db()
    meetings = [dict(r) for r in conn.execute("SELECT * FROM ambassador_meetings").fetchall()]
    cards = {
        key: {"key": key, "label": label, "departments": depts, "meetings_held": 0,
              "cancelled": 0, "biweekly_skip": 0, "present": 0, "absent": 0,
              "onsite_no_attend": 0, "excused": 0}
        for key, label, depts in AMBASSADOR_REPORT_CARD_GROUPS
    }
    for m in meetings:
        card_key = group_key_to_card.get(m["group_key"])
        if not card_key:
            continue
        c = cards[card_key]
        if m["status"] == "cancelled":
            c["cancelled"] += 1
            continue
        if m["status"] == "biweekly_skip":
            c["biweekly_skip"] += 1
            continue
        c["meetings_held"] += 1
        att_rows = conn.execute(
            "SELECT attendance_status, COUNT(*) as n FROM ambassador_meeting_attendance WHERE meeting_id=? GROUP BY attendance_status",
            (m["id"],),
        ).fetchall()
        for r in att_rows:
            if r["attendance_status"] in c:
                c[r["attendance_status"]] += r["n"]
    conn.close()
    out = []
    for key, label, depts in AMBASSADOR_REPORT_CARD_GROUPS:
        c = cards[key]
        total_recorded = c["present"] + c["absent"] + c["onsite_no_attend"] + c["excused"]
        c["attendance_pct"] = round(100 * c["present"] / total_recorded) if total_recorded else None
        out.append(c)
    return out


def get_ambassador_meeting_shift_grid():
    """Latest attendance in a department-row, shift-column matrix.

    Pack's shared meeting remains one meeting record, but its ambassadors are
    separated into Pack Multis, Pack Singles, and AFE rows. Every active roster
    member is included; an ambassador without a mark on the latest held meeting
    is explicitly labelled Not recorded.
    """
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM ambassador_meetings ORDER BY week_start DESC"
    ).fetchall()]
    latest_by_shift_group = {}
    for m in rows:
        key = (m["shift"], m["group_key"])
        if key not in latest_by_shift_group:
            latest_by_shift_group[key] = m
    status_labels = dict(AMBASSADOR_ATTENDANCE_LABELS)
    status_labels["not_recorded"] = "Not recorded"
    summary = {key: 0 for key in status_labels}
    departments = []

    for group_key, group_label, group_departments in AMBASSADOR_MEETING_GROUPS:
        for department in group_departments:
            department_data = {
                "department": department,
                "group_key": group_key,
                "group_label": group_label,
                "shifts": {},
            }
            aliases = list(department_group(department))
            placeholders = ",".join("?" * len(aliases))

            for shift_key, shift_label in SHIFTS.items():
                meeting = latest_by_shift_group.get((shift_key, group_key))
                roster_rows = [dict(r) for r in conn.execute(
                    f"SELECT id, login, full_name, department FROM ambassadors "
                    f"WHERE shift=? AND active=1 AND department IN ({placeholders}) "
                    "ORDER BY full_name, login",
                    [shift_key] + aliases,
                ).fetchall()]

                people = {
                    ("id", row["id"]): {
                        "id": row["id"],
                        "login": row.get("login") or "",
                        "full_name": row.get("full_name") or row.get("login") or "Unknown",
                        "attendance_status": "not_recorded",
                        "attendance_label": status_labels["not_recorded"],
                    }
                    for row in roster_rows
                }

                state = "no_record"
                week_start = None
                cancel_reason = None
                if meeting:
                    week_start = meeting["week_start"]
                    cancel_reason = meeting.get("cancel_reason")
                    if meeting["status"] == "cancelled":
                        state = "cancelled"
                    elif meeting["status"] == "biweekly_skip":
                        state = "biweekly_skip"
                    else:
                        attendance_rows = [dict(r) for r in conn.execute(
                            "SELECT ambassador_id, login, full_name, department, attendance_status "
                            "FROM ambassador_meeting_attendance WHERE meeting_id=?",
                            (meeting["id"],),
                        ).fetchall()]
                        for row in attendance_rows:
                            if normalize_department(row.get("department")) != normalize_department(department):
                                continue
                            status = row.get("attendance_status") or "not_recorded"
                            if status not in status_labels:
                                status = "not_recorded"
                            key = ("id", row.get("ambassador_id")) if row.get("ambassador_id") is not None else ("login", (row.get("login") or "").lower())
                            people[key] = {
                                "id": row.get("ambassador_id"),
                                "login": row.get("login") or "",
                                "full_name": row.get("full_name") or row.get("login") or "Unknown",
                                "attendance_status": status,
                                "attendance_label": status_labels[status],
                            }
                        state = "attended" if any(
                            person["attendance_status"] == "present" for person in people.values()
                        ) else "no_show"

                ambassadors = sorted(
                    people.values(),
                    key=lambda row: (row["full_name"].lower(), row["login"].lower()),
                )
                counts = {key: 0 for key in status_labels}
                for ambassador in ambassadors:
                    counts[ambassador["attendance_status"]] += 1
                    summary[ambassador["attendance_status"]] += 1

                department_data["shifts"][shift_key] = {
                    "shift": shift_key,
                    "shift_label": shift_label,
                    "state": state,
                    "week_start": week_start,
                    "cancel_reason": cancel_reason,
                    "ambassadors": ambassadors,
                    "counts": counts,
                    "total": len(ambassadors),
                }
            departments.append(department_data)
    conn.close()
    return {"departments": departments, "summary": summary, "status_labels": status_labels}


# Cross-Training Compliance scoring — proficiency_status ladder, worst to
# best: Lapsed (0 hours in the last 180 days, out of process too long,
# permission revoked) < Refresh (has at least 20 hours somewhere in the
# last 180 days, but not within 90 — coming due for renewal) < Practice
# (at least 20 hours within the last 90 days, actively current but not
# within 60) < Proficient (at least 20 hours within the last 60 days —
# fully qualified, the goal). This follows the actual upstream
# determination logic (a cascading hours-in-window check, checked most-
# recent-window first) rather than the two middle labels' plain-English
# reading, which suggests the opposite order. Each state earns points
# toward a 0-100 score; the score is the average points per record, so
# it reads like a percentage: 100 means every record is Proficient, 0
# means every record has Lapsed.
XT_PROFICIENCY_WEIGHTS = {"Proficient": 100, "Practice": 60, "Refresh": 30, "Lapsed": 0}


@request_memoize
def get_xt_proficiency_counts(am_login=None, fc=None):
    """Count of xt_hours records (one per employee+process, not per
    employee) by proficiency_status, scoped to an AM (or list of AMs via
    supervisor_login — the hours file's own reporting-line field) and/or
    FC.

    The supervisor match is on lower(supervisor_login), which no
    plain column index can serve; idx_xt_hours_supervisor_lower
    indexes that same expression, so the Cross-Training tile does a
    lookup instead of scanning the whole hours table once per
    manager.
    """
    if isinstance(am_login, (list, tuple)) and not am_login:
        return {}

    counts = _xt_proficiency_counts_if_worthwhile()
    if counts is not None:
        if am_login:
            wanted = ({a.lower() for a in am_login}
                      if isinstance(am_login, (list, tuple)) else {am_login.lower()})
        else:
            wanted = None
        out = {}
        for supervisor, row_fc, status, n in counts:
            if wanted is not None and supervisor not in wanted:
                continue
            if fc and row_fc != fc:
                continue
            out[status] = out.get(status, 0) + n
        return out

    conn = get_db()
    q = "SELECT proficiency_status, COUNT(*) as n FROM xt_hours WHERE proficiency_status IS NOT NULL"
    params = []
    if am_login:
        if isinstance(am_login, (list, tuple)):
            q += f" AND lower(supervisor_login) IN ({','.join('?' * len(am_login))})"
            params += [a.lower() for a in am_login]
        else:
            q += " AND lower(supervisor_login)=?"
            params.append(am_login.lower())
    if fc:
        q += " AND fc=?"
        params.append(fc)
    q += " GROUP BY proficiency_status"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return {r["proficiency_status"]: r["n"] for r in rows}


def _xt_proficiency_counts_if_worthwhile():
    """Proficiency counts by supervisor and FC, in one grouped read.

    Same bargain as the scorecard counts above: the Cross-Training tile
    on one manager's page is a single indexed lookup, and the ranking
    page is that same lookup once per manager."""
    def load():
        conn = get_db()
        rows = conn.execute(
            "SELECT lower(supervisor_login) AS supervisor, fc, proficiency_status, "
            "COUNT(*) AS n FROM xt_hours WHERE proficiency_status IS NOT NULL "
            "GROUP BY lower(supervisor_login), fc, proficiency_status").fetchall()
        conn.close()
        return [(r["supervisor"], r["fc"], r["proficiency_status"], r["n"]) for r in rows]

    return bulk_read_after("xt_proficiency", load)


def get_xt_compliance_score(am_login=None, fc=None):
    """The single Cross-Training Compliance number for the AM Overview
    scorecard, plus the raw counts behind it (including Refresh, called
    out separately since it's the state worth watching — still compliant
    today, but coming due). Unrecognized status values (anything besides
    the four tracked here) count for half credit rather than being
    dropped, so a data hiccup doesn't silently vanish from the total."""
    counts = get_xt_proficiency_counts(am_login=am_login, fc=fc)
    total = sum(counts.values())
    if not total:
        return {"score": None, "total": 0, "proficient": 0, "refresh": 0, "practice": 0, "lapsed": 0, "other": 0}
    weighted = sum(XT_PROFICIENCY_WEIGHTS.get(status, 50) * n for status, n in counts.items())
    known = set(XT_PROFICIENCY_WEIGHTS)
    return {
        "score": round(weighted / total, 1),
        "total": total,
        "proficient": counts.get("Proficient", 0),
        "refresh": counts.get("Refresh", 0),
        "practice": counts.get("Practice", 0),
        "lapsed": counts.get("Lapsed", 0),
        "other": sum(n for status, n in counts.items() if status not in known),
    }


def get_xt_proficiency_records(am_login=None, fc=None):
    """Every xt_hours record in scope, for the Cross-Training Compliance
    drill-down — one row per employee+process, each with its proficiency
    state and a projected expiry date/days-until (see compute_xt_expiry)
    based on last_date_on_process, using the current
    xt_proficiency_expiry_days setting."""
    conn = get_db()
    q = """SELECT employee_login, full_name, fclm_mapped, merged_function, proficiency_status,
                  trained_status, shift, supervisor_login, fc, last_date_on_process
           FROM xt_hours WHERE proficiency_status IS NOT NULL"""
    params = []
    if am_login:
        if isinstance(am_login, (list, tuple)):
            if not am_login:
                conn.close()
                return []
            q += f" AND lower(supervisor_login) IN ({','.join('?' * len(am_login))})"
            params += [a.lower() for a in am_login]
        else:
            q += " AND lower(supervisor_login)=?"
            params.append(am_login.lower())
    if fc:
        q += " AND fc=?"
        params.append(fc)
    q += " ORDER BY full_name, merged_function"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    threshold_days = get_xt_proficiency_expiry_days()
    out = []
    for r in rows:
        rec = dict(r)
        expiry_date, days_until = compute_xt_expiry(rec.get("last_date_on_process"), rec.get("proficiency_status"), threshold_days)
        rec["expiry_date"] = expiry_date
        rec["days_until_expiry"] = days_until
        out.append(rec)
    return out


def get_am_pool():
    """Every login holding the Area Manager role specifically — used
    everywhere an AM needs to be picked for trainer assignment. Used to
    also fall back to raw supervisor logins seen in the compliance data
    when no role was assigned yet, but that let Operations Managers and
    Senior Operations Managers leak in whenever they happened to appear
    as someone's direct supervisor — role='am' is the correct, precise
    signal now that auto-detect can assign roles reliably from the same
    data."""
    return [r["login"] for r in get_roster_by_roles(["am"])]


def get_unassigned_ams():
    """Area Manager logins (role='am' specifically — not Team Leads, and
    not the raw supervisor logins seen in the compliance data, which used
    to leak in Operations Managers and Senior Operations Managers
    whenever they happened to appear as someone's direct supervisor)
    with no trainer covering them yet."""
    covered = get_all_assigned_ams()
    return [am for am in get_am_pool() if am not in covered]


def get_am_to_trainers_map():
    """am_login -> [trainer_logins currently responsible for them], for
    showing a 'Trainer' column on the AM & Team Lead roster."""
    conn = get_db()
    rows = conn.execute("SELECT am_login, trainer_login FROM trainer_am_assignments").fetchall()
    conn.close()
    mapping = {}
    for r in rows:
        mapping.setdefault(r["am_login"], []).append(r["trainer_login"])
    return mapping


# ------------------------------------------------------------- OLR ----
# Operational Leadership Review — a yearly performance review every Area
# Manager and Operations Manager goes through, built from weekly L&D
# metric snapshots (uploaded, not live-computed — the scorecard tiles
# elsewhere are always "right now"; OLR needs a 12-month history, which
# nothing else in the app stores over time) plus how many Phase 1/2/3
# escalations have concerned them.
OLR_METRIC_KEYS = [k for k, _, _ in SCORECARD_CATEGORIES]
OLR_METRIC_LABELS = {k: label for k, label, _ in SCORECARD_CATEGORIES}


def get_olr_reviewees():
    """Every Area Manager and Operations Manager — the population this
    review applies to."""
    return get_roster_by_roles(["am", "om"])


def ingest_olr_weekly_csv(file_bytes, filename, uploaded_by):
    """Wide-format weekly upload: one row per person per week, one
    column per L&D metric (the same keys as the My L&D Scorecard tiles).
    Header: Login, Week Start, then any of Safety Compliance, DE
    Technical Briefing, Indirect Roles, Cross-Training, Ambassador
    Availability, Ambassador Readiness, BTS Compliance — case/spacing
    insensitive, matched against OLR_METRIC_LABELS. Re-uploading the
    same person+week+metric replaces the prior value (upsert), so a
    corrected re-upload for a past week is safe."""
    label_to_key = {v.lower(): k for k, v in OLR_METRIC_LABELS.items()}
    text = file_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return 0
    col_to_key = {}
    for col in reader.fieldnames:
        norm = (col or "").strip().lower()
        if norm in label_to_key:
            col_to_key[col] = label_to_key[norm]
        elif norm.replace(" ", "_") in OLR_METRIC_KEYS:
            col_to_key[col] = norm.replace(" ", "_")
    conn = get_db()
    cur = conn.cursor()
    now = _now()
    n = 0
    for row in reader:
        row = _ci_row(row)
        login = _clean(row.get("login"))
        week_raw = _clean(row.get("week start") or row.get("week"))
        if not login or not week_raw:
            continue
        week_start = week_start_for(week_raw)
        for col, key in col_to_key.items():
            val = _clean(row.get(col.strip().lower()))
            if val is None or val == "":
                continue
            try:
                val = float(str(val).replace("%", "").strip())
            except ValueError:
                continue
            cur.execute(
                """INSERT INTO olr_weekly_metrics (login, week_start, metric_key, value, uploaded_by, uploaded_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT (login, week_start, metric_key) DO UPDATE SET value=excluded.value, uploaded_by=excluded.uploaded_by, uploaded_at=excluded.uploaded_at""",
                (login, week_start, key, val, uploaded_by, now),
            )
            n += 1
    conn.commit()
    conn.close()
    return n


@request_memoize
def get_olr_weekly_series(login, since=None):
    """Every weekly metric row for this person, since a given ISO date
    (defaults to 12 months back) — shaped {week_start: {metric_key: value}},
    weeks in ascending order."""
    if not since:
        since = (date.today() - timedelta(days=365)).isoformat()

    everyone = _olr_weekly_series_if_worthwhile(since)
    if everyone is not None:
        return {week: dict(values) for week, values in everyone.get(login, {}).items()}

    conn = get_db()
    rows = conn.execute(
        "SELECT week_start, metric_key, value FROM olr_weekly_metrics WHERE login=? AND week_start>=? ORDER BY week_start",
        (login, since),
    ).fetchall()
    conn.close()
    series = {}
    for r in rows:
        series.setdefault(r["week_start"], {})[r["metric_key"]] = r["value"]
    return series


def _olr_weekly_series_if_worthwhile(since):
    """Everybody's weekly metrics since a date, in one read.

    The trend arrow beside a score is one person's history, and the
    ranking page draws forty-four of them from the same few weeks of the
    same table."""
    def load():
        conn = get_db()
        rows = conn.execute(
            "SELECT login, week_start, metric_key, value FROM olr_weekly_metrics "
            "WHERE week_start>=? ORDER BY week_start", (since,)).fetchall()
        conn.close()
        out = {}
        for r in rows:
            out.setdefault(r["login"], {}).setdefault(r["week_start"], {})[r["metric_key"]] = r["value"]
        return out

    return bulk_read_after(("olr_weekly", since), load)


def _olr_composite(week_values):
    """A week's overall score — the mean of whichever of the seven
    scorecard metrics were actually captured for it, not assuming all 7
    are always present.

    Only those seven count. A week's snapshot row also carries each
    metric's rank, the cross-training headcounts, the Indirect Roles and
    Ambassador gap counts and Safety's average overdue days, and
    averaging a rank of 4 and 11 overdue days in with seven percentages
    produced a "Total L&D Score" of 33.8% for a manager actually sitting
    at 83.1%. Filtering here rather than at each call site, because a
    caller that forgets is a silently wrong number on a chart, not an
    error anybody would see."""
    vals = [v for k, v in week_values.items()
            if v is not None and k in OLR_METRIC_KEYS]
    return sum(vals) / len(vals) if vals else None


def get_site_weekly_composite_series(weeks=8):
    """The current site's Total L&D score, week by week, from the OLR
    weekly snapshots — the trend line behind each site card on Regional
    Overview.

    Built as the mean of each manager's own composite for that week,
    which is NOT the same quantity as the live site-wide rollup shown as
    the site's headline score (that one is computed across every tracked
    item at once, not averaged per manager). The two can differ, so the
    page labels this series for what it is rather than implying the last
    point should equal the headline. Weeks with no snapshot are absent
    rather than zero — a site that was not being snapshotted yet has no
    history, and drawing that as 0% would read as a catastrophic score.
    """
    cutoff = (date.today() - timedelta(weeks=weeks)).isoformat()
    placeholders = ",".join("?" * len(OLR_METRIC_KEYS))
    conn = get_db()
    rows = conn.execute(
        f"SELECT week_start, login, metric_key, value FROM olr_weekly_metrics "
        f"WHERE week_start >= ? AND metric_key IN ({placeholders}) AND value IS NOT NULL "
        f"ORDER BY week_start",
        [cutoff] + list(OLR_METRIC_KEYS),
    ).fetchall()
    conn.close()

    by_week = {}
    for r in rows:
        by_week.setdefault(r["week_start"], {}).setdefault(r["login"], {})[r["metric_key"]] = r["value"]

    series = []
    for week_start in sorted(by_week):
        composites = [c for c in (_olr_composite(v) for v in by_week[week_start].values())
                      if c is not None]
        if composites:
            series.append((week_start, round(sum(composites) / len(composites), 1)))
    return series


# The Shift Pulse dashboard keeps its configuration in the browser's
# localStorage, which means every manager carries their own copy and an
# OM distributing "the correct settings for their shift" (the rollout
# deck's own words) has no way to actually do it. These keys move to the
# site's database instead, so one configuration serves everyone looking
# at that site. Anything genuinely personal — which panels you collapsed,
# whether you have dismissed the tour — stays in localStorage.
SHIFT_PULSE_SHARED_KEYS = (
    "warehouseId",
    "shiftSettings_",
    "bucketConfig_",
    "indirektHourlyIndirectTargets",
    "indirektHourlyProcessPathTargets",
    "indirektSummaryTargets",
)


def is_shift_pulse_shared_key(key):
    """Whether this localStorage key is shared site configuration rather
    than one person's view state. Prefix keys (shiftSettings_<FC>) match
    on their prefix."""
    if not key:
        return False
    return any(key == k or (k.endswith("_") and key.startswith(k))
               for k in SHIFT_PULSE_SHARED_KEYS)




# ------------------------------------------------------- floor state ----
#
# Who is actually on shift, where, and on what. None of this is an L&D
# figure: it comes from FCLM, through a manager's own browser, because
# this server has no Midway session and must never hold one. What lands
# here is a snapshot somebody's browser took and posted, with the time it
# covers, so every view built on it can say how old it is rather than
# implying it is live.
#
# FCLM identifies people by employee ID; LDIS knows them by login. The
# identity map below is how the two meet, and it learns: an ID resolved
# once is resolved for good, so later snapshots match without guessing
# at names.

FLOOR_PROCESSES_KEY = "floor_processes"
FLOOR_ALIASES_KEY = "floor_process_aliases"

# What FCLM calls a process, and what this site calls the job inside it.
#
# FCLM reports the process — "Each TSI" — and a manager wants the thing
# they trained somebody on: Stow Each Nike, or Stow Each Nike Light.
#
# This is only the seed. The real map is learned from the cross-training
# upload, which already carries both vocabularies side by side (see
# get_floor_aliases); these two are here so a site whose upload has no
# FCLM Mapped column still reads correctly, and because they are the two
# the floor is mostly standing in.
#
# A list, because a process can hold more than one defined job: the
# person's own cross-training decides which, and the first is the
# fallback when it cannot.
FLOOR_DEFAULT_ALIASES = {
    "each tsi": ["Stow Each Nike", "Stow Each Nike Light"],
    "each stp": ["Stow Each Nike Light", "Stow Each Nike"],
}

# Where a badge photo lives, with {id} standing in for the employee id.
# A guess, and deliberately only a fallback: the moment one real reading
# comes back from Employee Time Details the shape of the real URL is
# learned from it (get_floor_photo_template) and used for everybody,
# including the hundreds of people no per-person request was ever made
# for. Only ever a URL — see get_floor_photo_urls.
FLOOR_PHOTO_TEMPLATE = "https://fclm-portal.amazon.com/employee/photo?employeeId={id}"
FLOOR_PHOTO_HOST = "https://fclm-portal.amazon.com/"
FLOOR_WINDOW_KEY = "floor_window_minutes"
FLOOR_DEFAULT_WINDOW_MINUTES = 30
FLOOR_SNAPSHOT_KEEP = 8
FLOOR_STALE_MINUTES = 45

# The processes a sweep covers, as (key, FCLM process id, label). These
# are the IDs the network's own Shift Pulse provider ships with, so a
# site that runs the standard tool is already pointed at the same places.
# A site can override the list through the floor_processes setting.
FLOOR_DEFAULT_PROCESSES = (
    ("pick", "1003001", "Pick"),
    ("pack_single", "1002993", "Pack Single"),
    ("pack_multis", "1002991", "Pack Multis"),
    ("spp", "1002989", "SPP"),
    ("sort", "1003051", "Sort"),
    ("chuting", "1002969", "Chuting"),
    ("each_tsi", "1002976", "Each TSI"),
    ("tsi_decant", "1003019", "TSI Decant"),
    ("each_stp", "1003016", "Each StP"),
    ("prep_receiver", "1003002", "Prep Receiver"),
    ("cubiscan", "1002971", "Cubiscan"),
    # The support and lead processes matter as much as the direct ones
    # for a staffing picture: a first pass covered only the twelve above
    # and reported a site of eighty as three processes and forty-six
    # people "not seen", most of whom were on Pick Support, a dock or a
    # lead role the sweep never asked about.
    ("pack_support", "1002994", "Pack Support"),
    ("ob_lead", "1002987", "OB Lead/PA"),
    ("ob_problem_solve", "1002985", "OB Problem Solve"),
    ("pick_support", "1003049", "Pick Support"),
    ("receive_dock", "1003010", "Receive Dock"),
    ("receive_support", "1003033", "Receive Support"),
    ("tsi_support", "1003020", "TSI Support"),
    ("stp_support", "1003017", "StP Support"),
    ("rsr_support", "1003012", "RSR Support"),
    ("ib_lead", "1002982", "IB Lead"),
    ("transfer_out", "1003021", "Transfer Out"),
    ("tso_dock", "1003022", "TSO Dock"),
    ("to_lead", "1003023", "TO Lead/PA"),
    ("transfer_out_pick", "1003065", "Transfer Out Pick"),
    ("vret_support", "1003059", "VRET Support"),
    ("vret_pick", "1003034", "VRET Pick"),
    ("vret_pack", "1003056", "VRET Pack"),
)

_NAME_NOISE_RE = re.compile(r"[^a-z]+")


def normalise_person_name(name):
    """A name reduced to the letters in it, sorted into a stable order.

    FCLM writes "Lastname,Firstname"; the L&D uploads write "Firstname
    Lastname"; some of them carry a middle name on one side only. Sorting
    the parts makes the first two agree, and comparison falls back to
    this only when no ID or login matched, because two different people
    can share a name and an ID never lies."""
    if not name:
        return ""
    parts = [p for p in _NAME_NOISE_RE.split(name.lower()) if p]
    return " ".join(sorted(parts))


def _floor_identity_map():
    """Everything already known about which employee ID is which login."""
    conn = get_db()
    rows = conn.execute(
        "SELECT employee_id, employee_login FROM floor_identity WHERE employee_login IS NOT NULL"
    ).fetchall()
    conn.close()
    return {str(r["employee_id"]): r["employee_login"] for r in rows}


def _floor_known_people():
    """Every associate this site has a record of, keyed by the three
    things an FCLM row might be matched on: employee id, login, and a
    normalised name. Built from the same tables the directory reads, so
    presence can only ever attach to somebody LDIS already knows."""
    conn = get_db()
    by_id, by_login = {}, {}
    name_owners = {}

    def remember(login, full_name, employee_id=None):
        if not login:
            return
        login = login.strip()
        key = login.lower()
        by_login.setdefault(key, login)
        if full_name:
            name_owners.setdefault(normalise_person_name(full_name), set()).add(key)
        if employee_id:
            by_id.setdefault(str(employee_id).strip(), login)

    for r in conn.execute(
        "SELECT DISTINCT employee_id, employee_login, full_name FROM xt_hours "
        "WHERE employee_login IS NOT NULL").fetchall():
        remember(r["employee_login"], r["full_name"], r["employee_id"])
    for r in conn.execute(
        "SELECT DISTINCT employee_login, full_name FROM tracked_items "
        "WHERE employee_login IS NOT NULL").fetchall():
        remember(r["employee_login"], r["full_name"])
    for r in conn.execute(
        "SELECT DISTINCT login, full_name FROM ir_dashboard WHERE login IS NOT NULL").fetchall():
        remember(r["login"], r["full_name"])
    conn.close()
    # A name is only usable when exactly one person answers to it. Two
    # associates called "Mohammed,Ahmed" are not a match, they are a
    # coin toss, and a coin toss that puts one of them at the other's
    # station is worse than leaving the row unattributed.
    by_name = {key: by_login[next(iter(owners))]
               for key, owners in name_owners.items()
               if key and len(owners) == 1}
    return by_id, by_login, by_name


def _floor_match(row, identity, by_id, by_login, by_name):
    """Which LDIS login an FCLM row belongs to, and how we know.

    Tried in order of how much the answer can be trusted: a login the
    browser already resolved, an ID resolved on an earlier sweep, an ID
    the cross-training upload carries, then the name. Returns
    (login, method) with login None when nothing matched, because a row
    that cannot be attributed is better left unattributed than pinned on
    somebody who happens to share a surname."""
    login = (row.get("employee_login") or "").strip()
    if login and login.lower() in by_login:
        return by_login[login.lower()], "login"
    employee_id = str(row.get("employee_id") or "").strip()
    if employee_id:
        if employee_id in identity:
            return identity[employee_id], "identity"
        if employee_id in by_id:
            return by_id[employee_id], "employee_id"
    key = normalise_person_name(row.get("full_name"))
    if key and key in by_name:
        return by_name[key], "name"
    if login:
        return login, "unknown-login"
    return None, None


def record_floor_snapshot(rows, window_start=None, window_end=None,
                          taken_by=None, source="function-rollup", note=None,
                          reader_version=None):
    """Store one sweep of the floor and return what it managed to match.

    Rows are whatever the browser scraped: employee_id, full_name,
    manager_name, process_key/process_name, function_name, station,
    paid_hours, and employee_login when the browser could resolve it.
    Every row is kept, matched or not, so a site can see that a sweep ran
    and 40 of its people could not be identified rather than seeing an
    empty floor and assuming nobody is in."""
    rows = list(rows or [])
    if not rows:
        # A sweep that found nobody anywhere on site is a sweep that
        # failed — every process request erred, or the session had
        # expired — not a floor with nobody on it. Letting it become the
        # newest snapshot would blank the page for everyone and look
        # like the shift had gone home. The previous reading stays, and
        # goes stale on its own, which is the honest display.
        return {"snapshot_id": None, "rows": 0, "matched": 0, "unmatched": 0,
                "learned": 0, "stored": False,
                "reason": "an empty sweep is a failed sweep, so it was not stored"}
    identity = _floor_identity_map()
    by_id, by_login, by_name = _floor_known_people()
    now = _now()

    prepared, learned, matched = [], {}, 0
    for row in rows:
        login, method = _floor_match(row, identity, by_id, by_login, by_name)
        if login and method not in (None, "unknown-login"):
            matched += 1
        employee_id = str(row.get("employee_id") or "").strip() or None
        if employee_id and login and method in ("login", "employee_id", "name"):
            learned[employee_id] = (login, row.get("full_name"), method)
        prepared.append((
            employee_id, login, row.get("full_name"), row.get("manager_name"),
            row.get("process_key"), row.get("process_name"),
            row.get("function_name"), row.get("station") or None,
            _coerce_float(row.get("paid_hours")),
        ))

    conn = get_db()
    cur = conn.execute(
        "INSERT INTO floor_snapshots (taken_at, taken_by, window_start, window_end, "
        "source, reader_version, row_count, matched_count, station_count, process_count, note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (now, taken_by, window_start, window_end, source, reader_version,
         len(prepared), matched,
         len([p for p in prepared if p[7]]),
         len({p[4] for p in prepared if p[4]}), note),
    )
    snapshot_id = cur.lastrowid
    for item in prepared:
        conn.execute(
            "INSERT INTO floor_presence (snapshot_id, employee_id, employee_login, full_name, "
            "manager_name, process_key, process_name, function_name, station, paid_hours) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", (snapshot_id,) + item)
    for employee_id, (login, full_name, method) in learned.items():
        conn.execute(
            "INSERT INTO floor_identity (employee_id, employee_login, full_name, resolved_by, "
            "first_seen, last_seen) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT (employee_id) DO UPDATE SET employee_login=excluded.employee_login, "
            "full_name=excluded.full_name, resolved_by=excluded.resolved_by, "
            "last_seen=excluded.last_seen",
            (employee_id, login, full_name, method, now, now))

    # Keep a short history: enough to see that sweeps are happening and
    # to fall back one step if the newest came back empty, not enough to
    # grow without bound on a site that sweeps every few minutes.
    old = conn.execute(
        "SELECT id FROM floor_snapshots ORDER BY taken_at DESC, id DESC").fetchall()
    for r in old[FLOOR_SNAPSHOT_KEEP:]:
        conn.execute("DELETE FROM floor_presence WHERE snapshot_id = ?", (r["id"],))
        conn.execute("DELETE FROM floor_snapshots WHERE id = ?", (r["id"],))
    conn.commit()
    conn.close()
    return {"snapshot_id": snapshot_id, "rows": len(prepared), "matched": matched,
            "unmatched": len(prepared) - matched, "learned": len(learned), "stored": True}


def _coerce_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def get_latest_floor_snapshot():
    """The newest sweep's metadata, or None if the floor has never been
    swept here."""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM floor_snapshots ORDER BY taken_at DESC, id DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return None
    meta = dict(row)
    meta["age_minutes"] = _minutes_since(meta.get("taken_at"))
    meta["is_stale"] = (meta["age_minutes"] is None
                        or meta["age_minutes"] > FLOOR_STALE_MINUTES)
    return meta


def _minutes_since(stamp):
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return max(0, int((datetime.utcnow() - then).total_seconds() // 60))


def get_floor_presence():
    """The latest sweep as {login_lower: presence}, plus its metadata.

    One entry per person even though FCLM reports them per process and
    per function: somebody who moved from Pick to Pack during the window
    appears in both, and what a manager needs is where they are now
    (the process they booked the most time to in the window) with the
    rest kept beside it."""
    meta = get_latest_floor_snapshot()
    if not meta:
        return {}, None
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM floor_presence WHERE snapshot_id = ?", (meta["id"],)).fetchall()
    conn.close()

    people = {}
    for r in rows:
        login = (r["employee_login"] or "").strip()
        if not login:
            continue
        key = login.lower()
        entry = people.setdefault(key, {
            "employee_login": login, "full_name": r["full_name"],
            "employee_id": r["employee_id"], "manager_name": r["manager_name"],
            "station": None, "processes": [], "paid_hours": 0.0,
        })
        if r["station"] and not entry["station"]:
            entry["station"] = r["station"]
        hours = r["paid_hours"] or 0.0
        entry["paid_hours"] += hours
        entry["processes"].append({
            "process_key": r["process_key"], "process_name": r["process_name"],
            "function_name": r["function_name"], "paid_hours": hours,
        })

    for entry in people.values():
        entry["processes"].sort(key=lambda p: -(p["paid_hours"] or 0))
        top = entry["processes"][0] if entry["processes"] else {}
        entry["process_key"] = top.get("process_key")
        entry["process_name"] = top.get("process_name")
        entry["function_name"] = top.get("function_name")
        entry["paid_hours"] = round(entry["paid_hours"], 2)
        # "Also" is listed by function for the same reason the headline
        # is: Each TSI twice tells a manager nothing, Stow Each Nike and
        # Stow Each Nike Light are two different jobs.
        seen = {(top.get("function_name") or top.get("process_name") or "").lower()}
        entry["also_functions"] = []
        for other in entry["processes"][1:]:
            name = other.get("function_name") or other.get("process_name")
            if name and name.lower() not in seen:
                seen.add(name.lower())
                entry["also_functions"].append(name)
        entry["also_in"] = [p["process_name"] for p in entry["processes"][1:]
                            if p["process_name"] and p["process_name"] != entry["process_name"]]
    return people, meta


def get_floor_unmatched():
    """Rows from the latest sweep that could not be tied to anybody LDIS
    knows. Shown rather than dropped, because the usual cause is a name
    spelled differently in two uploads and that is fixable."""
    meta = get_latest_floor_snapshot()
    if not meta:
        return []
    conn = get_db()
    rows = conn.execute(
        "SELECT employee_id, full_name, manager_name, process_name, station "
        "FROM floor_presence WHERE snapshot_id = ? AND (employee_login IS NULL OR employee_login = '') "
        "ORDER BY full_name", (meta["id"],)).fetchall()
    conn.close()
    seen, out = set(), []
    for r in rows:
        key = (r["employee_id"], r["full_name"])
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(r))
    return out


def get_site_setting(key, default=None):
    """One site-level setting. Shares a table with the Shift Pulse keys
    because it is the same kind of thing — a per-site value somebody
    configured — but goes through its own accessor: the Shift Pulse pair
    deliberately refuses any key that is not one of the dashboard's
    proxied localStorage keys, and these are not."""
    conn = get_db()
    row = conn.execute(
        "SELECT setting_value FROM shift_pulse_settings WHERE setting_key = ?", (key,)).fetchone()
    conn.close()
    return row["setting_value"] if row and row["setting_value"] is not None else default


def set_site_setting(key, value, updated_by=None):
    conn = get_db()
    conn.execute(
        "INSERT INTO shift_pulse_settings (setting_key, setting_value, updated_by, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(setting_key) DO UPDATE SET "
        "setting_value=excluded.setting_value, updated_by=excluded.updated_by, "
        "updated_at=excluded.updated_at",
        (key, value, updated_by, _now()))
    conn.commit()
    conn.close()


def get_floor_aliases():
    """FCLM's name for a process, lowercased, to the jobs this site
    defines inside it.

    Learned from the cross-training upload, which carries both
    vocabularies in the same row: "FCLM Mapped" is what the report calls
    the process, "Merged Functions" is what this site calls the job
    trained in it. So the console does not have to be told that Each TSI
    means Stow Each Nike — it already knows, from the records it was
    given, and it keeps knowing when the site renames something.

    Ordered by how many people hold the training, so where a process
    holds several jobs the fallback is the one most of the floor is on.

    A site setting replaces the lot, for an upload that is wrong or has
    no FCLM Mapped column at all; the built-in seed fills gaps the
    upload leaves. Whatever is still unmapped keeps the name FCLM gave
    it — show what this site defines, and only otherwise what FCLM
    said."""
    raw = get_site_setting(FLOOR_ALIASES_KEY)
    if raw:
        try:
            parsed = json.loads(raw)
            cleaned = {}
            for key, value in (parsed or {}).items():
                names = value if isinstance(value, list) else [value]
                names = [str(n).strip() for n in names if str(n).strip()]
                if key and names:
                    cleaned[str(key).strip().lower()] = names
            if cleaned:
                return cleaned
        except (ValueError, TypeError, AttributeError):
            pass
    learned = _floor_learned_aliases()
    for key, names in FLOOR_DEFAULT_ALIASES.items():
        learned.setdefault(key, list(names))
    return learned


def _floor_learned_aliases():
    """The FCLM-to-defined map as the cross-training upload spells it."""
    conn = get_db()
    rows = conn.execute(
        "SELECT fclm_mapped, merged_function, COUNT(DISTINCT employee_login) AS people "
        "FROM xt_hours "
        "WHERE fclm_mapped IS NOT NULL AND fclm_mapped <> '' "
        "  AND merged_function IS NOT NULL AND merged_function <> '' "
        "GROUP BY fclm_mapped, merged_function "
        "ORDER BY people DESC").fetchall()
    conn.close()
    out = {}
    for row in rows:
        key = (row["fclm_mapped"] or "").strip().lower()
        name = (row["merged_function"] or "").strip()
        if not key or not name:
            continue
        names = out.setdefault(key, [])
        if name not in names:
            names.append(name)
    return out


def get_defined_processes():
    """Every process this site actually trains people on, as the
    cross-training upload spells them. The names on the page come from
    here wherever they can, so the floor and the training records use
    one vocabulary."""
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT merged_function FROM xt_hours "
        "WHERE merged_function IS NOT NULL AND merged_function <> ''").fetchall()
    conn.close()
    return sorted({(r["merged_function"] or "").strip() for r in rows if r["merged_function"]},
                  key=str.lower)


def get_floor_window_minutes():
    """How far back a sweep looks. Long enough that somebody on a break
    still counts as on site, short enough that it means "now"."""
    try:
        value = int(get_site_setting(FLOOR_WINDOW_KEY) or FLOOR_DEFAULT_WINDOW_MINUTES)
    except (TypeError, ValueError):
        return FLOOR_DEFAULT_WINDOW_MINUTES
    return max(5, min(value, 720))


FLOOR_CLOCK_STALE_MINUTES = 30


def _floor_task_assignment(state, entry):
    """How an incoming reading should treat the task already stored.

    Three different things arrive at this table. Employee Time Details
    knows what somebody is doing and says so. The attendance report
    knows only whether they are in the building — it has no idea what
    they are on, and must not wipe a task read a moment earlier. And a
    punch-out means whatever they were doing has stopped, so that one
    does clear it."""
    if state == "out":
        return ("current_title=NULL, current_process=NULL, current_function=NULL, "
                "current_kind=NULL, task_started_at=NULL, ")
    if not (entry.get("current_title") or entry.get("current_process")
            or entry.get("current_function")):
        return ("current_title=COALESCE(excluded.current_title, floor_clock.current_title), "
                "current_process=COALESCE(excluded.current_process, floor_clock.current_process), "
                "current_function=COALESCE(excluded.current_function, floor_clock.current_function), "
                "current_kind=COALESCE(excluded.current_kind, floor_clock.current_kind), "
                "task_started_at=COALESCE(excluded.task_started_at, floor_clock.task_started_at), ")
    return ("current_title=excluded.current_title, current_process=excluded.current_process, "
            "current_function=excluded.current_function, current_kind=excluded.current_kind, "
            "task_started_at=excluded.task_started_at, ")


def record_floor_clock(entries, checked_by=None):
    """Store what Employee Time Details said about a handful of people.

    Kept apart from the sweep on purpose. The sweep is one reading of the
    whole floor; this is one reading per person, so it arrives for
    whoever a manager happened to be looking at and each row carries its
    own freshness. Merging them would make a figure taken ten minutes
    ago look as current as one taken now."""
    stored = 0
    unresolved = 0
    now = _now()
    # The attendance report names people by employee id, not by login,
    # so the same matcher the sweep uses resolves them. Anything it
    # cannot place is counted and dropped rather than invented.
    identity = _floor_identity_map()
    by_id, by_login, by_name = _floor_known_people()
    conn = get_db()
    for entry in entries or []:
        login = (entry.get("employee_login") or "").strip()
        if not login:
            login, _method = _floor_match(entry, identity, by_id, by_login, by_name)
            login = (login or "").strip()
        if not login:
            unresolved += 1
            continue
        state = entry.get("clock_state")
        if state not in ("in", "out", "unknown", None):
            state = "unknown"
        task = {
            "title": entry.get("current_title") if state == "in" else None,
            "process": entry.get("current_process") if state == "in" else None,
            "function": entry.get("current_function") if state == "in" else None,
            "kind": entry.get("current_kind") if state == "in" else None,
            "started": entry.get("task_started_at") if state == "in" else None,
        }
        conn.execute(
            "INSERT INTO floor_clock (employee_login, employee_id, clock_state, "
            "clocked_in_at, clocked_out_at, photo_url, shift_code, home_location, "
            "current_title, current_process, current_function, current_kind, "
            "task_started_at, checked_at, checked_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (employee_login) DO UPDATE SET "
            "employee_id=COALESCE(excluded.employee_id, floor_clock.employee_id), "
            "clock_state=excluded.clock_state, clocked_in_at=excluded.clocked_in_at, "
            "clocked_out_at=excluded.clocked_out_at, "
            "photo_url=COALESCE(excluded.photo_url, floor_clock.photo_url), "
            "shift_code=COALESCE(excluded.shift_code, floor_clock.shift_code), "
            "home_location=COALESCE(excluded.home_location, floor_clock.home_location), "
            + _floor_task_assignment(state, entry) +
            "checked_at=excluded.checked_at, checked_by=excluded.checked_by",
            (login, entry.get("employee_id"), state or "unknown",
             entry.get("clocked_in_at"), entry.get("clocked_out_at"),
             entry.get("photo_url"), entry.get("shift_code"),
             entry.get("home_location"),
             task["title"], task["process"], task["function"], task["kind"], task["started"],
             now, checked_by))
        if entry.get("employee_id"):
            conn.execute(
                "INSERT INTO floor_identity (employee_id, employee_login, full_name, "
                "resolved_by, first_seen, last_seen) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT (employee_id) DO UPDATE SET employee_login=excluded.employee_login, "
                "resolved_by=excluded.resolved_by, last_seen=excluded.last_seen",
                (str(entry["employee_id"]), login, entry.get("full_name"),
                 "time-details", now, now))
        stored += 1
    conn.commit()
    conn.close()
    return {"stored": stored, "unresolved": unresolved}


def get_floor_clock():
    """Clock state by login, with how old each reading is. A reading
    older than FLOOR_CLOCK_STALE_MINUTES is handed back marked stale
    rather than withheld: a manager can judge a twenty-minute-old punch
    perfectly well, as long as nothing pretends it is live."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM floor_clock").fetchall()
    conn.close()
    out = {}
    for r in rows:
        entry = dict(r)
        entry["age_minutes"] = _minutes_since(entry.get("checked_at"))
        entry["is_stale"] = (entry["age_minutes"] is None
                             or entry["age_minutes"] > FLOOR_CLOCK_STALE_MINUTES)
        out[(entry["employee_login"] or "").lower()] = entry
    return out


def get_floor_photo_urls(logins=None):
    """Badge photo URLs, by login. Only ever a URL: the image itself
    stays on FCLM and is loaded by the manager's own browser, so this
    database never holds a photograph of anybody."""
    clock = get_floor_clock()
    return {k: v["photo_url"] for k, v in clock.items()
            if v.get("photo_url") and (logins is None or k in logins)}


def get_floor_photo_template():
    """The shape of a badge photo URL at this site, with {id} where the
    employee id goes.

    Read back out of the readings already stored rather than hard-coded,
    because only FCLM knows what that address looks like and it has no
    reason to keep it stable. Every stored reading that contains its own
    employee id tells us the shape; the one most of them agree on wins.
    FLOOR_PHOTO_TEMPLATE is the fallback for a site that has no readings
    yet, and is corrected by the first one that arrives.

    This is what makes photos appear for people nobody has run an
    Employee Time Details request for: their id is already on file from
    the cross-training upload, and the address is now known."""
    conn = get_db()
    rows = conn.execute(
        "SELECT employee_id, photo_url FROM floor_clock "
        "WHERE photo_url IS NOT NULL AND photo_url <> '' "
        "  AND employee_id IS NOT NULL AND employee_id <> ''").fetchall()
    conn.close()
    counts = {}
    for row in rows:
        emp_id = str(row["employee_id"]).strip()
        url = str(row["photo_url"]).strip()
        if not emp_id or emp_id not in url:
            continue
        if not url.startswith(FLOOR_PHOTO_HOST):
            continue
        template = url.replace(emp_id, "{id}")
        counts[template] = counts.get(template, 0) + 1
    if not counts:
        return FLOOR_PHOTO_TEMPLATE
    return max(sorted(counts), key=lambda t: counts[t])


def floor_photo_url(employee_id, template=None):
    """A badge photo address for one employee id, or None.

    The id is percent-encoded into the learned template and the result
    checked back against the FCLM host, so a template that somehow
    arrived pointing elsewhere cannot make this page load images from
    anywhere but FCLM."""
    if not employee_id:
        return None
    emp_id = str(employee_id).strip()
    if not emp_id:
        return None
    url = (template or FLOOR_PHOTO_TEMPLATE).replace("{id}", quote(emp_id, safe=""))
    return url if url.startswith(FLOOR_PHOTO_HOST) else None


def get_floor_processes():
    """The processes a sweep should cover at this site."""
    raw = get_site_setting(FLOOR_PROCESSES_KEY)
    if raw:
        try:
            parsed = json.loads(raw)
            cleaned = [
                {"key": p.get("key"), "process_id": str(p.get("process_id")),
                 "label": p.get("label") or p.get("key")}
                for p in parsed
                if p.get("key") and p.get("process_id")
            ]
            if cleaned:
                return cleaned
        except (ValueError, TypeError, AttributeError):
            pass
    return [{"key": k, "process_id": pid, "label": label}
            for k, pid, label in FLOOR_DEFAULT_PROCESSES]



def get_shift_pulse_settings():
    """Every shared Shift Pulse setting for the current site, as the flat
    {key: value} map the dashboard's own storage calls expect."""
    conn = get_db()
    rows = conn.execute(
        "SELECT setting_key, setting_value FROM shift_pulse_settings"
    ).fetchall()
    conn.close()
    return {r["setting_key"]: r["setting_value"] for r in rows}


def set_shift_pulse_setting(key, value, updated_by):
    """Upsert one shared setting. Values are stored exactly as the
    dashboard serialised them (JSON strings, mostly) so this layer never
    has to understand Shift Pulse's own shapes — it just has to hand back
    what was put in."""
    if not is_shift_pulse_shared_key(key):
        raise ValueError(f"{key!r} is not a shared Shift Pulse setting")
    conn = get_db()
    conn.execute(
        "INSERT INTO shift_pulse_settings (setting_key, setting_value, updated_by, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(setting_key) DO UPDATE SET "
        "setting_value=excluded.setting_value, updated_by=excluded.updated_by, "
        "updated_at=excluded.updated_at",
        (key, value, updated_by, _now()),
    )
    conn.commit()
    conn.close()


def get_shift_pulse_settings_meta():
    """Who last changed each setting and when — so the configuration page
    can show that these are shared values somebody owns, not local ones."""
    conn = get_db()
    rows = conn.execute(
        "SELECT setting_key, updated_by, updated_at FROM shift_pulse_settings "
        "ORDER BY updated_at DESC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# A training request is the other half of the planning loop. Everything
# else in the app starts from a record that already exists — somebody is
# overdue, so they get scheduled. This starts from a manager deciding
# somebody should learn something new (PIT, Jambuster, a role they want
# covered), where no overdue record exists to trigger it.
TRAINING_REQUEST_STATUSES = ("open", "scheduled", "declined")


def add_training_request(topic, nominees, requested_by, metric_key=None, shift=None,
                         department=None, reason=None, needed_by=None):
    """Raise a request for a training a manager wants, naming the people
    it is for. Returns the new request id.

    Nominees are stored by login with the name as it was at request
    time, so a request still reads correctly later even if somebody
    leaves the roster."""
    topic = (topic or "").strip()
    if not topic:
        raise ValueError("A training request needs a topic")
    if not nominees:
        raise ValueError("A training request needs at least one nominee")

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO training_requests (topic, metric_key, shift, department, reason, "
        "needed_by, status, requested_by, requested_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (topic, metric_key or None, shift or None, department or None,
         (reason or "").strip() or None, needed_by or None, "open", requested_by, _now()),
    )
    request_id = cur.lastrowid
    for nominee in nominees:
        login = (nominee.get("employee_login") or "").strip()
        if not login:
            continue
        cur.execute(
            "INSERT INTO training_request_nominees (request_id, employee_login, full_name) "
            "VALUES (?,?,?) ON CONFLICT (request_id, employee_login) DO NOTHING",
            (request_id, login, (nominee.get("full_name") or login).strip()),
        )
    conn.commit()
    conn.close()
    return request_id


def get_training_requests(status=None, requested_by=None):
    """Requests with their nominees attached, newest first."""
    conn = get_db()
    q = "SELECT * FROM training_requests WHERE 1=1"
    params = []
    if status:
        if isinstance(status, (list, tuple)):
            if not status:
                conn.close()
                return []
            q += f" AND status IN ({','.join('?' * len(status))})"
            params.extend(status)
        else:
            q += " AND status = ?"
            params.append(status)
    if requested_by:
        q += " AND lower(requested_by) = ?"
        params.append(requested_by.lower())
    rows = [dict(r) for r in conn.execute(q + " ORDER BY requested_at DESC", params).fetchall()]
    if rows:
        ids = [r["id"] for r in rows]
        nominees = conn.execute(
            f"SELECT * FROM training_request_nominees WHERE request_id IN "
            f"({','.join('?' * len(ids))}) ORDER BY full_name", ids
        ).fetchall()
        by_request = {}
        for n in nominees:
            by_request.setdefault(n["request_id"], []).append(dict(n))
        for row in rows:
            row["nominees"] = by_request.get(row["id"], [])
    conn.close()
    return rows


def decide_training_request(request_id, status, decided_by, note=None, slot_id=None):
    """Mark a request scheduled or declined. A declined request keeps its
    note: a manager who asked for training deserves to know why not,
    and the request stays on the record rather than disappearing."""
    if status not in TRAINING_REQUEST_STATUSES:
        raise ValueError(f"{status!r} is not a training request status")
    conn = get_db()
    conn.execute(
        "UPDATE training_requests SET status=?, decided_by=?, decided_at=?, "
        "decision_note=?, slot_id=? WHERE id=?",
        (status, decided_by, _now(), (note or "").strip() or None, slot_id, request_id),
    )
    conn.commit()
    conn.close()


def get_training_request_topics():
    """Topics worth offering a manager, drawn from what the site already
    trains on rather than a hardcoded menu: the training catalogue, the
    requirements tracked_items carries, and the Indirect Roles config.
    A manager can still type something new."""
    conn = get_db()
    topics = set()
    for row in conn.execute("SELECT name FROM trainings WHERE active=1").fetchall():
        if row["name"]:
            topics.add(row["name"].strip())
    for row in conn.execute(
        "SELECT DISTINCT subcategory FROM tracked_items WHERE subcategory IS NOT NULL"
    ).fetchall():
        if row["subcategory"]:
            topics.add(row["subcategory"].strip())
    for row in conn.execute("SELECT DISTINCT role FROM ir_role_config").fetchall():
        if row["role"]:
            topics.add(row["role"].strip())
    for row in conn.execute(
        "SELECT DISTINCT indirect_role FROM ir_dashboard WHERE indirect_role IS NOT NULL"
    ).fetchall():
        if row["indirect_role"]:
            topics.add(row["indirect_role"].strip())
    conn.close()
    return sorted(topics, key=str.lower)


def get_associate_directory(am_logins=None, fc=None):
    """Every associate in a manager's scope, with what the site actually
    knows about each of them: their L&D compliance record by section,
    the Indirect Roles they hold, the processes they are cross-trained
    on, and whether they are an Ambassador.

    Nothing here is a new source — it is the four existing ones joined on
    the login, which is the only thing they share. An associate appears
    if any of those sources has them, so somebody who is cross-trained
    but carries no compliance record is still visible rather than
    silently absent.

    am_logins is the manager scope (a login, a list, or None for the
    whole site); roles and processes come back as lists in the order the
    site records them, not a fixed menu, because which roles exist is a
    per-site fact.
    """
    if isinstance(am_logins, (list, tuple)) and not am_logins:
        return []

    def scope_clause(column, params):
        if not am_logins:
            return "", params
        if isinstance(am_logins, (list, tuple)):
            params.extend(am_logins)
            return f" AND lower({column}) IN ({','.join('?' * len(am_logins))})", params
        params.append(am_logins)
        return f" AND lower({column}) = ?", params

    lowered = ([a.lower() for a in am_logins] if isinstance(am_logins, (list, tuple))
               else (am_logins.lower() if am_logins else None))

    conn = get_db()
    people = {}

    def person(login, full_name=None):
        key = (login or "").lower()
        if not key:
            return None
        entry = people.setdefault(key, {
            "employee_login": login, "full_name": full_name or login,
            "sections": {}, "roles": [], "processes": [],
            "is_ambassador": False, "ambassador_kinds": [],
            "shift": None, "department": None, "manager": None,
        })
        if full_name and (not entry["full_name"] or entry["full_name"] == entry["employee_login"]):
            entry["full_name"] = full_name
        return entry

    # 1. Compliance records — one row per person per requirement.
    q = "SELECT employee_login, full_name, am_login, section, subcategory, status, due_date FROM tracked_items WHERE employee_login IS NOT NULL"
    params = []
    q2, params = scope_clause("am_login", params)
    q += q2
    if fc:
        q += " AND fc = ?"
        params.append(fc)
    for r in conn.execute(q, params).fetchall():
        entry = person(r["employee_login"], r["full_name"])
        if entry is None:
            continue
        entry["manager"] = entry["manager"] or r["am_login"]
        bucket = status_bucket(r["status"])
        sec = entry["sections"].setdefault(r["section"], {"ok": 0, "risk": 0, "gap": 0, "items": []})
        sec[bucket] += 1
        if bucket != "ok":
            sec["items"].append({"subcategory": r["subcategory"], "status": r["status"],
                                 "due_date": r["due_date"], "bucket": bucket})

    # 2. Cross-training processes and proficiency.
    q = "SELECT employee_login, full_name, supervisor_login, merged_function, proficiency_status, shift, fclm_mapped FROM xt_hours WHERE employee_login IS NOT NULL"
    params = []
    q2, params = scope_clause("supervisor_login", params)
    q += q2
    if fc:
        q += " AND fc = ?"
        params.append(fc)
    for r in conn.execute(q, params).fetchall():
        entry = person(r["employee_login"], r["full_name"])
        if entry is None:
            continue
        entry["manager"] = entry["manager"] or r["supervisor_login"]
        entry["shift"] = entry["shift"] or r["shift"]
        entry["department"] = entry["department"] or r["fclm_mapped"]
        if r["merged_function"]:
            entry["processes"].append({"process": r["merged_function"],
                                       "proficiency": r["proficiency_status"]})

    # 3. Indirect Roles held. ir_dashboard carries its own manager
    #    column, so the same scope applies without going through a join.
    q = "SELECT login, full_name, manager_login, indirect_role, indirect_role_status, shift FROM ir_dashboard WHERE login IS NOT NULL"
    params = []
    q2, params = scope_clause("manager_login", params)
    q += q2
    for r in conn.execute(q, params).fetchall():
        # Only attach a role to somebody already in scope when the scope
        # is a manager's: ir_dashboard's manager column is sparse, and
        # inventing people from it would widen the team silently.
        key = (r["login"] or "").lower()
        if lowered is not None and key not in people and not r["manager_login"]:
            continue
        entry = person(r["login"], r["full_name"])
        if entry is None:
            continue
        entry["shift"] = entry["shift"] or r["shift"]
        if r["indirect_role"]:
            entry["roles"].append({"role": r["indirect_role"],
                                   "status": r["indirect_role_status"]})

    # 4. Ambassadors — an instructor flag, not a role record.
    for r in conn.execute(
        "SELECT login, full_name, department, shift, is_process_ambassador, "
        "is_indirect_roles_ambassador FROM ambassadors WHERE active=1"
    ).fetchall():
        key = (r["login"] or "").lower()
        if key not in people:
            continue
        entry = people[key]
        entry["is_ambassador"] = True
        if r["is_process_ambassador"]:
            entry["ambassador_kinds"].append("Process")
        if r["is_indirect_roles_ambassador"]:
            entry["ambassador_kinds"].append("Indirect Roles")
        entry["department"] = entry["department"] or r["department"]
    conn.close()

    out = []
    for entry in people.values():
        totals = {"ok": 0, "risk": 0, "gap": 0}
        for sec in entry["sections"].values():
            for bucket in totals:
                totals[bucket] += sec[bucket]
        tracked = totals["ok"] + totals["risk"] + totals["gap"]
        entry["totals"] = totals
        entry["tracked_items"] = tracked
        entry["compliance_pct"] = round(100 * totals["ok"] / tracked) if tracked else None
        entry["open_items"] = [i for sec in entry["sections"].values() for i in sec["items"]]
        entry["open_items"].sort(key=lambda i: (0 if i["bucket"] == "gap" else 1,
                                                i["due_date"] or "9999"))
        entry["roles"].sort(key=lambda r: r["role"].lower())
        entry["processes"].sort(key=lambda p: p["process"].lower())
        entry["ambassador_kinds"] = sorted(set(entry["ambassador_kinds"]))
        entry["lapsed_processes"] = [p for p in entry["processes"]
                                     if p["proficiency"] == "Lapsed"]
        out.append(entry)

    out.sort(key=lambda e: (e["compliance_pct"] if e["compliance_pct"] is not None else 101,
                            (e["full_name"] or "").lower()))
    return out


def get_site_weekly_metric_series(weeks=8):
    """Per-metric weekly history for the current site — {metric_key:
    [(week_start, value)]} — the sparkline behind each metric card on
    Reporting.

    Same basis and same caveat as get_site_weekly_composite_series: each
    point is the mean across whichever managers were snapshotted that
    week, which is not the same quantity as the live site-wide rollup
    shown as the card's headline figure. Weeks with no snapshot for a
    metric are absent from that metric's series rather than plotted as
    zero.
    """
    cutoff = (date.today() - timedelta(weeks=weeks)).isoformat()
    placeholders = ",".join("?" * len(OLR_METRIC_KEYS))
    conn = get_db()
    rows = conn.execute(
        f"SELECT week_start, metric_key, AVG(value) AS avg_value FROM olr_weekly_metrics "
        f"WHERE week_start >= ? AND metric_key IN ({placeholders}) AND value IS NOT NULL "
        f"GROUP BY week_start, metric_key ORDER BY week_start",
        [cutoff] + list(OLR_METRIC_KEYS),
    ).fetchall()
    conn.close()

    series = {key: [] for key in OLR_METRIC_KEYS}
    for r in rows:
        series[r["metric_key"]].append((r["week_start"], round(r["avg_value"], 1)))
    return series


def get_login_weekly_composite_series(login, weeks=8):
    """One manager's own Total L&D composite week by week, for the trend
    on their card in SOM/OM Overview. Reads the same snapshots as the
    OLR page, so a manager's trend here and on their OLR agree."""
    cutoff = (date.today() - timedelta(weeks=weeks)).isoformat()
    weekly = get_olr_weekly_series(login, since=cutoff)
    out = []
    for week_start in sorted(weekly):
        composite = _olr_composite({k: v for k, v in weekly[week_start].items()
                                    if k in OLR_METRIC_KEYS})
        if composite is not None:
            out.append((week_start, round(composite, 1)))
    return out


def get_week_plan_utilisation(week_start):
    """Seats booked against seats offered on the current site's approved
    training plan for one week. Slots with no capacity set contribute
    their booked attendees but no seats, so utilisation can never be
    inflated by a slot nobody sized."""
    slots = get_training_slots(week_start)
    capacity = sum(s["capacity"] or 0 for s in slots)
    booked = sum(len(s.get("attendees") or []) for s in slots)
    return {
        "slots": len(slots),
        "capacity": capacity,
        "booked": booked,
        "seats_free": max(capacity - booked, 0),
        "pct": round(100 * booked / capacity) if capacity else None,
    }


def get_olr_averages(login):
    """WoW average (mean of every uploaded week in the last 12 months),
    month averages, quarter averages, and a simple development trend —
    most recent quarter's average vs the quarter before it. Each
    average is computed per metric, plus an overall composite (mean
    across whichever metrics are present that period)."""
    series = get_olr_weekly_series(login)
    weeks_sorted = sorted(series.keys())

    per_metric_values = {k: [] for k in OLR_METRIC_KEYS}
    composite_by_week = {}
    for wk in weeks_sorted:
        for k, v in series[wk].items():
            if v is not None and k in per_metric_values:
                per_metric_values[k].append(v)
        composite_by_week[wk] = _olr_composite(series[wk])

    wow_avg = {k: (sum(v) / len(v) if v else None) for k, v in per_metric_values.items()}
    composite_values = [v for v in composite_by_week.values() if v is not None]
    wow_composite_avg = sum(composite_values) / len(composite_values) if composite_values else None

    def period_key_month(wk):
        return wk[:7]  # YYYY-MM

    def period_key_quarter(wk):
        y, m = wk[:4], int(wk[5:7])
        q = (m - 1) // 3 + 1
        return f"{y}-Q{q}"

    def grouped_composite_avg(keyfunc):
        buckets = {}
        for wk, comp in composite_by_week.items():
            if comp is None:
                continue
            buckets.setdefault(keyfunc(wk), []).append(comp)
        return {k: sum(v) / len(v) for k, v in buckets.items()}

    month_avgs = grouped_composite_avg(period_key_month)
    quarter_avgs = grouped_composite_avg(period_key_quarter)

    quarters_sorted = sorted(quarter_avgs.keys())
    development = None
    if len(quarters_sorted) >= 2:
        latest, prior = quarter_avgs[quarters_sorted[-1]], quarter_avgs[quarters_sorted[-2]]
        diff = latest - prior
        if abs(diff) < 1:
            development = {"direction": "flat", "diff": round(diff, 1)}
        elif diff > 0:
            development = {"direction": "up", "diff": round(diff, 1)}
        else:
            development = {"direction": "down", "diff": round(diff, 1)}

    return {
        "weeks_recorded": len(weeks_sorted),
        "wow_avg_by_metric": wow_avg,
        "wow_composite_avg": round(wow_composite_avg, 1) if wow_composite_avg is not None else None,
        "month_avgs": {k: round(v, 1) for k, v in month_avgs.items()},
        "quarter_avgs": {k: round(v, 1) for k, v in quarter_avgs.items()},
        "latest_quarter": quarters_sorted[-1] if quarters_sorted else None,
        "latest_quarter_avg": round(quarter_avgs[quarters_sorted[-1]], 1) if quarters_sorted else None,
        "development": development,
    }


def get_olr_escalation_counts(login, since=None):
    """Phase 1/2/3 escalation counts — record escalations and Log
    Escalation tickets both — CONCERNING this person (am_login /
    concerning_manager), created/escalated in the last 12 months by
    default. Deliberately concerning-only, not assigned-to — OLR is
    reviewing THEIR performance, so what's assigned to them to help
    someone else isn't relevant here, only what's been raised about
    their own team."""
    if not since:
        since = (date.today() - timedelta(days=365)).isoformat()
    conn = get_db()
    record_rows = conn.execute(
        """SELECT re.phase, COUNT(*) as n FROM record_escalations re
           JOIN tracked_items ti ON ti.id = re.tracked_item_id
           WHERE ti.am_login=? AND re.escalated_at>=? GROUP BY re.phase""",
        (login, since),
    ).fetchall()
    ticket_rows = conn.execute(
        "SELECT phase, COUNT(*) as n FROM escalation_tickets WHERE concerning_manager=? AND created_at>=? GROUP BY phase",
        (login, since),
    ).fetchall()
    conn.close()
    counts = {1: 0, 2: 0, 3: 0}
    for r in record_rows:
        counts[r["phase"]] = counts.get(r["phase"], 0) + r["n"]
    for r in ticket_rows:
        counts[r["phase"]] = counts.get(r["phase"], 0) + r["n"]
    return counts


@request_memoize
def _roster_rows_by_roles(roles):
    conn = get_db()
    rows = conn.execute(
        f"SELECT * FROM user_roles WHERE role IN ({','.join('?' * len(roles))}) ORDER BY login",
        list(roles),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@request_memoize
def logins_in_current_data():
    """Every login the current uploaded data mentions, in any role.

    user_roles is assigned by hand and nothing ever clears it, so a
    manager who has left keeps their row — and with it a place on every
    ranking built from that roster. The uploaded exports are the thing
    that actually turns over: somebody who has gone stops appearing in
    them. This is the set to ask "is this person still here?" against.

    Both sides of each table are read, because a manager appears in the
    compliance exports as somebody's supervisor rather than as a row of
    their own.
    """
    conn = get_db()
    found = set()
    # Only the tables an upload replaces or prunes, because the question
    # is who is still here. org_map is deliberately not among them: it is
    # an accumulating employee-to-manager lookup that nothing clears, so
    # everyone who ever appeared is in it for good, and asking it would
    # answer "yes, still here" about every leaver forever.
    for sql in (
            "SELECT DISTINCT employee_login AS login FROM tracked_items",
            "SELECT DISTINCT am_login AS login FROM tracked_items",
            "SELECT DISTINCT employee_login AS login FROM xt_hours",
            "SELECT DISTINCT supervisor_login AS login FROM xt_hours",
            "SELECT DISTINCT login FROM ir_dashboard",
            "SELECT DISTINCT manager_login AS login FROM ir_dashboard",
            "SELECT DISTINCT login FROM ir_roster",
    ):
        try:
            for row in conn.execute(sql).fetchall():
                login = (row["login"] or "").strip().lower()
                if login:
                    found.add(login)
        except Exception:
            # A table an older deployment has not built yet is not a
            # reason to call everybody departed.
            continue
    conn.close()
    return found


def get_roster_by_roles(roles):
    """user_roles rows whose role is in the given list, for grouping the
    User Management roster by category (Admins/Trainers, SOM/OM, AM/Team
    Lead, etc.).

    Every caller gets its own copy of the rows. The read behind it is
    memoized for the request — a ranking page asks for the same manager
    list nine times — and handing nine callers the same dicts would mean
    one of them annotating a row and the other eight finding it
    annotated."""
    if not roles:
        return []
    return [dict(r) for r in _roster_rows_by_roles(tuple(roles))]


@request_memoize
def _ams_by_trainer():
    """The whole trainer-to-AM assignment table, by trainer login."""
    conn = get_db()
    rows = conn.execute(
        "SELECT trainer_login, am_login FROM trainer_am_assignments "
        "ORDER BY trainer_login, am_login"
    ).fetchall()
    conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["trainer_login"], []).append(r["am_login"])
    return out


def get_ams_for_trainer(trainer_login):
    return list(_ams_by_trainer().get(trainer_login, []))


def assign_am_to_trainer(trainer_login, am_login):
    conn = get_db()
    conn.execute(
        "INSERT INTO trainer_am_assignments (trainer_login, am_login, assigned_at) VALUES (?,?,?) ON CONFLICT (trainer_login, am_login) DO NOTHING",
        (trainer_login, am_login, _now()),
    )
    conn.commit()
    conn.close()


def assign_ams_to_trainer(trainer_login, am_logins):
    """Bulk version — assign several AMs to a trainer in one go."""
    for am_login in am_logins:
        assign_am_to_trainer(trainer_login, am_login)


def reassign_am(am_login, from_trainer, to_trainer):
    """Move a single AM from one trainer to another in one action, instead
    of unassign-then-reassign as two separate steps."""
    if from_trainer == to_trainer:
        return
    conn = get_db()
    conn.execute(
        "DELETE FROM trainer_am_assignments WHERE trainer_login=? AND am_login=?",
        (from_trainer, am_login),
    )
    conn.execute(
        "INSERT INTO trainer_am_assignments (trainer_login, am_login, assigned_at) VALUES (?,?,?) ON CONFLICT (trainer_login, am_login) DO NOTHING",
        (to_trainer, am_login, _now()),
    )
    conn.commit()
    conn.close()


def unassign_am_from_trainer(trainer_login, am_login):
    conn = get_db()
    conn.execute(
        "DELETE FROM trainer_am_assignments WHERE trainer_login=? AND am_login=?",
        (trainer_login, am_login),
    )
    conn.commit()
    conn.close()


# ------------------------------------------------------------------ roles --
# Role is assigned per-login by an admin-tier user (or requested by the
# user and approved). Unassigned logins get None ("pending").

@request_memoize
def _user_roles_by_login():
    """Every row of user_roles, by login, read once per request.

    The ranking pages ask about one manager at a time, once per manager,
    and each of those asks used to be its own statement — forty-four
    round trips to RDS to answer forty-four questions about one small
    table. This reads the table whole and every per-login lookup below
    answers out of it. One row or all of them is the same single round
    trip; the saving is the other forty-three.

    Outside a request scope request_memoize is a pass-through, so a
    script that asks about one login still only pays for one read."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM user_roles").fetchall()
    conn.close()
    return {r["login"]: dict(r) for r in rows}


def get_user_role(login):
    if not login:
        return None
    row = _user_roles_by_login().get(login)
    return row["role"] if row else None


def get_user_shift_and_department(login):
    if not login:
        return None, None
    row = _user_roles_by_login().get(login)
    if not row:
        return None, None
    return row["shift"], row["department"]


def set_user_role(login, role, assigned_by, shift=None, department=None, full_name=None, title=None):
    # Shift only means anything for the shift-bound roles; storing it for
    # an exempt role (Learning Manager, Senior Operations Manager, Admin)
    # would just be misleading data, so it's dropped.
    if role not in SHIFT_BOUND_ROLES:
        shift = None
    conn = get_db()
    conn.execute(
        "INSERT INTO user_roles (login, role, shift, department, full_name, title, assigned_by, assigned_at) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(login) DO UPDATE SET role=excluded.role, shift=excluded.shift, "
        "department=COALESCE(excluded.department, user_roles.department), "
        "full_name=COALESCE(excluded.full_name, user_roles.full_name), "
        "title=COALESCE(excluded.title, user_roles.title), "
        "assigned_by=excluded.assigned_by, assigned_at=excluded.assigned_at",
        (login, role, shift, department, full_name, title, assigned_by, _now()),
    )
    conn.commit()
    conn.close()
    # An approved request for this login is now resolved — clear any others
    # left pending so they don't linger in the queue.
    conn = get_db()
    conn.execute(
        "UPDATE role_requests SET status='approved', decided_by=?, decided_at=? WHERE login=? AND status='pending'",
        (assigned_by, _now(), login),
    )
    conn.commit()
    conn.close()
    # Being given the Trainer role is the ONLY thing that makes someone
    # eligible to have AMs assigned to them — no separate "add trainer"
    # step. This just satisfies the trainer_am_assignments FK invisibly;
    # get_trainers() below only ever surfaces logins that currently hold
    # the role, so a stale trainers row from a past role never resurfaces.
    if role == "trainer":
        add_trainer(login, full_name=None)


def set_reports_to(login, manager_login):
    """Who this person's manager is, for walking the org tree (used to
    find a manager's indirect reports too, not just their direct AMs).
    A Team Lead's department is kept in sync with their Area Manager's
    whenever this relationship is set or changes — see
    sync_team_lead_department below."""
    conn = get_db()
    conn.execute("UPDATE user_roles SET reports_to=? WHERE login=?", (manager_login or None, login))
    conn.commit()
    conn.close()
    sync_team_lead_department(login)


def sync_team_lead_department(login):
    """A Team Lead's department should always match their Area Manager's
    — actively kept in sync (not just filled once if blank) whenever
    their reports-to relationship is set or changes, whether that's from
    auto-detect or a manual edit. No-op for anyone who isn't a Team
    Lead, has no manager set, or whose manager isn't an AM with a
    department of their own yet."""
    conn = get_db()
    row = conn.execute("SELECT role, reports_to FROM user_roles WHERE login=?", (login,)).fetchone()
    if not row or row["role"] != "team_lead" or not row["reports_to"]:
        conn.close()
        return
    manager = conn.execute("SELECT role, department FROM user_roles WHERE login=?", (row["reports_to"],)).fetchone()
    conn.close()
    if manager and manager["role"] == "am" and manager["department"]:
        conn = get_db()
        conn.execute("UPDATE user_roles SET department=? WHERE login=?", (manager["department"], login))
        conn.commit()
        conn.close()


def set_department(login, department):
    """Direct, unconditional set (can clear it back to blank) — unlike
    set_user_role's department handling, which COALESCEs and so can
    never be used to clear an existing value. Editable from User
    Management regardless of how it first got filled in (auto-detect's
    roster lookup, or by hand here)."""
    conn = get_db()
    conn.execute("UPDATE user_roles SET department=? WHERE login=?", (department or None, login))
    conn.commit()
    conn.close()


def set_title(login, title):
    """Free-text job title, separate from the fixed role dropdown — this
    is what the Phase 3 escalation auto-lookup fuzzy-matches against
    ('Sr Ops Manager', 'Snr Operations', 'Interim Senior Operations
    Manager', 'General Manager', 'Site Lead', etc.)."""
    conn = get_db()
    conn.execute("UPDATE user_roles SET title=? WHERE login=?", (title or None, login))
    conn.commit()
    conn.close()


def mark_login_activated(login):
    """First-ever login marker — 'activated' means they've actually
    signed into the tool at least once, as distinct from just having a
    role assigned by an admin. Only writes the first time (WHERE
    activated_at IS NULL), so this is cheap to call on every request."""
    conn = get_db()
    conn.execute(
        "UPDATE user_roles SET activated_at=? WHERE login=? AND activated_at IS NULL",
        (_now(), login),
    )
    conn.commit()
    conn.close()


def is_login_activated(login):
    conn = get_db()
    row = conn.execute("SELECT activated_at FROM user_roles WHERE login=?", (login,)).fetchone()
    conn.close()
    return bool(row and row["activated_at"])



def suggest_am_profile(login):
    """Best-guess profile for an AM being assigned a role, sourced from
    data L&D already has rather than typed in by hand:
    - full_name: the AM's own row in Safety Training Compliance, if they
      have one (AMs are Amazon employees too, so they often show up in
      that export under their own login same as any associate).
    - shift: the most common shift among this AM's direct reports
      (tracked_items.am_login = this login), across every section.
    - department: the most common home department (fclm_mapped) among
      those same reports, looked up in the cross-training hours file.
    Any piece with no data to infer from comes back None — the caller
    decides whether to leave the field blank or keep what's already
    there."""
    login = (login or "").strip()
    if not login:
        return {"full_name": None, "shift": None, "department": None}
    conn = get_db()
    name_row = conn.execute(
        "SELECT full_name FROM tracked_items WHERE section='compliance_safety' AND lower(employee_login)=? "
        "AND full_name IS NOT NULL ORDER BY updated_at DESC LIMIT 1",
        (login.lower(),),
    ).fetchone()
    full_name = name_row["full_name"] if name_row else None

    shift_row = conn.execute(
        "SELECT shift, COUNT(*) as n FROM tracked_items WHERE lower(am_login)=? AND shift IS NOT NULL "
        "GROUP BY shift ORDER BY n DESC LIMIT 1",
        (login.lower(),),
    ).fetchone()
    shift = shift_row["shift"] if shift_row else None

    report_logins = [r["employee_login"] for r in conn.execute(
        "SELECT DISTINCT employee_login FROM tracked_items WHERE lower(am_login)=? AND employee_login IS NOT NULL",
        (login.lower(),),
    ).fetchall()]
    department = None
    if report_logins:
        placeholders = ",".join("?" * len(report_logins))
        dept_row = conn.execute(
            f"SELECT fclm_mapped, COUNT(DISTINCT employee_login) as n FROM xt_hours "
            f"WHERE employee_login IN ({placeholders}) AND fclm_mapped IS NOT NULL "
            f"GROUP BY fclm_mapped ORDER BY n DESC LIMIT 1",
            report_logins,
        ).fetchone()
        department = dept_row["fclm_mapped"] if dept_row else None
    conn.close()
    return {"full_name": full_name, "shift": shift, "department": department}


@request_memoize
def _reports_by_manager():
    """Who reports directly to whom, for the whole org, read once.

    The walk below used to issue one statement per level of the tree and
    was itself called once per manager by the rankings, so an org three
    deep cost a hundred and thirty round trips to read one small table.
    The shape of the tree does not change between those calls."""
    reports = {}
    for row in _user_roles_by_login().values():
        manager = row.get("reports_to")
        if manager:
            reports.setdefault(manager, []).append(row["login"])
    return reports


def get_descendant_ams(login):
    """Every login (direct or indirect) that reports up to this manager
    via the reports_to chain — {login: is_direct}. Empty dict for a leaf
    manager with nobody reporting to them."""
    reports = _reports_by_manager()
    result = {}
    frontier = [login]
    seen = {login}
    while frontier:
        next_frontier = []
        for manager in frontier:
            for report in reports.get(manager, []):
                if report in seen:
                    continue
                seen.add(report)
                result[report] = (manager == login)
                next_frontier.append(report)
        frontier = next_frontier
    return result


def get_am_breakdown_for_scope(sections, am_logins, fc=None):
    """For each manager login in scope, their own compliance gap count —
    surfaces which one is actually dragging a rolled-up number down."""
    out = []
    for am in am_logins:
        items = get_items(section=sections, am_login=am, fc=fc)
        if not items:
            continue
        gap_count = sum(1 for it in items if status_bucket(it["status"]) in ("risk", "gap"))
        out.append({
            "am_login": am, "total": len(items), "gap_count": gap_count,
            "pct_ok": round(100 * (len(items) - gap_count) / len(items)) if items else None,
        })
    out.sort(key=lambda r: -r["gap_count"])
    return out


def get_all_user_roles():
    conn = get_db()
    rows = conn.execute("SELECT * FROM user_roles ORDER BY login").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def revoke_user_role(login):
    """Removes a login's assigned role entirely — they go back to pending
    (no role) rather than being deleted as a user; if a fresh role request
    comes in later that's handled the normal way."""
    conn = get_db()
    conn.execute("DELETE FROM user_roles WHERE login=?", (login,))
    conn.commit()
    conn.close()


def request_role(login, requested_role):
    conn = get_db()
    conn.execute(
        "INSERT INTO role_requests (login, requested_role, status, requested_at) VALUES (?,?, 'pending', ?)",
        (login, requested_role, _now()),
    )
    conn.commit()
    conn.close()


def get_pending_role_requests():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM role_requests WHERE status='pending' ORDER BY requested_at"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def decide_role_request(request_id, approve, decided_by, role_if_approved=None):
    conn = get_db()
    row = conn.execute("SELECT * FROM role_requests WHERE id=?", (request_id,)).fetchone()
    conn.close()
    if not row:
        return
    if approve:
        set_user_role(row["login"], role_if_approved or row["requested_role"], decided_by)
    else:
        conn = get_db()
        conn.execute(
            "UPDATE role_requests SET status='denied', decided_by=?, decided_at=? WHERE id=?",
            (decided_by, _now(), request_id),
        )
        conn.commit()
        conn.close()


# ====================================================================
# Cross-training planning data: roster, shift calendar, associate day
#
# Three of the five inputs the cross-training standards evaluation
# reads (the other two, Hours on Function and process volume, have their
# own ingesters above). The shapes are written down for a site in
# LDIS_Day_Plan_Data_Spec.md, and the downloadable templates on the Data
# Upload tab are generated from the same sample the page can show, so a
# file built from a template always loads.
# ====================================================================

def _roster_date(value):
    """The roster writes dates as 'Tue Nov 03 00:00:00 UTC 2026' — Java's
    Date.toString — which none of the spreadsheet shapes match."""
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%a %b %d %H:%M:%S UTC %Y", "%a %b %d %H:%M:%S %Z %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return _volume_date(text)


def ingest_roster_csv(file_bytes, filename, uploaded_by=None):
    """The employee roster (employeeList export). Full replace: the file
    is the list of who is employed today, so anyone it no longer contains
    has left and must stop counting as available.

    Home department is deliberately NOT taken from here. The roster's
    Department ID is a cost centre — at SCN2 one code covers RSP, Pack
    Multis, Ship Dock and Pack Singles — so home department comes from
    Hours on Function's 'fclm mapped', which the roster's Management Area
    ID agrees with one-for-one. Both IDs are stored for reference."""
    text = file_bytes.decode("utf-8-sig")
    rows = []
    skipped = 0
    for raw in csv.DictReader(io.StringIO(text)):
        row = _ci_row(raw)
        login = (_clean(row.get("user id") or row.get("employee login") or row.get("login")) or "").lower()
        if not login:
            skipped += 1
            continue
        pattern = _clean(row.get("shift pattern") or row.get("shift"))
        rows.append((login, _clean(row.get("employee id")), _clean(row.get("employee name") or row.get("name")),
                     _clean(row.get("department id")), _clean(row.get("management area id")),
                     pattern, _derive_shift(pattern), _clean(row.get("employment type")),
                     _clean(row.get("job title")), _roster_date(row.get("employment start date")),
                     _clean(row.get("employee status")) or "Active", _clean(row.get("manager name"))))
    if not rows:
        # An empty or unreadable file is not "everybody left". Replacing
        # with nothing would mark the whole site unavailable.
        raise ValueError("no rows with a User ID were found — is this the employee list export?")
    conn = get_db()
    now = _now()
    conn.execute("DELETE FROM employee_roster")
    seen = set()
    for row in rows:
        if row[0] in seen:
            continue
        seen.add(row[0])
        conn.execute(
            "INSERT INTO employee_roster (employee_login, employee_id, full_name, department_id, "
            "management_area_id, shift_pattern, shift, employment_type, job_title, start_date, "
            "status, manager_name, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", row + (now,))
    conn.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                 (filename, "employee_roster", now, len(seen)))
    conn.commit()
    conn.close()
    return {"loaded": len(seen), "skipped": skipped}


def _calendar_stamp(value):
    text = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def _clock_minutes(value):
    """Minutes past midnight from '13:30', '13:30:00' or a full stamp."""
    text = (value or "").strip()
    stamp = _calendar_stamp(text)
    if stamp:
        return stamp.hour * 60 + stamp.minute
    match = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", text)
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _length_minutes(value, in_hours=False):
    """A break's length: '30', '0.5' in an hours column, '00:30', '0:30:00'."""
    text = (value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", text)
    if match:
        return int(match.group(1)) * 60 + int(match.group(2))
    try:
        number = float(text.replace(",", "."))
    except ValueError:
        return None
    return number * 60 if in_hours else number


def _sspot_breaks(row):
    """(unpaid minutes, paid minutes, found) from whatever break columns an
    SSPOT export carries. The exports seen so far have none, and the ones
    that do are not all laid out alike, so this reads by shape rather
    than by one name: a length column ('Break Minutes', 'Unpaid Break
    Duration', 'Break 1 Length (hrs)'), or a start and an end ('Break 1
    Start' / 'Break 1 End'), several of either summed. A column calling
    itself paid, and not unpaid, is a paid break: it stays in the hours."""
    unpaid = paid = 0.0
    found = False
    for key, value in row.items():
        if "break" not in key or not (value or "").strip() or key.endswith("end") and "start" not in key \
                and key.replace("end", "start") in row:
            continue
        is_paid = "paid" in key and "unpaid" not in key
        if "start" in key:
            begin = _clock_minutes(value)
            end = _clock_minutes(row.get(key.replace("start", "end")))
            if begin is None or end is None:
                continue
            minutes = (end - begin) % (24 * 60)
        else:
            minutes = _length_minutes(value, in_hours=any(w in key for w in ("hour", "hrs", "(h)")))
            if minutes is None:
                continue
        if not 0 <= minutes <= 180:
            continue                                   # not a break: a bad cell, or a whole shift
        found = True
        if is_paid:
            paid += minutes
        else:
            unpaid += minutes
    return unpaid, paid, found


def ingest_shift_calendar_csv(file_bytes, filename, uploaded_by=None):
    """The SSPOT shift calendar: one row per cohort per working day.

    A cohort is a shift pattern code plus a side — 'L58F12XE-OB' — and a
    day off is a day with no row, which is why this is an upsert per
    (cohort, day) rather than a replace: a file covering next month must
    not delete the history the evaluation replays. A night belongs to the
    calendar day it starts on, which is how the export already writes it."""
    text = file_bytes.decode("utf-8-sig")
    conn = get_db()
    now = _now()
    loaded, skipped, with_breaks = 0, 0, 0
    first, last = None, None
    for raw in csv.DictReader(io.StringIO(text)):
        row = _ci_row(raw)
        cohort = _clean(row.get("cohort"))
        day = _volume_date(row.get("calendar day") or row.get("date"))
        start = _calendar_stamp(row.get("start time"))
        end = _calendar_stamp(row.get("end time"))
        if not cohort or not day:
            skipped += 1
            continue
        code, _, side = cohort.rpartition("-")
        if not code:
            code, side = cohort, ""
        gross = round((end - start).total_seconds() / 3600, 2) if start and end and end > start else None
        unpaid, _paid, has_breaks = _sspot_breaks(row)
        # Paid hours are the shift less its unpaid breaks. An export with no
        # break columns leaves them in, and the page says so.
        hours = round(gross - unpaid / 60, 2) if gross is not None and has_breaks and unpaid < gross * 60 else gross
        with_breaks += 1 if has_breaks else 0
        conn.execute(
            "INSERT INTO shift_calendar (cohort, work_date, shift_code, side, shift, pattern, "
            "main_process, start_at, end_at, hours, source, uploaded_at, break_minutes, gross_hours) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (cohort, work_date) DO UPDATE SET shift_code=excluded.shift_code, "
            "side=excluded.side, shift=excluded.shift, pattern=excluded.pattern, "
            "main_process=excluded.main_process, start_at=excluded.start_at, end_at=excluded.end_at, "
            "hours=excluded.hours, source=excluded.source, uploaded_at=excluded.uploaded_at, "
            "break_minutes=excluded.break_minutes, gross_hours=excluded.gross_hours",
            (cohort, day, code, side, _derive_shift(code), _clean(row.get("shift pattern")),
             _clean(row.get("main process")), start.isoformat(sep=" ") if start else None,
             end.isoformat(sep=" ") if end else None, hours, filename, now,
             unpaid if has_breaks else None, gross))
        loaded += 1
        first = min(first or day, day)
        last = max(last or day, day)
    conn.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                 (filename, "shift_calendar", now, loaded))
    conn.commit()
    conn.close()
    return {"loaded": loaded, "skipped": skipped, "first_day": first, "last_day": last,
            "with_breaks": with_breaks}


# ---- FCLM streams: which process paths and functions make up a process ----
#
# FCLM books hours to a process path and a function within it, and one
# LDIS process can be fed from several of them: "Pick" is RF Pick,
# MultiLowDensityPick and MultiFlow Picking under the Pick path; a cart
# runner is three functions under three paths. Function names alone do
# not say which: "Scan Packages" under OB Problem Solve is OBPS, under
# V-Returns Support it is VRET packing. So the map is keyed by the pair,
# as the site's other labour tool keys it, and every path it names is
# read — the built-in list of paths had none of the Ship Dock ones.

FCLM_STREAMS_DEFAULT_PATH = os.path.join(os.path.dirname(__file__), "data_templates", "fclm_streams_default.csv")
# The same stream given to two jobs in the source mapping. FCLM hours can
# only count once, so the first is kept and these are shown on the page
# for a manager to decide.
FCLM_STREAM_SEED_CONFLICTS = {("1002994", "4300010621"): ["P2R - Process Guide"],
                              ("1003028", "4300032932"): ["IB - Receive WS"]}
_SQL_STREAM_RE = re.compile(
    r"'(\d+)'\s+as\s+process_id,\s*'([^']*)'\s+AS\s+process_name,\s*'(\d+)'\s+AS\s+function_id,\s*"
    r"'([^']*)'\s+AS\s+function_name\s*,\s*'[^']*'\s+AS\s+unique_key\s*,\s*'([^']*)'\s+AS\s+short_job_name",
    re.I)


def parse_fclm_streams_text(text):
    """A stream mapping pasted or uploaded: either a CSV with process_id,
    function_id and job (or process) columns — names optional — or the
    other tool's SQL (… AS process_id … AS short_job_name). Returns
    (rows, conflicts, problems): rows de-duplicated on the stream, the
    first job kept; conflicts list streams given to more than one job."""
    text = (text or "").strip()
    found = []
    if _SQL_STREAM_RE.search(text):
        for pid, pname, fid, fname, job in _SQL_STREAM_RE.findall(text):
            found.append({"process_id": pid, "process_name": pname, "function_id": fid,
                          "function_name": fname, "job": job, "process": None})
    elif text:
        reader = csv.DictReader(io.StringIO(text))
        for raw in reader:
            row = _ci_row(raw)
            pid = str(row.get("process_id") or row.get("process id") or "").strip().lstrip("0")
            fid = str(row.get("function_id") or row.get("function id") or "").strip().lstrip("0")
            job = (row.get("job") or row.get("short_job_name") or "").strip()
            process = (row.get("process") or row.get("ldis_process") or "").strip()
            if pid and fid and (job or process):
                found.append({"process_id": pid, "function_id": fid,
                              "process_name": (row.get("process_name") or "").strip(),
                              "function_name": (row.get("function_name") or "").strip(),
                              "job": job or process, "process": process or None})
    rows, conflicts, seen = [], [], {}
    for r in found:
        key = (r["process_id"].lstrip("0"), r["function_id"].lstrip("0"))
        r["process_id"], r["function_id"] = key
        if key in seen:
            if (seen[key]["process"] or seen[key]["job"]) != (r["process"] or r["job"]):
                conflicts.append({"process_id": key[0], "function_id": key[1], "function_name": r["function_name"],
                                  "kept": seen[key]["process"] or seen[key]["job"], "dropped": r["process"] or r["job"]})
            continue
        seen[key] = r
        rows.append(r)
    problems = [] if rows or not text else ["nothing in it looked like a stream (process_id, function_id, job)"]
    return rows, conflicts, problems


def label_fclm_jobs(rows, vocabulary=None):
    """Give each row its LDIS process: the job as the labour tool's SQL
    names it, exactly. The site asked for LDIS to use the SQL's names
    throughout (1 Dec), so a job is never relabelled with an older LDIS
    name; the older names are renamed to the SQL's instead (see
    adopt_sql_process_names). A row that names its process explicitly — a
    CSV with a process column, or an edit in the table — keeps it."""
    for r in rows:
        r["process"] = r.get("process") or r["job"]
    return rows


def save_fclm_streams(rows, updated_by):
    """Replace the stream map with these rows (the whole map, as edited)."""
    conn = get_db()
    conn.execute("DELETE FROM fclm_streams")
    now = _now()
    for r in rows:
        conn.execute("INSERT INTO fclm_streams (process_id, function_id, process_name, function_name, job, process, "
                     "note, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (r["process_id"], r["function_id"], (r.get("process_name") or "")[:120],
                      (r.get("function_name") or "")[:120], (r.get("job") or r["process"])[:120],
                      r["process"][:120], (r.get("note") or None), updated_by, now))
    conn.commit()
    conn.close()
    set_app_setting("fclm_streams_seeded", "1", updated_by)


def get_fclm_streams():
    """The stream map, seeded the first time from the site's labour-tool
    mapping (data_templates/fclm_streams_default.csv). A map a manager has
    since emptied stays empty: the seed runs once."""
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM fclm_streams ORDER BY process, job, process_id, function_id").fetchall()]
    conn.close()
    if rows and not get_app_setting("fclm_sql_names"):
        # A map seeded before the site chose the SQL's names carried older
        # LDIS labels; switch it, and rename the rest of LDIS to match.
        adopt_sql_process_names("system")
        return get_fclm_streams()
    if rows or get_app_setting("fclm_streams_seeded"):
        return rows
    try:
        with open(FCLM_STREAMS_DEFAULT_PATH, encoding="utf-8") as fh:
            seed, _conflicts, _problems = parse_fclm_streams_text(fh.read())
    except OSError:
        return []
    save_fclm_streams(label_fclm_jobs(seed), "system-seed")
    adopt_sql_process_names("system-seed")
    return get_fclm_streams()


# ---- One vocabulary: the labour tool's job names ---------------------------
#
# LDIS stores process names in many places — the standards' targets,
# internal targets, ambassador processes, training costs, staffing
# policies, scenarios, feedback, answers, uploaded volume. The site asked
# for all of them to be the SQL's short_job_name, exactly (1 Dec). A name
# that matches exactly one job is renamed automatically; one that matches
# several (Pack Singles is four jobs in the SQL) or none is left for a
# manager to choose, on the Data Upload tab, and renamed when they save.

def sql_job_names():
    """The labour tool's job names, from the stream map."""
    conn = get_db()
    jobs = {r["job"] for r in conn.execute("SELECT DISTINCT job FROM fclm_streams WHERE job IS NOT NULL").fetchall()}
    conn.close()
    return jobs


def process_names_in_use():
    """Every process name LDIS stores outside the stream map, with where
    it is used. A name the SQL does not have is one the pages cannot
    match against FCLM."""
    used = defaultdict(set)
    conn = get_db()
    for sql, where in (("SELECT DISTINCT target AS n FROM xt_standards", "standards"),
                       ("SELECT DISTINCT target_process AS n FROM internal_xt_targets", "internal targets"),
                       ("SELECT DISTINCT process AS n FROM ambassador_process_definitions", "ambassador processes"),
                       ("SELECT DISTINCT process AS n FROM xt_training_costs", "training costs"),
                       ("SELECT DISTINCT process AS n FROM xt_scenario_lines", "scenarios"),
                       ("SELECT DISTINCT process AS n FROM xt_feedback", "feedback"),
                       ("SELECT DISTINCT process AS n FROM process_volume WHERE source IS NULL OR source <> 'fclm'",
                        "uploaded volume")):
        for r in conn.execute(sql).fetchall():
            if r["n"] and r["n"].strip():
                used[r["n"].strip()].add(where)
    conn.close()
    text = get_app_setting("xt_staffing_policies")
    for line in (text or "").splitlines():
        name, sep, _rest = line.partition("=")
        if sep and name.strip() and not name.strip().lower().startswith("dept:"):
            used[name.strip()].add("staffing policies")
    for key, where in (("xt_process_owners", "owner answers"),):
        try:
            for k in json.loads(get_app_setting(key) or "{}"):
                used[k].add(where)
        except (ValueError, TypeError):
            pass
    for v in get_function_process_map().values():
        used[v].add("function map")
    return {k: sorted(v) for k, v in used.items()}


def suggest_sql_job(name, streams=None):
    """The SQL job an older LDIS name is, when exactly one fits: the job
    itself; the one job whose name ends in it ("Decant" is "IB - Decant");
    the one job all of a function of that name belongs to ("Stow Each
    Nike" is "RSP - Stow"); or the one job a process path of that name
    feeds ("Pack Multis" is "RSP - Multipack"). Returns (job or None,
    candidates) — the candidates are what a manager chooses from when no
    single job fits."""
    streams = get_fclm_streams_raw() if streams is None else streams
    key = (name or "").strip().lower()
    jobs = sorted({r["job"] for r in streams if r.get("job")})
    if any(j.lower() == key for j in jobs):
        return next(j for j in jobs if j.lower() == key), []
    if not key:
        return None, []
    word = re.compile(r"\b" + re.escape(key) + r"\b", re.I)
    # Jobs that mention the name anywhere, as a word: the other jobs a
    # short name could equally mean ("Pack" is in a dozen of them).
    mentioned = sorted({r["job"] for r in streams if r.get("job")
                        and (word.search(r["job"]) or word.search(r.get("function_name") or ""))})
    candidates = []
    for rule, test in (("tail", lambda r: r["job"].split(" - ", 1)[-1].strip().lower() == key),
                       ("function", lambda r: (r.get("function_name") or "").strip().lower() == key),
                       ("path", lambda r: (r.get("process_name") or "").strip().lower() == key)):
        hits = sorted({r["job"] for r in streams if r.get("job") and test(r)})
        # Only the end of a job's name: certain only if no other job or
        # function uses the word. "Pack" ends "VRET - Pack" but is also
        # P2R's packing; it is offered, not assumed.
        certain = len(hits) == 1 and (rule != "tail" or set(mentioned) <= set(hits))
        if certain and not candidates:
            return hits[0], []
        for h in hits:
            if h not in candidates:
                candidates.append(h)
    for h in mentioned:
        if h not in candidates:
            candidates.append(h)
    return None, candidates


def get_fclm_streams_raw():
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM fclm_streams").fetchall()]
    conn.close()
    return rows


def _rename_rows(conn, table, key_cols, value_cols, old, new, nullable=()):
    """Rename `process` from old to new in a table whose key includes it,
    adding into a row that already has the new name instead of clashing.

    Three statements whatever the size: add the old rows' values into the
    new-named rows they clash with, drop those old rows, rename the rest.
    It went row by row, two round trips a row, and renaming Pick over a
    season of associate days on RDS ran past the load balancer's minute
    (1 Dec): the save was cut off half done. A key column that is empty
    matches an empty one, so such rows are renamed too; row by row, an
    empty key matched nothing and the row kept its old name. Only the
    `nullable` columns are matched that way: an OR on every column kept
    Postgres off the key's index, and the statements took five seconds
    on a season of rows."""
    same = " AND ".join(f"(o.{c} = {table}.{c} OR (o.{c} IS NULL AND {table}.{c} IS NULL))" if c in nullable
                        else f"o.{c} = {table}.{c}" for c in key_cols)
    count = conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE process = ?", (old,)).fetchone()["n"]
    if not count:
        return 0
    if value_cols:
        sets = ", ".join(f"{c} = COALESCE({c}, 0) + COALESCE((SELECT o.{c} FROM {table} o WHERE o.process = ? "
                         f"AND {same}), 0)" for c in value_cols)
        conn.execute(f"UPDATE {table} SET {sets} WHERE process = ? AND EXISTS "
                     f"(SELECT 1 FROM {table} o WHERE o.process = ? AND {same})",
                     [old] * len(value_cols) + [new, old])
    conn.execute(f"DELETE FROM {table} WHERE process = ? AND EXISTS "
                 f"(SELECT 1 FROM {table} o WHERE o.process = ? AND {same})", (old, new))
    conn.execute(f"UPDATE {table} SET process = ? WHERE process = ?", (new, old))
    return count


def rename_processes(renames, updated_by):
    """Rename processes everywhere LDIS stores a process name:
    {old: new}. Rows that would clash with an existing new name are added
    into it. Returns what was renamed where."""
    renames = {o.strip(): n.strip() for o, n in (renames or {}).items() if o and n and o.strip() != n.strip()}
    if not renames:
        return {}
    done = defaultdict(int)
    conn = get_db()
    for old, new in renames.items():
        for sql, where in (("UPDATE xt_standards SET target = ? WHERE target = ?", "standards"),
                           ("UPDATE internal_xt_targets SET target_process = ? WHERE target_process = ?", "internal targets"),
                           ("UPDATE xt_feedback SET process = ? WHERE process = ?", "feedback")):
            cur = conn.execute(sql, (new, old))
            done[where] += max(cur.rowcount or 0, 0)
        for dept in [r["department"] for r in conn.execute(
                "SELECT department FROM ambassador_process_definitions WHERE process = ?", (old,)).fetchall()]:
            if conn.execute("SELECT 1 FROM ambassador_process_definitions WHERE department = ? AND process = ?",
                            (dept, new)).fetchone():
                conn.execute("DELETE FROM ambassador_process_definitions WHERE department = ? AND process = ?", (dept, old))
            else:
                conn.execute("UPDATE ambassador_process_definitions SET process = ? WHERE department = ? AND process = ?",
                             (new, dept, old))
            done["ambassador processes"] += 1
        if conn.execute("SELECT 1 FROM xt_training_costs WHERE process = ?", (old,)).fetchone():
            if conn.execute("SELECT 1 FROM xt_training_costs WHERE process = ?", (new,)).fetchone():
                conn.execute("DELETE FROM xt_training_costs WHERE process = ?", (old,))
            else:
                conn.execute("UPDATE xt_training_costs SET process = ? WHERE process = ?", (new, old))
            done["training costs"] += 1
        # Scenario lines are keyed by the process key the evaluation reads,
        # lower-cased: matched in either case, written lower-case.
        for spelt in {old, old.lower()}:
            done["scenarios"] += _rename_rows(conn, "xt_scenario_lines", ["scenario_id", "shift"], [], spelt, new.lower())
        done["volume"] += _rename_rows(conn, "process_volume", ["fc", "work_date", "shift"], ["units", "hours"], old, new,
                                       nullable=("fc",))
        done["associate days"] += _rename_rows(conn, "associate_day", ["work_date", "shift", "employee_login"],
                                               ["units", "hours"], old, new)
        done["associate weeks"] += _rename_rows(conn, "associate_week", ["week_start", "employee_login"],
                                                ["units", "hours"], old, new)
    # The model's stored recommendations are keyed by process: asked again.
    conn.execute("DELETE FROM xt_ai_predictions")
    conn.commit()
    conn.close()
    low = {o.lower(): n for o, n in renames.items()}
    text = get_app_setting("xt_staffing_policies")
    if text is not None:
        lines = []
        for rule in policy_rules_text(text):
            lines.append(rule)
        new_lines = []
        for line in lines:
            name, sep, rest = line.partition("=")
            if sep and name.strip().lower() in low and not name.strip().lower().startswith("dept:"):
                line = f"{low[name.strip().lower()]} ={rest}"
                done["staffing policies"] += 1
            new_lines.append(line)
        set_app_setting("xt_staffing_policies", "\n".join(new_lines), updated_by)
    for key in ("xt_process_owners", "xt_function_process_map", "fclm_ppr_map"):
        try:
            store = json.loads(get_app_setting(key) or "{}")
        except ValueError:
            continue
        if not isinstance(store, dict):
            continue
        changed = False
        out = {}
        for k, v in store.items():
            nk = low.get(str(k).strip().lower(), k) if key == "xt_process_owners" else k
            nv = low.get(str(v).strip().lower(), v) if key != "xt_process_owners" else v
            changed |= (nk != k or nv != v)
            out[nk] = nv
        if changed:
            set_app_setting(key, json.dumps(out), updated_by)
            done[key.replace("xt_", "").replace("_", " ")] += 1
    # A name link from an answered question is no longer needed once the
    # standard itself carries the SQL's name.
    try:
        aliases = json.loads(get_app_setting("xt_process_aliases") or "{}")
        kept = {k: v for k, v in aliases.items() if k not in low}
        if kept != aliases:
            set_app_setting("xt_process_aliases", json.dumps(kept), updated_by)
    except ValueError:
        pass
    log = json.loads(get_app_setting("fclm_rename_log") or "[]") if get_app_setting("fclm_rename_log") else []
    log += [{"from": o, "to": n, "at": _now(), "by": updated_by} for o, n in renames.items()]
    set_app_setting("fclm_rename_log", json.dumps(log[-200:]), updated_by)
    return dict(done)


def policy_rules_text(text):
    return [ln for ln in (text or "").splitlines() if ln.strip()]


def adopt_sql_process_names(updated_by="system"):
    """Make the SQL's job names LDIS's process names: the stream map's
    labels become the jobs exactly, every stored name that is exactly one
    job is renamed to it, and the stored FCLM history is attributed again.
    Names that are several jobs or none wait for a manager's choice.
    Runs once; returns what it did."""
    set_app_setting("fclm_sql_names", _now(), updated_by)
    conn = get_db()
    conn.execute("UPDATE fclm_streams SET process = job WHERE job IS NOT NULL AND job <> ''")
    conn.commit()
    conn.close()
    streams = get_fclm_streams_raw()
    jobs = {r["job"].lower() for r in streams}
    renames = {}
    for name in process_names_in_use():
        if name.lower() in jobs:
            continue
        job, _candidates = suggest_sql_job(name, streams)
        if job:
            renames[name] = job
    done = rename_processes(renames, updated_by)
    reapply_fclm_streams(updated_by)
    return {"renamed": renames, "where": done}


def sql_rename_status():
    """For the Data Upload tab: names still not the SQL's, each with the
    jobs it could be, and what was renamed already."""
    streams = get_fclm_streams_raw()
    jobs = {r["job"] for r in streams}
    labels = {r["process"] for r in streams if r.get("process")} - jobs
    lower = {j.lower() for j in jobs} | {g.lower() for g in labels}
    pending = []
    for name, where in sorted(process_names_in_use().items(), key=lambda x: x[0].lower()):
        # Scenario lines keep the evaluation's lower-case key: the same name.
        if name.lower() in lower:
            continue
        job, candidates = suggest_sql_job(name, streams)
        pending.append({"name": name, "where": where, "suggestion": job, "candidates": candidates})
    try:
        log = json.loads(get_app_setting("fclm_rename_log") or "[]")
    except ValueError:
        log = []
    return {"pending": pending, "jobs": sorted(jobs), "log": log[-60:], "labels": sorted(labels, key=str.lower),
            "reapply": reapply_state()}


def fclm_stream_map():
    """(process path id, function id) -> LDIS process."""
    return {(r["process_id"], r["function_id"]): r["process"] for r in get_fclm_streams()}


def fclm_stream_names():
    """(process path id, function name, lower-cased) -> LDIS process, for
    rows stored without a function id. A name the map gives to two
    processes under one path matches neither: a guess there would put
    hours under the wrong process everywhere they are read."""
    return _fclm_stream_names_from(get_fclm_streams())


def _fclm_stream_names_from(rows):
    seen, anywhere = {}, {}
    for r in rows:
        name = (r.get("function_name") or "").strip().lower()
        if not name:
            continue
        key = (r["process_id"], name)
        seen[key] = r["process"] if seen.get(key, r["process"]) == r["process"] else None
        anywhere[name] = r["process"] if anywhere.get(name, r["process"]) == r["process"] else None
    # A row with no process path at all (an older reader's) is matched by
    # its function name alone, where that name means one process across
    # the whole map, and by nothing where it means several.
    out = {k: v for k, v in seen.items() if v}
    out.update({("", name): v for name, v in anywhere.items() if v})
    return out


def fclm_read_processes():
    """The process paths a sync reads: the floor's list, and every path
    the stream map names that the list does not."""
    processes = list(get_floor_processes())
    have = {str(p["process_id"]).lstrip("0") for p in processes}
    extra = {}
    for r in get_fclm_streams():
        if r["process_id"] not in have:
            extra.setdefault(r["process_id"], r.get("process_name") or r["process_id"])
    for pid, name in sorted(extra.items()):
        processes.append({"key": f"fclm_{pid}", "process_id": pid, "label": name})
    return processes


def fclm_unmapped_streams(days=None):
    """Every stream FCLM has given that the map does not cover, with its
    process path's name, the hours on it and the last day it was worked:
    the rows the stream table lists below the mapped ones, to be mapped
    or left out. Their hours are kept, never counted (see
    _fclm_process_for), so mapping one later brings its history in."""
    conn = get_db()
    sql = ("SELECT process_id, function_id, MAX(function_name) AS function_name, SUM(hours) AS hours, "
           "MAX(period) AS last_day FROM fclm_stream_rows WHERE span = 'day'")
    params = []
    if days:
        sql += " AND period >= ?"
        params.append((date.today() - timedelta(days=days)).isoformat())
    rows = conn.execute(sql + " GROUP BY process_id, function_id", params).fetchall()
    conn.close()
    mapped, by_name = set(fclm_stream_map()), fclm_stream_names()
    paths = {str(p["process_id"]).lstrip("0"): p.get("label") for p in fclm_read_processes()}
    paths.update({r["process_id"]: r.get("process_name") for r in get_fclm_streams() if r.get("process_name")})
    out = [dict(r, process_name=paths.get(r["process_id"]) or "", legacy=not str(r["function_id"]).isdigit())
           for r in rows if r["process_id"] and (r["process_id"], r["function_id"]) not in mapped
           and (r["process_id"], (r["function_name"] or "").strip().lower()) not in by_name]
    return sorted(out, key=lambda r: -(r["hours"] or 0))


def reapply_fclm_streams(updated_by=None):
    """Attribute every stored FCLM day and week again through the current
    stream map, then rebuild trained status from the result. Days read
    before streams were stored have nothing to re-attribute; they change
    when read again."""
    conn = get_db()
    days = [r["period"] for r in conn.execute(
        "SELECT DISTINCT period FROM fclm_stream_rows WHERE span = 'day' ORDER BY period").fetchall()]
    weeks = [r["period"] for r in conn.execute(
        "SELECT DISTINCT period FROM fclm_stream_rows WHERE span = 'week' ORDER BY period").fetchall()]
    conn.close()
    ctx = _fclm_attribution_context()
    for d in days:
        _derive_fclm_day(d, updated_by, ctx)
    for w in weeks:
        _derive_fclm_week(w, ctx)
    hours = rebuild_hours_from_fclm(taken_by=updated_by, force=True) if (days or weeks) else {"status": "nothing"}
    return {"days": len(days), "weeks": len(weeks), "hours": hours.get("status")}


def stream_process_names():
    """The processes the stream table counts streams as ("Counts as
    process"): the SQL's jobs, and any name a manager gave several streams
    to sum them as one."""
    return {r["process"] for r in get_fclm_streams_raw() if r.get("process")}


def process_names_allowed():
    """The names a process may carry: the SQL's jobs, and the processes
    the stream table counts streams as. The stream table is the one place
    that says which FCLM streams make one process; a separate list of
    process groups said it a second way and was removed (2 Dec)."""
    return sql_job_names() | stream_process_names()


def reapply_state():
    """Where the background re-attribution stands: running, done, failed,
    or interrupted (running for longer than any run takes: the worker it
    ran in was stopped)."""
    try:
        state = json.loads(get_app_setting("fclm_reapply_state") or "{}")
    except ValueError:
        return {}
    if state.get("state") == "running":
        try:
            started = datetime.fromisoformat(state["started"][:19])
            if (datetime.utcnow() - started).total_seconds() > 1800:     # _now() is UTC
                state["state"] = "interrupted"
        except (KeyError, ValueError):
            pass
    return state


_REAPPLY_LOCK = threading.Lock()
_REAPPLY_JOBS = {}


def reapply_fclm_streams_async(updated_by=None, on_done=None, wait=False):
    """reapply_fclm_streams on a thread of its own, so the request that
    changed the map answers at once. A season of history took about
    twenty seconds on a fast local Postgres, and with trained status after
    it, too close to the load balancer's minute on RDS.

    The thread sets its own site first: the site is per-thread, and a
    thread that did not would read and write the default site. It runs
    outside any request scope, so every get_db() checks a connection out
    of the pool — which sets search_path for this thread's site on each
    checkout — and close() returns it; nothing is borrowed from the
    request that started it. Each day is its own delete and insert, so a
    run stopped part way leaves whole days, some on the old map; the
    state says so and the page offers to run it again."""
    site = get_current_site()
    set_app_setting("fclm_reapply_state", json.dumps({"state": "running", "started": _now(), "by": updated_by}),
                    updated_by)
    # A second save while a run is going must not start a second run: the
    # first, holding the old map, could finish last and write it back.
    # It asks the running one to go round once more instead. This holds
    # within one server process; a save that lands on another worker
    # while a run is going can still overlap it.
    def run():
        set_current_site(site)
        while True:
            try:
                result = reapply_fclm_streams(updated_by)
                state = {"state": "done", "finished": _now(), "by": updated_by, **result}
            except Exception as exc:          # a failed run is reported, never silent
                logging.getLogger(__name__).exception("Re-attributing FCLM history failed")
                state = {"state": "failed", "finished": _now(), "by": updated_by, "error": str(exc)[:200]}
            with _REAPPLY_LOCK:
                if job["again"]:
                    job["again"] = False
                    continue
                set_app_setting("fclm_reapply_state", json.dumps(state), updated_by)
                job["thread"] = None
                break
        if on_done:
            on_done()

    with _REAPPLY_LOCK:
        job = _REAPPLY_JOBS.setdefault(site, {"thread": None, "again": False})
        running = job["thread"] is not None and job["thread"].is_alive()
        if running:
            job["again"] = True
            thread = job["thread"]
        else:
            thread = threading.Thread(target=run, name=f"fclm-reapply-{site}", daemon=True)
            job["thread"] = thread
    if not running:
        thread.start()
    if wait:
        thread.join()
    return thread


def get_function_process_map():
    """FCLM function name -> process, for associate-day files that carry
    FCLM's own function names (MultiLowDensityPick, RF Pick) instead of
    the Merged Functions vocabulary. Kept as one setting: it is a short
    list a manager edits, not data."""
    raw = get_app_setting("xt_function_process_map") or "{}"
    try:
        value = json.loads(raw)
        return {str(k).strip().lower(): str(v).strip() for k, v in value.items() if v}
    except (ValueError, AttributeError):
        return {}


def ingest_associate_day_csv(file_bytes, filename, uploaded_by=None):
    """Units and hours per associate, per process, per shift, per day.

    Replaces the days the file covers and nothing else: re-sending a
    corrected day must drop a row the correction no longer contains (a
    labour move booked against the wrong process), while the weeks before
    it stay. Rows whose process cannot be named — no process column and
    an FCLM function with no mapping — are counted and reported by name,
    never loaded under a guess."""
    text = file_bytes.decode("utf-8-sig")
    mapping = get_function_process_map()
    prepared, skipped, unmapped = {}, 0, {}
    for raw in csv.DictReader(io.StringIO(text)):
        row = _ci_row(raw)
        day = _volume_date(row.get("date") or row.get("work_date"))
        shift = _volume_shift(row.get("shift"))
        login = (_clean(row.get("employee_login") or row.get("employee login") or row.get("login")
                        or row.get("user id")) or "").lower()
        function = _clean(row.get("fclm_function") or row.get("fclm function") or row.get("function"))
        process = _clean(row.get("process") or row.get("merged function") or row.get("merged functions"))
        if not process and function:
            process = mapping.get(function.lower())
            if not process:
                unmapped[function] = unmapped.get(function, 0) + 1
                continue
        if not day or not shift or not login or not process:
            skipped += 1
            continue
        key = (day, shift, login, process)
        units = _as_number(row.get("units")) or 0.0
        hours = _as_number(row.get("hours") or row.get("paid hours")) or 0.0
        # The same person on the same process twice in one file (two FCLM
        # functions that map to one process) is one row of work.
        if key in prepared:
            prepared[key] = (prepared[key][0], prepared[key][1] + units, prepared[key][2] + hours)
        else:
            prepared[key] = (function, units, hours)
    conn = get_db()
    now = _now()
    days = sorted({k[0] for k in prepared})
    for day in days:
        conn.execute("DELETE FROM associate_day WHERE work_date = ?", (day,))
    for (day, shift, login, process), (function, units, hours) in prepared.items():
        conn.execute(
            "INSERT INTO associate_day (work_date, shift, employee_login, process, fclm_function, "
            "units, hours, source, uploaded_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (day, shift, login, process, function, units, hours, filename, now))
    conn.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                 (filename, "associate_day", now, len(prepared)))
    conn.commit()
    conn.close()
    return {"loaded": len(prepared), "skipped": skipped, "days": len(days),
            "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
            "unmapped": sorted(unmapped.items(), key=lambda kv: -kv[1])}


def planning_data_status():
    """What each of the five inputs holds, for the upload cards and the
    page's readiness line."""
    conn = get_db()

    def one(sql):
        return dict(conn.execute(sql).fetchone())
    status = {
        "roster": one("SELECT COUNT(*) AS n, MAX(updated_at) AS updated FROM employee_roster"),
        "hours": one("SELECT COUNT(DISTINCT employee_login) AS n, MAX(updated_at) AS updated FROM xt_hours"),
        "calendar": one("SELECT COUNT(*) AS n, MIN(work_date) AS first_day, MAX(work_date) AS last_day "
                        "FROM shift_calendar"),
        "process_day": one("SELECT COUNT(*) AS n, MIN(work_date) AS first_day, MAX(work_date) AS last_day, "
                           "SUM(CASE WHEN plan_units IS NOT NULL THEN 1 ELSE 0 END) AS with_plan "
                           "FROM process_volume"),
        "associate_day": one("SELECT COUNT(*) AS n, MIN(work_date) AS first_day, MAX(work_date) AS last_day "
                             "FROM associate_day"),
    }
    conn.close()
    return status


def store_ops_plan(parsed, file_name, uploaded_by=None):
    """Keep one weekly plan (ops_plan.parse_plan_pdf's rows), replacing any
    plan already stored for the same week: a plan printed again is the
    newer word on that week. Plans for other weeks are kept, so earlier
    weeks can be uploaded in any order. Says whether the print names a
    different site, which is loaded all the same (a site's code in
    GalaxyBI need not be its code here) but reported."""
    week = parsed["plan_week"]
    conn = get_db()
    replaced = conn.execute("SELECT COUNT(*) AS n FROM ops_plans WHERE plan_week = ?", (week,)).fetchone()["n"]
    conn.execute("DELETE FROM ops_plan_rows WHERE plan_week = ?", (week,))
    conn.execute("DELETE FROM ops_plans WHERE plan_week = ?", (week,))
    conn.execute(
        "INSERT INTO ops_plans (plan_week, report_name, report_date, site, file_name, sections, row_count, "
        "uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (week, parsed.get("report_name"), parsed.get("report_date"), parsed.get("site"), file_name,
         json.dumps(parsed.get("sections") or []), len(parsed["rows"]), uploaded_by, _now()))
    _insert_rows(conn, "ops_plan_rows", ("plan_week", "section", "item", "week_start", "kind", "value", "seq"),
                 [(week, r["section"], r["item"], r["week_start"], r["kind"], r["value"], i)
                  for i, r in enumerate(parsed["rows"])])
    conn.commit()
    conn.close()
    site = (parsed.get("site") or "").strip()
    return {"plan_week": week, "rows": len(parsed["rows"]), "replaced": bool(replaced),
            "other_site": site if site and site.upper() != get_current_site().upper() else None}


def list_ops_plans():
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT plan_week, report_name, report_date, site, file_name, row_count, uploaded_by, uploaded_at "
        "FROM ops_plans ORDER BY plan_week DESC").fetchall()]
    conn.close()
    return rows


def ops_plan_mark():
    """Which plans are stored, as one value: part of the prepared data's
    cache key, so an upload or a delete is read on the next page."""
    conn = get_db()
    rows = conn.execute("SELECT plan_week, uploaded_at FROM ops_plans ORDER BY plan_week").fetchall()
    conn.close()
    return tuple((r["plan_week"], r["uploaded_at"]) for r in rows)


def delete_ops_plan(plan_week):
    conn = get_db()
    conn.execute("DELETE FROM ops_plan_rows WHERE plan_week = ?", (plan_week,))
    conn.execute("DELETE FROM ops_plans WHERE plan_week = ?", (plan_week,))
    conn.commit()
    conn.close()


# The plan sections the quarter review reads. The rest (headcount flow,
# backlog, flow percentages…) are stored for the record.
OPS_PLAN_SECTIONS = ("IB HQ", "OB HQ", "DA HQ", "VRET HQ", "CRET HQ", "Undiluted Rates by Path")


def ops_plan_inputs():
    """The stored plans as the quarter review reads them (ops_plan.plan_inputs),
    with which FCLM process paths each LDIS process is made of, from the
    stream map as stored — read raw, since get_fclm_streams() seeds and
    renames and a page load must never set that off."""
    import ops_plan
    conn = get_db()
    plans = {r["plan_week"]: {"plan_week": r["plan_week"], "rows": []}
             for r in conn.execute("SELECT plan_week FROM ops_plans").fetchall()}
    if not plans:
        conn.close()
        return None
    marks = ",".join("?" * len(OPS_PLAN_SECTIONS))
    # In page order: a rate path's department is read from where it is
    # printed (ops_plan.path_sides).
    rows = conn.execute(f"SELECT plan_week, section, item, week_start, kind, value FROM ops_plan_rows "
                        f"WHERE section IN ({marks}) ORDER BY plan_week, seq", OPS_PLAN_SECTIONS).fetchall()
    conn.close()
    for r in rows:
        if r["plan_week"] in plans:
            plans[r["plan_week"]]["rows"].append(dict(r))
    out = ops_plan.plan_inputs(list(plans.values()))
    paths = {}
    for s in get_fclm_streams_raw():
        if s.get("process") and s.get("process_name"):
            paths.setdefault(s["process"], set()).add(s["process_name"])
    out["paths"] = {p: sorted(v) for p, v in paths.items()}
    return out


def load_planning_data(since=None, capacity=None, with_plan=False):
    """Everything the standards evaluation reads, as plain rows. The
    evaluation itself (xt_planning.py) is pure arithmetic over these, so
    the in-memory sample and a site's real tables go through one path.
    With `capacity` ({'lines', 'share'}, from the Configuration tab), the
    units through each FCLM stream a shift come too, so the replay can
    tell a shift the machines capped from one short of people."""
    conn = get_db()
    roster = [dict(r) for r in conn.execute(
        "SELECT employee_login, shift_pattern, shift, status FROM employee_roster").fetchall()]
    hours = [dict(r) for r in conn.execute(
        "SELECT LOWER(employee_login) AS employee_login, fclm_mapped, merged_function, "
        "trained_status, shift_pattern, shift FROM xt_hours WHERE employee_login IS NOT NULL").fetchall()]
    params = (since,) if since else ()
    where = " WHERE work_date >= ?" if since else ""
    calendar = [dict(r) for r in conn.execute(
        "SELECT shift_code, side, shift, pattern, work_date, hours FROM shift_calendar" + where, params).fetchall()]
    process_day = [dict(r) for r in conn.execute(
        "SELECT work_date, shift, process, department, units, hours, plan_units, plan_rate, uploaded_at "
        "FROM process_volume" + where, params).fetchall()]
    associate_day = [dict(r) for r in conn.execute(
        "SELECT work_date, shift, employee_login, process, units, hours, uploaded_at FROM associate_day" + where, params).fetchall()]
    conn.close()
    try:
        owners = json.loads(get_app_setting("xt_process_owners") or "{}")
    except ValueError:
        owners = {}
    return {"roster": roster, "hours": hours, "calendar": calendar,
            "process_day": process_day, "associate_day": associate_day, "lend_rules": get_lend_rules(),
            "owner_overrides": owners if isinstance(owners, dict) else {},
            "capacity": (dict(capacity, streams=fclm_capacity_streams(since))
                         if capacity and capacity.get("lines") else None),
            # The weekly operations plans: read only by the quarter review.
            "plan": ops_plan_inputs() if with_plan else None}


def fclm_capacity_streams(since=None):
    """Units through each FCLM stream on each shift, with the stream's
    FCLM process name (the capacity sheet's "PP ID") and the LDIS process
    the stream map gives it, or None where it is unmapped. Summed in SQL:
    the stored rows are one per person, a season of them is large."""
    conn = get_db()
    params = (since,) if since else ()
    rows = conn.execute(
        "SELECT period, shift, process_id, function_id, MAX(function_name) AS function_name, SUM(units) AS units "
        "FROM fclm_stream_rows WHERE span = 'day'" + (" AND period >= ?" if since else "")
        + " GROUP BY period, shift, process_id, function_id", params).fetchall()
    conn.close()
    if not rows:
        return []
    # The map as stored, read without get_fclm_streams(): that seeds an
    # empty map and renames processes across the site, which a page load
    # must never set off (a fresh site's model tab renamed its standards).
    stored = get_fclm_streams_raw()
    names = {}
    for r in sorted(stored, key=lambda r: str(r["process_id"])):
        if r.get("process_name"):
            names.setdefault(r["process_id"], r["process_name"])
    streams = {(r["process_id"], r["function_id"]): r["process"] for r in stored}
    by_name = _fclm_stream_names_from(stored)
    out = []
    for r in rows:
        process, how = _fclm_process_for(r["process_id"], r["function_id"], r["function_name"], streams, by_name)
        out.append({"work_date": r["period"], "shift": r["shift"], "process_name": names.get(r["process_id"]),
                    "function_name": r["function_name"], "process": process if how else None,
                    "units": float(r["units"] or 0.0)})
    return out



# ====================================================================
# FCLM daily sync
#
# The console's server has no Midway session and must never hold one, so
# it cannot read FCLM itself. A manager's browser does, through the LDIS
# Floor Sync userscript (static/floor_provider.user.js), and posts what it
# read here. The server's part is to say which days are due, to attribute
# what arrives — employee id to login through the roster, person to shift
# through their shift pattern, FCLM function to the process vocabulary the
# Hours on Function file uses — and to store it in the same tables the
# CSV uploads fill, so everything downstream reads one shape whichever
# way the data came in.
# ====================================================================

# 180 days of history, because the proficiency rule reads 180 days of
# hours; six days a run so the first fill takes about thirty runs.
# detail_days: how far back each day is read on its own. The replay and
# the labour mix need days for a quarter; beyond that the history only
# feeds the 180-day trained status, which a week-span read serves at a
# seventh of the requests. concurrency: reports read from FCLM at once.
FCLM_SYNC_DEFAULTS = {"enabled": True, "backfill_days": 180, "days_per_run": 6, "day_start": "06:00",
                      "detail_days": 98, "concurrency": 5}
FCLM_ROSTER_SHRINK_LIMIT = 0.5


def get_fclm_sync_settings():
    raw = get_app_setting("fclm_sync_settings")
    settings = dict(FCLM_SYNC_DEFAULTS)
    try:
        settings.update({k: v for k, v in json.loads(raw or "{}").items() if k in FCLM_SYNC_DEFAULTS})
    except (ValueError, AttributeError):
        pass
    settings["backfill_days"] = max(1, min(400, int(settings["backfill_days"] or 180)))
    settings["detail_days"] = max(28, min(400, int(settings.get("detail_days") or 98)))
    settings["concurrency"] = max(1, min(8, int(settings.get("concurrency") or 5)))
    settings["days_per_run"] = max(1, min(14, int(settings["days_per_run"] or 3)))
    if not re.match(r"^\d{1,2}:\d{2}$", str(settings.get("day_start") or "")):
        settings["day_start"] = FCLM_SYNC_DEFAULTS["day_start"]
    return settings


def set_fclm_sync_settings(values, updated_by):
    current = get_fclm_sync_settings()
    current.update({k: v for k, v in values.items() if k in FCLM_SYNC_DEFAULTS})
    set_app_setting("fclm_sync_settings", json.dumps(current), updated_by)


def get_fclm_ppr_map():
    """Manual PPR line item -> process overrides, keyed by the line
    item's id or its name, lower-cased. Only needed where the automatic
    match (by the process paths a line item names) is ambiguous."""
    try:
        return {str(k).strip().lower(): str(v).strip()
                for k, v in json.loads(get_app_setting("fclm_ppr_map") or "{}").items() if v}
    except (ValueError, AttributeError):
        return {}


def fclm_day_start(day):
    """When an operating day begins: the usual start of the early shift
    on that date in the SSPOT calendar (the most common start among its
    early codes, Central excluded), else on any date, else the setting.
    Reading from there to the same time next morning puts a night shift
    wholly inside the day it began."""
    conn = get_db()
    rows = conn.execute(
        "SELECT start_at FROM shift_calendar WHERE shift = 'early' AND work_date = ? "
        "AND (pattern IS NULL OR LOWER(pattern) <> 'central') AND start_at IS NOT NULL", (day,)).fetchall()
    if not rows:
        rows = conn.execute(
            "SELECT start_at FROM shift_calendar WHERE shift = 'early' "
            "AND (pattern IS NULL OR LOWER(pattern) <> 'central') AND start_at IS NOT NULL "
            "ORDER BY work_date DESC LIMIT 400").fetchall()
    conn.close()
    starts = [str(r["start_at"])[11:16] for r in rows if r["start_at"] and len(str(r["start_at"])) >= 16]
    if starts:
        return max(set(starts), key=starts.count)
    return get_fclm_sync_settings()["day_start"]


def fclm_due_days(today=None):
    """The days a browser should read next: every day in the backfill
    window, newest first, that has not been stored complete — so
    yesterday arrives on the first run and the history fills in behind
    it, a few days per run."""
    settings = get_fclm_sync_settings()
    today = today or date.today()
    conn = get_db()
    logs = {r["sync_date"]: dict(r) for r in conn.execute(
        "SELECT sync_date, status, detail FROM fclm_sync_log WHERE kind = 'day'").fetchall()}
    conn.close()
    done = {d for d, r in logs.items() if r["status"] == "complete"}
    horizon = fclm_intraday_horizon()

    def span_for(day, back):
        # Past the intraday edge, by Day. Inside it, an intraday read that
        # already came back empty or for the wrong date is not tried again.
        if back > horizon:
            return "day"
        last = logs.get(day)
        if last and last["status"] in ("empty", "wrong_span"):
            try:
                tried = json.loads(last.get("detail") or "{}").get("span", "intraday")
            except ValueError:
                tried = "intraday"
            return "day" if tried == "intraday" else "intraday"
        return "intraday"
    due = []
    daily_back = settings["backfill_days"]
    if fclm_weeks_supported() is not False:
        daily_back = min(daily_back, (today - fclm_daily_start(today)).days)
    for back in range(1, daily_back + 1):
        day = (today - timedelta(days=back)).isoformat()
        if day in done:
            continue
        start = fclm_day_start(day)
        begin = datetime.fromisoformat(f"{day}T{start}")
        due.append({"date": day, "window_start": begin.strftime("%Y-%m-%dT%H:%M"),
                    "window_end": (begin + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                    "span": span_for(day, back)})
        if len(due) >= settings["days_per_run"]:
            break
    return due


def fclm_roster_due(today=None):
    today = (today or date.today()).isoformat()
    conn = get_db()
    row = conn.execute("SELECT status FROM fclm_sync_log WHERE kind = 'roster' AND sync_date = ?",
                       (today,)).fetchone()
    conn.close()
    return not row or row["status"] != "complete"


def _fclm_log(conn, day, kind, status, count, detail, taken_by):
    conn.execute(
        "INSERT INTO fclm_sync_log (sync_date, kind, status, row_count, detail, taken_by, taken_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT (sync_date, kind) DO UPDATE SET status=excluded.status, "
        "row_count=excluded.row_count, detail=excluded.detail, taken_by=excluded.taken_by, "
        "taken_at=excluded.taken_at",
        (day, kind, status, count, json.dumps(detail), taken_by, _now()))


def fclm_people():
    """employee id -> (login, shift) for everyone this site can name.
    The roster first (it is the current truth), then logins the floor
    sweep has learned, then the Hours on Function file."""
    conn = get_db()
    people = {}
    for r in conn.execute("SELECT employee_id, employee_login, shift FROM employee_roster "
                          "WHERE employee_id IS NOT NULL").fetchall():
        people[str(r["employee_id"]).lstrip("0")] = (r["employee_login"].lower(), r["shift"])
    hours_shift = {}
    for r in conn.execute("SELECT employee_id, employee_login, shift FROM xt_hours "
                          "WHERE employee_id IS NOT NULL AND employee_login IS NOT NULL").fetchall():
        key = str(r["employee_id"]).lstrip("0")
        hours_shift[r["employee_login"].lower()] = r["shift"]
        people.setdefault(key, (r["employee_login"].lower(), r["shift"]))
    for r in conn.execute("SELECT employee_id, employee_login FROM floor_identity "
                          "WHERE employee_id IS NOT NULL AND employee_login IS NOT NULL").fetchall():
        key = str(r["employee_id"]).lstrip("0")
        if key not in people:
            login = r["employee_login"].lower()
            people[key] = (login, hours_shift.get(login))
    conn.close()
    return people


def _fclm_process_names():
    """Merged Functions as Hours on Function spells them, keyed lower-
    case: FCLM's function names and LDIS's processes are the same words
    ("Stow Each Nike", "Pack Singles"), so this is the default mapping."""
    conn = get_db()
    names = {r["merged_function"].strip().lower(): r["merged_function"].strip()
             for r in conn.execute("SELECT DISTINCT merged_function FROM xt_hours "
                                   "WHERE merged_function IS NOT NULL").fetchall()}
    conn.close()
    return names


def fclm_plan_rate(process_ids, ppr, manual_items=None):
    """The planned rate for a process, from the PPR line item that most
    specifically covers the process paths it was worked under: of the
    line items naming any of those paths, prefer a "- Total" row, then the
    one naming the fewest paths (Each Receive - Total over Receive -
    Total, which also carries support). Returns (rate, line item name)."""
    items = manual_items or [i for i in ppr if set(i.get("process_ids") or []) & set(process_ids)
                             and i.get("plan_rate")]
    if not items:
        return None, None
    totals = [i for i in items if (i.get("name") or "").strip().lower().endswith("total")]
    pool = totals or items
    best = min(pool, key=lambda i: (len(i.get("process_ids") or []) or 999, -(i.get("volume") or 0)))
    if best.get("plan_hours") and best.get("volume"):
        rate = best["volume"] / best["plan_hours"]
    else:
        rate = best.get("plan_rate")
    return (round(rate, 2) if rate else None), best.get("name")


# How far back FCLM serves a Function Rollup over an intraday window.
# Past it the report comes back with nobody on it: at SCN2 it stopped at
# 26 October when read on 30 November (35 days), and every older day was
# read, stored as empty, and read again on every run, for ever. Older
# days are read with spanType=Day instead. The default sits inside what
# was seen; an empty intraday read of an older day teaches the real edge.
FCLM_INTRADAY_DAYS = 30
FCLM_INTRADAY_FLOOR = 7


def fclm_intraday_horizon():
    """Days back FCLM still answers an intraday Function Rollup, as
    learned (see record_fclm_day), else the default."""
    value = _as_number(get_app_setting("fclm_intraday_horizon"))
    return int(value) if value and value >= FCLM_INTRADAY_FLOOR else FCLM_INTRADAY_DAYS


def record_fclm_day(day, rows, ppr, failed, taken_by=None, timing=None, skipped=None, span="intraday",
                    spans=None):
    """Store one operating day read from FCLM as associate day and
    process day, replacing whatever an earlier read of that day stored.

    A row whose employee id nobody can name, or whose person has no
    shift on record, is counted and left out — never filed under a guess,
    since the replay would then count a stranger as present on a shift."""
    # Each report names the date it covers in its header. One that answers
    # for another date than the one asked — an out-of-range request FCLM
    # quietly moved — must not be filed under this one.
    # Only a report that says it is a Day is judged: that header is known
    # from a real report ("| Day 2026/11/27"); what an intraday one prints
    # is not, and refusing every real read over a guess would be worse.
    wrong = sorted({s.get("start") for s in (spans or [])
                    if s.get("span") == "day" and s.get("start") and s.get("start") != day})
    if wrong:
        conn = get_db()
        detail = {"span": span, "answered_for": wrong[:5], "timing": timing or {}}
        _fclm_log(conn, day, "day", "wrong_span", 0, detail, taken_by)
        conn.commit()
        conn.close()
        return {"date": day, "status": "wrong_span", "rows": 0, **detail}
    if not rows:
        # Nothing came back. Whatever an earlier read stored for this day
        # stays: an empty answer is not evidence the day was empty. An
        # intraday read of an older day that comes back empty says where
        # FCLM's intraday history ends, and the plan reads by Day from there.
        back = (date.today() - date.fromisoformat(day)).days
        if span == "intraday" and back > FCLM_INTRADAY_FLOOR and back <= fclm_intraday_horizon():
            set_app_setting("fclm_intraday_horizon", back - 1, taken_by or "system")
        conn = get_db()
        detail = {"span": span, "failed": [str(f)[:60] for f in (failed or [])][:50], "timing": timing or {},
                  "skipped": list(skipped or [])[:60]}
        before = conn.execute("SELECT status FROM fclm_sync_log WHERE sync_date = ? AND kind = 'day'", (day,)).fetchone()
        if before and before["status"] == "complete":
            # Nothing back over a day already whole: a glitch, not news.
            conn.close()
            return {"date": day, "status": "complete", "rows": 0, "kept_from_earlier_read": "all", **detail}
        _fclm_log(conn, day, "day", "empty", 0, detail, taken_by)
        conn.commit()
        conn.close()
        return {"date": day, "status": "empty", "rows": 0, **detail}
    people = fclm_people()
    raw, unresolved, no_shift = defaultdict(lambda: [None, 0.0, 0.0]), set(), set()
    for row in rows:
        emp = str(row.get("employee_id") or "").strip().lstrip("0")
        hours = _as_number(row.get("paid_hours")) or 0.0
        if not emp or hours <= 0:
            continue
        person = people.get(emp)
        if not person:
            unresolved.add(emp)
            continue
        login, shift = person
        if shift not in SHIFTS:
            no_shift.add(login)
            continue
        pid = str(row.get("process_id") or "").strip().lstrip("0")
        fid = str(row.get("function_id") or "").strip().lstrip("0")
        function = (row.get("function_name") or "").strip() or (row.get("process_key") or "unknown")
        cell = raw[(shift, login, pid, fid, function if not fid else "")]
        cell[0] = function
        cell[1] += _as_number(row.get("units")) or 0.0
        cell[2] += hours
    # The rows are kept as FCLM gave them — each person's hours per
    # process path and function — so a change to which streams make up
    # which process (fclm_streams) can be applied to the history already
    # read, without reading FCLM again.
    # A read where some process paths failed is published only for the
    # paths it did read: the stored rows of a failed path stay, so a retry
    # cannot shrink a day that an earlier read had whole (it once did — a
    # complete day of two processes became one). The planned rates stay
    # too if the Process Path Rollup itself failed.
    failed = [str(f)[:60] for f in (failed or [])][:50]
    conn = get_db()
    previous = conn.execute("SELECT status FROM fclm_sync_log WHERE sync_date = ? AND kind = 'day'", (day,)).fetchone()
    _replace_read_paths(conn, "day", day, failed, skipped, raw)
    for (shift, login, pid, fid, _f), (function, units, hours) in raw.items():
        conn.execute("INSERT INTO fclm_stream_rows (span, period, shift, employee_login, process_id, function_id, "
                     "function_name, units, hours) VALUES ('day',?,?,?,?,?,?,?,?)",
                     (day, shift, login, pid, fid or function.lower()[:60], function[:120], round(units, 2),
                      round(hours, 4)))
    if "ppr" not in failed or not conn.execute("SELECT 1 FROM fclm_ppr_raw WHERE work_date = ?", (day,)).fetchone():
        conn.execute("DELETE FROM fclm_ppr_raw WHERE work_date = ?", (day,))
        conn.execute("INSERT INTO fclm_ppr_raw (work_date, items) VALUES (?,?)",
                     (day, json.dumps([i for i in (ppr or []) if isinstance(i, dict)])))
    conn.commit()
    conn.close()
    derived = _derive_fclm_day(day, taken_by)
    detail = {"failed": failed, "unresolved_ids": len(unresolved), "no_shift": len(no_shift),
              "timing": timing or {}, "skipped": list(skipped or [])[:60], "span": span, **derived}
    if failed and previous and previous["status"] == "complete":
        # Read again over a day already whole: what failed this time is
        # still there from before, so the day is still whole.
        status = "complete"
        detail["kept_from_earlier_read"] = failed
    else:
        status = "complete" if not failed and rows else ("partial" if rows else "empty")
    conn = get_db()
    _fclm_log(conn, day, "day", status, derived["stored"], detail, taken_by)
    conn.commit()
    conn.close()
    return {"date": day, "status": status, "rows": derived["stored"], **detail}


def _fclm_process_for(pid, fid, function, streams, by_name):
    """The LDIS process one FCLM stream's hours belong to, from the stream
    map alone: the process path and function as FCLM gives them. Matched
    by function id; a row without one (read before the reader sent ids,
    stored with the function's name in its place) or with one the map
    lacks is matched by path and function name. Nothing else decides.

    Two older name-only mappings used to stand behind the map — the
    process names LDIS had used, and a function-name map from before the
    streams. They still carried names like "Stow Each Nike", so every row
    the map missed by id went to a process no standard named, and the
    people on it looked untrained (2 Dec: 1,670 hours of Stow Each Nike
    in five weeks). A row the map does not cover is counted nowhere until
    it is mapped; the stream table on Data Upload lists it. Returns
    (process, matched_by), matched_by None for an unmapped row."""
    hit = streams.get((pid, fid))
    if hit:
        return hit, "stream"
    hit = by_name.get((pid, (function or "").strip().lower()))
    if hit:
        return hit, "stream name"
    return function or "unknown", None


def _replace_read_paths(conn, span, period, failed, skipped, raw, key_at=2):
    """Clear the stored stream rows a new read replaces. A read with
    nothing failed replaces the whole period. One where something failed
    replaces only what it read: the paths it fetched (every path in the
    plan but the failed ones), the idle ones it skipped, and any path its
    rows name. A failed path's stored rows — or a path it cannot name —
    stay as they were."""
    if not failed:
        conn.execute("DELETE FROM fclm_stream_rows WHERE span = ? AND period = ?", (span, period))
        return
    plan = {p["key"]: str(p["process_id"]).lstrip("0") for p in fclm_read_processes()}
    read = {pid for key, pid in plan.items() if key not in failed}
    read |= {plan[k] for k in (skipped or []) if k in plan}
    read |= {k[key_at] for k in raw if k[key_at]}
    read -= {plan[k] for k in failed if k in plan}
    if read:
        marks = ",".join("?" * len(read))
        conn.execute(f"DELETE FROM fclm_stream_rows WHERE span = ? AND period = ? AND process_id IN ({marks})",
                     [span, period] + sorted(read))


def _fclm_attribution_context():
    """What attributing a day needs, read once: the stream map, the older
    name mappings, the PPR overrides and the processes' home departments.
    Re-applying the map to six months of days read these per day."""
    return {"streams": fclm_stream_map(), "by_name": fclm_stream_names(), "canonical": _fclm_process_names(),
            "mapping": get_function_process_map(), "manual": get_fclm_ppr_map(),
            "homes": {k.lower(): v for k, v in xt_process_home_departments().items() if k}}


def _insert_rows(conn, table, columns, rows, suffix=""):
    """Many rows, a few hundred to an INSERT, through the ordinary
    execute — so the Postgres wrapper's placeholder translation applies
    as it does everywhere, and nothing about the pooled connection
    changes. A day of FCLM was two thousand single-row INSERTs, one round
    trip each; saving the stream map re-derives every stored day, and on
    RDS that ran far past the load balancer's minute. 900 placeholders a
    statement stays under the oldest SQLite limit. `suffix` is an ON
    CONFLICT clause, which both engines apply row by row within one
    statement. On a table in _TABLES_WITH_ID_PK the wrapper adds
    RETURNING id and keeps the first; a caller here never reads it."""
    if not rows:
        return
    per = max(1, 900 // len(columns))
    head = f"INSERT INTO {table} ({', '.join(columns)}) VALUES "
    one = "(" + ",".join("?" * len(columns)) + ")"
    for i in range(0, len(rows), per):
        chunk = rows[i:i + per]
        conn.execute(head + ",".join([one] * len(chunk)) + suffix, [v for row in chunk for v in row])


def _derive_fclm_day(day, taken_by=None, ctx=None):
    """Associate day and process day for one date, from the stored FCLM
    stream rows and the current stream map. Run when the day is read, and
    again for every stored day when the map changes."""
    ctx = ctx or _fclm_attribution_context()
    streams, by_name, homes = ctx["streams"], ctx["by_name"], ctx["homes"]
    conn = get_db()
    raw = conn.execute("SELECT * FROM fclm_stream_rows WHERE span = 'day' AND period = ?", (day,)).fetchall()
    ppr_row = conn.execute("SELECT items FROM fclm_ppr_raw WHERE work_date = ?", (day,)).fetchone()
    conn.close()
    try:
        ppr = json.loads(ppr_row["items"]) if ppr_row else []
    except ValueError:
        ppr = []
    work, unmapped, process_ids = {}, {}, defaultdict(set)
    by_stream = 0
    for r in raw:
        process, how = _fclm_process_for(r["process_id"], r["function_id"], r["function_name"],
                                         streams, by_name)
        if how is None:
            # Not in the map: kept as read, counted nowhere. An unmapped
            # stream once went into every page under its function name, as
            # a process nobody had chosen; the site wants a stream in the
            # overviews only once it is mapped (2 Dec).
            label = f"{r['function_name']} [{r['process_id']}/{r['function_id']}]"
            unmapped[label] = unmapped.get(label, 0) + 1
            continue
        elif how == "stream":
            by_stream += 1
        if r["process_id"]:
            process_ids[process].add(r["process_id"])
        key = (r["shift"], r["employee_login"], process)
        prev = work.get(key, (None, 0.0, 0.0))
        work[key] = (r["function_name"] or prev[0], prev[1] + (r["units"] or 0.0), prev[2] + (r["hours"] or 0.0))

    for item in ppr:
        item["process_ids"] = [str(x).lstrip("0") for x in item.get("process_ids") or []]
    manual = ctx["manual"]
    manual_items = defaultdict(list)
    for item in ppr:
        target = manual.get((item.get("id") or "").lower()) or manual.get((item.get("name") or "").lower())
        if target:
            manual_items[target.lower()].append(item)
    by_process = defaultdict(lambda: [0.0, 0.0])
    for (shift, _login, process), (_f, units, hours) in work.items():
        by_process[(shift, process)][0] += units
        by_process[(shift, process)][1] += hours
    plans, no_plan = {}, []
    for process in {p for (_s, p) in by_process}:
        rate, _line = fclm_plan_rate(process_ids.get(process, ()), ppr, manual_items.get(process.lower()))
        plans[process] = rate
        if rate is None:
            no_plan.append(process)

    conn = get_db()
    now = _now()
    conn.execute("DELETE FROM associate_day WHERE work_date = ?", (day,))
    _insert_rows(conn, "associate_day", ["work_date", "shift", "employee_login", "process", "fclm_function", "units",
                                         "hours", "source", "uploaded_at"],
                 [(day, shift, login, process, function, round(units, 2), round(hours, 2), "fclm", now)
                  for (shift, login, process), (function, units, hours) in work.items()])
    site = get_current_site()
    conn.execute("DELETE FROM process_volume WHERE work_date = ? AND source = ?", (day, "fclm"))
    _insert_rows(conn, "process_volume", ["fc", "work_date", "shift", "process", "units", "hours", "plan_rate",
                                          "plan_hours", "plan_units", "department", "source", "uploaded_by",
                                          "uploaded_at"],
                 [(site, day, shift, process, round(units), round(hours, 2), plans.get(process),
                   round(units / plans[process], 2) if plans.get(process) and units else None, None,
                   homes.get(process.lower()), "fclm", taken_by, now)
                  for (shift, process), (units, hours) in by_process.items()],
                 suffix=""" ON CONFLICT (fc, work_date, shift, process) DO UPDATE SET
                 units=excluded.units, hours=excluded.hours, plan_rate=excluded.plan_rate,
                 plan_hours=excluded.plan_hours, department=excluded.department, source=excluded.source,
                 uploaded_by=excluded.uploaded_by, uploaded_at=excluded.uploaded_at""")
    conn.commit()
    conn.close()
    return {"stored": len(work), "unmapped_functions": sorted(unmapped)[:30], "no_plan_rate": sorted(no_plan)[:30],
            "people": len({k[1] for k in work}), "processes": len({k[2] for k in work}),
            "by_stream": by_stream, "raw_rows": len(raw)}


def record_fclm_roster(rows, taken_by=None):
    """Replace the roster with what FCLM's Employee Roster says today.

    Refused when the new list is less than half the current one: a page
    that came back filtered, half-loaded or for the wrong building looks
    exactly like most of the site having left, and replacing on it would
    mark them all unavailable. The refusal is logged and said."""
    cleaned = []
    seen = set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        login = (str(r.get("user_id") or "").strip().lower())[:60]
        if not login or login in seen:
            continue
        seen.add(login)
        pattern = (str(r.get("shift_pattern") or "").strip())[:20] or None
        cleaned.append((login, (str(r.get("employee_id") or "").strip())[:20] or None,
                        (str(r.get("name") or "").strip())[:160] or None,
                        (str(r.get("department_id") or "").strip())[:20] or None,
                        (str(r.get("management_area_id") or "").strip())[:20] or None,
                        pattern, _derive_shift(pattern),
                        (str(r.get("employment_type") or "").strip())[:20] or None,
                        (str(r.get("job_title") or "").strip())[:80] or None,
                        _roster_date(str(r.get("start_date") or "")),
                        (str(r.get("status") or "").strip())[:20] or "Active",
                        (str(r.get("manager") or "").strip())[:160] or None))
    conn = get_db()
    current = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
    today = date.today().isoformat()
    if not cleaned or (current >= 50 and len(cleaned) < current * FCLM_ROSTER_SHRINK_LIMIT):
        _fclm_log(conn, today, "roster", "refused", len(cleaned),
                  {"current": current, "received": len(cleaned)}, taken_by)
        conn.commit()
        conn.close()
        return {"status": "refused", "received": len(cleaned), "current": current}
    conn.execute("DELETE FROM employee_roster")
    now = _now()
    for row in cleaned:
        conn.execute(
            "INSERT INTO employee_roster (employee_login, employee_id, full_name, department_id, "
            "management_area_id, shift_pattern, shift, employment_type, job_title, start_date, "
            "status, manager_name, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", row + (now,))
    _fclm_log(conn, today, "roster", "complete", len(cleaned), {"previous": current}, taken_by)
    conn.execute("INSERT INTO uploads (filename, section, uploaded_at, row_count) VALUES (?,?,?,?)",
                 ("FCLM Employee Roster", "employee_roster", now, len(cleaned)))
    conn.commit()
    conn.close()
    return {"status": "complete", "loaded": len(cleaned), "previous": current}


def fclm_sync_status(today=None):
    """What the sync has stored, for the Data Upload tab."""
    settings = get_fclm_sync_settings()
    today = today or date.today()
    window = [(today - timedelta(days=b)).isoformat() for b in range(1, settings["backfill_days"] + 1)]
    conn = get_db()
    logs = {(r["sync_date"], r["kind"]): dict(r) for r in conn.execute(
        "SELECT * FROM fclm_sync_log WHERE sync_date >= ?", (window[-1],)).fetchall()}
    conn.close()
    days = [logs.get((d, "day")) for d in window]
    complete = [d for d in window if (logs.get((d, "day")) or {}).get("status") == "complete"]
    partial = [d for d in window if (logs.get((d, "day")) or {}).get("status") in ("partial", "empty", "wrong_span")]
    latest = next((logs[(d, "day")] for d in window if (d, "day") in logs), None)
    detail = json.loads(latest["detail"]) if latest and latest.get("detail") else {}
    roster = logs.get((today.isoformat(), "roster")) or next(
        (v for (d, k), v in sorted(logs.items(), reverse=True) if k == "roster"), None)
    conn = get_db()
    hours_build = conn.execute("SELECT * FROM fclm_sync_log WHERE kind = 'hours' "
                               "ORDER BY sync_date DESC, taken_at DESC LIMIT 1").fetchone()
    conn.close()
    hours_build = dict(hours_build) if hours_build else None
    return {"settings": settings, "window_days": len(window), "complete": len(complete),
            "partial": partial, "missing": len(window) - len(complete) - len(partial),
            "newest_complete": complete[0] if complete else None, "latest": latest, "latest_detail": detail,
            "roster": roster, "roster_detail": json.loads(roster["detail"]) if roster and roster.get("detail") else {},
            "intraday_horizon": fclm_intraday_horizon(),
            "hours": hours_build, "hours_detail": json.loads(hours_build["detail"]) if hours_build and hours_build.get("detail") else {},
            "hours_table": xt_hours_freshness()}



# ====================================================================
# Scenarios: planned volume for the weeks ahead
# ====================================================================

def list_scenarios():
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM xt_scenarios ORDER BY updated_at DESC, id DESC").fetchall()]
    conn.close()
    return rows


def get_scenario(scenario_id):
    """A saved scenario in the shape xt_planning reads: lines keyed by
    (process, shift), process lower-cased as the evaluation keys it."""
    conn = get_db()
    row = conn.execute("SELECT * FROM xt_scenarios WHERE id = ?", (scenario_id,)).fetchone()
    if not row:
        conn.close()
        return None
    lines = conn.execute("SELECT * FROM xt_scenario_lines WHERE scenario_id = ?", (scenario_id,)).fetchall()
    conn.close()
    return {"id": row["id"], "name": row["name"], "start": row["start_date"], "weeks": row["weeks"] or 4,
            "multiplier": row["multiplier"] or 1.0, "notes": row["notes"],
            "lines": {(l["process"].strip().lower(), l["shift"]): {"planned_units": l["planned_units"],
                                                                   "plan_rate": l["plan_rate"]}
                      for l in lines}}


def save_scenario(scenario_id, name, start_date, weeks, multiplier, notes, lines, updated_by):
    """Create or replace a scenario. `lines` is [(process, shift,
    planned_units or None, plan_rate or None)]; a line with neither is
    not stored, which means "use the forecast"."""
    conn = get_db()
    now = _now()
    if scenario_id:
        conn.execute("UPDATE xt_scenarios SET name=?, start_date=?, weeks=?, multiplier=?, notes=?, created_by=?, "
                     "updated_at=? WHERE id=?", (name, start_date, weeks, multiplier, notes, updated_by, now, scenario_id))
    else:
        cur = conn.execute("INSERT INTO xt_scenarios (name, start_date, weeks, multiplier, notes, created_by, updated_at) "
                           "VALUES (?,?,?,?,?,?,?)", (name, start_date, weeks, multiplier, notes, updated_by, now))
        scenario_id = cur.lastrowid
    conn.execute("DELETE FROM xt_scenario_lines WHERE scenario_id = ?", (scenario_id,))
    for process, shift, units, rate in lines:
        if units is None and rate is None:
            continue
        conn.execute("INSERT INTO xt_scenario_lines (scenario_id, process, shift, planned_units, plan_rate) "
                     "VALUES (?,?,?,?,?)", (scenario_id, process, shift, units, rate))
    conn.commit()
    conn.close()
    return scenario_id


def delete_scenario(scenario_id):
    conn = get_db()
    conn.execute("DELETE FROM xt_scenario_lines WHERE scenario_id = ?", (scenario_id,))
    conn.execute("DELETE FROM xt_scenarios WHERE id = ?", (scenario_id,))
    conn.commit()
    conn.close()


# ====================================================================
# Hours on Function, derived from FCLM
#
# The LDMT export's two status columns are formulas over hours a person
# booked on a function, which the FCLM sync already stores day by day:
#
#   Proficiency: >= 20h in 60 days Proficient; else >= 20h in 90 Practice;
#                else >= 20h in 180 Refresh; else Lapsed.
#   Trained:     Proficient, Practice or Refresh are Trained; Lapsed is not.
#
# So the file can be rebuilt here, in its own layout, and loaded through
# ingest_xt_hours_csv — exclusions, the Insights rollup and every page
# that reads xt_hours then behave exactly as they do for an upload.
# ====================================================================

HOURS_WINDOWS = (60, 90, 180)
PROFICIENCY_HOURS = 20.0


PROFICIENCY_RANK = {"Lapsed": 0, "Refresh": 1, "Practice": 2, "Proficient": 3}
# The history a status rests on: to say someone is no longer Practice, the
# whole 90 days must have been read, or their 20 hours may be in the days
# not read yet.
PROFICIENCY_WINDOW = {"Proficient": 60, "Practice": 90, "Refresh": 180}


def _held_status(previous, derived, covered):
    """The status to store: the derived one, unless it is lower than the
    status before and the history needed to lower it is not all read —
    then the status before, held. Returns (status, held)."""
    if not previous or not previous.get("status"):
        return derived, 0
    before = previous["status"]
    if PROFICIENCY_RANK.get(derived, 0) >= PROFICIENCY_RANK.get(before, 0):
        return derived, 0
    window = PROFICIENCY_WINDOW.get(before)
    if window and covered.get(window, 0) < window - 3:
        return before, 1
    return derived, 0


def fclm_proficiency(h60, h90, h180):
    if (h60 or 0) >= PROFICIENCY_HOURS:
        return "Proficient"
    if (h90 or 0) >= PROFICIENCY_HOURS:
        return "Practice"
    if (h180 or 0) >= PROFICIENCY_HOURS:
        return "Refresh"
    return "Lapsed"


def fclm_trained(proficiency):
    return "Trained" if proficiency in ("Proficient", "Practice", "Refresh") else "Not Trained"


def get_area_departments():
    """Management Area ID -> home department. The roster carries the area
    id; its Department ID is a cost centre spanning several departments
    (at SCN2, 1299 covers RSP, Pack Multis, Ship Dock and Pack Singles),
    so the area is what names a person's department."""
    try:
        return {str(k).strip(): str(v).strip()
                for k, v in json.loads(get_app_setting("fclm_area_departments") or "{}").items() if v}
    except (ValueError, AttributeError):
        return {}


def learn_area_departments(updated_by="system"):
    """Fill the area map from data already here: for every area, the
    department most of its people carry in the current Hours on Function
    data. Entries a person set by hand are kept; only gaps are filled, so
    once Hours on Function is itself derived from FCLM the map stays
    what it was learned as rather than learning from its own output."""
    conn = get_db()
    rows = conn.execute(
        "SELECT r.management_area_id AS area, h.fclm_mapped AS dept, COUNT(DISTINCT h.employee_login) AS n "
        "FROM employee_roster r JOIN xt_hours h ON LOWER(h.employee_login) = r.employee_login "
        "WHERE r.management_area_id IS NOT NULL AND h.fclm_mapped IS NOT NULL "
        "GROUP BY r.management_area_id, h.fclm_mapped").fetchall()
    conn.close()
    best = {}
    for r in rows:
        if r["area"] not in best or r["n"] > best[r["area"]][1]:
            best[r["area"]] = (r["dept"], r["n"])
    current = get_area_departments()
    merged = dict({k: v for k, (v, _n) in best.items()}, **current)
    if merged != current:
        set_app_setting("fclm_area_departments", json.dumps(merged), updated_by)
    return merged


def fclm_history_coverage(days=180, today=None):
    """Complete days stored in the last `days`, oldest included."""
    today = today or date.today()
    since = (today - timedelta(days=days)).isoformat()
    conn = get_db()
    n = conn.execute("SELECT COUNT(*) AS n FROM fclm_sync_log WHERE kind = 'day' AND status = 'complete' "
                     "AND sync_date >= ? AND sync_date < ?", (since, today.isoformat())).fetchone()["n"]
    weeks = conn.execute("SELECT COUNT(*) AS n FROM fclm_sync_log WHERE kind = 'week' AND status = 'complete' "
                         "AND sync_date >= ?", ((today - timedelta(days=days + 6)).isoformat(),)).fetchone()["n"]
    conn.close()
    return min(days, n + 7 * weeks)


def _name_key(name):
    text = re.sub(r"\s+", " ", (name or "").strip().lower())
    if "," in text:
        last, _, first = text.partition(",")
        return last.strip() + "," + (first.strip().split(" ")[0] if first.strip() else "")
    return text


def derive_hours_on_function(today=None):
    """Hours on Function in the LDMT layout, from the FCLM history: one
    row per person on the roster and function they booked hours on in the
    last 180 days, with the 60/90/180-day totals and the two statuses.
    Returns (csv_rows, report)."""
    today = today or date.today()
    asof = today - timedelta(days=1)
    since = (asof - timedelta(days=HOURS_WINDOWS[-1] - 1)).isoformat()
    areas = get_area_departments()
    # How much of each window the stored history covers, and the statuses
    # as they stand: a downgrade the history cannot prove yet is held.
    covered = {w: fclm_history_coverage(w, today) for w in HOURS_WINDOWS}
    conn = get_db()
    previous = {}
    for r in conn.execute("SELECT employee_login, merged_function, proficiency_status, fclm_mapped, last_date_on_process "
                          "FROM xt_hours WHERE merged_function IS NOT NULL").fetchall():
        previous[(r["employee_login"], r["merged_function"].lower())] = {
            "status": r["proficiency_status"], "process": r["merged_function"], "dept": r["fclm_mapped"],
            "last": r["last_date_on_process"]}
    held = 0
    roster = {r["employee_login"]: dict(r) for r in conn.execute("SELECT * FROM employee_roster").fetchall()}
    work = [dict(r) for r in conn.execute(
        "SELECT employee_login, process, work_date, SUM(hours) AS hours FROM associate_day "
        "WHERE work_date >= ? AND work_date <= ? GROUP BY employee_login, process, work_date",
        (since, asof.isoformat())).fetchall()]
    # Weeks read as weeks stand in for the days before the daily range.
    # Only weeks wholly before it count, so no day is counted twice; a
    # week is dated by its middle, so it falls inside a 180-day window
    # when most of it does — the far edge of the window is exact to
    # within half a week, which moves nobody across 20 hours unless they
    # were already within a few of it.
    first_daily = min((w["work_date"] for w in work), default=asof.isoformat())
    first_daily = min(first_daily, fclm_daily_start(today).isoformat())
    for w in conn.execute("SELECT week_start, employee_login, process, hours FROM associate_week "
                          "WHERE week_start < ?", (first_daily,)).fetchall():
        start = date.fromisoformat(w["week_start"])
        if (start + timedelta(days=6)).isoformat() >= first_daily:
            continue
        middle = start + timedelta(days=3)
        if middle.isoformat() >= since:
            work.append({"employee_login": w["employee_login"], "process": w["process"],
                         "work_date": middle.isoformat(), "hours": w["hours"]})
    conn.close()
    managers = {}
    for login, r in roster.items():
        key = _name_key(r.get("full_name"))
        managers[key] = None if key in managers else login     # an ambiguous name maps to nobody
    totals = defaultdict(lambda: {60: 0.0, 90: 0.0, 180: 0.0, "last": None})
    for w in work:
        if (w["process"] or "").strip().lower() == "indirect":
            continue
        age = (asof - date.fromisoformat(w["work_date"])).days
        t = totals[(w["employee_login"], w["process"])]
        for window in HOURS_WINDOWS:
            if age < window:
                t[window] += w["hours"] or 0
        if (w["hours"] or 0) > 0 and (t["last"] is None or w["work_date"] > t["last"]):
            t["last"] = w["work_date"]
    rows, no_area, not_on_roster = [], set(), set()
    for (login, process), t in sorted(totals.items()):
        person = roster.get(login)
        if not person:
            not_on_roster.add(login)
            continue
        dept = areas.get(str(person.get("management_area_id") or "").strip())
        if not dept:
            no_area.add(person.get("management_area_id") or "none")
        proficiency = fclm_proficiency(t[60], t[90], t[180])
        proficiency, was_held = _held_status(previous.get((login, process.lower())), proficiency, covered)
        held += was_held
        rows.append({
            "fc": get_current_site(), "fclm mapped": dept or "", "employee id": person.get("employee_id") or "",
            "employee login": login, "user name": person.get("full_name") or "",
            "supervisor login": managers.get(_name_key(person.get("manager_name"))) or "",
            "Proficiency Status": proficiency, "Merged Functions": process,
            "job title": person.get("job_title") or "", "active status": "1",
            "Trained Status": fclm_trained(proficiency), "fclm area": person.get("management_area_id") or "",
            "shift": person.get("shift_pattern") or "", "last date on process": t["last"] or "",
            "Total_Hours_60": round(t[60], 2), "Total_Hours_90": round(t[90], 2), "Total_Hours_180": round(t[180], 2),
        })
    # Someone with a status before and no FCLM hours yet at all: the same
    # unproven downgrade, to nothing. Held while the history is short.
    seen = {(r["employee login"], r["Merged Functions"].lower()) for r in rows}
    for (login, process_key), prev in previous.items():
        if (login, process_key) in seen or login not in roster:
            continue
        status, was_held = _held_status(prev, "Lapsed", covered)
        if not was_held:
            continue
        held += 1
        person = roster[login]
        rows.append({
            "fc": get_current_site(), "fclm mapped": prev.get("dept") or "", "employee id": person.get("employee_id") or "",
            "employee login": login, "user name": person.get("full_name") or "",
            "supervisor login": managers.get(_name_key(person.get("manager_name"))) or "",
            "Proficiency Status": status, "Merged Functions": prev["process"], "job title": person.get("job_title") or "",
            "active status": "1", "Trained Status": fclm_trained(status),
            "fclm area": person.get("management_area_id") or "", "shift": person.get("shift_pattern") or "",
            "last date on process": prev.get("last") or "", "Total_Hours_60": 0, "Total_Hours_90": 0, "Total_Hours_180": 0,
        })
    return rows, {"rows": len(rows), "people": len({r["employee login"] for r in rows}), "held": held,
                  "coverage": {str(k): v for k, v in covered.items()},
                  "areas_without_department": sorted(no_area), "not_on_roster": len(not_on_roster),
                  "asof": asof.isoformat()}


FCLM_HOURS_FILENAME = "FCLM-derived Hours on Function"


def _fclm_data_mark():
    """What FCLM data is stored, as one comparable value: how many days,
    weeks and rosters have been read and when the latest was. Trained
    status is rebuilt whenever this moves, not once a day."""
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) AS n, MAX(taken_at) AS latest FROM fclm_sync_log "
                       "WHERE kind IN ('day', 'week', 'roster') AND status = 'complete'").fetchone()
    conn.close()
    return f"{row['n'] or 0}|{row['latest'] or ''}"


def rebuild_hours_from_fclm(taken_by=None, force=False, today=None):
    """Replace the trained-status table (xt_hours, laid out like the old
    LDMT Hours on Function export) with the version derived from FCLM.

    FCLM is its only source. It used to wait, on the default setting,
    until 180 days of history were stored, keeping the last LDMT upload
    until then — and at six days a run that took a day or more of a
    browser left open, during which every standard, retention figure and
    ambassador readiness tile read the old file and looked as though it
    never updated. Now it is rebuilt whenever new FCLM data has arrived.
    With under 180 days stored the 90- and 180-day totals are short, so
    some Practice and Refresh people read as Lapsed until the history is
    filled; the report says how many days it had, and the sync card shows it."""
    today = today or date.today()
    coverage = fclm_history_coverage(HOURS_WINDOWS[-1], today)
    mark = _fclm_data_mark()
    if not force and get_app_setting("fclm_hours_built_from") == mark:
        return {"status": "up to date", "coverage": coverage}
    learn_area_departments(taken_by or "system")
    rows, report = derive_hours_on_function(today)
    conn = get_db()
    if not rows:
        _fclm_log(conn, today.isoformat(), "hours", "empty", 0, report, taken_by)
        conn.commit()
        conn.close()
        return {"status": "empty", **report}
    conn.close()
    header = list(rows[0].keys())
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=header)
    writer.writeheader()
    writer.writerows(rows)
    loaded = ingest_xt_hours_csv(out.getvalue().encode("utf-8"), FCLM_HOURS_FILENAME,
                                 uploaded_by=taken_by)
    report.update(coverage=coverage, loaded=loaded)
    conn = get_db()
    _fclm_log(conn, today.isoformat(), "hours", "complete", loaded, report, taken_by)
    conn.commit()
    conn.close()
    set_app_setting("fclm_hours_built_from", mark, taken_by or "system")
    return {"status": "complete", **report}



# ---- weekly history ------------------------------------------------------

def fclm_weeks_supported():
    """None until FCLM has answered a week-span request, then whether it
    honoured it. A site whose FCLM ignores spanType=Week goes back to
    reading every day, which is slower but right."""
    raw = get_app_setting("fclm_week_state")
    if not raw:
        return None
    try:
        return bool(json.loads(raw).get("supported"))
    except (ValueError, AttributeError):
        return None


def fclm_week_weekday():
    """The weekday FCLM's weeks start on (Monday 0 … Sunday 6), as its
    reports have said; Sunday until one has."""
    try:
        return int(json.loads(get_app_setting("fclm_week_state") or "{}").get("weekday", 6))
    except (ValueError, AttributeError, TypeError):
        return 6


def fclm_daily_start(today=None):
    """The first day read on its own: the detail limit, moved back to the
    start of FCLM's week, so the weeks before it and the days after it
    meet without a gap or an overlap."""
    today = today or date.today()
    edge = today - timedelta(days=get_fclm_sync_settings()["detail_days"])
    return edge - timedelta(days=(edge.weekday() - fclm_week_weekday()) % 7)


def fclm_due_weeks(today=None):
    """Week-span reads still due, newest first: every week before the
    daily range that reaches into the backfill window."""
    if fclm_weeks_supported() is False:
        return []
    settings = get_fclm_sync_settings()
    today = today or date.today()
    first_daily = fclm_daily_start(today)
    oldest = today - timedelta(days=settings["backfill_days"])
    conn = get_db()
    done = {r["sync_date"] for r in conn.execute(
        "SELECT sync_date FROM fclm_sync_log WHERE kind = 'week' AND status = 'complete'").fetchall()}
    conn.close()
    weeks, start = [], first_daily - timedelta(days=7)
    while start + timedelta(days=6) >= oldest and len(weeks) < settings["days_per_run"]:
        if start.isoformat() not in done:
            weeks.append({"week_start": start.isoformat()})
        start -= timedelta(days=7)
    return weeks


def record_fclm_week(requested_start, rows, spans, failed, timing=None, skipped=None, taken_by=None):
    """One week of FCLM history, read as a week. Stored only if every
    rollup said it covered a week; the first time FCLM answers with
    something else, weeks are switched off for the site and the days are
    read one by one instead."""
    spans = [x for x in (spans or []) if isinstance(x, dict)]
    conn = get_db()
    if spans and any(x.get("span") != "week" for x in spans):
        set_app_setting("fclm_week_state", json.dumps({"supported": False}), taken_by or "system")
        _fclm_log(conn, requested_start, "week", "unsupported", 0,
                  {"spans": sorted({x.get("span") for x in spans if x.get("span")})}, taken_by)
        conn.commit()
        conn.close()
        return {"week_start": requested_start, "status": "unsupported"}
    actual = spans[0].get("start") if spans else requested_start
    if spans:
        weekday = date.fromisoformat(actual).weekday()
        set_app_setting("fclm_week_state", json.dumps({"supported": True, "weekday": weekday}), taken_by or "system")
    conn.close()
    people = fclm_people()
    raw, unresolved = defaultdict(lambda: [None, 0.0, 0.0]), set()
    for row in rows:
        emp = str(row.get("employee_id") or "").strip().lstrip("0")
        hours = _as_number(row.get("paid_hours")) or 0.0
        if not emp or hours <= 0:
            continue
        person = people.get(emp)
        if not person:
            unresolved.add(emp)
            continue
        pid = str(row.get("process_id") or "").strip().lstrip("0")
        fid = str(row.get("function_id") or "").strip().lstrip("0")
        function = (row.get("function_name") or "").strip() or "unknown"
        cell = raw[(person[0], pid, fid or function.lower()[:60])]
        cell[0] = function
        cell[1] += _as_number(row.get("units")) or 0.0
        cell[2] += hours
    failed = [str(f)[:60] for f in (failed or [])][:50]
    if not raw:
        # Nothing came back for the week: not a week with nobody in it.
        # What was stored stays, and the week is read again.
        conn = get_db()
        detail = {"failed": failed, "unresolved_ids": len(unresolved), "week_start": actual,
                  "timing": timing or {}, "skipped": list(skipped or [])[:60]}
        _fclm_log(conn, requested_start, "week", "empty", 0, detail, taken_by)
        conn.commit()
        conn.close()
        return {"week_start": requested_start, "status": "empty", "rows": 0, **detail}
    conn = get_db()
    _replace_read_paths(conn, "week", actual, failed, skipped, raw, key_at=1)
    for (login, pid, fid), (function, units, hours) in raw.items():
        conn.execute("INSERT INTO fclm_stream_rows (span, period, shift, employee_login, process_id, function_id, "
                     "function_name, units, hours) VALUES ('week',?,'',?,?,?,?,?,?)",
                     (actual, login, pid, fid, function[:120], round(units, 2), round(hours, 4)))
    conn.commit()
    conn.close()
    stored = _derive_fclm_week(actual)
    status = "complete" if not failed else "partial"
    detail = {"failed": failed, "unresolved_ids": len(unresolved), "people": stored["people"],
              "week_start": actual, "timing": timing or {}, "skipped": list(skipped or [])[:60]}
    conn = get_db()
    _fclm_log(conn, requested_start, "week", status, stored["stored"], detail, taken_by)
    conn.commit()
    conn.close()
    return {"week_start": requested_start, "status": status, "rows": stored["stored"], **detail}


def _derive_fclm_week(week_start, ctx=None):
    """Associate week for one week, from its stored stream rows and the
    current stream map — like _derive_fclm_day, without process volume
    (a week only feeds the 180-day trained status)."""
    ctx = ctx or _fclm_attribution_context()
    streams, by_name = ctx["streams"], ctx["by_name"]
    conn = get_db()
    raw = conn.execute("SELECT * FROM fclm_stream_rows WHERE span = 'week' AND period = ?", (week_start,)).fetchall()
    totals = defaultdict(lambda: [0.0, 0.0])
    for r in raw:
        process, how = _fclm_process_for(r["process_id"], r["function_id"], r["function_name"],
                                         streams, by_name)
        if how is None:
            continue                     # unmapped: kept as read, counted nowhere
        totals[(r["employee_login"], process)][0] += r["units"] or 0.0
        totals[(r["employee_login"], process)][1] += r["hours"] or 0.0
    now = _now()
    conn.execute("DELETE FROM associate_week WHERE week_start = ?", (week_start,))
    _insert_rows(conn, "associate_week", ["week_start", "employee_login", "process", "units", "hours", "source",
                                          "uploaded_at"],
                 [(week_start, login, process, round(units, 2), round(hours, 2), "fclm", now)
                  for (login, process), (units, hours) in totals.items()])
    conn.commit()
    conn.close()
    return {"stored": len(totals), "people": len({k[0] for k in totals})}



# ====================================================================
# Feedback: what managers said about a recommendation, and what came of it
#
# Three things learn from it, none of them the language model's weights:
# lending rules change the arithmetic; applied recommendations are scored
# against what happened and recalibrate the coverage bar; and the reasons
# and site notes are handed to the model, which reasons with them.
# ====================================================================

FEEDBACK_DECISIONS = ("agree", "disagree", "applied")
FEEDBACK_REASONS = {
    "cannot_lend": "A department cannot lend on certain days",
    "volume": "The volume will be different",
    "rate": "The rate assumption is wrong",
    "people": "People or skills the data does not show",
    "other": "Something else",
}
CALIBRATION_MIN_OUTCOMES = 3
CALIBRATION_CAP = 0.05
OUTCOME_AFTER_DAYS = 14


def add_feedback(process, shift, decision, created_by, basis=None, verdict=None, current_target=None,
                 proposed_target=None, predicted_coverage=None, sources=None, reason_kind=None, reason=None):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO xt_feedback (created_at, created_by, process, shift, basis, verdict, current_target, "
        "proposed_target, predicted_coverage, sources, decision, reason_kind, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_now(), created_by, process, shift, basis, verdict, current_target, proposed_target, predicted_coverage,
         json.dumps(sources or []), decision, reason_kind, reason))
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return new_id


def get_feedback(limit=200, process=None):
    conn = get_db()
    if process:
        rows = conn.execute("SELECT * FROM xt_feedback WHERE LOWER(process) = ? ORDER BY id DESC LIMIT ?",
                            (process.strip().lower(), limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM xt_feedback ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["sources"] = json.loads(item.get("sources") or "[]")
        except ValueError:
            item["sources"] = []
        out.append(item)
    return out


def delete_feedback(feedback_id):
    conn = get_db()
    conn.execute("DELETE FROM xt_lend_rules WHERE feedback_id = ?", (feedback_id,))
    conn.execute("DELETE FROM xt_feedback WHERE id = ?", (feedback_id,))
    conn.commit()
    conn.close()


def add_lend_rule(department, shift, weekdays, reason, created_by, feedback_id=None):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO xt_lend_rules (department, shift, weekdays, reason, feedback_id, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (department, shift or None, ",".join(str(int(w)) for w in sorted(set(weekdays))), reason, feedback_id,
         created_by, _now()))
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return new_id


def get_ai_predictions(context):
    """The language model's stored recommendations for one way of judging
    (basis, window, site or sample), by standard. Each carries the hash of
    the evidence it was made on, so a page can tell a current one from one
    the data has since moved under."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM xt_ai_predictions WHERE context = ?", (context,)).fetchall()
    conn.close()
    out = {}
    for r in rows:
        row = dict(r)
        try:
            row["prediction"] = json.loads(row.get("prediction") or "{}")
            row["checked"] = json.loads(row.get("checked") or "{}")
        except ValueError:
            continue
        out[row["cell_id"]] = row
    return out


def save_ai_predictions(context, items, model_id=None):
    """Store recommendations: [{cell_id, item_hash, prediction, checked}]."""
    conn = get_db()
    now = _now()
    for item in items:
        conn.execute(
            "INSERT INTO xt_ai_predictions (context, cell_id, item_hash, prediction, checked, model_id, created_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT (context, cell_id) DO UPDATE SET item_hash=excluded.item_hash, "
            "prediction=excluded.prediction, checked=excluded.checked, model_id=excluded.model_id, "
            "created_at=excluded.created_at",
            (context, item["cell_id"], item["item_hash"], json.dumps(item["prediction"], default=str),
             json.dumps(item["checked"], default=str), model_id, now))
    conn.commit()
    conn.close()


def get_lend_rules():
    conn = get_db()
    rows = conn.execute("SELECT * FROM xt_lend_rules ORDER BY id").fetchall()
    conn.close()
    out = []
    for r in rows:
        item = dict(r)
        item["weekdays"] = [int(x) for x in (item.get("weekdays") or "").split(",") if x.strip().isdigit()]
        out.append(item)
    return out


def delete_lend_rule(rule_id):
    conn = get_db()
    conn.execute("DELETE FROM xt_lend_rules WHERE id = ?", (rule_id,))
    conn.commit()
    conn.close()


def get_site_notes():
    return get_app_setting("xt_site_notes") or ""


def set_site_notes(text, updated_by):
    set_app_setting("xt_site_notes", (text or "").strip()[:4000], updated_by)
