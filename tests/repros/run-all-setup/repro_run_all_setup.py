"""run_all.sh's own contract: engine preflight and per-check stderr.

With no speech-to-cli checkout every check failed on the same import, and the runner
discarded python stderr, so the reds did not say why (2026-12-24, 88 of 101 checks).

A COPY of tests/repros/run_all.sh runs over two stub checks in a per-run scratch tree.
Exit: 0 clean, 1 the defect is present, 2 setup failure.
"""
import atexit
import glob
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
RUNNER = os.path.join(os.path.dirname(HERE), "run_all.sh")
MODULES = ("state", "wyoming", "audio", "stt", "speech_tts")


def write(path, text="", mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)


def engine(path, omit=(), extra=None):
    for name in MODULES:
        if name not in omit:
            write(os.path.join(path, name + ".py"), (extra or {}).get(name, ""))
    os.makedirs(path, exist_ok=True)
    return path


def main():
    if not os.path.isfile(RUNNER):
        print(f"!! SETUP FAILURE: no runner at {RUNNER}")
        return 2
    base = os.path.join(REPO, "tmp", "repros")
    os.makedirs(base, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="run-all-setup.", dir=base)
    atexit.register(shutil.rmtree, scratch, True)

    tree = os.path.join(scratch, "tree")
    repros = os.path.join(tree, "tests", "repros")
    write(os.path.join(tree, "gnome-speaks-service.py"))
    write(os.path.join(repros, "gen_readme.sh"), "#!/usr/bin/env bash\necho ok\n", 0o755)
    shutil.copy(RUNNER, os.path.join(repros, "run_all.sh"))
    write(os.path.join(repros, "stub", "suite.list"), "good.py\nbad.py\n")
    write(os.path.join(repros, "stub", "good.py"),
          "import sys\nprint('PASS: fine')\nprint('QUIET-MARKER', file=sys.stderr)\n")
    write(os.path.join(repros, "stub", "bad.py"),
          "import sys\nfor i in range(40):\n    print(f'trace line {i}', file=sys.stderr)\n"
          "print('BOOM-MARKER', file=sys.stderr)\nsys.exit(1)\n")

    def run(engine_path, home="home"):
        env = {k: v for k, v in os.environ.items() if k not in ("SPEECH_ENGINE_PATH", "GS_SVC_PATH")}
        env["HOME"] = os.path.join(scratch, home)
        if engine_path is not None:
            env["SPEECH_ENGINE_PATH"] = engine_path
        p = subprocess.run(["bash", os.path.join(repros, "run_all.sh")], cwd=scratch, env=env,
                           capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout + p.stderr

    failures = []

    def check(name, ok, out):
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            failures.append(name)
            print("\n".join("      " + ln for ln in out.splitlines()[-12:]), file=sys.stderr)

    def one_setup_line(name, result, *needles):
        rc, out = result
        lines = [ln for ln in out.splitlines() if ln.strip()]
        check(name, rc == 2 and len(lines) == 1 and lines[0].startswith("SETUP FAILURE: ")
              and all(n in lines[0] for n in needles), out)

    gone = os.path.join(scratch, "no-such-engine")
    one_setup_line("E1 engine path missing: one SETUP FAILURE line", run(gone), gone)
    one_setup_line("E2 no SPEECH_ENGINE_PATH: names the default checkout", run(None),
                   os.path.join(scratch, "home", "Projects", "speech-to-cli"))
    one_setup_line("E3 a module is missing: names it",
                   run(engine(os.path.join(scratch, "partial"), omit=("stt",))), "stt.py")
    one_setup_line("E4 a dependency does not import: names it",
                   run(engine(os.path.join(scratch, "nodep"),
                              extra={"audio": "import gs_no_such_dependency\n"})),
                   "gs_no_such_dependency")

    engine(os.path.join(scratch, "eng"))
    rc, out = run("eng")  # relative: the runner resolves it before the suites cd
    logs = glob.glob(os.path.join(tree, "tmp", "run_all-*", "*bad.py*"))
    kept = open(logs[0], encoding="utf-8").read() if len(logs) == 1 else ""
    check("G1 failing check: stderr tail shown, whole stderr kept, passing check silent",
          rc == 1 and "3 checks: 2 pass, 1 fail" in out and "BOOM-MARKER" in out
          and "trace line 0\n" not in out and "trace line 0\n" in kept and "BOOM-MARKER" in kept
          and "QUIET-MARKER" not in out, out)

    shutil.rmtree(os.path.join(tree, "tmp"), True)
    write(os.path.join(repros, "stub", "suite.list"), "good.py\n")
    rc, out = run(os.path.join(scratch, "eng"))
    check("G2 all green: exit 0 and no log directory left behind",
          rc == 0 and "ALL SUITES GREEN" in out
          and not glob.glob(os.path.join(tree, "tmp", "run_all-*")), out)

    if failures:
        print(f"FAIL: {len(failures)} case(s): {', '.join(f.split()[0] for f in failures)}")
        return 1
    print("ALL GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
