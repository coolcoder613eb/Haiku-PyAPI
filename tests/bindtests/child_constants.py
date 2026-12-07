#!/usr/bin/env python3
# child_constants.py — the Python side of the constants sweep: ONE process
# imports the whole union closure (dependency-ordered) and dumps each
# module's constant values/types at runtime. A failed import poisons the
# process for THAT module's re-import, so it is reported and skipped,
# never retried — the parent turns each failure into an honest FAIL row.
# (Pre-pybind11-3.0.2 there was also a TSS-key wall that forced per-module
# children; see the history note in common.py. pybind11 >= 3.0.2 imports
# the full farm in one process, so this child does exactly that.)
#
# Usage:
#   python3 child_constants.py chunk '<json [modules]>' '<json {mod: [names]}>'
# Prints one JSON line:
#   {"loaded": [...], "failed": {mod: "Exc: msg"}, "results": {mod: rows}}
# typeclass: T = the C "integral" class — int (bool included) and pybind
#            enum instances (int()-extractable), S = str, F = float,
#            C = anything else (a C++ composite on the emitter side —
#            matched by typeclass only), MISSING = not in the module.
import importlib
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common                # FARM lives here

FARM = common.FARM


def try_load(mods):
    pkg = types.ModuleType("Be")
    pkg.__path__ = [FARM]
    sys.modules["Be"] = pkg
    for m in mods:
        mod = importlib.import_module("Be." + m)
        for k, v in vars(mod).items():
            # dunders only: _VIEW_TOP_ & co. are real m.attr exports
            if k.startswith("__") and k.endswith("__"):
                continue
            setattr(pkg, k, v)
    return pkg


def dump_rows(Be, names):
    res = []
    for n in names:
        if not hasattr(Be, n):
            res.append([n, "MISSING", None])
        else:
            v = getattr(Be, n)
            if isinstance(v, str):
                res.append([n, "S", v])
            elif isinstance(v, int):       # bool is an int subclass: T, as in C
                res.append([n, "T", str(int(v))])
            elif isinstance(v, float):
                res.append([n, "F", repr(v)])
            else:
                try:
                    # pybind enum_ instances (e.g. BSpacing values auto-exported
                    # to module scope by .value()) are integral in C
                    res.append([n, "T", str(int(v))])
                except BaseException:
                    res.append([n, "C", repr(v)[:40]])
    return res


if sys.argv[1] != "chunk":
    sys.stderr.write("usage: child_constants.py chunk '<json [modules]>' "
                     "'<json {mod: [names]}>'\n")
    sys.exit(2)

# ONE process imports the WHOLE union closure, dependency-ordered by the
# parent's common.closure(). A failed import is recorded and the sweep
# continues (most unrelated modules still import cleanly); a failure that
# truly poisons the process loses the remainder, and the parent reports
# those modules as import failures — no fallback children exist anymore.
union = json.loads(sys.argv[2])
names_by_mod = json.loads(sys.argv[3])
results, failed = {}, {}
for m in union:
    try:
        try_load([m])     # the Be package persists across try_load calls
        results[m] = dump_rows(sys.modules["Be"], names_by_mod[m])
    except BaseException as e:
        failed[m] = "%s: %s" % (type(e).__name__, str(e)[:120])
print("JSON " + json.dumps({"loaded": list(results),
                            "failed": failed,
                            "results": results}))
