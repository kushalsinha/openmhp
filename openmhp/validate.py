"""Validate a device package. Used by `mhp validate <folder>` and the onboarding skill."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .package import DevicePackage, load_package

TYPES = {"number", "integer", "boolean", "string", "object", "array"}
APPROVAL = {"auto", "confirm", "forbid"}

# SPEC 13: the class vocabulary, openmhp/classes.json (built by scripts/build_classes.py). Each class is
# the snake_case form of a published ontology label (Allotrope, CHMO, OBI, NCIT) where one exists and
# carries that term's reference. An unknown class still loads; agents and directories filter on these.
CLASS_INFO: dict[str, dict] = json.loads((Path(__file__).parent / "classes.json").read_text(encoding="utf-8"))
CLASSES = tuple(CLASS_INFO)
CLASS_ALIASES = {alias: slug for slug, e in CLASS_INFO.items() for alias in e.get("aliases", [])}


def canonical_class(name: str) -> str:
    """The SPEC 13 class for a name: itself, or the class an old name is an alias of."""
    return name if name in CLASS_INFO else CLASS_ALIASES.get(name, name)

# SPEC 4.6: instrument self-state, the reserved names every instrument SHOULD answer (C12)
SELF_STATE = {"calibration_status": "string", "calibration_last": "string", "calibration_due": "string",
              "qualification_status": "string", "usage_count": "integer", "out_of_spec": "boolean"}
SOURCES = {"record", "runtime", "instrument"}
RUNTIME = {"state", "busy", "active_jobs", "connected"}
# SPEC 4.4 / C20: words that mean a handling system meets this instrument at a boundary
ACCESS_WORDS = re.compile(r"\b(lid|door|drawer|tray|hatch|sash|carousel|autosampler|deck|antechamber|airlock|load[- ]?lock)\b", re.I)


def validate(pkg: DevicePackage, location: str | None = None) -> tuple[list[str], list[str]]:
    """Return (errors, warnings).

    `location` is where the device actually stands, when the caller knows it (a fleet record, which is
    the authority once a device is installed). A distributable package cannot know its own location, so
    an empty one in the frontmatter is only worth mentioning when nothing else supplies it.
    """
    err, warn = [], []
    m, d = pkg.meta, pkg.descriptor
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(m.get("id", ""))):
        err.append("frontmatter id missing or not lowercase-hyphenated")
    if not m.get("class"):
        err.append("frontmatter class missing")
    elif m["class"] in CLASS_ALIASES:
        warn.append(f"class {m['class']!r} is an older name for {CLASS_ALIASES[m['class']]!r} (SPEC 13); "
                    "it still loads, but use the published name so directories group it with its kind")
    elif m["class"] not in CLASSES:
        import difflib
        near = difflib.get_close_matches(str(m["class"]), CLASSES, n=1, cutoff=0.5)
        warn.append(f"class {m['class']!r} is not in the SPEC 13 vocabulary"
                    + (f"; nearest is {near[0]!r}" if near else "") + ". It still loads, but agents and directories filter on known classes")
    ref = m.get("class_ref")
    if ref is not None and not re.fullmatch(r"(AFE_\d{7}|[A-Z]+:[A-Za-z0-9_]+)", str(ref)):
        err.append(f"class_ref {ref!r} is not a CURIE (CHMO:0002427) or Allotrope short form (AFE_0000693)")
    desc = str(m.get("description", ""))
    if not desc:
        err.append("frontmatter description missing")
    elif len(desc) > 1024:
        err.append(f"description is {len(desc)} chars (max 1024)")
    elif len(desc) < 60:
        warn.append("description is very short; say what it is and when to pick it")
    if not m.get("tags"):
        err.append("frontmatter tags missing (directory filters on them)")
    if not (str(location or "").strip() or str(m.get("location") or "").strip()):
        warn.append("no location: say where this device stands with `mhp lab location <id> \"bay 3\"` "
                    "(or mhp_lab op='location'); the directory filters on it")
    body = pkg.instructions
    if len(body) < 200:
        warn.append("DEVICE.md body is short; agents rely on it once they pick the device")
    if "## Operating procedure" not in body:
        warn.append("DEVICE.md has no '## Operating procedure' section")
    for rel in re.findall(r"`((?:references|scripts)/[^`]+)`", body):
        if rel not in pkg.resources:
            err.append(f"DEVICE.md mentions {rel} but the file is missing")
    sigs = {s.get("name") for s in d.get("signals", [])}
    for sect in ("signals", "settings", "actions"):
        names = [x.get("name") for x in d.get(sect, [])]
        if len(names) != len(set(names)):
            err.append(f"{sect}: duplicate names")
    for s in d.get("signals", []) + d.get("settings", []):
        if s.get("type", "number") not in TYPES:
            err.append(f"{s.get('name')}: bad type {s.get('type')}")
    driver_py = pkg.dir / "driver.py"
    manual = driver_py.is_file() and "drivers.manual" in driver_py.read_text(encoding="utf-8", errors="replace")
    # SPEC 4.6: instrument self-state (C12). The names are reserved so two devices answer alike;
    # the base answers them from the lab's record unless the signal says source: instrument.
    for s in d.get("signals", []):
        n, src = s.get("name"), s.get("source")
        if src is not None and src not in SOURCES:
            err.append(f"signals.{n}: source must be one of {sorted(SOURCES)}")
        if n in SELF_STATE and s.get("type", "number") != SELF_STATE[n]:
            err.append(f"signals.{n}: a self-state signal of this name is a {SELF_STATE[n]} (SPEC 4.6)")
        if src == "record" and n not in SELF_STATE:
            err.append(f"signals.{n}: source: record is only for the self-state names {sorted(SELF_STATE)}")
        if src == "runtime" and n not in RUNTIME:
            err.append(f"signals.{n}: source: runtime is only for {sorted(RUNTIME)}")
    if not manual and m.get("class") != "generic" and not (sigs & set(SELF_STATE)):
        warn.append("no instrument self-state signals (SPEC 4.6, C12): declare calibration_status, "
                    "qualification_status and usage_count; the base answers them from config.json "
                    "`self_state`, so an agent can tell whether this instrument is fit to use")
    for n in ("state", "busy"):
        if n not in sigs and not manual:
            warn.append(f"no '{n}' signal: declare it with source: runtime and the base answers it (C7)")
    # SPEC 4.4 / C20: a handling system meets this instrument at a lid, door, tray or drawer
    prose = " ".join([str((d.get("device") or {}).get("notes", "")), str((d.get("physical") or {}).get("notes", "")),
                      *[str(x.get("notes", "")) for sect in ("signals", "settings", "actions") for x in d.get(sect, [])],
                      pkg.instructions])
    if "robot_access_ready" not in sigs and ACCESS_WORDS.search(prose) and not manual:
        word = ACCESS_WORDS.search(prose).group(0)
        warn.append(f"the package mentions a {word.lower()} but declares no 'robot_access_ready' signal (SPEC 4.4, "
                    f"C20): a handling system reads that one name on every instrument before it loads or unloads")
    for s in d.get("settings", []):
        lim = s.get("limits")
        if s.get("type", "number") in ("number", "integer"):
            if not isinstance(lim, dict) or ("min" not in lim and "max" not in lim):
                err.append(f"settings.{s.get('name')}: numeric setting needs limits with min and/or max")
            elif "min" not in lim or "max" not in lim:
                warn.append(f"settings.{s.get('name')}: only one bound declared ({sorted(lim)})")
        if s.get("approval", "auto") not in APPROVAL:
            err.append(f"settings.{s.get('name')}: bad approval")
        if "during_job" in s and not isinstance(s["during_job"], bool):
            err.append(f"settings.{s.get('name')}: during_job must be true or false")
    for a in d.get("actions", []):
        if a.get("approval", "auto") not in APPROVAL:
            err.append(f"actions.{a.get('name')}: bad approval")
        if a.get("duration", "short") not in ("short", "long"):
            err.append(f"actions.{a.get('name')}: duration must be short|long")
        for i in a.get("interlocks", []):
            if i not in sigs:
                err.append(f"actions.{a.get('name')}: interlock '{i}' is not a signal")
        if a.get("approval", "auto") == "auto" and not a.get("interlocks"):
            warn.append(f"actions.{a.get('name')}: auto action with no interlocks; confirm this is safe")
        declared = a.get("params") if isinstance(a.get("params"), dict) else None
        for pname, bound in (a.get("limits") or {}).items():
            if declared is not None and pname not in declared:
                err.append(f"actions.{a.get('name')}: limits name undeclared parameter '{pname}'")
            ok_list = isinstance(bound, (list, tuple)) and len(bound) == 2
            ok_dict = isinstance(bound, dict) and bool({"min", "max", "enum"} & set(bound))
            if not (ok_list or ok_dict):
                err.append(f"actions.{a.get('name')}: malformed limits for '{pname}' (use [min, max], {{min, max}} or {{enum: [...]}})")
        for req in a.get("required") or []:
            if declared is not None and req not in declared:
                err.append(f"actions.{a.get('name')}: required parameter '{req}' is not declared in params")
        for flag in ("concurrent", "pausable", "cancellable", "methods"):
            if flag in a and not isinstance(a[flag], bool):
                err.append(f"actions.{a.get('name')}: {flag} must be true or false")
        if a.get("methods") is True and not a.get("params"):
            warn.append(f"actions.{a.get('name')}: method-driven but declares no params; a method cannot be validated when saved")
        if a.get("params") and not a.get("examples"):
            warn.append(f"actions.{a.get('name')}: has params but no examples")
        if a.get("duration") == "long" and not isinstance(a.get("returns"), dict):
            warn.append(f"actions.{a.get('name')}: a long action with no `returns`; the result's structure is then "
                        f"per-driver convention, which a caller cannot check (SPEC 4.4, C5)")
    saf = d.get("safety") or {}
    if "estop" not in saf:
        err.append("safety.estop missing (true/false)")
    if "watchdog_s" not in saf:
        err.append("safety.watchdog_s missing (a number of seconds, or null)")
    wd_action = saf.get("watchdog_action")
    if wd_action is not None and wd_action not in ("estop", "release"):
        err.append(f"safety.watchdog_action must be 'estop' or 'release' (got {wd_action!r})")
    if saf.get("watchdog_s") and (wd_action or "estop") == "estop" and saf.get("estop") is not True:
        err.append("safety.watchdog_action is 'estop' (the default) but safety.estop is not true: the watchdog would "
                   "claim a stop this device cannot perform; declare watchdog_action: release")
    if wd_action and not saf.get("watchdog_s"):
        warn.append(f"safety.watchdog_action is '{wd_action}' but watchdog_s is null, so nothing watches the holder")
    for block in ("serial", "scpi", "modbus"):
        decl = d.get(block)
        if saf.get("estop") is True and isinstance(decl, dict) and not decl.get("estop"):
            err.append(f"safety.estop is true but {block}.estop lists no stop commands")
    if manual and saf.get("estop") is True:
        warn.append("operator-run instrument declares estop: true; a request to a person is not an automatic stop (use estop: false, estop_kind: operator)")
    if manual and saf.get("watchdog_s"):
        warn.append("operator-run instrument declares a watchdog; nothing stops automatically if the agent goes silent")
    if not manual and not saf.get("watchdog_s"):
        warn.append("safety.watchdog_s is null: nothing notices if the controller dies holding the lease, and "
                    "operating this device needs no lease at all. An instrument that must keep running unattended "
                    "can declare a window with watchdog_action: release rather than switching the watchdog off")
    if "driver.py" not in pkg.resources:
        warn.append("no driver.py in the package")
    # units: UCUM is the declared vocabulary (SPEC 4.4). Common non-UCUM spellings have an
    # exact replacement, so say which rather than only that it is wrong.
    NON_UCUM = {"degC": "Cel", "degrees_c": "Cel", "celsius": "Cel", "C": "Cel",
                "rpm": "{rev}/min", "RPM": "{rev}/min", "percent": "%", "pct": "%",
                "seconds": "s", "sec": "s", "millimetres": "mm", "millimeters": "mm",
                "litres": "L", "liters": "L", "microlitres": "uL", "microliters": "uL"}
    for group in ("signals", "settings"):
        for item in d.get(group, []) or []:
            u = item.get("unit")
            if isinstance(u, str) and u in NON_UCUM:
                warn.append(f"{group}/{item.get('name')}: unit {u!r} is not UCUM; use {NON_UCUM[u]!r} (SPEC 4.4)")

    # action parameters declared as prose are documentation, not a contract (SPEC 4.4)
    for a in d.get("actions", []) or []:
        for pname, shape in (a.get("params") or {}).items():
            if isinstance(shape, str):
                warn.append(f"actions/{a.get('name')}: parameter {pname!r} is declared as prose, so nothing "
                            f"inside it is type-checked or bounded; declare a shape "
                            f"({{type, unit, limits}}, or items/properties when nested)")

    # a parameter that is neither required nor defaulted can be omitted, and whatever the
    # driver substitutes is invisible to the caller: the silent-default hazard (SPEC 4.4)
    def _undefaulted(where, shape):
        if not isinstance(shape, dict):
            return []
        out = []
        if shape.get("type") == "object" and isinstance(shape.get("properties"), dict):
            req = set(shape.get("required") or [])
            for k, sub in shape["properties"].items():
                if k not in req and isinstance(sub, dict) and "default" not in sub and not sub.get("nullable"):
                    out.append(f"{where}.{k}")
                out += _undefaulted(f"{where}.{k}", sub)
        if isinstance(shape.get("items"), dict):
            out += _undefaulted(f"{where}[]", shape["items"])
        return out

    for a in d.get("actions", []) or []:
        req = set(a.get("required") or [])
        for pname, shape in (a.get("params") or {}).items():
            if not isinstance(shape, dict):
                continue
            missing = ([f"{pname}"] if pname not in req and "default" not in shape
                       and not shape.get("nullable") else []) + _undefaulted(pname, shape)
            for m in missing:
                warn.append(f"actions/{a.get('name')}: {m!r} is optional but declares no default; "
                            f"if the driver substitutes one, the caller is never told (SPEC 4.4)")

    # config.schema.json: the questions `mhp node setup` asks
    from .node_setup import schema_problems
    err += schema_problems(pkg.dir)
    from .usb_check import spec_problems
    err += spec_problems(pkg.dir)

    # methods/ (SPEC 4.5): only on devices that declare a method-driven action, and only well-formed records
    from .methods import MethodStore
    driven = [a["name"] for a in d.get("actions", []) if a.get("methods") is True]
    mdir = pkg.dir / "methods"
    if mdir.exists() and not driven:
        err.append("methods/ folder present but no action is declared with methods: true (M1)")
    if mdir.exists() and not mdir.is_dir():
        err.append("methods must be a folder")
    if mdir.is_dir() and driven:
        store = MethodStore(mdir, capable=True, method_driven=lambda: driven)
        err += store.problems()
        for m in store.list():
            if m.get("validated") is None:
                warn.append(f"methods/{m['project']}/{m['name']}: never validated by the device; save it through methods/save once")
    return err, warn


def validate_path(path: str, location: str | None = None) -> dict:
    err, warn = validate(load_package(path), location=location)
    return {"ok": not err, "errors": err, "warnings": warn}


def main(argv=None):
    import sys
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.exit("usage: mhp validate <device package folder>")
    r = validate_path(argv[0])
    for e in r["errors"]:
        print("error", e)
    for w in r["warnings"]:
        print("warn ", w)
    print("OK" if r["ok"] else f"{len(r['errors'])} error(s)")
    return 0 if r["ok"] else 1
