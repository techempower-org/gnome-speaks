#!/usr/bin/env python3
"""#205: static mechanisms for three CLAUDE.md rules that named none.

A rule is not a state until something goes red when it is broken. These three
are cheap to check from source, so they are checked here:

  A  `log()` is deprecated in GJS -- extension.js / prefs.js must not call a
     bare `log(...)` (console.log/warn/error/debug instead).
  B  pw-record ignores SIGTERM -- any service function that calls
     `.terminate()` must also call `.kill()` (escalate to SIGKILL), the shape
     of `_reap_recorder`. A terminate() with no kill() leaves pw-record alive.
  C  Never a fixed scratch path -- no tracked file under tests/ may hard-code a
     `/tmp/...` or `/var/tmp/...` path in CODE (comments and prose are fine).
     Scratch is per-PID (mktemp / the repo's gitignored tmp/), because two
     agents sharing one fixed dir corrupted each other (2026-09-06).

Each detector has a POSITIVE CONTROL: it is run on a planted violation (and a
planted clean sample) first, and if it cannot see the plant the result is a
setup failure (exit 2), never a pass -- a detector that matches nothing makes
"zero violations" meaningless.

Inputs: GS_SVC_PATH (the service under test; extension.js and prefs.js come
from its directory, or GS_WT). The tests/ tree is this checkout's.
Exit 0 clean, 1 a rule is broken, 2 a file is missing or a control failed.
"""
import ast
import io
import os
import re
import subprocess
import sys
import tokenize

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
SVC_PATH = os.environ.get("GS_SVC_PATH",
                          os.path.join(REPO_ROOT, "gnome-speaks-service.py"))
WT = os.environ.get("GS_WT") or os.path.dirname(os.path.abspath(SVC_PATH))
JS_FILES = [os.path.join(WT, "extension.js"), os.path.join(WT, "prefs.js")]

setup_errors = []
violations = []


# --- A: bare log( in GJS --------------------------------------------------

# `log(` not preceded by an identifier char, `.` or `$` -- so console.log(,
# this._log(, myLog( and $log( are all allowed.
_BARE_LOG = re.compile(r"(?<![\w.$])log\s*\(")


def _strip_js_comments(src):
    """Blank out // and /* */ comments, keeping line numbers. Strings are left
    alone; a `//` inside a string only hides the rest of that line, which can
    only cause a miss, and the positive control covers the common shape."""
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"),
                 src, flags=re.S)
    return re.sub(r"//[^\n]*", "", src)


def bare_log_calls(src):
    out = []
    for n, line in enumerate(_strip_js_comments(src).splitlines(), 1):
        if _BARE_LOG.search(line):
            out.append((n, line.strip()))
    return out


# --- B: terminate() without kill() ----------------------------------------

def _calls_attr(node, name):
    for sub in ast.walk(node):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == name):
            return sub.lineno
    return None


def terminate_without_kill(src):
    out = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        line = _calls_attr(fn, "terminate")
        if line is not None and _calls_attr(fn, "kill") is None:
            out.append((line, fn.name))
    return out


# --- C: fixed /tmp or /var/tmp paths in test code --------------------------

_PY_LIT = re.compile(r"""^[rRbBuUfF]*('{3}|"{3}|'|")/(var/)?tmp(/|\1)""")
_SH_PATH = re.compile(r"""(^|[\s=("':])/(var/)?tmp(/|\b)""")


def fixed_tmp_python(src):
    out = []
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    for i, tok in enumerate(toks):
        if tok.type == tokenize.STRING and _PY_LIT.match(tok.string):
            out.append((tok.start[0], tok.string))
        # 3.12+: f"/tmp/{x}" is FSTRING_START + FSTRING_MIDDLE
        fs = getattr(tokenize, "FSTRING_START", None)
        if (fs is not None and tok.type == fs and i + 1 < len(toks)
                and toks[i + 1].type == tokenize.FSTRING_MIDDLE
                and re.match(r"/(var/)?tmp(/|$)", toks[i + 1].string)):
            out.append((tok.start[0], tok.string + toks[i + 1].string))
    return out


def fixed_tmp_text(src, js=False):
    """Shell / JS: scan code lines only (comment lines are skipped)."""
    if js:
        src = _strip_js_comments(src)
    out = []
    for n, line in enumerate(src.splitlines(), 1):
        if not js and line.lstrip().startswith("#"):
            continue
        if _SH_PATH.search(line):
            out.append((n, line.strip()))
    return out


