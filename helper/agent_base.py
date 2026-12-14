"""Agent part: paths, settings, logging (never patient data or secrets), config.ini (AgentConfig), JSON-safe values."""
from __future__ import annotations
import configparser
import datetime as dt
import decimal
import logging
import logging.handlers
import re
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List


# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.ini"
SQLITE_PATH = BASE_DIR / "shadow_queue.db"
LEARN_PATH = BASE_DIR / "learning.db"      # permanent memory: never reset with the queue
LOG_DIR = BASE_DIR / "logs"

DEFAULT_POLL_INTERVAL = 5
MAX_BACKOFF_SEC = 60
CLOUD_TIMEOUT_SEC = 15
OCR_TIMEOUT_SEC = 90               # fax OCR runs server-side and can take a while
DB_CONNECT_TIMEOUT_SEC = 10
BATCH_SIZE = 50
HEARTBEAT_EVERY_SEC = 300
RECHECK_EVERY_SEC = 60            # how often rows still being filled in by staff are re-read
INBOUND_FAX_EVERY_SEC = 60        # how often Kroll's Inbound Docs (faxes) are checked
INBOUND_FAX_PER_CYCLE = 5         # at most this many faxes are read per check (keeps OCR cost / time bounded)
INBOUND_FAX_MAX_TRIES = 3
FAX_LEARN_EVERY_SEC = 120         # how often faxes pushed to Kroll are compared with the Rx staff finished
FAX_LEARN_GIVE_UP_HOURS = 24      # a pushed fax with no matching Rx after this long is closed without learning
COMPARE_EVERY_SEC = 600          # how often SHADOW looks for staff entries
COMPARE_GIVE_UP_DAYS = 3         # an AUTO decision never entered by staff after this long is reported as such
SPOOL_MAX_ATTEMPTS = 20          # then the item is parked as dead-letter
SPOOL_MAX_ROWS = 5000            # safety cap for a long outage

# Tables present in your Kroll database that PharmFlow cares about
# (taken from your own table extract).
KNOWN_TABLES: List[str] = [
    "PendingNewRx", "ERx", "ERxOrder", "RxToDo",
    "Pat", "PatAdd", "PatPhone", "PatPln", "PatAlg",
    "Doc", "DocLicence", "DocPhone", "DocAdd",
    "Rx", "RxWorkflow", "RxWorkflowDetail", "RxPln", "RxPlnAdj", "RxScriptImage",
]

# [RxSchema] keys (all optional; --shadow-report needs the table + the compared columns).
RX_SCHEMA_KEYS = [
    "rx_table", "rx_id", "rx_link_col",       # rx_link_col = column holding the PendingRxId, if Kroll keeps one
    "rx_pat_id", "rx_doc_id", "rx_drug_id", "rx_qty", "rx_refills", "rx_sig", "rx_created",
]

# Identifiers (table / column names) are interpolated into SQL, so they are
# validated against this pattern. Values are never interpolated.
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")

# Default Kroll schema mapping. These are best guesses — run `--discover` on the
# real server and override anything that differs in the [Schema] section.
DEFAULT_SCHEMA: Dict[str, str] = {
    "pending_table": "dbo.PendingNewRx",
    "pending_id": "PendingRxId",
    "pending_pat_id": "PatId",
    "pending_doc_id": "DocId",
    "pending_drug_id": "DrugId",
    "pending_qty": "Qty",
    "pending_refills": "Refills",
    "pending_sig": "SigText",
    "pending_created": "DateCreated",
    "pending_status": "Status",
    "pending_status_value": "New",      # leave empty to skip the status filter
    "pat_table": "dbo.Pat",
    "pat_id": "PatId",
    "pat_first": "FirstNm",
    "pat_last": "LastNm",
    "pat_dob": "BirthDate",
    "addr_table": "dbo.PatAdd",
    "addr_pat_id": "PatId",
    "addr_line": "Address1",
    "addr_primary_col": "IsPrimary",   # leave empty if there is no such column
    "plan_table": "dbo.PatPln",
    "plan_pat_id": "PatId",
    "plan_id": "PlanId",
    "plan_seq_col": "SeqNum",         # leave empty if there is no such column
    "plan_deleted_col": "",           # e.g. Deleted -> only plans where Deleted = 0; empty = no filter
    "doc_table": "dbo.Doc",
    "doc_id": "DocId",
    "doc_first": "FirstNm",
    "doc_last": "LastNm",
    "lic_table": "dbo.DocLicence",
    "lic_doc_id": "DocId",
    "lic_num": "LicenceNum",
    "pending_script_image_id": "",     # e.g. ScriptImageId; empty = no fax image / OCR
}


# ---------------------------------------------------------------------------
# Logging (no PHI, no secrets)
# ---------------------------------------------------------------------------

