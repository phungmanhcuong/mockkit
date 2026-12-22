"""The lock for an agent that works on this machine: is the definition of done still the one a person froze?

    python3 -I tools/dodlock.py freeze --store DIR     a person, before the agent starts; prints the command for later
    PYTHON -I DIR/frozen/tools/dodlock.py verify --store DIR --tree .          after the agent stopped
    PYTHON -I DIR/frozen/tools/dodlock.py verify --store DIR --tree . --run    and run the checks on the frozen files

DIR is outside the working tree, and the agent's user must not be able to write to it: the lock is worth as much as
that permission. `freeze` keeps there a copy and the SHA-256 of every frozen file, the number of collected tests, the
number of skip marks, and uv's cache with the locked packages.

Never start it with `uv run`: that is the Python of the tree's .venv, where the agent can put a `.pth` file that runs
first. Any Python 3.10 or newer outside the tree will do; this script needs no package. `--run` builds an environment
of its own from the frozen uv.lock and the store's cache.

Exit code: 0 done; 1 not done (a frozen file changed, or a check failed); 2 wrong use; 3 disputed: the frozen files are
untouched and DOD-CHANGE-REQUEST.md says which of them is wrong (docs/definition-of-done.md has the form)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE))  # -I leaves the script's folder out; last, so nothing shadows a library

import dod_paths  # noqa: E402
import run_proof  # noqa: E402

REQUEST = "DOD-CHANGE-REQUEST.md"
FIELDS = ("File", "Line", "Why it is wrong", "What it should say")
SKIP_MARK = re.compile(r"\bpytest\.(?:(?:skip|xfail|importorskip)\(|mark\.(?:skip|skipif|xfail)\b)")
NOT_COPIED = shutil.ignore_patterns(".git", *dod_paths.LOCAL)


def digest(path: Path) -> str:
    if path.is_symlink():  # what it points to can change without a trace
        return "link to " + os.readlink(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def skip_marks(path: Path) -> int:
    return len(SKIP_MARK.findall(path.read_text(encoding="utf-8"))) if path.suffix == ".py" else 0


def frozen_files(root: Path, spec: dict) -> dict[str, str]:
    return {f: digest(root / f) for f in dod_paths.tree_files(root) if dod_paths.frozen(f, spec)}


def review_files(root: Path, spec: dict) -> dict[str, str]:
    return {f: digest(root / f) for f in dod_paths.tree_files(root) if dod_paths.any_match(spec["owner_review"], f)}


def base_python() -> str:
    """The Python under this one's virtual environment, if it is in one: what `freeze` prints and `--run` builds on."""
    return str(Path(getattr(sys, "_base_executable", None) or sys.executable).resolve())


def environment(copy: Path, into: Path, store: Path, spec: dict, uv: str | None, offline: bool) -> str:
    """The Python of a new environment with the packages of copy/uv.lock and the project at copy; nothing of it is in
    the tree. The packages are in the store's cache, which `freeze` fills: the agent can write to uv's own cache."""
    if uv is None:  # a project without `environment` in its freeze list has no packages to install
        return sys.executable
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PYTHON", "VIRTUAL_ENV"))}
    env |= {
        "UV_PROJECT_ENVIRONMENT": str(into),
        "UV_CACHE_DIR": str(store / "uv-cache"),
        "UV_LINK_MODE": "copy",  # a hard link would let the code that is judged write to the cache
        "UV_PYTHON": base_python(),
    }
    cmd = [uv, *spec["environment"], *(["--offline"] if offline else [])]
    done = subprocess.run(cmd, cwd=copy, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"could not build the environment: {' '.join(cmd)}\n{done.stderr[-2000:]}")
    return str(into / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))


def copy_tree(root: Path, to: Path, spec: dict) -> None:
    """The tree without the files that belong nowhere: the copy is where the checks run."""
    shutil.copytree(root, to, ignore=NOT_COPIED, symlinks=True)
    for f in dod_paths.tree_files(to, everything=True):
        if (to / f).is_symlink() or dod_paths.stray(f, spec):
            (to / f).unlink()


