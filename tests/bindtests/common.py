#!/usr/bin/env python3
#
# common.py — shared harness for the Haiku-PyAPI binding tests (run where the
# bindings are built).
#
# Tests run against the SYMLINK FARM (/boot/home/prefixrun/Be -> the shared
# build dir), NOT /boot/home/Be — so a rebuilt .so is picked up without a
# re-copy, and tests never shadow each other. Import order matters (base
# modules first): use closure() for anything with cross-module bases.
#
# No pytest in the build environment (no pip): each test file is a plain
# script printing JSON result lines + an exit code; run_all.py aggregates.
#
import importlib
import json
import os
import re
import subprocess
import sys
import types

# Configuration (env-overridable; defaults match the standard layout —
# the suite dir is otherwise self-contained and relocatable):
#   BE_PKG_DIR           the Be package dir to import (the .so farm)
#   BINDTESTS_SCRATCH    scratch dir for test files
#   BINDTESTS_ENV        alternate .env location (default: ./.env)
#   PYAPI_BINDINGS       bindings source tree (selectmods analysis)
#   PYAPI_STOCK_INIT     stock import-order file
#   PYAPI_BUDGET         budget.py for selectmods --budget
#   PYAPI_SELECTMODS_DIR fallback dir for selectmods.py
#
# .env support: stdlib-only loader (no pip/python-dotenv in the build env).
# Precedence is the dotenv standard: values already in the environment
# ALWAYS win over .env entries.
HERE = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    for path in (os.environ.get("BINDTESTS_ENV"),
                 os.path.join(HERE, ".env")):
        if path and os.path.isfile(path):
            for line in open(path, errors="replace"):
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                os.environ.setdefault(k, v)   # env wins over .env
            break


_load_dotenv()

def _default_farm():
    p = "/boot/home/prefixrun/Be"
    return p if os.path.isdir(p) else "/boot/home/Be"

FARM = os.environ.get("BE_PKG_DIR", _default_farm())
SCRATCH = os.environ.get("BINDTESTS_SCRATCH", os.path.join(HERE, "scratch"))

os.makedirs(SCRATCH, exist_ok=True)

RESULTS = []
ABSENT = set()          # module names whose .so isn't in FARM (not built)


class Absent(Exception):
    """a row used a module that didn't build (an _Absent sentinel) → ABSENT."""
    def __init__(self, name):
        self.name = name
        super().__init__(name)


class Skip(Exception):
    """raised from a check() body to record the row SKIP (e.g. it needs a live
    resource unavailable headless); check() routes it to skip()."""
    pass


class _Absent:
    """sentinel bound for a name whose module didn't build (see bind_names);
    using it — calling, attribute access, comparing, hashing — raises Absent so
    the row is reported ABSENT, not a crash or a silent mis-comparison. The
    dunders are defined explicitly (special methods are looked up on the type,
    not via __getattr__)."""
    def __init__(self, name): self.name = name
    def __call__(self, *a, **k): raise Absent(self.name)
    def __getattr__(self, k): raise Absent(self.name)
    def __eq__(self, other): raise Absent(self.name)
    def __ne__(self, other): raise Absent(self.name)
    def __hash__(self): raise Absent(self.name)


def load(mods):
    """Seed an empty Be package over the farm; import each module that has a
    built `.so` — a module that didn't build is recorded in ABSENT (not
    imported, not fatal). -> the Be package (present modules' public names)."""
    global ABSENT
    ABSENT = set()
    pkg = types.ModuleType("Be")
    pkg.__path__ = [FARM]
    sys.modules["Be"] = pkg
    for m in mods:
        if not os.path.isfile(os.path.join(FARM, m + ".so")):
            ABSENT.add(m)
            continue
        mod = importlib.import_module("Be." + m)
        for k, v in vars(mod).items():
            if not k.startswith("_"):
                setattr(pkg, k, v)
    return pkg


def bind_names(Be, names):
    """Bind a whitespace-separated list of `names` for the caller: present
    ones from Be, absent ones as _Absent sentinels (so a module that didn't
    build doesn't crash the file's import). Use:
        globals().update(common.bind_names(Be, "BNode BFile B_OK ..."))"""
    return {n: (getattr(Be, n) if hasattr(Be, n) else _Absent(n)) for n in names.split()}


def absent(name, why):
    RESULTS.append({"test": name, "status": "ABSENT", "detail": why})


