"""
flow.py - the PharmFlow agent on the pharmacy's Kroll SERVER (one per pharmacy, Windows task "PharmFlow Agent").

It only ever READS Kroll's SQL database (SELECT ... WITH (NOLOCK)) and talks to the PharmFlow cloud. It never types into
Kroll; that is workstation_helper.py on the staff PCs.

What it does, every few seconds
  1. Inbound faxes: reads Kroll's Inbound Docs, sends every page to the cloud (OCR), and for each prescription fax looks
     up the patient, the doctor and the drug in Kroll (enrich_fax) so the app can pre-fill the review screen.
  2. Pending Rx rows (older flow): PendingNewRx rows + their script image -> cloud.
  3. Hides faxes staff already processed in Kroll; heartbeat; learns sig style / staff corrections; updates itself.

This file is the main loop (PharmFlowAgent) and the command line. The rest is in parts, each with a map at its top:
  agent_base.py       paths, settings, logging (no patient data), config.ini (AgentConfig), jsonable
  agent_store.py      local SQLite state + offline spool (LocalStore); the automation rules (validate_row ...)
  agent_images.py     Kroll fax images -> JPEG pages (fax_page_urls: every page of a fax)
  agent_kroll.py      ALL Kroll SQL (KrollDB: patients, doctors, drugs, Rx history; Inbound Docs)
  agent_cloud.py      every call to the cloud API (CloudClient)
  agent_learning.py   staff corrections (Learner), the shadow report (go-live check), the pharmacy's sig style
  agent_match.py      fax patient -> Kroll patient; doctor + drug picks for a fax (enrich_fax, _enrich_drug)
  agent_update.py     self-update (flow.py + agent_*.py, checked and rolled back together)
AGENT_CODE_VERSION stays in THIS file: the cloud and the pre-commit hook read it here.

Rules: never write to Kroll; never log patient names/DOBs/addresses; cloud pushes are idempotent (safe to retry).
Tests: helper/tests (run by `pnpm test`, which every deploy runs first).
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import re
import secrets
import socket
import sys
import time
import traceback
from typing import Any, Dict, List, Optional
import pyodbc

from agent_base import AgentConfig, BASE_DIR, BATCH_SIZE, CLOUD_TIMEOUT_SEC, COMPARE_EVERY_SEC, COMPARE_GIVE_UP_DAYS, CONFIG_PATH, FAX_LEARN_EVERY_SEC, FAX_LEARN_GIVE_UP_HOURS, HEARTBEAT_EVERY_SEC, IDENT_RE, INBOUND_FAX_EVERY_SEC, INBOUND_FAX_MAX_TRIES, INBOUND_FAX_PER_CYCLE, LEARN_PATH, RECHECK_EVERY_SEC, setup_logging, SQLITE_PATH
from agent_store import core_complete, is_blank_stub, LocalStore, planned_entry, validate_row
from agent_images import fax_page_urls, find_image_source
from agent_kroll import fetch_inbound_faxes, fetch_kroll_pending_ids, KrollDB, load_mail_attachment_bytes
from agent_cloud import build_payload, CloudClient
from agent_learning import field_matches, learn_sig_style, Learner, read_sig_history, RECENT_DAYS, RECENT_MONTHS, shadow_report, W_NOW, W_YEAR
from agent_update import PENDING_UPDATE, self_update, UPDATE_EVERY_SEC, update_guard
from agent_match import enrich_fax, find_finished_rx, kroll_match, resolve_patient, split_regimen_report


AGENT_CODE_VERSION = "1.4.24"     # reported in heartbeats so the dashboard shows which code is running
class PharmFlowAgent:
    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self.log = setup_logging(cfg.agent_version)
        self.store = LocalStore(SQLITE_PATH, self.log)
        self.db = KrollDB(cfg, self.log)
        self.cloud = CloudClient(cfg, self.log)
        if cfg.cloud_enabled:
            self.db.dpd_lookup = self.cloud.din_lookup
        self.learner: Optional[Learner] = Learner(cfg, LEARN_PATH, self.log) if cfg.learn_enabled else None
        self._last_learn = -cfg.learn_sql_every
        self._last_heartbeat = 0.0
        self._last_compare = -COMPARE_EVERY_SEC
        self._last_recheck = -RECHECK_EVERY_SEC
        self._last_inbound = -INBOUND_FAX_EVERY_SEC
        self._fax_retry: Dict[int, float] = {}
        self._fax_giveups: Dict[int, int] = {}
        self._last_fax_learn = -FAX_LEARN_EVERY_SEC
        self._running = True
        self.log.info(
            "Config loaded | mode=%s | poll=%ss | db_user=%s | api=%s",
            cfg.mode, cfg.poll_interval, cfg.db_uid, cfg.api_url or "(none)",
        )

    def _process_row(self, row: Dict[str, Any]) -> None:
        raw_id = row.get("PendingRxId")
        if raw_id is None:
            return
        pending_id = int(raw_id)

        if self.store.is_processed(pending_id):
            return

        if self.learner:
            try:
                self.learner.apply(row)       # fixes the agent learned from staff earlier (never blocks the sync)
            except Exception as exc:
                self.log.warning("Learning apply skipped for PendingRxId=%s: %s", pending_id, exc)

        issues = validate_row(row, self.cfg.require_plan)
        self.store.record_decision(
            pending_id, "EXCEPTION" if issues else "AUTO", issues, planned_entry(row)
        )

        if self.cfg.mode == "SHADOW" and not self.cfg.cloud_enabled:
            # IDs only — no patient / doctor names in logs.
            self.log.info(
                "[SHADOW] PendingRxId=%s | would=%s | issues=%s",
                pending_id,
                "EXCEPTION" if issues else "AUTO",
                "; ".join(issues) or "-",
            )
            self.store.mark_processed(pending_id)
            return

        payload = build_payload(row, self.cfg)
        if row.get("_learned"):
            payload["learning"] = row["_learned"]
        payload["decision"] = {
            "action": "EXCEPTION" if issues else "AUTO",
            "issues": issues,
            "planned": planned_entry(row),
        }
        if self.cfg.cloud_enabled:
            drug = self.db.drug_by_id(row.get("DrugId"))
            if drug:
                payload["pending_rx"]["drug_din"] = drug["din"]
                payload["pending_rx"]["drug_name"] = drug["name"]

        if self.cfg.cloud_enabled and row.get("ScriptImageId"):
            with_img = self.db.attach_image(row)
            if with_img.get("page_image_data_url"):
                ocr_payload = dict(payload)
                ocr_payload["page_images"] = [with_img["page_image_data_url"]]
                ok, err, _ = self.cloud.push_rx(ocr_payload)
                if ok:
                    self.log.info("Synced PendingRxId=%s to cloud with fax OCR", pending_id)
                    try:
                        self._hint_din_from_kroll(pending_id)
                    except Exception as exc:  # a DIN hint must never stop the sync loop
                        self.log.warning("DIN hint skipped for PendingRxId=%s: %s", pending_id, exc)
                    self.store.mark_processed(pending_id)
                    return
                self.log.warning("Fax OCR upload failed for PendingRxId=%s (%s) - syncing SQL fields only",
                                 pending_id, err)

        ok, err, permanent = self.cloud.push(payload)
        if ok:
            self.log.info("Synced PendingRxId=%s to cloud", pending_id)
        else:
            self.log.error("Cloud push failed for PendingRxId=%s: %s", pending_id, err)
            if not permanent:
                self.store.spool_payload(pending_id, payload, err)
        self.store.mark_processed(pending_id)

    def _early_ocr(self, row: Dict[str, Any]) -> None:
        """A fax just arrived and staff have not filled the pending Rx in yet: read the fax image now and put it
        on the waiting list. When staff finish, the normal push updates the same entry (no duplicate) and the
        comparison / learning loop runs as usual. Never raises."""
        try:
            raw_id = row.get("PendingRxId")
            if raw_id is None or not self.cfg.cloud_enabled or not row.get("ScriptImageId"):
                return
            pid = int(raw_id)
            if self.store.has_early(pid) or self.store.is_processed(pid):
                return
            with_img = self.db.attach_image(row)
            if not with_img.get("page_image_data_url"):
                return
            payload = build_payload(row, self.cfg)          # no decision yet: staff have not entered it
            payload["page_images"] = [with_img["page_image_data_url"]]
            ok, err, _ = self.cloud.push_rx(payload)
            if ok:
                self.store.mark_early(pid)
                self.log.info("Fax for PendingRxId=%s read and placed on the waiting list (staff have not filled it in yet)", pid)
            else:
                self.log.warning("Early fax read failed for PendingRxId=%s (%s) - will retry", pid, err)
        except Exception as exc:
            self.log.warning("Early fax read skipped for PendingRxId=%s: %s", row.get("PendingRxId"), exc)

    def _poll_inbound_faxes(self) -> None:
        """Read faxes in Kroll's Inbound Docs (before staff make a pending Rx) and let the cloud OCR them.
        Read-only on Kroll. Every fax is tried at most INBOUND_FAX_MAX_TRIES times. Never raises."""
        if not (self.cfg.inbound_fax and self.cfg.cloud_enabled):
            return
        if time.monotonic() - self._last_inbound < INBOUND_FAX_EVERY_SEC:
            return
        self._last_inbound = time.monotonic()
        try:
            faxes = fetch_inbound_faxes(self.db.ensure(), 0, 50, self.cfg.inbound_fax_hours)
        except Exception as exc:
            self.log.warning("Could not list inbound faxes: %s", exc)
            return
        try:
            days = 60
            ids = fetch_kroll_pending_ids(self.db.ensure(), days)
            since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            if not self.cloud.push_kroll_pending(ids, since):
                self.log.warning("Could not tell the cloud which faxes are pending in Kroll")
            else:
                self.log.info("Kroll Pending list: %d fax(es)", len(ids))
        except Exception as exc:                                 # never block fax reading on this
            self.log.warning("Could not read Kroll's pending list: %s", str(exc)[:120])
        try:                                                     # staff already entered it in Kroll (fax left unread)? then it is done
            filled = []
            for item in self.cloud.get_open_faxes():
                since = dt.datetime.strptime(str(item["received"])[:10], "%Y-%m-%d")   # Kroll's fill date may carry no time of day
                if all(self.db.rx_filled_since(item["pat_id"], dins, since) for dins in item["meds"]):
                    filled.append(int(item["mail_id"]))
            if filled and self.cloud.push_kroll_filled(filled):
                self.log.info("%d fax(es) already entered in Kroll: removed from To do (Mail=%s)", len(filled), ",".join(map(str, filled[:10])))
        except Exception as exc:
            self.log.warning("Filled-in-Kroll check skipped: %s", str(exc)[:120])
        try:                                                     # who is the real Kroll patient on each new fax?
            for item in self.cloud.get_unresolved_faxes(10):
                script = ((item.get("ocr") or {}).get("scripts") or [{}])[0]
                kp = resolve_patient(self.db, script)
                self.cloud.push_kroll_enrich(int(item["mail_id"]), enrich_fax(self.db, script, kp))
                if self.cloud.push_kroll_patient(int(item["mail_id"]), kp):
                    self.log.info("Fax Mail=%s patient lookup by date of birth: %s (name fit %.2f, %d with that DOB)",
                                  item["mail_id"], kp["status"], kp["score"], kp["n_dob"])
        except Exception as exc:
            self.log.warning("Patient lookup by date of birth failed: %s", str(exc)[:120])
        # One fax can have several attachments (one row each): group them so every page goes up together, in order.
        groups: Dict[int, Dict[str, Any]] = {}
        for f in faxes:
            g = groups.setdefault(int(f["mail_id"]), {**f, "contents": []})
            g["contents"].append((int(f.get("attachment_id") or 0), f["content_id"]))
        faxes = list(groups.values())

        def load_pages(fx: Dict[str, Any]) -> List[str]:
            raws = [load_mail_attachment_bytes(self.db.ensure(), cid) for _, cid in sorted(fx["contents"], key=lambda t: t[0])]
            return fax_page_urls([r for r in raws if r])

        stored = self.cloud.stored_fax_ids([int(f["mail_id"]) for f in faxes]) if faxes else None
        # Faxes stored before all pages were sent: upload the missing pages (pictures only, no AI cost).
        sent_pages = getattr(self, "_pages_sent", set())
        self._pages_sent = sent_pages
        for mid in [m for m in (self.cloud.last_need_pages or []) if m in groups and m not in sent_pages][:3]:
            sent_pages.add(mid)
            try:
                urls = load_pages(groups[mid])
                if urls and self.cloud.push_fax_pages(mid, urls):
                    self.log.info("Fax Mail=%s: %d page(s) stored for the review screen", mid, len(urls))
            except Exception as exc:  # noqa: BLE001
                self.log.warning("Fax Mail=%s pages upload failed: %s", mid, str(exc)[:120])
        done = 0
        for fax in reversed(faxes):                              # oldest first
            if done >= INBOUND_FAX_PER_CYCLE:
                break
            mid = int(fax["mail_id"])
            if self.store.fax_done(mid):
                # A fax given up on (cloud could not read it) is not stored in the cloud: try it again every 15 minutes.
                if not (stored is not None and mid not in stored and time.monotonic() >= self._fax_retry.get(mid, 0)):
                    continue
            sender = str(fax["from"] or "")
            if any(n and n in sender for n in self.cfg.inbound_fax_ignore):
                self.store.fax_mark_done(mid)
                continue
            done += 1
            try:
                urls = load_pages(fax)
                if not urls:
                    self.log.warning("Inbound fax Mail=%s has no readable image; skipped", mid)
                    self.store.fax_mark_done(mid)
                    continue
                ok, err, body = self.cloud.push_fax({
                    "store_id": self.cfg.store_id, "mail_id": mid, "received": str(fax["received"]),
                    "from": sender[:80], "page_images": urls,
                    "agent": {"version": AGENT_CODE_VERSION, "hostname": socket.gethostname()},
                })
            except Exception as exc:
                ok, err, body = False, str(exc), {}
            if ok:
                self.store.fax_mark_done(mid)
                self.log.info("Inbound fax Mail=%s from %s read: %s%s", mid, sender[:30],
                              "PRESCRIPTION" if body.get("is_prescription") else "not a prescription",
                              f" ({body.get('summary')})" if body.get("summary") else "")
            else:
                tries = self.store.fax_bump(mid)
                self.log.warning("Inbound fax Mail=%s read failed (%s) - try %d of %d", mid, err, tries, INBOUND_FAX_MAX_TRIES)
                if tries >= INBOUND_FAX_MAX_TRIES:
                    self.store.fax_mark_done(mid)
                    self._fax_giveups[mid] = self._fax_giveups.get(mid, 0) + 1
                    # give up for now, look again in 15 minutes - but only 3 rounds, so a fax that keeps failing cannot burn credit
                    self._fax_retry[mid] = time.monotonic() + (900 if self._fax_giveups[mid] < 3 else 10 ** 9)

    def _learn_from_pushed_faxes(self) -> None:
        """After staff push a fax to Kroll they may still change the sig there. Find the finished Rx, compare, and let
        the cloud store the correction (a wording fix is applied to the next fax automatically, a dose / frequency
        change only becomes a hint). Read-only on Kroll. Never raises."""
        r = self.cfg.rx_schema
        if not (self.cfg.cloud_enabled and r.get("rx_table")):
            return
        if time.monotonic() - self._last_fax_learn < FAX_LEARN_EVERY_SEC:
            return
        self._last_fax_learn = time.monotonic()
        try:
            items = self.cloud.get_pushed_faxes()
            now = dt.datetime.now(dt.timezone.utc)
            for item in items:
                pushed = item.get("pushed") or {}
                raw_at = str(item.get("pushed_at") or "")
                try:
                    at = dt.datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
                except ValueError:
                    at = now
                # Kroll stores local server time: compare from the start of the day the fax was pushed
                since = at.astimezone().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
                found = find_finished_rx(self.db.ensure(), r, pushed, since, self.cfg.schema)
                if found is None and now - at < dt.timedelta(hours=FAX_LEARN_GIVE_UP_HOURS):
                    continue                                       # staff have not finished it in Kroll yet
                payload = {"type": "fax_result", "store_id": self.cfg.store_id, "mail_id": item.get("mail_id"),
                           "found": found is not None,
                           "final": ({"sig": found.get("rx_sig"), "qty": found.get("rx_qty"), "refills": found.get("rx_refills")}
                                     if found else None)}
                if self.cloud.push_fax_result(payload):
                    self.log.info("Pushed fax Mail=%s %s", item.get("mail_id"),
                                  "compared with Kroll's final Rx" if found else "closed (no matching Rx found)")
        except Exception as exc:
            self.log.warning("Learning from pushed faxes skipped: %s", exc)

    def _hint_din_from_kroll(self, pending_id: int) -> None:
        """Fax had no DIN? Look the drug up in Kroll's own drug table and tell the cloud what we found."""
        body = getattr(self.cloud, "last_body", None) or {}
        med = ((body.get("merged") or {}).get("medications") or [{}])[0]
        if med.get("din") or med.get("is_compound") or not med.get("drug_name"):
            return
        cands = self.db.search_drugs(med.get("drug_name", ""), med.get("strength", ""))
        if not cands:
            return
        top = cands[0]
        # Fill only when it is clear-cut: a single product, or one the pharmacy dispenses far more than the rest.
        clear = len(cands) == 1 or (top["uses"] >= 5 and top["uses"] >= 3 * max(1, cands[1]["uses"]))
        self.cloud.session.post(
            self.cloud._sibling("agent-rx"),
            json={"type": "din_hint", "store_id": self.cfg.store_id, "pending_rx_id": pending_id,
                  "din": top["din"] if clear else "", "source": "kroll_sql",
                  "candidates": [{"din": c["din"], "name": c["name"], "uses": c["uses"]} for c in cands]},
            timeout=CLOUD_TIMEOUT_SEC,
        )
        self.log.info("DIN hint sent for PendingRxId=%s (%d candidate(s), auto-fill=%s)", pending_id, len(cands), clear)

    def _flush_spool(self) -> None:
        if not self.cfg.cloud_enabled:
            return
        items = self.store.load_spool(limit=30)
        if not items:
            return

        self.log.info("Flushing %d spooled payload(s)…", len(items))
        for item in items:
            try:
                payload = json.loads(item["payload_json"])
            except json.JSONDecodeError:
                self.store.delete_spool_item(item["id"])
                continue

            ok, err, permanent = self.cloud.push(payload)
            if ok:
                self.store.delete_spool_item(item["id"])
                self.log.info("Spool item %s (PendingRxId=%s) uploaded", item["id"], item["pending_rx_id"])
                continue

            if err.startswith("HTTP 401"):
                # wrong/rotated agent key: the whole queue is fine, so keep it intact and wait for the key to be fixed
                self.log.warning("Cloud rejected the agent key (401) - keeping %d spooled payload(s); fix API_KEY / AGENT_API_KEY", len(items))
                break
            dead = self.store.bump_spool_attempt(item["id"], err, permanent)
            if dead:
                self.log.error("Spool item %s parked as dead-letter: %s", item["id"], err)
                continue          # a bad item must not block the ones behind it
            self.log.warning("Spool retry failed id=%s: %s", item["id"], err)
            break                 # network/server down — try again next cycle

    def _compare_with_staff(self) -> None:
        """SHADOW: look up what staff actually entered in Kroll and report the match to the cloud."""
        r = self.cfg.rx_schema
        if not r["rx_table"] or not (self.cfg.cloud_enabled or self.learner):
            return
        if time.monotonic() - self._last_compare < COMPARE_EVERY_SEC:
            return
        self._last_compare = time.monotonic()

        now = dt.datetime.now(dt.timezone.utc)
        skipped = 0
        for d in self.store.load_uncompared(limit=100):
            if self.cfg.cloud_enabled and self.store.has_spooled(d["pending_rx_id"]):
                continue                                 # the cloud does not have this Rx yet; compare after it uploads
            planned = json.loads(d["planned"])
            planned["pending_rx_id"] = d["pending_rx_id"]
            # Pending rows rarely carry a usable date, so only accept staff entries filled on or after
            # the day the agent first saw this pending Rx (local server time).
            seen = dt.datetime.fromisoformat(d["decided_at"])
            if seen.tzinfo is not None:
                seen = seen.astimezone()
            planned["date_created"] = seen.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
            actual = self.db.fetch_actual_rx(planned)
            if actual is None:
                return                                   # [RxSchema] incomplete
            age = now - dt.datetime.fromisoformat(d["decided_at"])
            if not actual and age < dt.timedelta(days=COMPARE_GIVE_UP_DAYS):
                continue                                 # staff have not entered it yet
            if actual and self.learner and not self.store.has_learned(d["pending_rx_id"]):
                self.store.mark_learned(d["pending_rx_id"])   # first, so a failed upload below can never count it twice
                try:
                    fixes = self.learner.learn_from_staff(planned, actual)
                    if fixes:
                        self.log.info("Learned %d staff correction(s) for PendingRxId=%s", fixes, d["pending_rx_id"])
                except Exception as exc:
                    self.log.warning("Learning from staff skipped for PendingRxId=%s: %s", d["pending_rx_id"], exc)
            if self.cfg.cloud_enabled:
                # the cloud keeps its own copy of the corrections (extraction_feedback / learned_mappings)
                result = {
                    "type": "shadow_result",
                    "store_id": self.cfg.store_id,
                    "pending_rx_id": d["pending_rx_id"],
                    "actual": actual or None,
                    "field_match": field_matches(planned, actual, r) if actual else None,
                }
                ok, err, permanent = self.cloud.push(result)
                if not ok:
                    if not permanent:                  # network / server trouble: try again next cycle
                        self.log.warning("Could not upload comparison for PendingRxId=%s: %s", d["pending_rx_id"], err)
                        return
                    skipped += 1                       # e.g. 404: the cloud has no waiting-list entry for this old Rx
            self.store.mark_compared(d["pending_rx_id"])
        if skipped:
            self.log.info("Skipped %d comparison(s) the cloud has no entry for (old prescriptions); learning from them was kept locally", skipped)

    def _learn_sig_style(self) -> None:
        """Every few hours: read the sigs of the newest finished prescriptions and send the cloud how this pharmacy writes them."""
        if not self.cfg.cloud_enabled or time.monotonic() - getattr(self, "_last_style", -1e9) < 4 * 3600:
            return
        self._last_style = time.monotonic() - 4 * 3600 + 600      # if anything below fails, try again in 10 minutes
        r = self.cfg.rx_schema
        if not (r.get("rx_table") and r.get("rx_sig") and (r.get("rx_id") or r.get("rx_created"))):
            self.log.warning("Sig style learning skipped: rx_schema has no table/sig column (%s)", {k: r.get(k) for k in ("rx_table", "rx_sig", "rx_id", "rx_created")})
            return
        cur = self.db.ensure().cursor()
        try:
            sigs = read_sig_history(cur, r)
        finally:
            cur.close()
        style = learn_sig_style(sigs)
        ok = style["samples"] >= 200 and self.cloud.push_sig_style(style)
        if ok:
            self._last_style = time.monotonic()
        self.log.info("Sig style: read %d sigs, %s; Kroll codes=%s time=%s forms=%s", style["samples"], "sent to the cloud" if ok else "NOT sent",
                      style["code"], style["time"], style["forms"])

    def _learn_background(self) -> None:
        """Mode 1: quietly absorb finished prescriptions from Kroll SQL (read-only)."""
        try:
            self._learn_sig_style()                  # own schedule (every 4 h), independent of the Rx history backlog below
        except Exception as exc:  # noqa: BLE001
            self.log.warning("Sig style learning failed: %s", exc)
        if not self.learner:
            return
        gap = 5 if self.learner._backlog else self.cfg.learn_sql_every
        if time.monotonic() - self._last_learn < gap:
            return
        self._last_learn = time.monotonic()
        try:
            self.learner.learn_from_sql(self.db)
            if self.cfg.cloud_enabled:
                self.learner.restore_from_cloud(self.cloud)
        except pyodbc.Error as exc:
            self.log.warning("SQL learning paused (database): %s", exc)
        except Exception as exc:
            self.log.warning("SQL learning skipped: %s", exc)

    def _heartbeat(self) -> None:
        if not self.cfg.cloud_enabled or time.monotonic() - self._last_heartbeat < HEARTBEAT_EVERY_SEC:
            return
        self._last_heartbeat = time.monotonic()
        ok, err, _ = self.cloud.push(
            {
                "type": "heartbeat",
                "mode": self.cfg.mode,
                "store_id": self.cfg.store_id,
                "incomplete": self.store.count_incomplete(),
                "agent": {
                    "version": AGENT_CODE_VERSION,
                    "hostname": socket.gethostname(),
                    "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
            }
        )
        if not ok:
            self.log.warning("Heartbeat failed: %s", err)

    def apply_start_mode(self) -> None:
        """First ever run in NEW_ONLY mode: skip everything already in the pending table."""
        if self.cfg.start_mode == "NEW_ONLY" and not self.store.has_watermark():
            top = self.db.max_pending_id()
            self.store.set_watermark(top)
            self.log.info("First run (START_MODE=NEW_ONLY): ignoring existing rows up to PendingRxId=%s", top)

    def _recheck_incomplete(self) -> None:
        if time.monotonic() - self._last_recheck < RECHECK_EVERY_SEC:
            return
        self._last_recheck = time.monotonic()
        items = self.store.load_incomplete(100)
        if not items:
            return
        rows = {int(r["PendingRxId"]): r for r in self.db.fetch_by_ids([i for i, _ in items])}
        now = dt.datetime.now(dt.timezone.utc)
        limit = dt.timedelta(hours=self.cfg.wait_hours)
        for pid, first_seen in items:
            row = rows.get(pid)
            if row is None:                                   # deleted in Kroll
                self.store.drop_incomplete(pid)
                self.log.info("PendingRxId=%s no longer exists in Kroll; dropped", pid)
            elif core_complete(row):
                self._process_row(row)
                self.store.drop_incomplete(pid)
            elif now - dt.datetime.fromisoformat(first_seen) <= limit and not self.store.has_early(pid):
                self._early_ocr(row)                              # first attempt failed (cloud / image): try again
            elif now - dt.datetime.fromisoformat(first_seen) > limit:
                if is_blank_stub(row):
                    self.store.mark_processed(pid)            # never filled in: ignore, do not report
                    self.log.info("Ignored empty placeholder PendingRxId=%s", pid)
                else:
                    self._process_row(row)                    # judged as it is -> EXCEPTION
                self.store.drop_incomplete(pid)

    def run_once(self) -> int:
        try:
            watermark = self.store.get_watermark()
            rows = self.db.fetch_pending(watermark)
            if rows:
                self.log.info("Polled %d new pending row(s)", len(rows))
            for row in rows:
                rid = row.get("PendingRxId")
                if rid is None or self.store.is_processed(int(rid)):
                    continue
                if self.cfg.wait_hours and not core_complete(row):
                    self.store.add_incomplete(int(rid))     # staff are still filling it in: re-read later
                    self._early_ocr(row)                    # ...but read the fax now and show it on the waiting list
                    continue
                self._process_row(row)
            if rows:
                top = max(int(r["PendingRxId"]) for r in rows if r.get("PendingRxId") is not None)
                self.store.set_watermark(max(top, watermark))
            self._recheck_incomplete()
            self._poll_inbound_faxes()
            self._learn_from_pushed_faxes()
            self._flush_spool()
            self._compare_with_staff()
            self._learn_background()
            self._heartbeat()
            return len(rows)
        except pyodbc.Error as exc:
            self.log.error("SQL error during poll: %s", exc)
            self.db.close()
        except Exception:
            self.log.error("Unexpected error in run_once:\n%s", traceback.format_exc())
        return 0

    def run(self) -> None:
        self.log.info("Entering poll loop (Ctrl+C to stop)")
        try:
            try:
                self.apply_start_mode()
            except Exception as exc:  # DB down at boot: the loop retries normally, baseline is retried next start
                self.log.error("Could not set the start baseline yet: %s", exc)
            if update_guard(self.log):
                raise SystemExit(3)
            t_start = time.monotonic()
            next_update = t_start + 60
            while self._running:
                if PENDING_UPDATE.exists() and time.monotonic() - t_start > 180:
                    PENDING_UPDATE.unlink(missing_ok=True)
                    (BASE_DIR / "flow.prev.py").unlink(missing_ok=True)
                    self.log.info("New agent version %s is running fine", AGENT_CODE_VERSION)
                if self.cfg.auto_update and self.cfg.cloud_enabled and time.monotonic() >= next_update:
                    next_update = time.monotonic() + UPDATE_EVERY_SEC
                    try:
                        if self_update(self.cfg, self.cloud, self.log, AGENT_CODE_VERSION):
                            raise SystemExit(3)
                    except SystemExit:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        self.log.warning("Self-update failed: %s", exc)
                started = time.monotonic()
                fetched = self.run_once()
                if fetched >= BATCH_SIZE:
                    continue  # backlog — drain it without sleeping
                elapsed = time.monotonic() - started
                time.sleep(max(0.5, self.cfg.poll_interval - elapsed))
        except KeyboardInterrupt:
            self.log.info("Shutdown requested")
        finally:
            self.db.close()
            self.log.info("Agent stopped")

# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="PharmFlow Kroll poller")
    parser.add_argument("--discover", action="store_true", help="list DB tables/columns and exit")
    parser.add_argument("--skip-backlog", action="store_true",
                        help="ignore every row already in the pending table; process only new ones")
    parser.add_argument("--profile", metavar="TABLE", help="print per-column fill counts (no values) and exit")
    parser.add_argument("--shadow-report", action="store_true",
                        help="compare shadow decisions with what staff entered; prints go-live verdict")
    parser.add_argument("--schema-report", action="store_true",
                        help="write schema_report.txt (columns of your Kroll tables, no data) and exit")
    parser.add_argument("--find-images", action="store_true",
                        help="find which table holds the fax images for recent pending Rx and exit")
    parser.add_argument("--gen-key", action="store_true",
                        help="print a new random agent API key (put it in config.ini [Cloud] API_KEY and Vercel AGENT_API_KEY)")
    parser.add_argument("--requeue-dead", type=int, metavar="FROM_ID",
                        help="retry payloads that were parked after failed uploads (PendingRxId >= FROM_ID), then exit")
    parser.add_argument("--learning-report", action="store_true",
                        help="show what the agent has learned so far (no patient data) and exit")
    parser.add_argument("--inbound-test", type=int, nargs="?", const=10, metavar="N",
                        help="list the newest N inbound faxes (Kroll Inbound Docs) and check their images load, then exit")
    parser.add_argument("--match-test", type=int, nargs="?", const=10, metavar="N",
                        help="check the newest N prescription faxes against Kroll (patient, drug history, doctor) and "
                             "print yes/no results only (no names), then exit")
    parser.add_argument("--pending-test", action="store_true",
                        help="count inbound faxes by processed/pending markers (no patient data) and exit")
    parser.add_argument("--selfcheck", action="store_true", help="load the code and config, print OK and exit (used to test a downloaded update)")
    parser.add_argument("--sig-test", action="store_true",
                        help="read every finished Rx sig (counted in SQL), print how many were read, the most common sig patterns (digits as #) and the learned style, then exit (no patient data)")
    parser.add_argument("--drug-test", nargs="+", metavar="TEXT",
                        help="show how Kroll's drug table names a drug, e.g. --drug-test candesartan 4 mg (drug names only)")
    parser.add_argument("--split-test", metavar="DRUG",
                        help="how the pharmacy fills a dose that has no single product (e.g. pregabalin 375 mg = 300 + 75): strengths dispensed, "
                             "same-day multi-strength fills and their sigs, last 24 months (counts and sig patterns only, no patient data)")
    parser.add_argument("--test", action="store_true", help="connect, poll once, print counts, exit")
    args = parser.parse_args(argv)

    if args.gen_key:
        print(secrets.token_urlsafe(32))
        return 0

    try:
        cfg = AgentConfig(CONFIG_PATH)
    except Exception as exc:
        print(f"FATAL config error: {exc}", file=sys.stderr)
        return 1

    if args.selfcheck:
        print(f"SELFCHECK OK version={AGENT_CODE_VERSION}")
        return 0

    if args.sig_test:
        logger = setup_logging(cfg.agent_version)
        db = KrollDB(cfg, logger)
        r = cfg.rx_schema
        print("rx schema:", {k: r.get(k) for k in ("rx_table", "rx_id", "rx_sig", "rx_drug_id", "rx_created")})
        cur = db.ensure().cursor()
        order = r.get("rx_id") or r["rx_created"]
        sigs = read_sig_history(cur, r)
        st = learn_sig_style(sigs)
        print(f"most used exact sigs learned: {len(st['common'])}")
        print(f"distinct sigs read: {len(sigs)}  weighted total: {st['samples']}  (needs >= 200 to be sent; last {RECENT_MONTHS} months count {1 + W_YEAR}x, last {RECENT_DAYS} days {1 + W_YEAR + W_NOW}x)")
        print(f"Kroll codes (T3T): {st['code']}  time format: {st['time']}  take-first: {st['take']}  upper: {st['upper']}")
        print("learned spellings:", st["forms"])
        print("most common sig patterns (digits shown as #):")
        for t in st["top"][:25]:
            print(f"  {t['n']:6d}  {t['p']}")
        print(f"typed in the last {RECENT_DAYS} days (digits shown as #):")
        for t in st["recent"][:30]:
            print(f"  {t['n']:6d}  {t['p']}")
        try:
            n = db.ensure().cursor()
            ds = db._resolve_drug_schema() or {}
            if ds and r.get("rx_drug_id"):
                n.execute(f"SELECT TOP 3 CAST([{r['rx_sig']}] AS varchar(300)), COUNT(*) FROM {r['rx_table']} WITH (NOLOCK) WHERE [{r['rx_drug_id']}] IN "
                          f"(SELECT TOP 1 [{r['rx_drug_id']}] FROM {r['rx_table']} WITH (NOLOCK) ORDER BY [{order}] DESC) GROUP BY CAST([{r['rx_sig']}] AS varchar(300)) ORDER BY COUNT(*) DESC")
                print("per-drug sig lookup works:", [tuple(x) for x in n.fetchall()])
        except Exception as exc:  # noqa: BLE001
            print("per-drug sig lookup FAILED:", exc)
        return 0

    if args.split_test:
        logger = setup_logging(cfg.agent_version)
        db = KrollDB(cfg, logger)
        split_regimen_report(db, args.split_test)
        return 0

    if args.drug_test:
        logger = setup_logging(cfg.agent_version)
        db = KrollDB(cfg, logger)
        text = " ".join(args.drug_test)
        ds = db._resolve_drug_schema() or {}
        print("drug schema:", ds)
        found = db.search_drugs(text)
        print(f"search_drugs({text!r}) -> {len(found)} product(s)")
        for f in found[:8]:
            print("  ", f)
        word = max((w for w in re.split(r"[^a-z]+", text.lower()) if w not in KrollDB._NOISE), key=len, default="")
        if ds and word:
            cur = db.ensure().cursor()
            cur.execute(f"SELECT TOP 10 [{ds['drug_id']}], [{ds['drug_din']}], [{ds['drug_name']}] FROM {ds['drug_table']} "
                        f"WITH (NOLOCK) WHERE [{ds['drug_name']}] LIKE ?", (f"%{word}%",))
            print(f"raw rows containing {word!r}:")
            for row in cur.fetchall():
                print("  ", " | ".join(str(v) for v in row))
            # Which column of the drug table holds the generic name? Columns and sample drug names only (no patient data).
            tbl = ds["drug_table"].split(".")[-1]
            cur.execute("SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = ?", (tbl,))
            cols = cur.fetchall()
            print(f"columns of {tbl}:", ", ".join(f"{c[0]}:{c[1]}" for c in cols))
            for c in cols:
                if c[1] in ("varchar", "nvarchar", "char") and IDENT_RE.match(c[0]):
                    try:
                        cur.execute(f"SELECT COUNT(*) FROM {ds['drug_table']} WITH (NOLOCK) WHERE [{c[0]}] LIKE ?", (f"%{word[:6]}%",))
                        print(f"  column {c[0]}: {cur.fetchone()[0]} row(s) containing {word[:6]!r}")
                    except Exception as exc:  # noqa: BLE001
                        print(f"  column {c[0]}: error {str(exc)[:60]}")
            cur.execute(f"SELECT COUNT(*) FROM {ds['drug_table']} WITH (NOLOCK)")
            print("rows in drug table:", cur.fetchone()[0])
            cur.execute(f"SELECT TOP 12 [{ds['drug_id']}], [{ds['drug_din']}], [{ds['drug_name']}] FROM {ds['drug_table']} WITH (NOLOCK) "
                        f"WHERE [{ds['drug_name']}] LIKE ? ORDER BY [{ds['drug_id']}] DESC", (f"{word[:1].upper()}%",))
            print(f"sample drug names starting with {word[:1].upper()!r}:")
            for row in cur.fetchall():
                print("  ", " | ".join(str(v) for v in row))
        return 0

    if args.pending_test:
        logger = setup_logging(cfg.agent_version)
        cur = KrollDB(cfg, logger).ensure().cursor()
        cur.execute(
            "SELECT CASE WHEN a.ScriptImageId IS NULL THEN 'no' ELSE 'yes' END AS script_image, "
            "CASE WHEN m.SenderDateDeleted IS NULL THEN 'no' ELSE 'yes' END AS deleted, "
            "CASE WHEN m.PatId IS NULL THEN 'no' ELSE 'yes' END AS patient_linked, "
            "CASE WHEN m.RxNum IS NULL THEN 'no' ELSE 'yes' END AS rx_linked, "
            "CASE WHEN m.DateCreated >= DATEADD(day,-7,GETDATE()) THEN 'last 7 days' ELSE 'older' END AS age, "
            "COUNT(*) AS n FROM dbo.Mail m WITH (NOLOCK) JOIN dbo.MailAttachment a WITH (NOLOCK) ON a.MailId = m.Id "
            "WHERE m.MessageType = 19 AND m.MessageId LIKE 'SRFax.%' "
            "GROUP BY CASE WHEN a.ScriptImageId IS NULL THEN 'no' ELSE 'yes' END, "
            "CASE WHEN m.SenderDateDeleted IS NULL THEN 'no' ELSE 'yes' END, "
            "CASE WHEN m.PatId IS NULL THEN 'no' ELSE 'yes' END, CASE WHEN m.RxNum IS NULL THEN 'no' ELSE 'yes' END, "
            "CASE WHEN m.DateCreated >= DATEADD(day,-7,GETDATE()) THEN 'last 7 days' ELSE 'older' END "
            "ORDER BY 6 DESC")
        print("script_image | deleted | patient_linked | rx_linked | age | count")
        for row in cur.fetchall():
            print(" | ".join(str(v) for v in row))
        print("\n-- last 7 days, by recipient markers (folder / read / deleted / flagged) --")
        try:
            cur.execute(
                "SELECT r.FolderId, CASE WHEN r.DateRead IS NULL THEN 'unread' ELSE 'read' END, "
                "CASE WHEN r.DateDeleted IS NULL THEN 'not deleted' ELSE 'deleted' END, r.Flagged, COUNT(*) "
                "FROM dbo.Mail m WITH (NOLOCK) JOIN dbo.MailRecipient r WITH (NOLOCK) ON r.MailId = m.Id "
                "WHERE m.MessageType = 19 AND m.MessageId LIKE 'SRFax.%' AND m.DateCreated >= DATEADD(day,-7,GETDATE()) "
                "GROUP BY r.FolderId, CASE WHEN r.DateRead IS NULL THEN 'unread' ELSE 'read' END, "
                "CASE WHEN r.DateDeleted IS NULL THEN 'not deleted' ELSE 'deleted' END, r.Flagged ORDER BY 5 DESC")
            print("folder | read | deleted | flagged | count")
            for row in cur.fetchall():
                print(" | ".join(str(v) for v in row))
        except Exception as exc:  # noqa: BLE001
            print("recipient query failed:", str(exc)[:150])
        print("\nCompare with Kroll: Inbound Docs badge / the 'Pending' list count shown right now.")
        return 0

    if args.match_test:
        logger = setup_logging(cfg.agent_version)
        db = KrollDB(cfg, logger)
        items = CloudClient(cfg, logger).get_recent_fax_scripts(args.match_test)
        print(f"{len(items)} recent prescription fax(es) from the cloud\n")
        tally = {"patient_one": 0, "drug_in_history": 0, "doctor_found": 0}
        for i, item in enumerate(items, 1):
            script = ((item.get("ocr") or {}).get("scripts") or [{}])[0]
            try:
                m = kroll_match(db, script)
            except Exception as exc:  # noqa: BLE001
                print(f"{i:>2}. FAILED: {str(exc)[:120]}")
                continue
            tally["patient_one"] += m["patient"] == "one"
            tally["drug_in_history"] += bool(m["drug_in_history"])
            tally["doctor_found"] += m["doctor"] == "found"
            print(f"{i:>2}. patient={m['patient']:<7} dob_match={'yes' if m['dob_ok'] else 'no ':<3} "
                  f"drug_products_in_kroll={m['drug_candidates']:<3} drug_in_patient_history={'yes' if m['drug_in_history'] else 'no ':<3} "
                  f"doctor={m['doctor']:<5} doctor_name_matches={m['doctor_name_ok']}")
        print(f"\nSummary of {len(items)}: patient found exactly once {tally['patient_one']}, "
              f"drug already in history {tally['drug_in_history']}, doctor found by licence {tally['doctor_found']}")
        return 0

    if args.inbound_test:
        logger = setup_logging(cfg.agent_version)
        conn = KrollDB(cfg, logger).ensure()
        for f in fetch_inbound_faxes(conn, 0, args.inbound_test):
            raw = load_mail_attachment_bytes(conn, f["content_id"])
            kind = "no image"
            if raw:
                kind = ("TIFF" if raw[:4] in (b"II*\x00", b"MM\x00*") else "PDF" if raw[:4] == b"%PDF"
                        else "PNG" if raw[:4] == b"\x89PNG" else "JPEG" if raw[:3] == b"\xff\xd8\xff" else raw[:4].hex())
                kind += f" {len(raw):,} bytes"
            print(f"Mail {f['mail_id']} | {f['received']} | {f['from'][:40]} | {kind}")
        return 0

    if args.profile:
        logger = setup_logging(cfg.agent_version)
        KrollDB(cfg, logger).profile_table(args.profile)
        return 0

    if args.skip_backlog:
        logger = setup_logging(cfg.agent_version)
        top = KrollDB(cfg, logger).max_pending_id()
        LocalStore(SQLITE_PATH, logger).set_watermark(top)
        print(f"Done: rows up to PendingRxId={top} will be ignored. Restart the agent (and press "
              "'Start shadow week' on the Live dashboard).")
        return 0

    if args.requeue_dead is not None:
        logger = setup_logging(cfg.agent_version)
        revived, reset = LocalStore(SQLITE_PATH, logger).requeue_dead(args.requeue_dead)
        print(f"Re-queued {revived} parked payload(s); {reset} staff comparison(s) will run again once they upload. "
              "The running agent picks them up within a minute; no restart needed.")
        return 0

    if args.learning_report:
        print(Learner(cfg, LEARN_PATH, setup_logging(cfg.agent_version)).report())
        return 0

    if args.shadow_report:
        return shadow_report(cfg, BASE_DIR / "shadow_report.txt")

    if args.schema_report:
        logger = setup_logging(cfg.agent_version)
        KrollDB(cfg, logger).schema_report(BASE_DIR / "schema_report.txt")
        return 0

    if args.discover:
        logger = setup_logging(cfg.agent_version)
        KrollDB(cfg, logger).discover()
        return 0

    if args.find_images:
        logger = setup_logging(cfg.agent_version)
        db = KrollDB(cfg, logger)
        sc = cfg.schema
        col = sc.get("pending_script_image_id") or "ScriptImageId"
        conn = db.ensure()
        cur = conn.cursor()
        try:
            cur.execute(f"SELECT TOP 5 [{col}] FROM {sc['pending_table']} WITH (NOLOCK) "
                        f"WHERE [{col}] IS NOT NULL ORDER BY [{sc['pending_id']}] DESC")
            ids = [r[0] for r in cur.fetchall()]
        except Exception as exc:
            print(f"Could not read {col} from {sc['pending_table']}: {exc}")
            print("That column may not exist. Run find_kroll_tables.sql (in this folder) and look for the fax image link.")
            return 1
        finally:
            cur.close()
        if not ids:
            print(f"No pending prescriptions have a {col} yet. Receive a fax in Kroll first, then run this again.")
            return 1
        print(f"Testing recent {col} values: {ids}")
        find_image_source(conn, ids)
        return 0

    agent = PharmFlowAgent(cfg)

    if args.test:
        try:
            rows = agent.db.fetch_pending(0)
        except Exception as exc:
            print(f"TEST FAILED: {exc}", file=sys.stderr)
            return 2
        print(f"TEST OK: connected, query ran, {len(rows)} pending row(s) visible (batch cap {BATCH_SIZE}).")
        return 0

    agent.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