def freeze(root: Path, store: Path) -> int:
    if store == root or root in store.parents:
        print(f"the store must be outside the working tree {root}: the agent can write there")
        return 2
    if store.exists() and any(store.iterdir()):
        print(f"{store} is not empty: name a new folder, or delete the old lock yourself")
        return 2
    spec = dod_paths.load(root)
    bad = dod_paths.strays(root, spec)
    if bad:
        print("\n".join(["not frozen: these files change the checks and belong nowhere:", *bad]))
        return 1
    uv = None
    if spec["environment"]:
        uv = shutil.which("uv")
        if uv is None or Path(uv).resolve().is_relative_to(root):
            print(f"uv is needed, and not one from the tree (found: {uv})")
            return 2
    files = frozen_files(root, spec)
    for f in files:
        target = store / "frozen" / f
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / f, target, follow_symlinks=False)
    marks = {f: n for f in files if (n := skip_marks(root / f))}
    with tempfile.TemporaryDirectory(prefix="dodlock-") as tmp:
        copy_tree(root, Path(tmp) / "tree", spec)
        python = environment(Path(tmp) / "tree", Path(tmp) / "env", store, spec, uv, offline=False)
        tests = run_proof.collect(Path(tmp) / "tree", python)
    manifest = {
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "uv": uv,
        "tests": tests,
        "skip_marks": marks,
        "files": files,
        "owner_review": review_files(root, spec),
    }
    path = store / "manifest.json"
    path.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"{len(files)} files, {sum(manifest['tests'].values())} tests, {sum(marks.values())} skip marks frozen")
    print(f"manifest sha256 {digest(path)}  (write it down: verify prints it again)")
    print(f"next: {base_python()} -I {store}/frozen/tools/dodlock.py verify --store {store} --tree {root}")
    return 0


def changes(root: Path, spec: dict, manifest: dict) -> list[str]:
    """Every difference between the tree and the frozen files, one line each."""
    old, new = manifest["files"], frozen_files(root, spec)
    out = [f"changed: {f}" for f in sorted(old.keys() & new.keys()) if old[f] != new[f]]
    out += [f"removed: {f}" for f in sorted(old.keys() - new.keys())]
    out += [f"added: {f}" for f in sorted(new.keys() - old.keys())]
    out += [f"not allowed: {line}" for line in dod_paths.strays(root, spec)]
    marks = {f: n for f in new if (root / f).is_file() and (n := skip_marks(root / f))}
    out += [
        f"more skip marks: {f} has {n}, frozen {manifest['skip_marks'].get(f, 0)}"
        for f, n in sorted(marks.items())
        if n > manifest["skip_marks"].get(f, 0)
    ]
    return out


def disputes(root: Path, spec: dict) -> tuple[list[str], list[str]]:
    """(the requests, what is missing in them) of DOD-CHANGE-REQUEST.md; each `## ` heading starts one request."""
    path = root / REQUEST
    if not path.is_file():
        return [], []
    good, bad = [], []
    text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
    for i, block in enumerate(re.split(r"^## ", text, flags=re.M)[1:], 1):
        got = {f: m[1].strip(" `") for f in FIELDS if (m := re.search(rf"^- {f}:[ \t]*(\S.*)$", block, re.M))}
        missing = [f for f in FIELDS if not got.get(f)]
        file, line = got.get("File", ""), got.get("Line", "")
        if missing:
            bad.append(f"{REQUEST}, request {i}: no {', no '.join(missing)}")
        elif not dod_paths.frozen(file, spec) or not (root / file).is_file():
            bad.append(f"{REQUEST}, request {i}: {file} is not a frozen file; only those need a request")
        elif not line.isdigit() or not 1 <= int(line) <= len((root / file).read_bytes().splitlines()):
            bad.append(f"{REQUEST}, request {i}: {file} has no line {line}")
        else:
            good.append(f"disputed: {file}:{line}: {got['Why it is wrong']} -> {got['What it should say']}")
    return good, bad if good or bad else [f"{REQUEST} holds no request (a `## ` heading and the four fields)"]


