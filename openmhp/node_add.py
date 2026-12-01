"""``mhp node add <package> [<dir>]``: put a device package on this instrument PC.

A node serves whatever package folders sit in its devices directory; this is how a folder gets there
without a git checkout or a USB stick. The package name is looked up in the registry (the bundled
index ships with openmhp, so the list works offline), fetched as a tarball of the repository over
HTTPS (no git needed on the lab PC), copied into the devices directory, given a ``config.json`` from
its example, and the person is told, in order, what to fill in and run next.

``--from <folder | archive>`` takes the package from a local checkout, a copied folder or a .tar.gz
instead, for PCs with no internet.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

from . import bundled, registry

TARBALL = "https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"
DEFAULT_REF = "main"
HOME = Path(os.environ.get("OPENMHP_HOME", Path.home() / ".openmhp"))


def default_dir() -> Path:
    """Where packages go when no directory is given: the same place the agent-side tools use."""
    return HOME / "devices"


def short(p) -> str:
    """A path the way a person types it: ~ for the home folder on macOS and Linux, as is on Windows."""
    p = str(p)
    if os.name != "nt":
        home = str(Path.home())
        if p == home or p.startswith(home + os.sep):
            return "~" + p[len(home):]
    return p


def this_os() -> str:
    return {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(sys.platform, sys.platform)


def windows_only(folder: Path, entry: dict | None) -> bool:
    """Does the package drive its instrument through Windows-only vendor software?"""
    if (entry or {}).get("os") == "windows":
        return True
    setup = folder / "references" / "setup.md"
    if setup.is_file():
        first = setup.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
        return bool(first) and "(windows)" in first[0].lower()
    return False


def config_keys(folder: Path, limit: int = 6) -> list[str]:
    """The settings a person types into config.json: the string-valued keys of the example, in its order."""
    ex = folder / "config.example.json"
    try:
        data = json.loads(ex.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    keys = [k for k, v in data.items() if isinstance(v, str)] if isinstance(data, dict) else []
    return keys[:limit] + (["..."] if len(keys) > limit else [])


def _frontmatter(folder: Path, key: str) -> str:
    try:
        for line in (folder / "DEVICE.md").read_text(encoding="utf-8", errors="replace").splitlines()[1:40]:
            if line == "---":
                break
            if line.startswith(key + ":"):
                return line.split(":", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def set_identity(folder: Path, *, id: str | None = None, location: str | None = None) -> None:
    """Rename the instrument and say where it is, in DEVICE.md's front matter: the two fields people and
    agents tell instruments apart by. The gateway lists it as <this PC's name>/<id>; the location is part of
    the card an agent's search reads ("the ÄKTA in bay 3")."""
    import json
    import re
    from .fleet import safe_id
    path = folder / "DEVICE.md"
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError(f"{path} has no front matter")
    end = text.index("\n---", 3)
    head, rest = text[:end], text[end:]
    if id is not None:
        safe_id(id)
        head, n = re.subn(r"(?m)^id:.*$", f"id: {id}", head, count=1)
        if not n:
            raise ValueError(f"{path} has no id")
    if location is not None:
        line = f"location: {json.dumps(location.strip(), ensure_ascii=False)}"     # a JSON string is a YAML string
        head, n = re.subn(r"(?m)^location:.*$", lambda m: line, head, count=1)
        if not n:
            head = re.sub(r"(?m)^(id:.*)$", lambda m: m.group(1) + "\n" + line, head, count=1)
    path.write_text(head + rest, encoding="utf-8")


def available() -> list[dict]:
    """Every package the registry knows, by name."""
    return sorted(registry.load(), key=lambda e: e.get("name", ""))


def full_name(name: str) -> str:
    """The package a short name means, when only one fits: blaze -> wasatch-raman-blaze."""
    names = [e.get("name", "") for e in available()]
    if name in names or not name.strip():
        return name
    hits = [n for n in names if name.lower() in n.split("-")]
    if len(hits) > 1:
        raise LookupError(f"{name} could be: {', '.join(hits)}. Which one?  mhp node add <package>")
    return hits[0] if hits else name


