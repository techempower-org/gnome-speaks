#!/usr/bin/env python3
"""scripts/install-release.sh: run the service from a release tree, never from a Syncthing working copy.

Everything is fake: a throwaway git origin, a throwaway root and unit dir, and PATH shims for systemctl,
loginctl, curl and busctl that record their calls. No service is touched.

  R1  dry run (no --apply) prints the plan and changes nothing
  R2  --apply clones the sha into <root>/releases/<sha>, points <root>/current at it, writes a drop-in that
      clears and sets ExecStart AND ExecStopPost to current/gnome-speaks-service.py, then daemon-reload
      before restart, and reads State and /talk back
  R3  a busy desk (IdleHint=no) refuses the apply: exit 3, nothing created, no restart
  R4  an unknown sha fails (exit 2) and leaves the previous current symlink alone
  R5  a second apply of another sha moves current and keeps the first release (rollback = re-run with it)
  R6  a dirty working copy is never read: the release holds the committed bytes only

A tree without scripts/install-release.sh is reported as FAILING. exit 0/1.
"""
import os
import subprocess
import sys
import shutil
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WT = os.environ.get("GS_WT") or os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SCRIPT = os.path.join(WT, "scripts", "install-release.sh")
FAILS = []


def check(name, ok, detail=""):
    print(("  ok  : " if ok else "  FAIL: ") + name + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def sh(*a, cwd=None, env=None):
    return subprocess.run(a, cwd=cwd, env=env, capture_output=True, text=True)


def main():
    if not os.path.exists(SCRIPT):
        print("FAIL: this tree has no scripts/install-release.sh")
        return 1
    # derived from this tree, never a fixed path (rule-mechanisms C)
    scratch = os.path.join(WT, "tmp", "repros")
    os.makedirs(scratch, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="gs-release.", dir=scratch)
    import atexit
    atexit.register(shutil.rmtree, tmp, True)
    origin, root, units, shims, log = (os.path.join(tmp, d) for d in ("origin", "root", "units", "bin", "calls.log"))
    for d in (origin, shims):
        os.makedirs(d)
    g = lambda *a: sh("git", "-C", origin, "-c", "user.email=t@t", "-c", "user.name=t", *a)
    g("init", "-q", "-b", "main")
    open(os.path.join(origin, "gnome-speaks-service.py"), "w").write("#!/usr/bin/env python3\nprint('v1')\n")
    g("add", "."); g("commit", "-q", "-m", "one")
    sha1 = g("rev-parse", "HEAD").stdout.strip()
    open(os.path.join(origin, "gnome-speaks-service.py"), "w").write("#!/usr/bin/env python3\nprint('v2')\n")
    g("commit", "-qam", "two")
    sha2 = g("rev-parse", "HEAD").stdout.strip()
    # dirty working copy in origin: must never reach a release
    open(os.path.join(origin, "gnome-speaks-service.py"), "a").write("print('DIRTY')\n")

    def shim(name, body):
        p = os.path.join(shims, name)
        open(p, "w").write("#!/usr/bin/env bash\n" + body)
        os.chmod(p, 0o755)

    shim("systemctl", f'echo "systemctl $*" >> {log}\nexit 0\n')
    shim("curl", f'echo "curl $*" >> {log}\nprintf "%s" "${{FAKE_CURL_CODE:-400}}"\n')
    shim("busctl", f'echo "busctl $*" >> {log}\necho \'s "idle"\'\n')
    shim("loginctl", 'case "$1" in list-sessions) echo "c1 1000 jp seat0";; show-session) '
         'case "$*" in *Type*) echo wayland;; *IdleHint*) echo "${FAKE_IDLE:-yes}";; esac;; esac\n')
    env = dict(os.environ, PATH=shims + ":" + os.environ["PATH"], FAKE_IDLE="yes", GS_RELEASE_HOUR="12")
    base = [SCRIPT, "--repo", origin, "--root", root, "--unit-dir", units]

    r = sh("bash", *base, "--sha", sha1, env=env)
    check("R1 dry run exits 0", r.returncode == 0, r.stderr[-200:])
    check("R1 dry run created nothing", not os.path.exists(root) and not os.path.exists(units))

    r = sh("bash", *base, "--sha", sha1, "--apply", env=env)
    check("R2 apply exits 0", r.returncode == 0, (r.stdout + r.stderr)[-300:])
    rel1 = os.path.join(root, "releases", sha1)
    check("R2 release dir holds the sha", os.path.isfile(os.path.join(rel1, "gnome-speaks-service.py")))
    check("R2 current -> release", os.path.realpath(os.path.join(root, "current")) == os.path.realpath(rel1))
    dropin = os.path.join(units, "gnome-speaks.service.d", "release.conf")
    d = open(dropin).read() if os.path.exists(dropin) else ""
    cur = os.path.join(root, "current", "gnome-speaks-service.py")
    check("R2 drop-in clears then sets ExecStart", "ExecStart=\nExecStart=" + cur in d, d)
    check("R2 drop-in clears then sets ExecStopPost", "ExecStopPost=\nExecStopPost=-" + cur + " --restore-ime" in d, d)
    calls = open(log).read() if os.path.exists(log) else ""
    check("R2 daemon-reload before restart",
          0 <= calls.find("daemon-reload") < calls.find("restart"), calls)
    check("R2 reads State back", "GetState" in calls, calls)
    check("R2 probes /talk", "/talk" in calls, calls)

    open(log, "w").close()
    envb = dict(env, FAKE_IDLE="no")
    r = sh("bash", *base, "--sha", sha2, "--apply", env=envb)
    check("R3 busy desk refused with exit 3", r.returncode == 3, str(r.returncode))
    check("R3 no release created, no restart", not os.path.exists(os.path.join(root, "releases", sha2))
          and "restart" not in open(log).read())

    r = sh("bash", *base, "--sha", "0" * 40, "--apply", env=env)
    check("R4 unknown sha exits 2", r.returncode == 2, str(r.returncode))
    check("R4 current untouched", os.path.realpath(os.path.join(root, "current")) == os.path.realpath(rel1))

    r = sh("bash", *base, "--sha", sha2, "--apply", env=env)
    check("R5 second apply exits 0", r.returncode == 0, (r.stdout + r.stderr)[-300:])
    check("R5 current moved, first release kept",
          os.path.realpath(os.path.join(root, "current")).endswith(sha2) and os.path.isdir(rel1))
    body = open(os.path.join(root, "releases", sha2, "gnome-speaks-service.py")).read()
    check("R6 release holds committed bytes only", "v2" in body and "DIRTY" not in body, body)
    print("FAIL: " + str(FAILS) if FAILS else "PASS: release-tree install behaves (R1-R6)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