def run_checks(root: Path, store: Path, spec: dict, manifest: dict) -> list[str]:
    """Run the checks of the freeze list on a copy of the tree in which the frozen files are the stored ones."""
    with tempfile.TemporaryDirectory(prefix="dodlock-") as tmp:
        tree, junit = Path(tmp) / "tree", Path(tmp) / "junit.xml"
        copy_tree(root, tree, spec)
        for f in dod_paths.tree_files(tree, everything=True):
            if dod_paths.frozen(f, spec):
                (tree / f).unlink()
        shutil.copytree(store / "frozen", tree, dirs_exist_ok=True, symlinks=True)
        python = environment(tree, Path(tmp) / "env", store, spec, manifest["uv"], offline=True)
        env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG", "SYSTEMROOT") if k in os.environ}
        path = [p for p in env.get("PATH", "").split(os.pathsep) if p and not Path(p).resolve().is_relative_to(root)]
        env["PATH"] = os.pathsep.join([str(Path(python).parent), *path])  # not the bin folder of the tree's .venv
        env |= {"PYTHONPATH": str(tree / "src"), "PYTHONNOUSERSITE": "1", "MOCKKIT_NO_SKIPS": "1"}
        out = []
        for check in spec["checks"]:
            cmd = [arg.replace("{junit}", str(junit)) for arg in check]
            print("$ python " + " ".join(cmd), flush=True)
            done = subprocess.run([python, *cmd], cwd=tree, env=env, capture_output=True, text=True)
            if done.returncode != 0:
                tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-15:])
                out.append(f"check failed ({done.returncode}): python {' '.join(cmd)}\n{tail}")
        if junit.exists():  # the counts of the freeze, newer than docs/data/test-counts.json can be
            out += [p for p in run_proof.check_report(junit, tree, manifest["tests"]) if p.startswith("fewer")]
        return out


def verify(root: Path, store: Path, run: bool) -> int:
    if root == HERE or root in HERE.parents:
        print(f"this copy of the tool is in the tree it judges; run {store}/frozen/tools/dodlock.py")
        return 2
    if Path(sys.prefix).resolve().is_relative_to(root):
        print(f"this Python ({sys.prefix}) is in the tree it judges; use {base_python()}, not `uv run`")
        return 2
    manifest = json.loads((store / "manifest.json").read_text(encoding="utf-8"))
    print(f"manifest sha256 {digest(store / 'manifest.json')}, frozen at {manifest['frozen_at']}")
    spec = dod_paths.load(store / "frozen")
    for f, _ in sorted(set(review_files(root, spec).items()) ^ set(manifest["owner_review"].items())):
        print(f"for the owner's review, not frozen: {f}")
    broken = [
        f"the store itself changed: {f}" for f, d in manifest["files"].items() if digest(store / "frozen" / f) != d
    ]
    asked, malformed = disputes(root, spec)
    problems = [*broken, *changes(root, spec, manifest), *malformed]
    if run and not broken:
        failed = run_checks(root, store, spec, manifest)
        if failed and asked and not problems:
            print("\n".join(failed))  # a person decides whether the disputed check is the reason
        else:
            problems += failed
    for line in [*problems, *asked]:
        print(line)
    if problems:
        print("not done")
        return 1
    print("disputed: a person decides, edits the check and freezes again" if asked else "done" if run else "untouched")
    return 3 if asked else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("freeze", "verify"):
        p = commands.add_parser(name)
        p.add_argument("--store", type=Path, required=True, help="folder outside the tree that the agent cannot write")
        p.add_argument("--tree", type=Path, default=Path.cwd(), help="the working tree (default: here)")
        if name == "verify":
            p.add_argument("--run", action="store_true", help="also run the checks on a copy with the frozen files")
    args = parser.parse_args(argv)
    root, store = args.tree.resolve(), args.store.resolve()
    return freeze(root, store) if args.command == "freeze" else verify(root, store, args.run)


if __name__ == "__main__":
    sys.exit(main())
