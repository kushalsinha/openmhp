"""Recipes, plan mode, background runs and data, events, pause/resume, elicitation,
safety card, registry, simulated twins. No hardware, no network.

    PYTHONPATH=. python tests/test_runs.py
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, ".")
os.environ["OPENMHP_HOME"] = tempfile.mkdtemp()
os.environ["OPENMHP_NO_SKILL_REFRESH"] = "1"     # never touch the skills installed on this machine

from openmhp.client import RemoteError                                      # noqa: E402
from openmhp.fleet import Fleet                                            # noqa: E402
from openmhp.mcp_bridge import Bridge, StdioLoop, TOOLS                    # noqa: E402

HOME = os.environ["OPENMHP_HOME"]


def fresh_bridge():
    from openmhp import client as C
    for target in list(C._inprocess):                 # fresh drivers: earlier bridges may still hold leases
        C.drop_inprocess(target)
    f = Fleet(os.path.join(HOME, "fleet.json"))
    b = Bridge(fleet=f)
    for name in ("thermocycler-01", "arm-01"):
        b.call_tool("mhp_lab", {"op": "add", "target": f"openmhp/devices/{name}"})
    return b


def test_recipes_plan_and_run():
    b = fresh_bridge()
    rs = b.call_tool("mhp_lab", {"op": "recipes", "query": "pcr plate transfer"})["recipes"]
    assert rs[0]["name"] == "pcr-with-plate-transfer" and "robot_arm" in rs[0]["needs"]
    # plan: nothing moves, gates evaluated, long steps flagged
    plan = b.call_tool("mhp_run", {"recipe": "pcr-with-plate-transfer", "params": {"cycles": 2}, "plan": True})["plan"]
    kinds = [s["kind"] for s in plan["steps"]]
    assert "invoke" in kinds and "write" in kinds and plan["refused"] == [] and "ok" in plan["verdict"]
    assert any(s.get("long_running") for s in plan["steps"])
    assert len(plan["asks_human"]) == 2                                      # both lid openings need a person
    assert b.lab["arm-01"].read("homed") is False                            # plan did not home the arm
    # plan catches a refusal before anything runs
    bad = b.call_tool("mhp_run", {"script": "lab['thermocycler-01'].write('target_temperature', 500)", "plan": True})["plan"]
    assert bad["refused"] and "refused at step 1" in bad["verdict"]
    # real run: a person confirms both lid openings
    b.client_caps, b.send_request = {"elicitation": {}}, lambda m, p: {"action": "accept", "content": {"confirm": True}}
    r = b.call_tool("mhp_run", {"recipe": "pcr-with-plate-transfer", "params": {"cycles": 2, "steps": [{"temp": 95, "hold_s": 0}, {"temp": 60, "hold_s": 0}]}, "name": "pcr test"})
    assert r["ok"] and "pcr done" in r["stdout"], r
    assert b.lab["arm-01"].read("homed") is True


def test_background_run_and_data():
    b = fresh_bridge()
    r = b.call_tool("mhp_run", {"recipe": "setpoint-sweep", "background": True,
                                "params": {"device": "thermocycler-01", "values": [30, 40], "settle_s": 0.3, "samples": 2, "restore": 22}})
    rid = r["run"]["id"]
    assert r["run"]["state"] == "running"
    for _ in range(200):
        runs = b.call_tool("mhp_data", {"op": "runs"})["runs"]
        mine = next(r for r in runs if r["id"] == rid)
        if mine["state"] != "running":
            break
        time.sleep(0.1)
    assert mine["state"] == "done", mine
    files = b.call_tool("mhp_data", {"op": "list", "run": "latest"})["files"]
    assert "sweep.csv" in files
    csv = b.call_tool("mhp_data", {"op": "read", "run": rid, "path": "sweep.csv"})["text"]
    assert csv.startswith("setpoint,measured_mean") and "40," in csv
    out = b.call_tool("mhp_data", {"op": "read", "run": "latest", "path": "stdout.txt"})["text"]
    assert "measured" in out
    for _ in range(100):                                       # the state flips to done before run/finish is logged
        log = b.call_tool("mhp_data", {"op": "log", "since": 0})["events"]
        if any(e["kind"] == "run/finish" and e["run"] == rid for e in log):
            break
        time.sleep(0.1)
    assert any(e["kind"] == "run/finish" and e["run"] == rid for e in log)
    try:
        b.call_tool("mhp_data", {"op": "read", "run": rid, "path": "../../fleet.json"}); assert False
    except PermissionError:
        pass


def test_scripts_that_outlive_their_call_are_reported():
    b = fresh_bridge()
    told = []
    b.runs.notify = lambda event, run: told.append((event, run.id, run.state))
    quick = b.call_tool("mhp_run", {"script": "x = 1", "name": "quick"})
    assert quick["run"]["state"] == "done" and told == []                       # finished within its call: nothing to tell
    bg = b.call_tool("mhp_run", {"script": "import time\ntime.sleep(0.5)", "name": "bg", "background": True})["run"]["id"]
    slow = b.call_tool("mhp_run", {"script": "import time\ntime.sleep(1.0)", "name": "slow", "timeout_s": 0.1})["run"]["id"]
    for _ in range(100):
        if sum(1 for e in told if e[0] == "ended") == 2:
            break
        time.sleep(0.05)
    for rid in (bg, slow):
        mine = [e for e in told if e[1] == rid]
        assert [e[0] for e in mine] == ["started", "ended"] and mine[1][2] == "done", told
    b.runs.notify = None


def test_pause_resume_and_events():
    b = fresh_bridge()
    job = b.call_tool("mhp_invoke", {"device": "thermocycler-01", "name": "run_protocol",
                                     "params": {"steps": [{"temp": 95, "hold_s": 0.2}, {"temp": 60, "hold_s": 0.2}], "cycles": 30}})
    time.sleep(0.3)
    p = b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"], "op": "pause"})
    assert p["paused"] is True
    time.sleep(0.4)                                                            # the step in flight reaches its checkpoint
    prog = b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"]})["progress"]
    time.sleep(0.6)
    assert b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"]})["progress"] == prog   # frozen while paused
    b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"], "op": "resume"})
    time.sleep(0.5)
    assert b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"]})["progress"] > prog
    c = b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"], "op": "cancel"})
    time.sleep(0.5)
    assert b.call_tool("mhp_job", {"device": "thermocycler-01", "id": job["id"]})["state"] == "cancelled"
    ev = b.call_tool("mhp_lab", {"op": "events", "since": 0})["events"]
    kinds = {e["kind"] for e in ev}
    assert "job/pause" in kinds and "job/cancel" in kinds and "device/jobs/finished" in kinds
    try:
        b.call_tool("mhp_write", {"device": "thermocycler-01", "name": "target_temperature", "value": 900}); assert False
    except RemoteError:
        pass
    assert any(e["kind"] == "refused" and e["code"] == -32010 for e in b.log.recent)


def test_elicitation_confirms_gated_action():
    """Drive the bridge through StdioLoop with a fake client that answers elicitation requests."""
    b = fresh_bridge()
    b.client_caps = {"elicitation": {}}
    answers, sent = {"accept": True}, []

    class FakeStdout:
        def write(self, s):
            msg = json.loads(s)
            sent.append(msg)
            if msg.get("method") == "elicitation/create":       # the "harness" asks the person, who says yes or no
                with loop._cv:
                    loop._pending[str(msg["id"])] = {"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "action": "accept" if answers["accept"] else "decline", "content": {"confirm": True}}}
                    loop._cv.notify_all()
        def flush(self): pass

    loop = StdioLoop(b, out=FakeStdout())
    j = b.call_tool("mhp_invoke", {"device": "thermocycler-01", "name": "open_lid", "wait": True})
    assert j["state"] == "done"
    assert any(m.get("method") == "elicitation/create" and "open_lid" in m["params"]["message"] for m in sent)
    answers["accept"] = False
    b.lab["thermocycler-01"].driver.lid_closed = True
    try:
        b.call_tool("mhp_invoke", {"device": "thermocycler-01", "name": "open_lid", "approved": True}); assert False
    except RemoteError as e:
        assert "declined" in e.message
    b.call_tool("mhp_estop", {"device": "thermocycler-01", "reason": "test"})
    assert any(m.get("method") == "notifications/message" and "E-STOP" in m["params"]["data"] for m in sent)
    try:                                                    # a reset is a person's call, asked through elicitation too
        b.call_tool("mhp_reset", {"device": "thermocycler-01"}); assert False
    except RemoteError as e:
        assert "declined" in e.message and "safety/reset" in e.message
    answers["accept"] = True
    assert b.call_tool("mhp_reset", {"device": "thermocycler-01"})["state"] == "idle"
    assert any(m.get("method") == "elicitation/create" and "clear its stop" in m["params"]["message"] for m in sent)


def test_safety_card_registry_and_sim_twin():
    b = fresh_bridge()
    card = b.call_tool("mhp_lab", {"op": "safety_card", "id": "thermocycler-01"})
    assert card["ok"] and "SAFETY CARD" in card["text"] and "refused" in card["text"]
    assert any(p["name"] == "open_lid" and "once a person confirms" in p["result"] for p in card["probes"])
    reg = b.call_tool("mhp_lab", {"op": "registry", "query": "ika hotplate serial"})["packages"]
    assert reg[0]["name"] == "ika-c-mag-hs7"
    # community package's simulated twin, added from the local checkout (github: would clone)
    added = b.call_tool("mhp_lab", {"op": "add", "target": "supported-devices/ika-c-mag-hs7", "sim": True})["added"]
    assert added["id"] == "ika-c-mag-hs7-01-sim" and "simulated" in added["tags"]
    dev = "ika-c-mag-hs7-01-sim"
    assert b.call_tool("mhp_read", {"device": dev, "names": ["plate_temperature"]})["values"]["plate_temperature"] > 0
    b.call_tool("mhp_write", {"device": dev, "name": "target_temperature", "value": 60})
    b.call_tool("mhp_invoke", {"device": dev, "name": "start_heating", "wait": True})
    time.sleep(0.3)
    assert b.call_tool("mhp_read", {"device": dev, "names": ["plate_temperature"]})["values"]["plate_temperature"] > 22
    try:
        b.call_tool("mhp_write", {"device": dev, "name": "target_temperature", "value": 400}); assert False
    except RemoteError as e:
        assert e.code == -32010
    c2 = b.call_tool("mhp_lab", {"op": "add", "target": "supported-devices/manual-benchtop-centrifuge", "sim": True})["added"]
    assert c2["class"] == "centrifuge"
    hits = b.call_tool("mhp_find", {"query": "spin tubes centrifuge"})
    assert hits[0]["id"] == "centrifuge-01-sim"
    card2 = b.call_tool("mhp_lab", {"op": "safety_card", "id": "centrifuge-01-sim"})
    assert "requires balanced" in card2["text"]
    assert len(TOOLS) == 12


def test_names_use_forward_slashes_on_every_os():
    """Resource and run file names are protocol data, not local paths: DEVICE.md, the validator and agents write
    them with '/'. Built with str(), Windows reported references\\protocols.md, so the validator and the safety
    card called files missing that were there."""
    from openmhp.package import load_package
    from openmhp.validate import validate_path
    pkg = "openmhp/devices/thermocycler-01"
    resources = load_package(pkg).resources
    assert "references/protocols.md" in resources and "scripts/pcr.py" in resources
    assert not [r for r in resources if "\\" in r]
    v = validate_path(pkg)
    assert v["ok"], v["errors"]
    b = fresh_bridge()
    res = b.call_tool("mhp_run", {"script": "import os\nos.makedirs(os.path.join(run_dir, 'plots'))\n"
                                            "open(os.path.join(run_dir, 'plots', 'trace.csv'), 'w').close()"})
    assert res["ok"] and res["files"] == ["plots/trace.csv"], res
    rid = res["run"]["id"]
    assert "plots/trace.csv" in b.call_tool("mhp_data", {"op": "list", "run": rid})["files"]
    assert b.call_tool("mhp_data", {"op": "read", "run": rid, "path": "plots/trace.csv"})["text"] == ""


def test_mcp_surface():
    b = fresh_bridge()
    init = b.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {"elicitation": {}}}})["result"]
    assert "logging" in init["capabilities"] and "plan=true" in init["instructions"] and b.can_elicit() is False  # no send_request yet
    prompts = [p["name"] for p in b.handle({"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})["result"]["prompts"]]
    assert prompts == ["setup-my-lab", "add-instrument", "run-experiment", "lab-status"]
    b.call_tool("mhp_run", {"script": "print('hello run')"})
    res = b.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "mhp://runs/latest/stdout.txt"}})["result"]
    assert "hello run" in res["contents"][0]["text"]
    log = b.handle({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "mhp://log/today"}})["result"]
    assert "run/finish" in log["contents"][0]["text"]


def test_update_notice_reaches_the_agent_once():
    """A newer release on PyPI is passed to the agent in the server instructions and once on a tool result,
    with the upgrade command for this install. Offline, current, pre-release or opted out: nothing is said."""
    from openmhp import __version__, update_check as U
    ci_off = os.environ.pop("OPENMHP_NO_UPDATE_CHECK", None)        # CI turns the check off; this test needs it on
    assert U.newer("99.0.0") and not U.newer(__version__) and not U.newer("99.0.0rc1") and not U.newer(None)
    assert U.parse("0.10.0") == (0, 10, 0) and U.parse("0.10.0.dev1") is None
    if U.cache_path().exists():
        U.cache_path().unlink()
    assert U.notice() is None                                          # nothing cached yet: nothing said

    def boom():
        raise OSError("offline")
    day = U.CHECK_EVERY_S
    assert U.refresh(fetch=boom, now=10 * day)["latest"] is None and U.notice() is None     # offline lab: quiet
    calls = []
    assert U.refresh(fetch=lambda: calls.append(1) or "99.0.0", now=10 * day + 60)["latest"] is None and not calls  # < 1 day
    assert U.refresh(fetch=lambda: "99.0.0", now=11 * day + 1)["latest"] == "99.0.0"
    assert U.refresh(fetch=boom, now=13 * day)["latest"] == "99.0.0"                       # a failed check keeps what it knew
    n = U.notice()
    assert "99.0.0" in n and __version__ in n and ("openmhp-cli@latest update" in n or "pip install -U" in n)

    b = fresh_bridge()
    init = b.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]
    assert "OpenMHP 99.0.0 is available" in init["instructions"]
    call = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "mhp_lab", "arguments": {"op": "status"}}}
    first = b.handle({**call, "id": 2})["result"]["content"]
    second = b.handle({**call, "id": 3})["result"]["content"]
    assert len(first) == 2 and "99.0.0" in first[1]["text"] and len(second) == 1   # once per session
    json.loads(first[0]["text"])                                                   # the tool's own answer is untouched

    # a lab PC: the command names the interpreter the node runs on, and reinstalling the service restarts it
    npx_py = U.home() / "venv" / ("Scripts" if os.name == "nt" else "bin") / "python"
    assert U.node_upgrade_command("/lab/my devices", True, python=str(npx_py)).startswith("npx -y openmhp-cli@latest node \"")
    other = U.node_upgrade_command("/lab/devices", True, python=os.path.join(tempfile.gettempdir(), "elsewhere", "bin", "python"))
    assert "elsewhere" in other and '-m pip install -U "openmhp[node]"' in other and other.endswith("--install-service")
    assert "start `" in U.node_upgrade_command("/lab/devices", False, python=os.path.join(tempfile.gettempdir(), "x", "python"))
    assert U.node_upgrade_command("<devices folder>", True).count("<devices folder>") == 1
    if os.name != "nt":            # a venv's python is a symlink to the interpreter it was made from: still the venv
        npx_py.parent.mkdir(parents=True, exist_ok=True)
        if not npx_py.exists():
            npx_py.symlink_to(sys.executable)
        assert U.node_upgrade_command("/lab/devices", True, python=str(npx_py)).startswith("npx -y openmhp-cli@latest node")
    # `npm install -g openmhp-cli` puts `mhp` on PATH: its hints use it, and say to update the npm package first
    (U.home() / "launcher").write_text("npm\n", encoding="utf-8")
    try:
        assert U.node_upgrade_command("/lab/devices", True, python=str(npx_py)) == \
            f"npm install -g openmhp-cli@latest && mhp node {Path('/lab/devices').resolve()} --install-service"   # Windows adds a drive
        assert U.launcher_kind() == "npm"
    finally:
        (U.home() / "launcher").unlink()
    assert U.launcher_kind() == "npx"

    os.environ["OPENMHP_NO_UPDATE_CHECK"] = "1"
    try:
        assert U.notice() is None and "99.0.0" not in fresh_bridge().handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]["instructions"]
    finally:
        del os.environ["OPENMHP_NO_UPDATE_CHECK"]
        U.cache_path().unlink()
        if ci_off is not None:
            os.environ["OPENMHP_NO_UPDATE_CHECK"] = ci_off


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok ", name)