def tracked_test_files():
    # git only when REPO_ROOT is itself a checkout's top level: an extracted
    # SHA under the repo's tmp/ would otherwise ask the PARENT repo, which
    # lists nothing for that path (measured: 0 files on a baseline run).
    try:
        top = subprocess.run(
            ["git", "-C", REPO_ROOT, "rev-parse", "--show-toplevel"],
            check=True, capture_output=True, text=True).stdout.strip()
        if os.path.realpath(top) != os.path.realpath(REPO_ROOT):
            raise RuntimeError("not a checkout root")
        names = subprocess.run(
            ["git", "-C", REPO_ROOT, "ls-files", "tests"], check=True,
            capture_output=True, text=True).stdout.split()
        return [os.path.join(REPO_ROOT, n) for n in names]
    except Exception:
        out = []
        for d, dirs, files in os.walk(os.path.join(REPO_ROOT, "tests")):
            dirs[:] = [x for x in dirs if x not in ("__pycache__", "tmp")
                       and not x.startswith("run-")]
            out += [os.path.join(d, f) for f in files]
        return out


def scan_file(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    if path.endswith(".py"):
        return fixed_tmp_python(src)
    if path.endswith(".sh"):
        return fixed_tmp_text(src)
    if path.endswith(".js"):
        return fixed_tmp_text(src, js=True)
    return []


# --- positive controls ------------------------------------------------------

def control(name, got_bad, got_good):
    if not got_bad:
        setup_errors.append(f"{name}: detector missed its planted violation")
    if got_good:
        setup_errors.append(f"{name}: detector flagged its clean sample: "
                            f"{got_good}")


control("A bare log(",
        bare_log_calls("function f() {\n    log('x');\n}\n"),
        bare_log_calls("console.log('x'); this._log('y'); // log('z')\n"
                       "/* log('w') */ const myLog = 1; myLog(2);\n"))
control("B terminate without kill",
        terminate_without_kill("def f(p):\n    p.terminate()\n    p.wait()\n"),
        terminate_without_kill("def f(p):\n    p.terminate()\n"
                               "    p.kill()\n"))
control("C fixed tmp (py)",
        fixed_tmp_python("D = '/tmp/audit-repro/state'\n"
                         "E = os.path.join(\"/var/tmp\", 'x')\n"),
        fixed_tmp_python("# '/tmp/x' in a comment\n"
                         "d = tempfile.mkdtemp()\n"
                         "s = 'never /tmp/x here'\n"))
if len(fixed_tmp_python("D = '/tmp/a'\nE = \"/var/tmp\"\n")) != 2:
    setup_errors.append("C fixed tmp (py): did not see both planted literals")
control("C fixed tmp (sh)",
        fixed_tmp_text("STATE=/var/tmp/cancel-repros\nmkdir -p /tmp/x\n"),
        fixed_tmp_text("# never /tmp/x\nd=$(mktemp -d \"$REPO/tmp/r-XXXX\")\n"
                       "find . -path ./tmp -prune\n"))
control("C fixed tmp (js)",
        fixed_tmp_text("const d = '/tmp/rig';\n", js=True),
        fixed_tmp_text("// '/tmp/rig'\nconst d = GLib.dir_make_tmp(null);\n",
                       js=True))


# --- the real scan ----------------------------------------------------------

print(f"service under test: {SVC_PATH}")

for js in JS_FILES:
    if not os.path.isfile(js):
        setup_errors.append(f"missing {js}")
        continue
    with open(js, encoding="utf-8") as fh:
        hits = bare_log_calls(fh.read())
    for n, line in hits:
        violations.append(f"A {os.path.basename(js)}:{n}: bare log(): {line}")
    print(f"  A  {os.path.basename(js)}: {len(hits)} bare log() call(s)")

if not os.path.isfile(SVC_PATH):
    setup_errors.append(f"missing {SVC_PATH}")
else:
    with open(SVC_PATH, encoding="utf-8") as fh:
        svc_src = fh.read()
    hits = terminate_without_kill(svc_src)
    n_term = len(re.findall(r"\.terminate\(\)", svc_src))
    for n, fn in hits:
        violations.append(f"B service:{n}: {fn}() calls terminate() with no "
                          f"kill() escalation (pw-record ignores SIGTERM)")
    print(f"  B  service: {n_term} terminate() call(s), "
          f"{len(hits)} without a kill() escalation")

files = [f for f in tracked_test_files()
         if f.endswith((".py", ".sh", ".js")) and os.path.isfile(f)]
if len(files) < 20:
    # Floor: the tree holds ~110 such files; a near-empty list means the
    # enumeration broke, and a clean scan of nothing is not a pass.
    setup_errors.append(f"C: only {len(files)} test files found under tests/")
n_hits = 0
for f in files:
    for n, what in scan_file(f):
        n_hits += 1
        violations.append(f"C {os.path.relpath(f, REPO_ROOT)}:{n}: fixed "
                          f"scratch path: {what}")
print(f"  C  tests/: {len(files)} files scanned, {n_hits} fixed /tmp path(s)")

if setup_errors:
    for e in setup_errors:
        print(f"!! SETUP FAILURE: {e}")
    sys.exit(2)
if violations:
    for v in violations:
        print(f"  FAIL: {v}")
    print(f"FAIL: {len(violations)} rule violation(s)")
    sys.exit(1)
print("PASS: no bare log(), every terminate() escalates to kill(), "
      "no fixed scratch path in tests/")
