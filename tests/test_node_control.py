"""A node is live as soon as it is added or paired; `mhp node start | stop | restart`; what is wrong with a USB
connection. No hardware and no real background service: the service is a stand-in, the nodes are real processes.

    PYTHONPATH=. python tests/test_node_control.py
"""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ["OPENMHP_HOME"] = tempfile.mkdtemp(prefix="openmhp-node-control-")
os.environ["OPENMHP_NO_UPDATE_CHECK"] = "1"
os.environ["OPENMHP_SERVICE_MANAGER"] = "none"

from openmhp import node_add, node_control as NC, node_setup as NS, relay as R, service as S, usb_check as U   # noqa: E402


class patched:
    def __init__(self, obj, **kw):
        self.obj, self.kw = obj, kw

    def __enter__(self):
        self.old = {k: getattr(self.obj, k) for k in self.kw}
        for k, v in self.kw.items():
            setattr(self.obj, k, v)

    def __exit__(self, *a):
        for k, v in self.old.items():
            setattr(self.obj, k, v)


_bases = iter(range(21000, 60000, 37))


def free_base(n=4):
    """Free ports, and never the same ones twice: nothing holds them between this answer and their use."""
    for base in _bases:
        socks = []
        try:
            for i in range(n):
                s = socket.socket(); socks.append(s); s.bind(("127.0.0.1", base + i))
            return base
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("no free ports")


def devices(*names):
    root = Path(tempfile.mkdtemp()) / "devices"
    for n in names:
        node_add.add(n, root)
    return root


def configure(folder):
    NS.write_config(folder, json.loads((folder / "config.example.json").read_text(encoding="utf-8")))