def lookup(name: str) -> dict:
    for e in available():
        if e.get("name") == name:
            return e
    names = ", ".join(e.get("name", "?") for e in available())
    raise LookupError(f"no package named {name!r}. Known packages: {names}. "
                      f"Run `mhp node add` alone for descriptions, or pass --from <folder> for your own package.")


def parse_github(target: str) -> tuple[str, str, str, str]:
    """github:owner/repo[/sub/path][@ref] -> owner, repo, sub, ref."""
    spec = target[len("github:"):] if target.startswith("github:") else target
    spec, _, ref = spec.partition("@")
    parts = spec.strip("/").split("/")
    if len(parts) < 2:
        raise ValueError(f"{target!r}: expected github:owner/repo/path")
    return parts[0], parts[1], "/".join(parts[2:]), ref or DEFAULT_REF


def _safe_members(tar: tarfile.TarFile, want: str):
    """Regular files and directories under ``want`` only: no links, no absolute paths, no `..`."""
    for m in tar.getmembers():
        parts = Path(m.name).parts
        if not parts or parts[0] in ("", "/", "..") or ".." in parts:
            continue
        rel = "/".join(parts[1:])                       # drop the "<repo>-<ref>/" the archive wraps everything in
        if not (rel == want or rel.startswith(want + "/")):
            continue
        if not (m.isfile() or m.isdir()):
            continue                                    # a symlink or device in a device package is never right
        yield m, Path(rel[len(want):].lstrip("/"))


def extract_package(archive: bytes | Path, sub: str, dest: Path) -> Path:
    """Copy supported-devices/<name> (``sub``) out of a repository tarball into ``dest``."""
    fobj = io.BytesIO(archive) if isinstance(archive, bytes) else open(archive, "rb")
    try:
        with tarfile.open(fileobj=fobj, mode="r:gz") as tar:
            found = False
            for m, rel in _safe_members(tar, sub.strip("/")):
                found = True
                target = dest / rel
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                if src is None:
                    continue
                with src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    finally:
        fobj.close()
    if not found or not (dest / "DEVICE.md").is_file():
        raise FileNotFoundError(f"the archive has no device package at {sub}")
    return dest


