#!/usr/bin/env python3
"""#205: static mechanisms for four CLAUDE.md rules that named none.

A rule is not a state until something goes red when it is broken. These three
are cheap to check from source, so they are checked here:

  A  `log()` is deprecated in GJS -- extension.js / prefs.js must not call a
     bare `log(...)` (console.log/warn/error/debug instead).
  B  pw-record ignores SIGTERM -- any function in the root or scripts/
     sources that calls `.terminate()` or sends SIGTERM must also send SIGKILL
     (the shape of `_reap_recorder`), and no pkill/killall of a recorder
     without -9.
  C  Never a fixed scratch path -- no tracked file under tests/ may hard-code a
     `/tmp/...` or `/var/tmp/...` path in CODE (comments and prose are fine).
     Scratch is per-PID (mktemp / the repo's gitignored tmp/), because two
     agents sharing one fixed dir corrupted each other (2026-09-06).
  D  Every speech path claims `_speak_token`: audio is played only inside the
     speech workers, a function that starts `_speak_worker` / `_talk_worker`
     claims the token first, and the streaming worker claims it itself.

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


# --- B: terminate()/SIGTERM without a SIGKILL ------------------------------

def _signal_of(call):
    """"term" / "kill" for a call that signals a process, else None."""
    if not isinstance(call.func, ast.Attribute):
        return None
    attr = call.func.attr
    on_os = isinstance(call.func.value, ast.Name) and call.func.value.id == "os"
    if attr == "terminate":
        return "term"
    if attr == "kill" and not on_os:
        return "kill"
    if attr == "send_signal" or (on_os and attr in ("kill", "killpg")):
        args = call.args[1:] if on_os else call.args
        sent = " ".join(ast.unparse(a) for a in args)
        if re.search(r"SIGTERM|\b15\b", sent):
            return "term"
        if re.search(r"SIGKILL|\b9\b", sent):
            return "kill"
    return None


def terminate_without_kill(src):
    out = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        seen = {}
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Call) and _signal_of(sub):
                seen.setdefault(_signal_of(sub), sub.lineno)
        if "term" in seen and "kill" not in seen:
            out.append((seen["term"], fn.name))
    return out


# pkill/killall sends SIGTERM unless told otherwise.
_PKILL_REC = re.compile(r"\b(pkill|killall)\b.*\b(pw-record|pw-cat|parec)")


def soft_pkill_recorder(src):
    return [(n, line.strip()) for n, line in enumerate(src.splitlines(), 1)
            if not line.lstrip().startswith(("#", "//"))
            and _PKILL_REC.search(line)
            and not re.search(r"-9\b|KILL", line)]


# --- D: every speech path claims _speak_token ------------------------------
# Playback happens in these functions only; whoever launches one of the two
# workers claims the token first; the streaming worker claims it itself.
_SINK_OWNERS = {"_speak_worker", "_talk_worker", "_stream_conversation_worker",
                "_PreparedSentence"}
_WORKERS = ("_speak_worker", "_talk_worker")
_SINK = re.compile(r"(^speech_tts\.(tts|tts_play|talk_fullduplex)$)|(\.play$)")


def _claims(node):
    """Line numbers of `self._speak_token = <something that is not None>`."""
    return [a.lineno for a in ast.walk(node) if isinstance(a, ast.Assign)
            and any(ast.unparse(t) == "self._speak_token" for t in a.targets)
            and not (isinstance(a.value, ast.Constant) and a.value.value is None)]


def unclaimed_speech(src):
    """(violations [(line, text)], names of the workers/streamer seen)."""
    out, seen = [], set()

    def walk(node, chain):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef,
                               ast.ClassDef)):
                if ch.name == "_stream_conversation_worker":
                    seen.add(ch.name)
                    if not _claims(ch):
                        out.append((ch.lineno, f"{ch.name}() never claims"))
                walk(ch, chain + [ch])
                continue
            if isinstance(ch, ast.Call):
                name = ast.unparse(ch.func)
                if (_SINK.search(name)
                        and not _SINK_OWNERS & {c.name for c in chain}):
                    out.append((ch.lineno, f"{name}() plays audio outside the "
                                           f"speech workers"))
                targets = [ast.unparse(k.value) for k in ch.keywords
                           if k.arg == "target"]
                for worker in _WORKERS:
                    if f"self.{worker}" in [name] + targets:
                        seen.add(worker)
                        owner = chain[-1] if chain else None
                        if not owner or not any(n < ch.lineno
                                                for n in _claims(owner)):
                            out.append((ch.lineno, f"{worker} started with no "
                                                   f"earlier claim"))
            walk(ch, chain)

    walk(ast.parse(src), [])
    return out, seen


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
for planted in ("p.send_signal(signal.SIGTERM)", "os.kill(p.pid, signal.SIGTERM)",
                "os.killpg(g, 15)"):
    control(f"B {planted}", terminate_without_kill(f"def f(p):\n    {planted}\n"),
            terminate_without_kill(f"def f(p):\n    {planted}\n"
                                   "    os.kill(p.pid, signal.SIGKILL)\n"))
control("B pkill",
        soft_pkill_recorder('subprocess.run(["pkill", "pw-record"])\n'),
        soft_pkill_recorder("# pkill pw-record\npkill -9 pw-record\n"))
_OK_D = ("class S:\n    def speak(self):\n        self._speak_token = t\n"
         "        Thread(target=self._speak_worker)\n"
         "    def _speak_worker(self):\n        speech_tts.tts(x)\n")
for label, planted in (
        ("new playback site", "class S:\n    def beep(self):\n        speech_tts.tts(x)\n"),
        ("no claim", _OK_D.replace("self._speak_token = t", "pass")),
        ("claim of None", _OK_D.replace("token = t", "token = None")),
        ("claim after launch", "class S:\n    def f(self):\n        self._talk_worker()\n"
                               "        self._speak_token = t\n"),
        ("streamer", "class S:\n    def _stream_conversation_worker(self):\n"
                     "        item.play()\n")):
    control(f"D {label}", unclaimed_speech(planted)[0],
            unclaimed_speech(_OK_D)[0])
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
    sources = [SVC_PATH] + sorted(
        os.path.join(d, f) for d in (WT, os.path.join(WT, "scripts"))
        if os.path.isdir(d) for f in os.listdir(d)
        if f.endswith((".py", ".sh", ".js"))
        and os.path.join(d, f) != SVC_PATH
        and f != os.path.basename(SVC_PATH))
    n_soft = 0
    for path in sources:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        name = os.path.relpath(path, WT)
        if path == SVC_PATH or path.endswith(".py"):
            for n, fn in terminate_without_kill(src):
                n_soft += 1
                violations.append(f"B {name}:{n}: {fn}() sends SIGTERM with no "
                                  f"SIGKILL escalation (pw-record ignores it)")
        for n, line in soft_pkill_recorder(src):
            n_soft += 1
            violations.append(f"B {name}:{n}: pkill/killall of a recorder "
                              f"without -9: {line}")
    print(f"  B  {len(sources)} source file(s), {n_soft} unescalated SIGTERM(s)")

    hits, seen = unclaimed_speech(svc_src)
    for n, what in hits:
        violations.append(f"D service:{n}: {what} (_speak_token fences "
                          f"playback cleanup)")
    missing = set(_WORKERS + ("_stream_conversation_worker",)) - seen
    if missing:
        setup_errors.append(f"D: never saw {sorted(missing)}; renamed? the "
                            f"rule would be checking nothing")
    print(f"  D  service: {len(seen)} speech worker(s) seen, "
          f"{len(hits)} unclaimed path(s)")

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
print("PASS: no bare log(), every SIGTERM escalates to SIGKILL, "
      "no fixed scratch path in tests/, every speech path claims _speak_token")
