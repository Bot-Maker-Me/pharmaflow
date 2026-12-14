"""Agent part: every call to the PharmFlow cloud (CloudClient). Header x-api-key = the agent key in config.ini.
Pushes are idempotent (safe to retry); failed ones are spooled by LocalStore and sent again."""
from __future__ import annotations
import datetime as dt
import logging
import logging.handlers
import socket
from typing import Any, Dict, List, Optional, Tuple
import requests

from agent_base import AgentConfig, CLOUD_TIMEOUT_SEC, OCR_TIMEOUT_SEC


# ---------------------------------------------------------------------------
# Cloud sync
# ---------------------------------------------------------------------------

class CloudClient:
    def __init__(self, cfg: AgentConfig, logger: logging.Logger):
        self.cfg = cfg
        self.log = logger
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "x-api-key": cfg.api_key,
                "User-Agent": f"PharmFlow-Agent/{cfg.agent_version}",
            }
        )
        if cfg.bypass_token:
            self.session.headers["x-vercel-protection-bypass"] = cfg.bypass_token

    def push(self, payload: Dict[str, Any]) -> Tuple[bool, str, bool]:
        """Returns (ok, error, permanent). permanent=True for 4xx (retry is pointless)."""
        try:
            resp = self.session.post(self.cfg.api_url, json=payload, timeout=CLOUD_TIMEOUT_SEC)
        except requests.RequestException as exc:
            return False, str(exc), False
        if 200 <= resp.status_code < 300:
            return True, "", False
        permanent = 400 <= resp.status_code < 500 and resp.status_code not in (401, 408, 429)
        return False, f"HTTP {resp.status_code}: {resp.text[:200]}", permanent


    def _sibling(self, name: str) -> str:
        base = self.cfg.api_url
        return base[: base.rfind("/")] + "/" + name if "/" in base.split("://", 1)[-1] else base

    def push_rx(self, payload: Dict[str, Any]) -> Tuple[bool, str, bool]:
        """POST to /api/agent-rx: cloud OCR reads the fax image and merges it with the SQL fields."""
        try:
            resp = self.session.post(self._sibling("agent-rx"), json=payload, timeout=OCR_TIMEOUT_SEC)
        except requests.RequestException as exc:
            return False, str(exc), False
        if 200 <= resp.status_code < 300:
            try:
                body = resp.json()
                self.last_body = body
                if body.get("ocr_error"):
                    self.log.warning("Cloud OCR note: %s", body["ocr_error"])
            except ValueError:
                pass
            return True, "", False
        return False, f"HTTP {resp.status_code}: {resp.text[:200]}", False

    def push_fax(self, payload: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        """POST to /api/agent-fax: the cloud reads one inbound fax and says whether it is a prescription."""
        try:
            resp = self.session.post(self._sibling("agent-fax"), json=payload, timeout=OCR_TIMEOUT_SEC)
        except requests.RequestException as exc:
            return False, str(exc), {}
        if not 200 <= resp.status_code < 300:
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}", {}
        try:
            body = resp.json()
        except ValueError:
            return False, "bad response", {}
        if not body.get("ok"):
            return False, str(body.get("ocr_error") or "cloud could not read the fax"), body
        return True, "", body

    def push_kroll_pending(self, ids: List[int], since_label: str) -> bool:
        """Tell the cloud which faxes are still pending in Kroll so Intake mirrors Kroll's Pending list."""
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={
                "type": "kroll_pending", "store_id": self.cfg.store_id, "ids": ids, "since_label": since_label},
                timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def stored_fax_ids(self, ids: List[int]) -> Optional[set]:
        """Which of these faxes the cloud really holds (None = could not ask)."""
        try:
            resp = self.session.get(self._sibling("agent-fax"), params={"have": ",".join(str(i) for i in ids[:200]), "store_id": self.cfg.store_id},
                                    timeout=CLOUD_TIMEOUT_SEC)
            if resp.status_code != 200:
                return None
            body = resp.json()
            self.last_need_pages = [int(x) for x in (body.get("need_pages") or [])]
            return {int(x) for x in (body.get("have") or [])}
        except (requests.RequestException, ValueError):
            return None

    last_need_pages: List[int] = []

    def push_fax_pages(self, mail_id: int, urls: List[str]) -> bool:
        """Store all pages of a fax the cloud already read (pictures only: no OCR, no AI cost)."""
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={
                "type": "fax_pages", "store_id": self.cfg.store_id, "mail_id": int(mail_id), "page_count": len(urls),
                "page_images": urls[1:]}, timeout=OCR_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def get_open_faxes(self) -> List[Dict[str, Any]]:
        """Pending prescription faxes with the Kroll patient and the DINs that would count as filled."""
        try:
            resp = self.session.get(self._sibling("agent-fax"), params={"open_faxes": 1, "store_id": self.cfg.store_id}, timeout=CLOUD_TIMEOUT_SEC)
            return list(resp.json().get("items") or []) if resp.status_code == 200 else []
        except (requests.RequestException, ValueError):
            return []

    def push_kroll_filled(self, ids: List[int]) -> bool:
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={"type": "kroll_filled", "store_id": self.cfg.store_id, "ids": ids},
                                     timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def get_pushed_faxes(self) -> List[Dict[str, Any]]:
        """Faxes staff pushed to Kroll that have not been compared with Kroll's final Rx yet."""
        try:
            resp = self.session.get(self._sibling("agent-fax"), params={"pending_learn": 1, "store_id": self.cfg.store_id},
                                    timeout=CLOUD_TIMEOUT_SEC)
            if resp.status_code != 200:
                self.log.warning("Could not list pushed faxes: HTTP %s", resp.status_code)
                return []
            return list(resp.json().get("items") or [])
        except (requests.RequestException, ValueError) as exc:
            self.log.warning("Could not list pushed faxes: %s", exc)
            return []

    def get_recent_fax_scripts(self, n: int) -> List[Dict[str, Any]]:
        try:
            resp = self.session.get(self._sibling("agent-fax"), params={"recent": int(n), "store_id": self.cfg.store_id},
                                    timeout=CLOUD_TIMEOUT_SEC)
            return list(resp.json().get("items") or []) if resp.status_code == 200 else []
        except (requests.RequestException, ValueError):
            return []

    def get_unresolved_faxes(self, n: int = 10) -> List[Dict[str, Any]]:
        try:
            resp = self.session.get(self._sibling("agent-fax"), params={"unresolved": int(n), "store_id": self.cfg.store_id},
                                    timeout=CLOUD_TIMEOUT_SEC)
            return list(resp.json().get("items") or []) if resp.status_code == 200 else []
        except (requests.RequestException, ValueError):
            return []

    def push_kroll_patient(self, mail_id: int, kp: Dict[str, Any]) -> bool:
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={
                "type": "kroll_patient", "store_id": self.cfg.store_id, "mail_id": int(mail_id), "kroll_patient": kp},
                timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def push_sig_style(self, style: Dict[str, Any]) -> bool:
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={"type": "sig_style", "store_id": self.cfg.store_id, "style": style},
                                     timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def din_lookup(self, name: str, strength: str = "") -> List[Dict[str, Any]]:
        """Health Canada DPD products (DIN, brand, strength, ingredient) for a drug name, through the cloud. Never raises."""
        try:
            resp = self.session.get(self._sibling("din-lookup"), params={"name": str(name)[:120], "strength": str(strength)[:40]},
                                    timeout=12)
            if resp.status_code != 200:
                return []
            return list(resp.json().get("candidates") or [])
        except (requests.RequestException, ValueError):
            return []

    def push_kroll_enrich(self, mail_id: int, enrich: Dict[str, Any]) -> bool:
        try:
            resp = self.session.post(self._sibling("agent-fax"), json={
                "type": "kroll_enrich", "store_id": self.cfg.store_id, "mail_id": int(mail_id), "kroll_enrich": enrich},
                timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False

    def push_fax_result(self, payload: Dict[str, Any]) -> bool:
        try:
            resp = self.session.post(self._sibling("agent-fax"), json=payload, timeout=CLOUD_TIMEOUT_SEC)
            return 200 <= resp.status_code < 300
        except requests.RequestException:
            return False


def build_payload(row: Dict[str, Any], cfg: AgentConfig) -> Dict[str, Any]:
    return {
        "schema_version": "1.1",
        "mode": cfg.mode,
        "store_id": cfg.store_id,
        "agent": {
            "version": cfg.agent_version,
            "hostname": socket.gethostname(),
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        },
        "pending_rx": {
            "pending_rx_id": row.get("PendingRxId"),
            "pat_id": row.get("PatId"),
            "doc_id": row.get("DocId"),
            "drug_id": row.get("DrugId"),
            "qty": row.get("Qty"),
            "refills": row.get("Refills"),
            "sig_text": row.get("SigText"),
            "date_created": row.get("DateCreated"),
        },
        "patient": {
            "first_name": row.get("PatientFirstName"),
            "last_name": row.get("PatientLastName"),
            "dob": row.get("PatientDOB"),
            "address": row.get("PatientAddress"),
            "primary_plan_id": row.get("PrimaryInsurancePlan"),
        },
        "doctor": {
            "first_name": row.get("DocFirstName"),
            "last_name": row.get("DocLastName"),
            "licence": row.get("DoctorLicence"),
        },
    }