def setup_logging(agent_version: str) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("pharmflow")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    fh = logging.handlers.TimedRotatingFileHandler(
        filename=str(LOG_DIR / "pharmflow.log"),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
        utc=False,
    )
    fh.suffix = "%Y-%m-%d"
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    logger.info("PharmFlow agent starting | version=%s | host=%s", agent_version, socket.gethostname())
    return logger


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class AgentConfig:
    def __init__(self, path: Path):
        if not path.exists():
            raise FileNotFoundError(
                f"config.ini not found at {path}. Copy config.ini.example to config.ini first."
            )

        try:
            path.open("rb").close()          # configparser.read() silently skips unreadable files
        except PermissionError as exc:
            raise PermissionError(
                f"Access denied reading {path}. This file is protected: run as Administrator "
                "(right-click, Run as administrator)."
            ) from exc
        cp = configparser.ConfigParser(interpolation=None)  # passwords may contain '%'
        cp.read(path, encoding="utf-8")

        self.mode: str = cp.get("Agent", "MODE", fallback="SHADOW").strip().upper()
        self.poll_interval: int = cp.getint("Agent", "POLL_INTERVAL_SEC", fallback=DEFAULT_POLL_INTERVAL)
        self.agent_version: str = cp.get("Agent", "AGENT_VERSION", fallback="1.1.0")
        self.auto_update: bool = cp.getboolean("Agent", "AUTO_UPDATE", fallback=True)     # fetch new agent code from the cloud
        # Same value on every PC of one pharmacy: all PCs that read the same Kroll DB
        # then de-duplicate to a single row per prescription in the cloud.
        self.store_id: str = cp.get("Agent", "STORE_ID", fallback="default").strip() or "default"
        # NEW_ONLY: on the very first run, ignore everything already in the pending table.
        self.start_mode: str = cp.get("Agent", "START_MODE", fallback="NEW_ONLY").strip().upper()
        # Self-pay patients legitimately have no plan; only treat it as an exception if you ask for that.
        self.require_plan: bool = cp.getboolean("Agent", "REQUIRE_PLAN", fallback=False)
        # Kroll creates a pending row first and fills patient / prescriber / drug / quantity later
        # (or never). Rows missing any of those are tracked as "incomplete" and re-read until they are
        # filled in, for at most this many hours; then they are judged as they are. 0 = judge at once.
        self.wait_hours: float = max(0.0, cp.getfloat("Agent", "WAIT_HOURS", fallback=24.0))
        # Read faxes sitting in Kroll's Inbound Docs (before staff create a pending Rx) and OCR them in the cloud.
        # Only faxes received in the last INBOUND_FAX_HOURS are read; INBOUND_FAX_IGNORE = comma list of sender
        # numbers to skip (e.g. your own fax number). Needs the cloud connection.
        self.inbound_fax: bool = cp.getboolean("Agent", "INBOUND_FAX", fallback=True)
        self.inbound_fax_hours: float = max(1.0, cp.getfloat("Agent", "INBOUND_FAX_HOURS", fallback=24.0))
        self.inbound_fax_ignore: List[str] = [x.strip() for x in cp.get("Agent", "INBOUND_FAX_IGNORE", fallback="").split(",") if x.strip()]

        self.db_server: str = cp.get("Database", "SERVER", fallback="localhost").strip()
        self.db_name: str = cp.get("Database", "DATABASE", fallback="Pharmacy").strip()
        self.db_uid: str = cp.get("Database", "UID", fallback="rx").strip()
        self.db_pwd: str = cp.get("Database", "PWD", fallback="")
        self.db_driver: str = cp.get("Database", "DRIVER", fallback="ODBC Driver 17 for SQL Server").strip()
        self.db_trust_cert: bool = cp.getboolean("Database", "TRUST_SERVER_CERTIFICATE", fallback=True)

        self.api_url: str = cp.get("Cloud", "API_URL", fallback="").strip().rstrip("/")
        self.api_key: str = cp.get("Cloud", "API_KEY", fallback="").strip()
        # Only needed if Vercel Deployment Protection is on for the API URL
        self.bypass_token: str = cp.get("Cloud", "VERCEL_BYPASS_TOKEN", fallback="").strip()

        self.schema: Dict[str, str] = dict(DEFAULT_SCHEMA)
        if cp.has_section("Schema"):
            for key in DEFAULT_SCHEMA:
                if cp.has_option("Schema", key):
                    self.schema[key] = cp.get("Schema", key).strip()

        # Where the finished prescriptions live (used only by --shadow-report, read-only).
        self.rx_schema: Dict[str, str] = {k: "" for k in RX_SCHEMA_KEYS}
        if cp.has_section("RxSchema"):
            for key in RX_SCHEMA_KEYS:
                self.rx_schema[key] = cp.get("RxSchema", key, fallback="").strip()
        self.go_live_min_match: float = cp.getfloat("Shadow", "GO_LIVE_MIN_MATCH", fallback=0.995)
        self.go_live_min_samples: int = cp.getint("Shadow", "GO_LIVE_MIN_SAMPLES", fallback=200)
        self.go_live_min_auto: float = cp.getfloat("Shadow", "GO_LIVE_MIN_AUTO_RATE", fallback=0.80)


        # [Learning] two modes, both stored permanently in learning.db (and mirrored to the cloud):
        #   1. SQL history   - reads finished Rx rows in the background to learn the usual sig per drug / prescriber
        #   2. staff fixes   - when staff change what PharmFlow planned, remember the right value
        self.learn_enabled: bool = cp.getboolean("Learning", "ENABLED", fallback=True)
        # A learned sig correction is applied automatically only after staff made the SAME fix this many times
        # for the SAME drug. 0 = never rewrite, only show it as a hint.
        self.sig_apply_min_hits: int = cp.getint("Learning", "SIG_APPLY_MIN_HITS", fallback=2)
        self.sig_apply_safe_only: bool = cp.getboolean("Learning", "SIG_APPLY_SAFE_ONLY", fallback=True)
        self.learn_sql_every: int = cp.getint("Learning", "SQL_LEARN_EVERY_SEC", fallback=900)
        self.learn_backfill_days: int = cp.getint("Learning", "SQL_BACKFILL_DAYS", fallback=365)   # only if rx_id is not set
        # With rx_id set, learning starts this many Rx rows back from the newest one (index seek, light on the server).
        self.learn_backfill_rows: int = cp.getint("Learning", "SQL_BACKFILL_ROWS", fallback=300000)
        self.suggest_min_samples: int = cp.getint("Learning", "SUGGEST_MIN_SAMPLES", fallback=5)
        self.suggest_min_share: float = cp.getfloat("Learning", "SUGGEST_MIN_SHARE", fallback=0.6)

        # Where Kroll keeps the fax image bytes (auto-detected when blank).
        self.image_schema: Dict[str, str] = {"image_table": "", "image_id": "", "image_data": ""}
        if cp.has_section("Schema"):
            for key in self.image_schema:
                self.image_schema[key] = cp.get("Schema", key, fallback="").strip()
        for key, value in self.image_schema.items():
            if value and not IDENT_RE.match(value):
                raise ValueError(f"[Schema] {key}={value!r} is not a valid SQL identifier")

        # Kroll's drug table (DIN lookup). Blank = auto-detect dbo.Drg / dbo.Drug on first use.
        self.drug_schema: Dict[str, str] = {"drug_table": "", "drug_id": "", "drug_din": "", "drug_name": "", "drug_name2": "", "drug_strength": ""}
        if cp.has_section("Schema"):
            for key in self.drug_schema:
                self.drug_schema[key] = cp.get("Schema", key, fallback="").strip()
        for key, value in self.drug_schema.items():
            if value and not IDENT_RE.match(value):
                raise ValueError(f"[Schema] {key}={value!r} is not a valid SQL identifier")

        # SHADOW also records to Supabase (decisions + comparisons) when the cloud is configured.
        self.cloud_enabled: bool = bool(self.api_url and self.api_key and "CHANGE_ME" not in self.api_key)

        if self.start_mode not in ("NEW_ONLY", "ALL"):
            raise ValueError("START_MODE must be NEW_ONLY or ALL")
        if self.mode not in ("SHADOW", "LIVE"):
            raise ValueError(f"Invalid MODE: {self.mode}. Use SHADOW or LIVE.")
        if self.poll_interval < 1:
            raise ValueError("POLL_INTERVAL_SEC must be >= 1")
        if not self.db_pwd or "CHANGE_ME" in self.db_pwd:
            raise ValueError("Database PWD is empty / still the placeholder in config.ini")
        if self.mode == "LIVE":
            if not self.api_url or not self.api_key or "CHANGE_ME" in self.api_key:
                raise ValueError("LIVE mode needs Cloud API_URL and a real API_KEY in config.ini")
        if self.cloud_enabled and not self.api_url.lower().startswith("https://"):
            raise ValueError("Cloud API_URL must be https:// (patient data is sent over it)")

        for key, value in self.rx_schema.items():
            if value and not IDENT_RE.match(value):
                raise ValueError(f"[RxSchema] {key}={value!r} is not a valid SQL identifier")

        for key, value in self.schema.items():
            is_optional = key.endswith("_col") or key in ("pending_status_value", "pending_script_image_id")
            if not value:
                if is_optional or key == "pending_status":
                    continue
                raise ValueError(f"[Schema] {key} must not be empty")
            if key != "pending_status_value" and not IDENT_RE.match(value):
                raise ValueError(f"[Schema] {key}={value!r} is not a valid SQL identifier")


# ---------------------------------------------------------------------------
# JSON-safe conversion (pyodbc returns Decimal / date / bytes)
# ---------------------------------------------------------------------------

def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)
