"""The four IBus checks on a host without the IBus typelib (gir1.2-ibus-1.0).

They failed there with IndexError / NameError / wrong verdicts (2026-12-24), which
reads as a product regression. Each must print one SETUP FAILURE line and exit 2.

The typelib is hidden by a sitecustomize.py in a per-run scratch dir that makes
gi.require_version("IBus") raise, as it does when the package is absent.
Exit: 0 clean, 1 the defect is present, 2 setup failure.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
CHECKS = ("verify_ibus_injector.py", "repro_derive_cache.py",
          "repro_no_global_engine_noise.py", "repro_fake_context_fallback.py")
WANT = "!! SETUP FAILURE: IBus typelib (gir1.2-ibus-1.0) not importable"
HIDE = """import gi
_real = gi.require_version


def require_version(namespace, version):
    if namespace == "IBus":
        raise ValueError("Namespace IBus not available")
    return _real(namespace, version)


gi.require_version = require_version
"""


def main():
    base = os.path.join(REPO, "tmp", "repros")
    os.makedirs(base, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="no-typelib.", dir=base)
    atexit.register(shutil.rmtree, scratch, True)
    with open(os.path.join(scratch, "sitecustomize.py"), "w", encoding="utf-8") as f:
        f.write(HIDE)
    env = dict(os.environ, PYTHONPATH=scratch)

    # control: the hiding must take in a child, or every verdict below is blind
    probe = subprocess.run([sys.executable, "-c", "import gi; gi.require_version('IBus', '1.0')"],
                           env=env, capture_output=True, text=True, timeout=60)
    if "Namespace IBus not available" not in probe.stderr:
        print("!! SETUP FAILURE: could not hide the IBus typelib from a child python")
        return 2

    bad = []
    for name in CHECKS:
        p = subprocess.run([sys.executable, os.path.join(HERE, name)], cwd=HERE, env=env,
                           capture_output=True, text=True, timeout=60)
        ok = p.returncode == 2 and p.stdout.strip().splitlines() == [WANT]
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: rc={p.returncode}")
        if not ok:
            bad.append(name)
    if bad:
        print(f"FAIL: {len(bad)} of {len(CHECKS)} checks do not report the missing typelib")
        return 1
    print("ALL GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