def closure(*wanted):
    """selectmods.analyze() dependency closure, stock-ordered.
    `wanted` may be module names OR C++ class names (resolved via the
    analyzer's type map)."""
    # selectmods sits with the suite; fall back to the traditional location
    # (or PYAPI_SELECTMODS_DIR) for deployments without the copy.
    for d in (HERE, os.environ.get("PYAPI_SELECTMODS_DIR", "/boot/home")):
        if d not in sys.path:
            sys.path.insert(0, d)
    import selectmods
    found, deps, order, stock, cls_map = selectmods.analyze()
    resolved = []
    for w in wanted:
        if w in found:
            resolved.append(w)
        elif w in cls_map:
            resolved.append(cls_map[w])
    got, stack = set(), list(resolved)
    while stack:
        m = stack.pop()
        if m in got:
            continue
        got.add(m)
        stack.extend(deps.get(m, ()))
    return sorted(got, key=lambda m: order.get(m, 9999))


# --------------------------------------------------------------------------
# Import discipline.
#
# Two facts shape how the suite imports the farm; both are properties of
# the bindings, not workarounds:
#   - imports must follow the dependency CLOSURE: a type's base module
#     must load first (AppFileInfo needs NodeInfo's BNodeInfo registered).
#     Anything cross-module uses closure() for the order.
#   - a FAILED import leaves partial C++ registrations behind and poisons
#     the process against re-importing that module (or anything sharing
#     its types) — so every suite runs in its own child process, and a
#     module that fails to import is REPORTED, never retried.
#
# History: pybind11 <= 3.0.1 allocated a TSS (pthread) key per module
# init. Haiku's CPython pool (~507 keys; Linux ~1024) then capped one
# process at ~120 modules, and the next import ABORTED the interpreter
# ("could not initialize the TSS key") — which is why an adaptive
# strategy layer (measured pool, per-module fallback children) once lived
# here. pybind11 >= 3.0.2 (upstream #5834) moved internals to
# thread_local, a full 200-module farm imports in one process, and the
# strategy layer retired with the wall (Haiku-PyAPI 72cc169 moved the
# pin; measured on beta6, 2026-12-07).


def check(name, fn):
    """Run one assertion group; record {test, status, detail}. Status is
    derived from the outcome of fn(): a return → PASS, a raised Skip → SKIP,
    Absent (a row that touched a module that didn't build) → ABSENT,
    AssertionError → FAIL, any other exception → ERROR — so one bad row doesn't
    take down the rest."""
    try:
        detail = fn()
    except Skip as e:
        return skip(name, str(e))
    except Absent as e:
        return absent(name, "not built: %s" % e.name)
    except AssertionError as e:
        return fail(name, str(e))
    except BaseException as e:
        return error(name, "%s: %s" % (type(e).__name__, e))
    RESULTS.append({"test": name, "status": "PASS", "detail": detail or ""})


def skip(name, why):
    RESULTS.append({"test": name, "status": "SKIP", "detail": why})


def fail(name, detail):
    """Record a FAIL row directly — the absent()/skip() counterpart for FAIL,
    for when the outcome is known without a check() body to run. (Keeps the
    same [:300] bound check() applies to a failed body's message.)"""
    RESULTS.append({"test": name, "status": "FAIL", "detail": str(detail)[:300]})


def error(name, detail):
    """Record an ERROR row directly — fail()'s counterpart for ERROR (an
    unexpected exception, as opposed to an assertion failure)."""
    RESULTS.append({"test": name, "status": "ERROR", "detail": str(detail)[:300]})


# object-repr memory addresses (`<... object at 0x7f…>`) vary run to run but
# carry no signal; normalize them so the report (and the baseline pinned from
# it) is deterministic.
_OBJADDR_RE = re.compile(r"object at 0x[0-9a-f]+")


def report(suite):
    for r in RESULTS:
        r = dict(r)
        d = str(r.get("detail", ""))
        d = _OBJADDR_RE.sub("object at 0x…", d)
        r["detail"] = " ".join(d.split())  # single-line
        print("JSON " + json.dumps({"suite": suite, **r}))
    c = lambda s: sum(1 for r in RESULTS if r["status"] == s)
    print("SUMMARY %s: %d pass, %d fail, %d error, %d absent, %d skip" %
          (suite, c("PASS"), c("FAIL"), c("ERROR"), c("ABSENT"), c("SKIP")))
    return 1 if (c("FAIL") or c("ERROR")) else 0


def scratch_file(name, data=b""):
    p = os.path.join(SCRATCH, name)
    with open(p, "wb") as f:
        f.write(data)
    return p
