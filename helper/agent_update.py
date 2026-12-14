"""Agent part: self-update. Every ~10 min the agent asks the cloud for a newer flow.py and changed agent_*.py modules,
checks their sha256, puts the modules in place, test-starts the new flow.py (--selfcheck) and swaps it in. If the new
version does not stay up 3 minutes in 3 starts, update_guard puts every file back (flow.prev.py, *.prev.py)."""
from __future__ import annotations
import base64
import hashlib
import json
import logging
import logging.handlers
import os
import re
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple
import requests

from agent_cloud import CloudClient
from agent_base import AgentConfig, BASE_DIR


# ---------------------------------------------------------------------------
# Main agent
# ---------------------------------------------------------------------------

UPDATE_EVERY_SEC = 600
PENDING_UPDATE = BASE_DIR / "update_pending.json"


def _ver_tuple(v: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]*\.py$")     # a plain module file name (never a path, never *.new.py / *.prev.py)


def local_module_shas(folder: Path, skip: str = "flow.py") -> str:
    """'name:sha256,...' for the other .py files next to this one, so the cloud can send only what changed."""
    return ",".join(f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()}" for p in sorted(folder.glob("*.py"))
                    if MODULE_NAME.match(p.name) and p.name != skip)


def self_update(cfg: AgentConfig, cloud: "CloudClient", log: logging.Logger, version: str) -> bool:
    """Ask the cloud for a newer flow.py (and changed modules). Verify, test-start, swap in. True = restart needed.
    Modules are written before the self-check (the new flow.py imports them) and put back if anything fails."""
    me = BASE_DIR / "flow.py"                               # the agent's main file (this code lives in agent_update.py)
    mine = me.read_bytes()
    try:
        resp = cloud.session.get(cloud._sibling("agent-update"), timeout=60,
                                 params={"sha": hashlib.sha256(mine).hexdigest(), "version": version, "store_id": cfg.store_id,
                                         "mods": local_module_shas(BASE_DIR)})
    except requests.RequestException as exc:
        log.info("Update check skipped (cloud unreachable): %s", exc)
        return False
    if resp.status_code != 200:
        log.info("Update check: HTTP %s", resp.status_code)
        return False
    data = resp.json()
    if not data.get("update"):
        return False
    modules = []
    for m in data.get("modules") or []:
        name, raw = str(m.get("name") or ""), base64.b64decode(m.get("content_b64") or "")
        if not MODULE_NAME.match(name) or name == "flow.py" or hashlib.sha256(raw).hexdigest() != m.get("sha"):
            log.warning("Update rejected: damaged module %s", name)
            return False
        modules.append((name, raw))
    new = base64.b64decode(data["content_b64"]) if data.get("content_b64") else mine     # modules only: same flow.py
    if hashlib.sha256(new).hexdigest() != data.get("sha") or len(new) < 5_000 or b"AGENT_CODE_VERSION" not in new:
        log.warning("Update rejected: the download is damaged (checksum/size mismatch)")
        return False
    m = re.search(rb'AGENT_CODE_VERSION\s*=\s*"([\d.]+)"', new)
    new_ver = m.group(1).decode() if m else "0"
    if _ver_tuple(new_ver) < _ver_tuple(version):
        return False
    staged = BASE_DIR / "flow.new.py"
    staged.write_bytes(new)
    backed_up, created = [], []
    try:
        for name, raw in modules:                             # in place before the self-check: the new code imports them
            target = BASE_DIR / name
            if target.exists():
                (BASE_DIR / (name[:-3] + ".prev.py")).write_bytes(target.read_bytes())
                backed_up.append(name)
            else:
                created.append(name)
            target.write_bytes(raw)
            py_compile.compile(str(target), doraise=True)
        py_compile.compile(str(staged), doraise=True)
        chk = subprocess.run([sys.executable, str(staged), "--selfcheck"], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=120)
        if chk.returncode != 0:
            raise RuntimeError(f"self-check failed: {(chk.stdout + chk.stderr).strip()[-300:]}")
    except Exception as exc:  # noqa: BLE001
        log.error("Update to %s rejected, staying on %s: %s", new_ver, version, exc)
        staged.unlink(missing_ok=True)
        _restore_modules(backed_up, created)
        return False
    (BASE_DIR / "flow.prev.py").write_bytes(mine)
    PENDING_UPDATE.write_text(json.dumps({"from": version, "to": new_ver, "boots": 0, "modules": backed_up, "created": created}))
    os.replace(staged, me)
    log.info("Agent updated %s -> %s. Restarting in a moment.", version, new_ver)
    if sys.platform == "win32":
        try:                                                  # backup restart in case Task Scheduler does not restart a clean exit
            subprocess.Popen('cmd /c timeout /t 20 /nobreak >nul & schtasks /run /tn "PharmFlow Agent"', shell=True,
                             creationflags=0x00000008 | 0x00000200, close_fds=True)
        except Exception:  # noqa: BLE001
            pass
    return True


def _restore_modules(backed_up: List[str], created: List[str]) -> None:
    """Put the previous module files back (and remove modules an update added)."""
    for name in backed_up:
        prev = BASE_DIR / (name[:-3] + ".prev.py")
        if prev.exists():
            os.replace(prev, BASE_DIR / name)
    for name in created:
        (BASE_DIR / name).unlink(missing_ok=True)


def update_guard(log: logging.Logger) -> bool:
    """On start after an update: if the new code was started 3 times without ever running healthy for 3 minutes, go back. True = restart."""
    if not PENDING_UPDATE.exists():
        return False
    try:
        info = json.loads(PENDING_UPDATE.read_text())
    except Exception:  # noqa: BLE001
        PENDING_UPDATE.unlink(missing_ok=True)
        return False
    info["boots"] = int(info.get("boots", 0)) + 1
    if info["boots"] >= 3 and (BASE_DIR / "flow.prev.py").exists():
        os.replace(BASE_DIR / "flow.prev.py", BASE_DIR / "flow.py")
        _restore_modules(info.get("modules") or [], info.get("created") or [])
        PENDING_UPDATE.unlink(missing_ok=True)
        log.error("Version %s did not start cleanly: went back to %s", info.get("to"), info.get("from"))
        return True
    PENDING_UPDATE.write_text(json.dumps(info))
    return False