def serve(root, base):
    return subprocess.Popen([sys.executable, "-m", "openmhp.cli", "node", str(root), "--http", str(base)], cwd=str(REPO),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait(test, s=30):
    end = time.time() + s
    while time.time() < end:
        if test():
            return True
        time.sleep(0.1)
    return False


def test_an_instrument_not_set_up_yet_does_not_take_the_others_offline():
    """A package whose question is called `port` was mistaken for a port in use, and the whole node did not serve."""
    root, base = devices("wasatch-raman-blaze", "new-era-syringe-pump"), free_base()
    node_add.add("wasatch-raman-blaze", root, as_id="wasatch-raman-blaze-2")          # its name begins with the first one's
    configure(root / "wasatch-raman-blaze")
    p = serve(root, base)
    try:
        assert wait(lambda: NC.served(root, base)["wasatch-raman-blaze"]), "the configured instrument is not served"
        assert NC.served(root, base)["new-era-syringe-pump"] is None
    finally:
        p.kill(); p.wait()
    started, said = [], []
    svc = types.SimpleNamespace(status=lambda: {"installed": False}, install=lambda r, b: started.append(r) or {"ok": True})
    NS.finish(root, base, NS.auto_ask, said.append, svc=svc)
    assert started == [root] and any("new-era-syringe-pump" in s for s in said), said


def test_added_and_paired_it_is_on_the_gateway_at_once_and_after_a_restart():
    """End to end on every OS: a real gateway, the pairing line answered in setup, the node started by the code that
    starts it on Windows. Setup returns only once the gateway lists the instrument; nobody logs in again."""
    import contextlib, io, shutil, threading
    from openmhp import gateway as G
    if not shutil.which("openssl"):
        print("skip: openssl is needed for the gateway's certificate")
        return
    port, base, root = free_base(1), free_base(), devices("wasatch-raman-blaze")
    configure(root / "wasatch-raman-blaze")
    with contextlib.redirect_stderr(io.StringIO()):
        assert G.init(server_name="127.0.0.1", listen=port) == 0 and G.pair("bay3") == 0
    gw = G.Gateway(G.load())
    threading.Thread(target=G.make_server(gw, "127.0.0.1", port).serve_forever, daemon=True).start()
    line = f"https://127.0.0.1:{port} {next(iter(G.load()['codes']))}"
    procs, real_popen, state = [], subprocess.Popen, {"installed": False}

    def popen(argv, **kw):
        procs.append(real_popen(argv, **{**kw, "cwd": str(REPO), "creationflags": 0}))
        return procs[-1]

    def end(*a):
        for p in procs:
            p.kill(); p.wait()
        return {"ok": True, "steps": []}

    def install(r, b):
        with patched(subprocess, Popen=popen):
            out = S.start_windows([sys.executable, "-m", "openmhp.cli", "node", str(r), "--http", str(b)])
        state["installed"] = True
        return out
    said = []
    try:
        with patched(S, manager_off=lambda: False, status=lambda: dict(state), install=install, installed_record=lambda: None,
                     _servers=lambda label: [], stop=end, restart=lambda r, b: (end(), install(r, b))[1]):
            out = NS.finish(root, base, lambda prompt, *a: line if "gateway" in prompt else "", said.append)
            assert (out["service"] or {}).get("ok") and any("connected as 'bay3'" in x for x in said), said
            assert list(gw.nodes["bay3"].devices) == ["wasatch-raman-blaze-01"]
            assert NC.main("stop", [str(root)], base=base, say=said.append) == 0
            assert wait(lambda: not any(NC.served(root, base).values()))
            assert NC.main("restart", [str(root)], base=base, say=said.append) == 0, said[-6:]
    finally:
        end()
        for f in (R.NODE_FILE, R.LINK_FILE):
            f.unlink(missing_ok=True)


def test_verify_waits_for_the_instrument_and_the_gateway():
    root, base, said = devices("wasatch-raman-blaze"), free_base(), []
    configure(root / "wasatch-raman-blaze")
    link, cfg = {"state": "starting"}, {"gateway": "https://gw", "name": "bay3"}
    with patched(S, manager_off=lambda: False), patched(R, load_node_config=lambda: cfg, load_link=lambda: dict(link)):
        assert NC.verify(root, base, said.append, timeout_s=0.5) is False and any("NOT serving" in s for s in said)
        p = serve_without_gateway(root, base)
        try:
            assert wait(lambda: all(NC.served(root, base).values()))
            said.clear()
            assert NC.verify(root, base, said.append, timeout_s=0.5) is False       # serving, but not yet on the gateway
            assert any("NOT connected" in s for s in said), said
            said.clear()
            assert NC.verify(root, base, said.append, timeout_s=20,
                             sleep=lambda s: link.update(state="connected")) is True
            assert any("connected as 'bay3'" in s for s in said), said
            link["state"], t0 = "unpaired", time.time()                             # retrying cannot fix it: say so at once
            assert NC.verify(root, base, said.append, timeout_s=20) is False and time.time() - t0 < 10
        finally:
            p.kill(); p.wait()


def serve_without_gateway(root, base):
    return subprocess.Popen([sys.executable, "-m", "openmhp.cli", "node", str(root), "--http", str(base), "--no-relay"],
                            cwd=str(REPO), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_a_working_stopped_or_silent_instrument_is_not_stopped_without_force():
    root, said = devices("ika-c-mag-hs7"), []
    answer = {}
    stops = []
    get = lambda port, body=None, timeout=2.0: ({"result": answer} if answer else None) if body else \
        ({"device": {"id": "hotplate"}} if port == 5000 else None)                 # noqa: E731
    with patched(NC, _get=get, _stop_processes=lambda: []), \
            patched(S, manager_off=lambda: False, status=lambda: {"installed": True}, installed_record=lambda: None,
                    stop=lambda: stops.append(1) or {"ok": True, "steps": []}):
        for facts, why in (({"state": "busy", "active_jobs": ["job_1"]}, "running a job"), ({"state": "estop"}, "estop"),
                           ({"state": "fault"}, "fault"), ({"state": "idle", "lease": "run-7"}, "in use by run-7"),
                           ({}, "does not say")):
            answer.clear(); answer.update(facts); said.clear()
            assert NC.stop(root, 5000, False, said.append) == 1 and any(why in s for s in said), (facts, said)
        assert not stops
        assert NC.stop(root, 5000, True, said.append) == 0 and stops == [1]
        answer.clear(); answer.update(state="idle", lease=None)
        assert NC.stop(root, 5000, False, said.append) == 0 and stops == [1, 1]


def test_restart_stops_then_starts_and_says_when_it_does_not_serve():
    root, calls = devices("ika-c-mag-hs7"), []
    with patched(S, manager_off=lambda: False, status=lambda: {"installed": True}, installed_record=lambda: None,
                 stop=lambda: calls.append("stop") or {"ok": True, "steps": []},
                 restart=lambda r, b: calls.append("start") or {"ok": True}), \
            patched(NC, _stop_processes=lambda: calls.append("strays") or [], may_stop=lambda *a: True,
                    verify=lambda *a, **k: False):
        assert NC.main("restart", [str(root)], base=free_base(), say=lambda s: None) == 1
    assert calls == ["stop", "strays", "start"]
    with patched(S, installed_record=lambda: {"folder": "/srv/dev", "http": 19000}):
        assert NC.where() == (Path("/srv/dev"), 19000) and NC.where(Path("/x"), 5) == (Path("/x"), 5)


def test_the_commands_do_not_mistake_themselves_for_the_node():
    rows = [(i, f"python -m openmhp.cli node {w}") for i, w in enumerate(
        ("stop", "restart", "start", "status", "setup blaze", "add blaze", "C:\\lab\\devices --http 18900", "C:\\stop\\dev"))]
    with patched(S, find_processes=lambda verb: rows):
        assert [pid for pid, _ in S._servers(S.LABEL)] == [6, 7]


def test_windows_start_leaves_the_terminals_job_when_it_may():
    tried = []

    def popen(argv, creationflags=0, **kw):
        tried.append(creationflags)
        if creationflags & 0x01000000:
            raise PermissionError("the job does not allow it")
        return types.SimpleNamespace(pid=7)
    with patched(S, manager_off=lambda: False, _servers=lambda label: []), \
            patched(S.subprocess, Popen=popen):
        S.subprocess.CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        assert S.start_windows(["python"])["ok"] and len(tried) == 2


def test_a_port_another_program_listens_on_is_still_caught():
    ika = REPO / "supported-devices" / "ika-c-mag-hs7"

    class BindAlwaysWorks(socket.socket):           # as on macOS, beside a listener on every address
        def bind(self, address):
            pass
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
        port = s.getsockname()[1]
        caught = lambda: any(p.startswith("port ") for p in NS.preflight_problems([ika], "127.0.0.1", port))   # noqa: E731
        assert caught()
        if os.name != "nt":                         # Windows relies on the bind alone
            with patched(NS.socket, socket=BindAlwaysWorks):
                assert caught()


def test_short_names():
    assert node_add.full_name("blaze") == "wasatch-raman-blaze" and node_add.full_name("ika-c-mag-hs7") == "ika-c-mag-hs7"
    try:
        node_add.full_name("ika"); raise AssertionError("two packages fit")
    except LookupError as e:
        assert "ika-c-mag-hs7" in str(e) and "Which one?" in str(e)
    root = devices("wasatch-raman-blaze")
    node_add.add("wasatch-raman-blaze", root, as_id="blaze-2")
    folders = NC.folders_in(root)
    assert [f.name for f in NS.match_folders(folders, "blaze-2")] == ["blaze-2"]
    assert len(NS.match_folders(folders, "blaze")) == 2 and NS.match_folders(folders, "akta") == []
    node_add.set_identity(root / "wasatch-raman-blaze", id="probe-bay3")
    assert [f.name for f in NS.match_folders(folders, "probe-bay3")] == ["wasatch-raman-blaze"]


def test_usb_says_which_thing_is_wrong():
    blaze = REPO / "supported-devices" / "wasatch-raman-blaze"
    dev = lambda service="", error=0, vid="24AA": {"id": f"USB\\VID_{vid}&PID_4000\\1", "name": "WP Raman",   # noqa: E731
                                                   "service": service, "error": error}
    said = lambda devs, loads=True: " ".join(U.diagnose(blaze, platform="win32", devices=devs, loads=lambda n: loads))  # noqa: E731
    assert "Check the cable" in said([dev("WinUSB", vid="1AB1")])
    assert "no driver for it" in said([dev(error=28)]) and "ENLIGHTEN" in said([dev(error=28)])
    assert "uses the WinUSB driver; this package needs libusb0" in said([dev("WinUSB")])
    assert "code 10" in said([dev("libusb0", error=10)])
    assert said([dev("libusb0")]) == "" and said([dev("usbccgp"), dev("libusb0")]) == ""
    assert "libusb0.dll" in said([dev("libusb0")], loads=False)
    # a package that says nothing about USB still hears about a device without a driver, such as a serial cable
    ika = REPO / "supported-devices" / "ika-c-mag-hs7"
    assert "no driver for a USB device" in " ".join(U.diagnose(ika, platform="win32", devices=[dev(error=28, vid="0403")]))
    assert U.diagnose(ika, platform="win32", devices=[dev("WinUSB")]) == []
    assert "udev" in U.diagnose(blaze, platform="linux", devices=[{"vid": "24aa", "open": False}])[0]
    assert U.diagnose(blaze, platform="linux", devices=[{"vid": "24aa", "open": True}]) == []


def test_every_usb_json_is_valid():
    files = list((REPO / "supported-devices").glob("*/usb.json"))
    assert len(files) >= 7
    for f in files:
        assert U.spec_problems(f.parent) == [], f


def blaze_driver():
    spec = importlib.util.spec_from_file_location("blaze_driver", REPO / "supported-devices/wasatch-raman-blaze/driver.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_blaze_offers_serial_numbers_and_names_the_missing_library():
    """Setup listed USB addresses but open() compares serial numbers, so a picked one was never found."""
    m = blaze_driver()
    ids = [types.SimpleNamespace(serial_number="WP-01234"), types.SimpleNamespace(serial_number=None)]
    m._find = lambda: ids
    assert m.BlazeRaman.discover({}, "spectrometers") == ["WP-01234"]
    assert "WP-01234" in m.BlazeRaman.probe({"serial_number": None})
    ids.pop()
    try:
        m.BlazeRaman.probe({"serial_number": "WP-9"}); raise AssertionError("another spectrometer")
    except m.DeviceFault as e:
        assert "WP-9" in str(e)
    m = blaze_driver()
    libusb0 = types.ModuleType("usb.backend.libusb0"); libusb0.get_backend = lambda: None
    backend = types.ModuleType("usb.backend"); backend.libusb0 = libusb0
    usb = types.ModuleType("usb"); usb.backend = backend
    bus = types.ModuleType("wasatch.WasatchBus"); bus.WasatchBus = lambda: types.SimpleNamespace(device_ids=[])
    fakes = {"usb": usb, "usb.backend": backend, "usb.backend.libusb0": libusb0,
             "wasatch": types.ModuleType("wasatch"), "wasatch.WasatchBus": bus}
    sys.modules.update(fakes)
    try:
        with patched(m, sys=types.SimpleNamespace(platform="win32")):
            m.BlazeRaman.probe({}); raise AssertionError("no libusb0")
    except m.DeviceFault as e:
        assert "libusb0" in str(e) and "ENLIGHTEN" in str(e)
    finally:
        for k in fakes:
            sys.modules.pop(k, None)


def test_install_lines_are_ones_pip_can_run():
    for f in (REPO / "supported-devices").glob("*/DEVICE.md"):
        for line in node_add.pip_lines(f.parent):
            assert any(not w.startswith("-") for w in line.split()), (f.parent.name, line)
    ran = []
    NS.pip_install('"pylabrobot[usb]"', lambda argv: ran.append(argv[-1]) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert ran == ["pylabrobot[usb]"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok ", name)
