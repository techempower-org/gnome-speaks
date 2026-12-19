#!/usr/bin/env bash
# install-release.sh -- run gnome-speaks-service from a RELEASE TREE, not from a working copy.
#
# The desktop's ~/Projects/gnome-speaks is a Syncthing working copy that holds its owner's uncommitted
# edits: nothing pulls, resets or copies over it. This script clones the repo at ONE sha into
# <root>/releases/<sha>, points <root>/current at it, and repoints the systemd user unit with a drop-in
# (ExecStart AND ExecStopPost, which restores the IME and must run the same tree). Releases are kept, so a
# rollback is re-running with an earlier sha.
#
#   scripts/install-release.sh --sha <40-hex|ref>            dry run: print the plan, change nothing
#   scripts/install-release.sh --sha <sha> --apply           do it, restart the service, read State and /talk back
#
# Options: --repo URL (default: this clone's origin) --root DIR (default ~/srv/wt/gnome-speaks)
#          --unit-dir DIR (default ~/.config/systemd/user) --ignore-desk-guards (skip the checks below)
# Guards on --apply: the desktop session must read IdleHint=yes and the hour must be 07-19 (daylight);
# otherwise exit 3 with nothing changed. Exit 2: bad sha or failed clone. Exit 4: read-back failed.
set -euo pipefail

REPO="" ROOT="$HOME/srv/wt/gnome-speaks" UNITDIR="$HOME/.config/systemd/user" SHA="" APPLY=0 GUARDS=1
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2;;
    --root) ROOT="$2"; shift 2;;
    --unit-dir) UNITDIR="$2"; shift 2;;
    --sha) SHA="$2"; shift 2;;
    --apply) APPLY=1; shift;;
    --ignore-desk-guards) GUARDS=0; shift;;
    -h|--help) sed -n '2,17p' "$0"; exit 0;;
    *) echo "install-release: unknown argument $1" >&2; exit 2;;
  esac
done
[ -n "$SHA" ] || { echo "install-release: --sha is required" >&2; exit 2; }
[ -n "$REPO" ] || REPO="$(git -C "$(dirname "$(realpath "$0")")/.." remote get-url origin)"

# Resolve the sha against the repo BEFORE anything is created.
FULL="$SHA"
if ! printf '%s' "$SHA" | grep -Eq '^[0-9a-f]{40}$'; then
  FULL="$(git ls-remote "$REPO" "$SHA" | awk 'NR==1{print $1}')"
fi
printf '%s' "$FULL" | grep -Eq '^[0-9a-f]{40}$' || { echo "install-release: cannot resolve $SHA in $REPO" >&2; exit 2; }
REL="$ROOT/releases/$FULL"
DROPIN="$UNITDIR/gnome-speaks.service.d/release.conf"
EXE="$ROOT/current/gnome-speaks-service.py"

if [ "$APPLY" -ne 1 ]; then
  echo "plan (dry run, nothing changed):"
  echo "  clone $REPO at $FULL -> $REL"
  echo "  $ROOT/current -> releases/$FULL"
  echo "  drop-in $DROPIN: ExecStart=$EXE ; ExecStopPost=-$EXE --restore-ime"
  echo "  systemctl --user daemon-reload && restart gnome-speaks.service, then read State and /talk back"
  exit 0
fi

if [ "$GUARDS" -eq 1 ]; then
  hour="${GS_RELEASE_HOUR:-$(date +%H)}"; hour=$((10#$hour))
  if [ "$hour" -lt 7 ] || [ "$hour" -ge 20 ]; then echo "install-release: refused, not daylight (hour $hour)" >&2; exit 3; fi
  idle=no
  for s in $(loginctl list-sessions --no-legend | awk '{print $1}'); do
    [ "$(loginctl show-session "$s" -p Type --value)" = wayland ] || continue
    [ "$(loginctl show-session "$s" -p IdleHint --value)" = yes ] && idle=yes
  done
  [ "$idle" = yes ] || { echo "install-release: refused, desk session IdleHint is not yes" >&2; exit 3; }
fi

mkdir -p "$ROOT/releases"
if [ ! -d "$REL" ]; then
  tmp="$ROOT/releases/.tmp-$FULL.$$"
  trap 'rm -rf "${tmp:?}"' EXIT
  git clone --quiet "$REPO" "$tmp" || { echo "install-release: clone failed" >&2; exit 2; }
  git -C "$tmp" checkout --quiet --detach "$FULL" || { echo "install-release: no such commit $FULL" >&2; exit 2; }
  [ "$(git -C "$tmp" rev-parse HEAD)" = "$FULL" ] || { echo "install-release: checked-out head is not $FULL" >&2; exit 2; }
  mv "$tmp" "$REL"
  trap - EXIT
fi
ln -sfn "releases/$FULL" "$ROOT/current.new"
mv -T "$ROOT/current.new" "$ROOT/current"

mkdir -p "$(dirname "$DROPIN")"
cat > "$DROPIN" <<UNIT
# Written by scripts/install-release.sh: the service runs from a release tree, not the working copy.
[Service]
ExecStart=
ExecStart=$EXE
ExecStopPost=
ExecStopPost=-$EXE --restore-ime
UNIT

systemctl --user daemon-reload
systemctl --user restart gnome-speaks.service

# Read-back: State over D-Bus, and POST /talk answers (a 400 for an empty body is "route exists"; 404 is not).
state=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  state="$(busctl --user call org.gnome.Speaks /org/gnome/Speaks org.gnome.Speaks GetState 2>/dev/null || true)"
  [ -n "$state" ] && break
  sleep 1
done
[ -n "$state" ] || { echo "install-release: read-back failed, no GetState answer" >&2; exit 4; }
code="$(curl -s -m 5 -K "$HOME/.config/gnome-speaks/curl.conf" -o /dev/null -w '%{http_code}' \
  -X POST http://127.0.0.1:7710/talk -H 'Content-Type: application/json' -d '{}' || true)"
[ "$code" != 404 ] && [ -n "$code" ] || { echo "install-release: POST /talk answered '$code'" >&2; exit 4; }
echo "installed $FULL: State=$state ; POST /talk probe http=$code ; service runs $EXE"
