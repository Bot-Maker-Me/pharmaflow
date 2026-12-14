"""Agent part: the local SQLite state (watermark, processed ids, decisions) + the offline spool for failed cloud calls
(LocalStore), and the automation rules (validate_row ...: a row is AUTO only if nothing needed a human judgement call)."""
from __future__ import annotations
import datetime as dt
import json
import logging
import logging.handlers
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agent_base import SPOOL_MAX_ATTEMPTS, SPOOL_MAX_ROWS


# ---------------------------------------------------------------------------
# SQLite state + offline spool
# ---------------------------------------------------------------------------

class LocalStore:
    """Tracks the watermark / processed ids and spools failed cloud payloads."""

    def __init__(self, db_path: Path, logger: logging.Logger):
        self.db_path = db_path
        self.log = logger
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed (
                    pending_rx_id INTEGER PRIMARY KEY,
                    processed_at  TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spool (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    pending_rx_id INTEGER,
                    payload_json  TEXT NOT NULL,
                    created_at    TEXT NOT NULL,
                    attempts      INTEGER NOT NULL DEFAULT 0,
                    last_error    TEXT,
                    dead          INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS shadow_decisions (
                    pending_rx_id INTEGER PRIMARY KEY,
                    decided_at    TEXT NOT NULL,
                    action        TEXT NOT NULL,       -- AUTO | EXCEPTION
                    issues        TEXT NOT NULL,       -- JSON list
                    planned       TEXT NOT NULL        -- JSON: what would be entered
                );
                CREATE TABLE IF NOT EXISTS shadow_compared (
                    pending_rx_id INTEGER PRIMARY KEY,
                    compared_at   TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS incomplete (
                    pending_rx_id INTEGER PRIMARY KEY,
                    first_seen    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS learned_local (    -- staff fixes already counted: a retry must never count twice
                    pending_rx_id INTEGER PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS early_ocr (       -- fax already sent to the waiting list before staff filled it in
                    pending_rx_id INTEGER PRIMARY KEY,
                    pushed_at     TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbound_fax (     -- inbound fax (Kroll Mail id) already read, or given up on
                    mail_id  INTEGER PRIMARY KEY,
                    done     INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_spool_created ON spool(created_at);
                """
            )
            conn.commit()
        finally:
            conn.close()

    # -- watermark ---------------------------------------------------------
    def get_watermark(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='watermark'").fetchone()
            return int(row["value"]) if row else 0
        finally:
            conn.close()

    def has_watermark(self) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM meta WHERE key='watermark'").fetchone() is not None
        finally:
            conn.close()

    def set_watermark(self, value: int) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('watermark', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(value),),
            )
            conn.commit()
        finally:
            conn.close()

    # -- processed ---------------------------------------------------------
    def is_processed(self, pending_rx_id: int) -> bool:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT 1 FROM processed WHERE pending_rx_id = ?", (pending_rx_id,)
            ).fetchone() is not None
        finally:
            conn.close()

    def mark_processed(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO processed (pending_rx_id, processed_at) VALUES (?, ?)",
                (pending_rx_id, dt.datetime.now(dt.timezone.utc).isoformat()),
            )
            conn.commit()
        finally:
            conn.close()

    def has_learned(self, pending_rx_id: int) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM learned_local WHERE pending_rx_id = ?", (pending_rx_id,)).fetchone() is not None
        finally:
            conn.close()

    def mark_learned(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO learned_local(pending_rx_id) VALUES (?)", (pending_rx_id,))
            conn.commit()
        finally:
            conn.close()

    # -- inbound faxes (Kroll Inbound Docs) -------------------------------------
    def fax_done(self, mail_id: int) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM inbound_fax WHERE mail_id = ? AND done = 1", (mail_id,)).fetchone() is not None
        finally:
            conn.close()

    def fax_mark_done(self, mail_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT INTO inbound_fax(mail_id, done, attempts) VALUES (?, 1, 0) "
                         "ON CONFLICT(mail_id) DO UPDATE SET done = 1", (mail_id,))
            conn.commit()
        finally:
            conn.close()

    def fax_bump(self, mail_id: int) -> int:
        """Count a failed attempt; returns the new number of attempts."""
        conn = self._connect()
        try:
            conn.execute("INSERT INTO inbound_fax(mail_id, done, attempts) VALUES (?, 0, 1) "
                         "ON CONFLICT(mail_id) DO UPDATE SET attempts = attempts + 1", (mail_id,))
            conn.commit()
            return conn.execute("SELECT attempts FROM inbound_fax WHERE mail_id = ?", (mail_id,)).fetchone()[0]
        finally:
            conn.close()

    # -- early fax push -------------------------------------------------------
    def has_early(self, pending_rx_id: int) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM early_ocr WHERE pending_rx_id = ?", (pending_rx_id,)).fetchone() is not None
        finally:
            conn.close()

    def mark_early(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO early_ocr(pending_rx_id, pushed_at) VALUES (?, ?)",
                         (pending_rx_id, dt.datetime.now(dt.timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()

    # -- incomplete rows (waiting for Kroll staff to fill them in) -----------
    def add_incomplete(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO incomplete(pending_rx_id, first_seen) VALUES (?, ?)",
                         (pending_rx_id, dt.datetime.now(dt.timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()

    def load_incomplete(self, limit: int = 100) -> List[Tuple[int, str]]:
        conn = self._connect()
        try:
            return [(int(r["pending_rx_id"]), r["first_seen"]) for r in conn.execute(
                "SELECT pending_rx_id, first_seen FROM incomplete ORDER BY first_seen ASC LIMIT ?", (limit,))]
        finally:
            conn.close()

    def drop_incomplete(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM incomplete WHERE pending_rx_id = ?", (pending_rx_id,))
            conn.commit()
        finally:
            conn.close()

    def count_incomplete(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM incomplete").fetchone()[0])
        finally:
            conn.close()

    # -- shadow decisions ----------------------------------------------------
    def record_decision(self, pending_rx_id: int, action: str, issues: List[str], planned: Dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO shadow_decisions(pending_rx_id, decided_at, action, issues, planned) "
                "VALUES (?, ?, ?, ?, ?)",
                (pending_rx_id, dt.datetime.now(dt.timezone.utc).isoformat(), action,
                 json.dumps(issues), json.dumps(planned, default=str)),
            )
            conn.commit()
        finally:
            conn.close()

    def load_uncompared(self, limit: int = 100) -> List[sqlite3.Row]:
        conn = self._connect()
        try:
            return list(conn.execute(
                "SELECT d.* FROM shadow_decisions d "
                "LEFT JOIN shadow_compared c ON c.pending_rx_id = d.pending_rx_id "
                "WHERE d.action = 'AUTO' AND c.pending_rx_id IS NULL ORDER BY d.pending_rx_id LIMIT ?",
                (limit,),
            ).fetchall())
        finally:
            conn.close()

    def mark_compared(self, pending_rx_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO shadow_compared VALUES (?, ?)",
                         (pending_rx_id, dt.datetime.now(dt.timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()

    def load_decisions(self) -> List[sqlite3.Row]:
        conn = self._connect()
        try:
            return list(conn.execute("SELECT * FROM shadow_decisions ORDER BY pending_rx_id").fetchall())
        finally:
            conn.close()

    # -- spool -------------------------------------------------------------
    def spool_payload(self, pending_rx_id: int, payload: Dict[str, Any], error: str = "") -> None:
        conn = self._connect()
        try:
            count = conn.execute("SELECT COUNT(*) FROM spool WHERE dead = 0").fetchone()[0]
            if count >= SPOOL_MAX_ROWS:
                self.log.error("Spool full (%d) — dropping PendingRxId=%s", count, pending_rx_id)
                return
            conn.execute(
                "INSERT INTO spool (pending_rx_id, payload_json, created_at, attempts, last_error) "
                "VALUES (?, ?, ?, 0, ?)",
                (
                    pending_rx_id,
                    json.dumps(payload, default=str),
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                    error[:500] if error else None,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        self.log.warning("Spooled PendingRxId=%s for retry", pending_rx_id)

    def has_spooled(self, pending_rx_id: int) -> bool:
        """True while a live (not dead-lettered) payload for this Rx still waits to reach the cloud."""
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM spool WHERE pending_rx_id = ? AND dead = 0 LIMIT 1",
                                (pending_rx_id,)).fetchone() is not None
        finally:
            conn.close()

    def requeue_dead(self, from_id: int) -> Tuple[int, int]:
        """Give parked payloads (PendingRxId >= from_id) another chance and let their staff comparison run again.
        Learning is never repeated: has_learned() still guards every Rx. Returns (revived, comparisons_reset)."""
        conn = self._connect()
        try:
            ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT pending_rx_id FROM spool WHERE dead = 1 AND pending_rx_id >= ?", (from_id,))]
            conn.execute("UPDATE spool SET dead = 0, attempts = 0 WHERE dead = 1 AND pending_rx_id >= ?", (from_id,))
            revived = conn.total_changes
            reset = 0
            for rid in ids:
                reset += conn.execute("DELETE FROM shadow_compared WHERE pending_rx_id = ?", (rid,)).rowcount
            conn.commit()
            return revived, reset
        finally:
            conn.close()

    def load_spool(self, limit: int = 30) -> List[sqlite3.Row]:
        conn = self._connect()
        try:
            return list(
                conn.execute(
                    "SELECT id, pending_rx_id, payload_json, attempts FROM spool "
                    "WHERE dead = 0 ORDER BY id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            )
        finally:
            conn.close()

    def delete_spool_item(self, spool_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM spool WHERE id = ?", (spool_id,))
            conn.commit()
        finally:
            conn.close()

    def bump_spool_attempt(self, spool_id: int, error: str, permanent: bool) -> bool:
        """Returns True if the item was parked as dead-letter."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT attempts FROM spool WHERE id = ?", (spool_id,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            dead = 1 if (permanent or attempts >= SPOOL_MAX_ATTEMPTS) else 0
            conn.execute(
                "UPDATE spool SET attempts = ?, last_error = ?, dead = ? WHERE id = ?",
                (attempts, error[:500], dead, spool_id),
            )
            conn.commit()
            return bool(dead)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Automation rules: a row is AUTO only if nothing needed a human judgement call
# ---------------------------------------------------------------------------


def validate_row(row: Dict[str, Any], require_plan: bool = False) -> List[str]:
    """Return the reasons this prescription must go to a human (empty list = AUTO)."""
    issues: List[str] = []
    if not row.get("PatientLastName"):
        issues.append("patient not found")
    if not row.get("DocLastName"):
        issues.append("prescriber not found")
    elif not row.get("DoctorLicence"):
        issues.append("prescriber has no licence number")
    if row.get("DrugId") in (None, ""):
        issues.append("no drug")
    try:
        if float(row.get("Qty") or 0) <= 0:
            issues.append("quantity missing or zero")
    except (TypeError, ValueError):
        issues.append("quantity not a number")
    if not str(row.get("SigText") or "").strip():
        issues.append("no sig / directions")
    if require_plan and not row.get("PrimaryInsurancePlan"):
        issues.append("no insurance plan on file")
    return issues


def _present(value: Any) -> bool:
    return value not in (None, "", 0, "0")


def core_complete(row: Dict[str, Any]) -> bool:
    """Patient, prescriber, drug and a positive quantity are all filled in."""
    try:
        qty_ok = float(row.get("Qty") or 0) > 0
    except (TypeError, ValueError):
        qty_ok = False
    return _present(row.get("PatId")) and _present(row.get("DocId")) and _present(row.get("DrugId")) and qty_ok


def is_blank_stub(row: Dict[str, Any]) -> bool:
    """No patient and no drug at all: an empty placeholder, not a prescription."""
    return not _present(row.get("PatId")) and not _present(row.get("DrugId"))


def planned_entry(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "pat_id": row.get("PatId"),
        "doc_id": row.get("DocId"),
        "drug_id": row.get("DrugId"),
        "qty": row.get("Qty"),
        "refills": row.get("Refills"),
        "sig": row.get("SigText"),
        "sig_raw": row.get("_sig_raw", row.get("SigText")),
        "learned_applied": bool(row.get("_learned_applied")),
        "plan_id": row.get("PrimaryInsurancePlan"),
        "date_created": row.get("DateCreated"),
    }
