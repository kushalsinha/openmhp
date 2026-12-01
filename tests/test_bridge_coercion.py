"""The MCP bridge brings a client's value to the type the descriptor declares when its form is unambiguous, and
leaves anything else for the device's gates to refuse. Runs against a real driver, so the gates are the real ones.

    PYTHONPATH=. python tests/test_bridge_coercion.py
"""
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, ".")
HOME = tempfile.mkdtemp(prefix="openmhp-coercion-tests-")
os.environ["OPENMHP_HOME"] = HOME
os.environ["OPENMHP_NO_SKILL_REFRESH"] = "1"     # never touch the skills installed on this machine

from openmhp.client import RemoteError
from openmhp.driver import Driver
from openmhp.mcp_bridge import Bridge


class Dev(Driver):
    descriptor = {
        "mhp": "0.1", "device": {"id": "d-01", "name": "d-01", "class": "x"},
        "signals": [{"name": "temp", "type": "number"}],
        "settings": [{"name": "temp", "type": "number", "limits": {"min": 0, "max": 2000}},
                     {"name": "label", "type": "string"},
                     {"name": "n", "type": "integer", "limits": {"min": 0, "max": 50}},
                     {"name": "on", "type": "boolean"}],
        "actions": [{"name": "go", "duration": "short", "params": {
            "wells": {"type": "array", "items": {"type": "string"}},
            "vol": {"type": "number", "limits": {"min": 0, "max": 10}}}}]}


mod = types.ModuleType("coercion_dev")
mod.Dev = Dev
sys.modules["coercion_dev"] = mod
bridge = Bridge({"d-01": "local:coercion_dev:Dev"}, home=Path(HOME))


def write(name, value):
    r = bridge.call_tool("mhp_write", {"device": "d-01", "name": name, "value": value, "dryRun": True})
    return r["wouldWrite"][name]


def sent(tool, **a):
    """The request the bridge puts to the device."""
    dev, seen = bridge._device("d-01"), []
    orig = dev.call

    def call(method, params=None, *rest, **kw):
        if method in ("settings/write", "actions/invoke", "signals/read"):
            seen.append(params)
        if method == "signals/read":
            return {}                        # this driver has no hardware to read
        return orig(method, params, *rest, **kw)
    dev.call = call
    try:
        bridge.call_tool(tool, {"device": "d-01", **a})
    finally:
        del dev.call
    return seen[-1]


def invoke(**params):
    return sent("mhp_invoke", name="go", params=params, dryRun=True)["params"]


def refused(fn, *a, **kw):
    try:
        r = fn(*a, **kw)
    except RemoteError:
        return
    raise AssertionError(f"not refused: {a} {kw} gave {r!r}")


def same(got, want):
    assert got == want and type(got) is type(want), (got, want)


def test_unambiguous_forms_are_restored():
    same(write("temp", "0.5"), 0.5)
    same(write("temp", " 1e3 "), 1000.0)
    same(write("n", "10"), 10)
    same(write("on", "true"), True)
    same(write("on", 1), True)
    same(write("label", 700000), "700000")
    same(write("label", 0.5), "0.5")


def test_typed_values_are_untouched():
    for name, v in (("temp", 95), ("n", 10), ("on", False), ("label", "AC"), ("label", "5")):
        same(write(name, v), v)


def test_limits_still_decide():
    refused(write, "temp", "99999")
    refused(write, "n", "60")
    refused(invoke, wells=["A1"], vol="50")


def test_questionable_numbers_are_refused():
    for v in ("abc", "", "nan", "inf", "1e999", "1_000", "１２", '"0.5"', "0,5", "5 C", True):
        refused(write, "temp", v)
    for v in ("1_0", "10.0", "1e1", "9" * 5000, True):
        refused(write, "n", v)
    refused(write, "on", "yes")
    for v in (1e300, 10 ** 5000, float("nan"), float("inf")):
        refused(write, "label", v)


def test_list_text_becomes_that_list():
    assert invoke(wells='["A1","A2"]', vol="5") == {"wells": ["A1", "A2"], "vol": 5.0}
    assert invoke(wells="A1", vol=5)["wells"] == ["A1"]


def test_text_that_could_be_several_items_is_refused():
    for v in ("A1,A2", "A1 A2", "A1;A2", "A1|A2", '["A1",', "['A1']", '"A1"', '{"a": 1}', "", "["* 100000):
        refused(invoke, wells=v, vol=5)


def test_item_types_still_decide():
    refused(invoke, wells="[1, 2]", vol=5)


def test_unknown_and_malformed_names_reach_the_device():
    refused(write, "nope", "1")
    refused(invoke, wells=["A1"], vol=5, nope="1")
    for name in (None, ["temp"], {"a": 1}):
        refused(write, name, 1)


def test_bare_signal_name_is_one_name():
    assert sent("mhp_read", names="temp")["names"] == ["temp"]


def test_types_are_read_afresh():
    dev = bridge._device("d-01")
    orig, typ = dev.call, "number"

    def call(method, params=None, *rest, **kw):
        if method == "device/describe":
            return {"settings": [{"name": "x", "type": typ}]}
        return params if method == "settings/write" else orig(method, params, *rest, **kw)
    dev.call = call
    try:
        ask = {"device": "d-01", "name": "x", "value": "5"}
        same(bridge.call_tool("mhp_write", ask)["value"], 5.0)
        typ = "string"
        same(bridge.call_tool("mhp_write", ask)["value"], "5")
    finally:
        del dev.call


def test_no_descriptor_means_no_coercion():
    class Silent:
        def call(self, *a, **k):
            raise TimeoutError("no answer")
    assert bridge._declared_spec(Silent(), "settings", "temp") == {}
    same(bridge._coerce_value(None, "95"), "95")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"{len(fns)} tests passed")
