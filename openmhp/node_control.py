"""`mhp node start | stop | restart | status`, and the proof that a started node serves.

Starting a process proves nothing about the instruments: it can exit at once, skip a package, or fail to reach the
gateway. After every start the node is asked, on its own ports, which instruments it serves, and its gateway link is
read. Before every stop it is asked whether an instrument is working, because ending the node ends its jobs.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

VERBS = ("start", "stop", "restart", "status")


def say_err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _get(port: int, body: dict | None = None, timeout: float = 2.0) -> dict | None:
    url = f"http://127.0.0.1:{port}" + ("/rpc" if body else "/mhp.json")
    from .transport import device_token
    tok = device_token()
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {tok}"} if tok else {})})
    try:
        # no proxy: a company proxy must not be asked for this PC's own ports
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
            ans = json.loads(r.read())
            return ans if isinstance(ans, dict) else None
    except (OSError, ValueError):
        return None


def folders_in(root: Path) -> list[Path]:
    return sorted(p.parent for p in Path(root).glob("*/DEVICE.md"))


def where(root: Path | None = None, base: int | None = None) -> tuple[Path, int]:
    """The folder and first port the node uses: what it was installed with, unless told otherwise."""
    from . import service as S
    from .node_add import default_dir
    rec = S.installed_record() or {}
    return Path(root or rec.get("folder") or default_dir()).expanduser(), int(base or rec.get("http") or 18900)


def busy(root: Path, base: int) -> list[str]:
    """What ending the running node would cut short or clear, one line per instrument. A node that does not say
    counts: an instrument is not stopped on a guess. Ports, not folders, because a package may just have been added."""
    out = []
    for port in range(base, base + len(folders_in(root)) + 1):
        plate = _get(port)
        did = ((plate or {}).get("device") or {}).get("id")
        if not did:
            continue
        ans = (_get(port, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}) or {}).get("result")
        if not ans:
            out.append(f"{did} does not say whether it is working")
        elif ans.get("active_jobs") or ans.get("state") == "busy":
            out.append(f"{did} is running a job")
        elif ans.get("state") in ("estop", "fault"):
            out.append(f"{did} is in {ans['state']}, which a restart would clear without anyone checking it")
        elif ans.get("lease"):
            out.append(f"{did} is in use by {ans['lease']}")
    return out


def served(root: Path, base: int) -> dict[str, str | None]:
    """Package folder -> the device id answering on its port, None when nothing does."""
    return {f.name: ((_get(base + i) or {}).get("device") or {}).get("id") for i, f in enumerate(folders_in(root))}


def link_reset() -> None:
    """Forget the last node's gateway link, so a 'connected' read after a start is this start's."""
    from . import relay as R
    if R.load_node_config():
        R.save_link("starting")


def verify(root: Path, base: int, say=say_err, timeout_s: float = 30.0, sleep=time.sleep) -> bool:
    """Wait until every set-up instrument answers and, on a paired PC, the gateway has accepted this node."""
    from . import relay as R
    from . import service as S
    from .node_add import _frontmatter, short
    from .node_setup import preflight_problems
    if S.manager_off():                                      # nothing was started
        return True
    folders = folders_in(root)
    not_ready = {f.name for f in folders if preflight_problems([f], "127.0.0.1", base, check_ports=False)}
    want = {f.name: _frontmatter(f, "id") for f in folders if f.name not in not_ready}
    cfg = R.load_node_config()
    end = time.monotonic() + timeout_s
    while True:
        have = served(root, base)
        down = [n for n, did in want.items() if have.get(n) != did]
        link = (R.load_link() or {}) if cfg else {}
        linked = not cfg or link.get("state") == "connected"
        rejected = link.get("state") in ("unpaired", "certificate_changed")
        if (not down and (linked or rejected)) or time.monotonic() >= end:
            break
        sleep(0.5)
    for n, did in want.items():
        say(f"  {did}: " + ("serving" if n not in down else "NOT serving"))
    if down:
        say(f"  why:  see {short(R.HOME / 'node.log')}" if sys.platform != "linux" else
            "  why:  journalctl --user -u openmhp-node -n 30")
    if cfg:
        say(f"  gateway {cfg.get('gateway')}: " + (f"connected as '{cfg.get('name')}'; agents can use these instruments now"
            if linked else f"NOT connected ({link.get('detail') or 'no answer yet'}). It keeps trying; check with  mhp node status"))
    return bool(want) and not down and linked


def _stop_processes() -> list[str]:
    from . import service as S
    return [f"stopped pid {pid}" if S.stop_process(pid) else f"could not stop pid {pid}" for pid, _ in S._servers(S.LABEL)]


def may_stop(root: Path, base: int, force: bool, say=say_err) -> bool:
    from . import service as S
    if force or S.manager_off():
        return True
    reasons = list(dict.fromkeys(busy(root, base) + busy(*where())))     # where it was asked for, and where it runs
    for r in reasons:
        say(f"  {r}")
    if reasons:
        say("the running node was left alone. Try again when the instrument is free and checked, or add --force.")
    return not reasons


def stop(root: Path, base: int, force: bool = False, say=say_err) -> int:
    from . import service as S
    if not may_stop(root, base, force, say):
        return 1
    installed = S.status().get("installed")
    r = S.stop() if installed else {"ok": True, "steps": []}
    steps = r["steps"] + ([] if S.manager_off() else _stop_processes())      # a copy in a window, or a stray one
    from . import relay as R
    if R.load_node_config():
        R.save_link("stopped")
    if not r["ok"] or any(s.startswith("could not") for s in steps):
        say("could not stop the node: " + (r.get("error") or "; ".join(steps)))
        return 1
    say("the node is stopped." + (" It starts again at the next login." if installed else "") + "  Start it now:  mhp node start")
    return 0


def start(root: Path, base: int, say=say_err, force: bool = False) -> int:
    """(Re)start the background service on this folder, installing it first if need be, and prove it serves."""
    from . import service as S
    from .node_add import short
    from .node_setup import preflight_problems
    folders = folders_in(root)
    if not folders:
        say(f"no instruments in {short(root)}. Add one with:  mhp node add <package>")
        return 1
    problems = preflight_problems(folders, "127.0.0.1", base, check_ports=False)
    for p in problems:
        say(f"  - {p}")
    if len(problems) == len(folders):
        return 1
    if not may_stop(root, base, force, say):
        return 1
    installed = S.status().get("installed")
    if not S.manager_off():
        if installed:
            S.stop()                                         # first, or launchd and systemd start it again when it is killed
        _stop_processes()
    link_reset()
    r = S.restart(root, base) if installed else S.install(root, base)
    if not r.get("ok"):
        say(f"could not start the node: {r.get('error') or '; '.join(r.get('steps', []))}")
        return 1
    say("the node runs in the background, now and after every login.")
    return 0 if verify(root, base, say) else 1


def main(verb: str, args: list[str], *, base: int | None = None, force: bool = False, say=say_err) -> int:
    root, base = where(Path(args[0]) if args else None, base)
    if verb == "stop":
        return stop(root, base, force, say)
    if verb == "start":
        from . import service as S
        have = served(root, base)
        if S.status().get("installed") and have and all(have.values()):
            say("the node is already running.")
            return 0 if verify(root, base, say, timeout_s=5) else 1
    return start(root, base, say, force)
