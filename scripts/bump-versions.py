#!/usr/bin/env python3
"""Raise the patch number of AGENT_CODE_VERSION / VERSION when an agent file (flow.py, agent_*.py) or a helper file
(workstation_helper.py, kroll_*.py) changed
and the number was not raised by hand. Run by the git pre-commit hook. The cloud only sends an update when the version is not older."""
import fnmatch
import re
import subprocess
import sys

# bundle -> (file holding the version, regex of the version line, file patterns that belong to the bundle)
BUNDLES = [
    ("helper/flow.py", r'^(AGENT_CODE_VERSION\s*=\s*")([\d.]+)(")', ["helper/flow.py", "helper/agent_*.py"]),
    ("helper/workstation_helper.py", r'^(VERSION\s*=\s*")([\d.]+)(")', ["helper/workstation_helper.py", "helper/kroll_*.py"]),
]


def git(*a):
    r = subprocess.run(["git", *a], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def main() -> int:
    changed = (git("diff", "--cached", "--name-only") or "").split()
    for vfile, rx, members in BUNDLES:
        if not any(fnmatch.fnmatch(c, m) for c in changed for m in members):
            continue
        head = git("show", f"HEAD:{vfile}")
        cur = open(vfile, encoding="utf-8").read()
        if head is None:
            continue
        mh, mc = re.search(rx, head, re.M), re.search(rx, cur, re.M)
        if not (mh and mc):
            continue
        if mc.group(2) != mh.group(2):
            continue                                   # already raised by hand
        parts = mc.group(2).split(".")
        parts[-1] = str(int(parts[-1]) + 1)
        new = ".".join(parts)
        cur = re.sub(rx, lambda m: m.group(1) + new + m.group(3), cur, count=1, flags=re.M)
        open(vfile, "w", encoding="utf-8", newline="").write(cur)
        subprocess.run(["git", "add", vfile])
        print(f"bump-versions: {vfile} {mh.group(2)} -> {new}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