def fetch(entry_target: str, dest: Path, archive_url: str | None = None) -> Path:
    """Download the repository tarball once and take the package folder out of it."""
    owner, repo, sub, ref = parse_github(entry_target)
    url = archive_url or TARBALL.format(owner=owner, repo=repo, ref=ref)
    req = urllib.request.Request(url, headers={"User-Agent": "openmhp"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    return extract_package(data, sub, dest)


def pip_lines(folder: Path) -> list[str]:
    """`pip install ...` commands the package's setup notes mention, deduplicated, openmhp itself dropped."""
    out: list[str] = []
    for md in sorted(folder.rglob("*.md")):
        for m in re.finditer(r"pip install ((?:\"[^\"]+\"|[\w\[\],.=<>~-]+)(?: (?:\"[^\"]+\"|[\w\[\],.=<>~-]+))*)", md.read_text(encoding="utf-8", errors="replace")):
            pkgs = [p for p in m.group(1).split() if p != "openmhp" and not p.startswith('"openmhp')]
            if any(not p.startswith("-") for p in pkgs) and " ".join(pkgs) not in out:
                out.append(" ".join(pkgs))
    return out


def add(name: str, dest_dir: Path | str | None = None, source: str | Path | None = None, as_id: str | None = None) -> dict:
    """Install one package into ``dest_dir`` and return what happened and what to do next.

    ``as_id`` installs it under that id and folder name instead: a second instrument of the same kind on
    this PC (UNICORN's System2, a second balance) needs a name of its own."""
    if as_id is not None:
        from .fleet import safe_id
        safe_id(as_id)
    dest_dir = Path(dest_dir or default_dir()).expanduser()
    source = str(source) if source is not None else None
    entry = None
    if source is None:
        name = full_name(name)
    if source is None or source.startswith("github:"):
        entry = lookup(name) if not (source or "").startswith("github:") else {"name": name, "target": source}
        target = entry["target"]
        if not str(target).startswith("github:"):
            raise ValueError(f"{name}: registry target {target!r} is not a github: target; use --from")
    folder = dest_dir / (as_id or name)
    if (folder / "DEVICE.md").exists():
        hint = "" if as_id else f" For a second {name} on this PC, give it its own name:  mhp node add {name} --as <name>."
        raise FileExistsError(f"{folder} already holds a package. To replace it, move that folder away first "
                              f"(its config.json is your lab's settings; keep a copy).{hint}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    staging = dest_dir / f".{folder.name}.partial"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        shipped = bundled.for_target(target) if source is None or source.startswith("github:") else None
        if shipped is not None:                            # in the wheel: no web or git access needed
            shutil.copytree(shipped, staging, ignore=shutil.ignore_patterns("__pycache__", "config.json", ".git"))
            from . import __version__
            origin = f"{target} (the copy shipped with OpenMHP {__version__})"
        elif source is None or source.startswith("github:"):
            fetch(target, staging)
            origin = target
        elif source.startswith(("http://", "https://", "file:")) or source.endswith((".tar.gz", ".tgz")):
            if source.startswith(("http://", "https://", "file:")):
                fetch(f"github:x/x/supported-devices/{name}", staging, archive_url=source)
            else:
                extract_package(Path(source), f"supported-devices/{name}", staging)
            origin = source
        else:
            src = Path(source).expanduser()
            cand = [src, src / name, src / "supported-devices" / name]
            src = next((c for c in cand if (c / "DEVICE.md").is_file()), None)
            if src is None:
                raise FileNotFoundError(f"no device package {name!r} under {source} (looked for DEVICE.md in {[str(c) for c in cand]})")
            shutil.copytree(src, staging, ignore=shutil.ignore_patterns("__pycache__", "config.json", ".git"))
            origin = str(src)
        if as_id is not None:
            set_identity(staging, id=as_id)
        staging.rename(folder)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    made_config = False
    if (folder / "config.example.json").is_file() and not (folder / "config.json").is_file():
        shutil.copyfile(folder / "config.example.json", folder / "config.json")
        made_config = True
    from .validate import validate_path
    v = validate_path(str(folder))
    setup = next((p for p in (folder / "references" / "setup.md", folder / "SETUP.md") if p.is_file()), None)
    title = " ".join(x for x in (_frontmatter(folder, "make"), _frontmatter(folder, "model")) if x) or (entry or {}).get("model", "")
    return {"name": folder.name, "package": name, "title": title, "folder": str(folder), "dir": str(dest_dir),
            "dir_is_default": dest_dir.resolve() == default_dir().expanduser().resolve(),
            "origin": origin, "config_created": made_config,
            "config": str(folder / "config.json") if (folder / "config.json").is_file() else None,
            "config_keys": config_keys(folder),
            "setup": str(setup) if setup else None, "pip": pip_lines(folder),
            "windows_only": windows_only(folder, entry),
            "valid": v["ok"], "errors": v["errors"]}


def say_next(r: dict, joined: dict | None, service_installed: bool) -> str:
    """What is printed after ``add``: one line on what happened, then the few commands that remain."""
    where = "" if r["dir_is_default"] else f" {short(r['dir'])}"          # plain `mhp node` finds the default folder itself
    title = f" ({r['title']})" if r.get("title") else ""
    lines = []
    if r.get("windows_only") and sys.platform != "win32":
        lines.append(f"  note: this package needs the vendor's Windows software, and this is {this_os()}. Only the simulated "
                     f"twin runs here; to control the instrument, add it on the Windows PC wired to it.")
    steps = [f"pip install {p}" for p in r["pip"]]
    if r["config"]:
        keys = ", ".join(r.get("config_keys") or []) or "the values it asks for"
        hint = "   (references/setup.md explains each)" if r["setup"] else ""
        steps.append(f"edit {short(r['config'])}\n     fill in {keys}{hint}")
    steps.append(f"mhp node setup {r['name']}{where}   (asks the questions instead of steps 1-2, then checks)" if r["config"] or r["pip"] else f"mhp node{where} --check")
    if joined:
        steps.append(f"restart mhp node: {joined.get('gateway')} lists the new instrument when the node reconnects"
                     + (f"\n     (service: mhp node --uninstall-service, then mhp node{where} --install-service)" if service_installed else ""))
    else:
        steps.append(f"mhp node{where}   (with a gateway, the first time add:  --join <gateway url> <code>)")
    lines.append("\nnext:")
    lines += [f"  {i}. {st}" for i, st in enumerate(steps, 1)]
    return "\n".join(lines)


def say_available() -> str:
    rows = available()
    if not rows:
        return "no packages in the registry (is openmhp installed completely?)"
    w = max(len(e.get("name", "")) for e in rows)
    out = ["mhp node add <name>   adds one of these to this PC:"]
    titles = {"pharma-small-molecule": "Pharma, small molecule", "pharma-biologics": "Pharma, biologics",
              "chemistry": "Chemistry", "biology": "Biology", "physics": "Physics and optics",
              "engineering": "Engineering and data acquisition"}
    groups: dict[str, list[dict]] = {}
    for e in rows:
        groups.setdefault(str(e.get("category") or "other"), []).append(e)
    order = [k for k in titles if k in groups] + sorted(k for k in groups if k not in titles)
    for key in order:
        out.append(f"\n{titles.get(key, key.replace('-', ' ').capitalize())}")
        for e in sorted(groups[key], key=lambda x: x.get("name", "")):
            what = f"{e.get('make', '')} {e.get('model', '')}".strip()
            if len(what) > 70:
                what = what[:67].rsplit(" ", 1)[0] + "..."
            tag = "   [Windows]" if e.get("os") == "windows" else ""
            tpl = "   (template: commands unverified)" if e.get("status") == "template" else ""
            out.append(f"  {e.get('name', ''):{w}s}  {what}{tag}{tpl}")
    out.append(f"\nthey go to {short(default_dir())} unless you name a folder.  Your own package:  mhp node add <name> --from <folder>")
    return "\n".join(out)


def main(args: list[str], source: str | None = None, *, no_setup: bool = False, yes: bool = False, sets: list[str] | None = None,
         all_fields: bool = False, no_pip: bool = False, base: int = 18900, as_id: str | None = None) -> int | str:
    """``mhp node add``. Returns 0 or 1; the background service serves what it adds."""
    import sys
    if not args:
        print(say_available(), file=sys.stderr)
        return 0
    name, dest = args[0], (args[1] if len(args) > 1 else None)
    try:
        r = add(name, dest, source, as_id=as_id)
    except (LookupError, FileExistsError, FileNotFoundError, ValueError, OSError, tarfile.TarError) as e:
        print(f"could not add {name}: {e}", file=sys.stderr)
        return 1
    from . import node_setup
    print(f"added {r['name']}" + (f" ({r['title']})" if r.get("title") else "") + f" to {short(r['dir'])}", file=sys.stderr)
    if not r["valid"]:
        print("  WARNING: the package did not pass validation: " + "; ".join(r["errors"]), file=sys.stderr)
    if no_setup or not (yes or node_setup.interactive()):
        print(say_next(r, _joined(), _service_installed()), file=sys.stderr)
        return 0
    return node_setup.run([Path(r["folder"])], Path(r["dir"]), base, yes=yes, sets=sets, all_fields=all_fields, no_pip=no_pip)


def _joined() -> dict | None:
    try:
        from . import relay
        return relay.load_node_config()
    except Exception:                                   # noqa: BLE001
        return None


def _service_installed() -> bool:
    try:
        from . import service
        return bool(service.status().get("installed"))
    except Exception:                                   # noqa: BLE001
        return False
