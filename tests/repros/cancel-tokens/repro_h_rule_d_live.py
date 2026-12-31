#!/usr/bin/env python3
"""Rule D, live (Flow 16e74bc6): every speech path claims `_speak_token` before
its audio, and a Stop starts no later chunk.

rule-mechanisms check D reads the source: a function that starts a speech
worker must assign `self._speak_token` first. This suite watches the running
service instead, in-process (the harness: no audio, no network, no D-Bus, no
port 7710). It catches what a source scan cannot: a claim that is made but is
not the token holding the wire when the audio starts, a claim left stale from
an earlier utterance, a chunk that starts after a Stop, and a player started
as a new process outside the speech seam.

The fake TTS plays each utterance as CHUNKS chunks of CHUNK_S seconds, and it
polls the wire between chunks as speech_tts does. At the start of every chunk
it records whether the playback claim (`_speak_token`) is the token that holds
the wire (`_cancels._owner`) and is not cancelled.

PATH shims stand in for every player the engine can start (aplay, pw-cat,
ffplay and the like). Each one logs its name and argv, swallows its input and
exits. No real player can run, so no sound is made.

H0  controls. If either one fails the result is a SETUP FAILURE (exit 2),
    never a pass:
    (a) `aplay` resolves into the shim dir, and the engine's own
        _start_player() puts a line in the shim log;
    (b) a tts() call made with no claim at all is flagged by the claim check.
H1  queue path, D-Bus Stop: three items A1 B1 C1 queued; stop() at A1's
    first chunk. Every chunk start holds the claim, no chunk starts after
    stop() returns, and B1 and C1 never start.
H2  queue path, skip: A2 B2 queued; skip_current() at A2's first chunk. B2
    starts under a NEW token that is the claim, never A2's stale one.
H3  direct path: speak() of D3; stop() at its first chunk. The claim holds
    and no later chunk starts.
H4  no player process was started anywhere in H1-H3 (the shim log stays
    empty).

exit 0 = all hold · 1 = a check is red · 2 = setup failure.
"""
import os
import stat
import sys
import threading
import time

PLAYERS = ("aplay", "paplay", "pw-play", "pw-cat", "ffplay", "mpv", "play",
           "sox", "canberra-gtk-play", "gst-launch-1.0")
CHUNKS, CHUNK_S = 6, 0.06

import harness  # noqa: E402  (sets up the per-PID scratch first)

SHIM_DIR = os.path.join(harness.SCRATCH, "player-shims")
PLAYER_LOG = os.path.join(harness.SCRATCH, "players.log")
os.makedirs(SHIM_DIR, exist_ok=True)
for _p in PLAYERS:
    _f = os.path.join(SHIM_DIR, _p)
    with open(_f, "w", encoding="utf-8") as fh:
        fh.write('#!/bin/sh\nprintf \'%s %s\\n\' "${0##*/}" "$*" >> "$GS_RULE_D_PLAYER_LOG"\n'
                 'exec cat > /dev/null\n')
    os.chmod(_f, stat.S_IRWXU)
os.environ["GS_RULE_D_PLAYER_LOG"] = PLAYER_LOG
os.environ["PATH"] = SHIM_DIR + os.pathsep + os.environ.get("PATH", "")
open(PLAYER_LOG, "w").close()


def players_logged():
    with open(PLAYER_LOG, encoding="utf-8") as fh:
        return [l.rstrip("\n") for l in fh if l.strip()]


def build():
    mod, _events, _inj = harness.load(fake_tts_seconds=CHUNKS * CHUNK_S)
    ref = {"svc": None}
    chunks = []          # dicts: tag, i, t, tok, claimed

    def fake_tts(text, **kw):
        tag = text.split()[0]
        for i in range(CHUNKS):
            if mod.state._cancel_event.is_set():
                return {"spoken": False, "cancelled": True}
            svc = ref["svc"]
            tok = getattr(svc, "_speak_token", None)
            owner = getattr(getattr(svc, "_cancels", None), "_owner", None)
            chunks.append({"tag": tag, "i": i, "t": time.monotonic(), "tok": tok,
                           "claimed": tok is not None and tok is owner and not tok.cancelled})
            end = time.monotonic() + CHUNK_S
            while time.monotonic() < end:
                if mod.state._cancel_event.is_set():
                    return {"spoken": False, "cancelled": True}
                time.sleep(0.005)
        return {"spoken": True}

    harness.isolation.install_fake_tts(mod, fake_tts)
    svc = harness.make_service(mod)
    ref["svc"] = svc
    return mod, svc, chunks


def started(chunks, tag):
    return [c for c in chunks if c["tag"] == tag]


def settle(svc, timeout=5.0):
    return harness.wait_for(lambda: svc._queue_current is None and svc._tts_queue.empty()
                            and svc.current_state == "idle", timeout)


def main():
    print(f"service under test: {harness.SVC_PATH}")
    failures = []

    def check(ok, label):
        print(f"  {'ok  ' if ok else 'FAIL'} {label}")
        if not ok:
            failures.append(label)

    mod, svc, chunks = build()

    # --- H0 (a): the shims are what the engine starts, and they log.
    import shutil
    where = shutil.which("aplay") or ""
    if os.path.dirname(where) != SHIM_DIR:
        print(f"!! SETUP FAILURE: aplay resolves to {where!r}, not the shim dir")
        return 2
    start_player = getattr(mod.speech_tts, "_start_player", None)
    if start_player is None:
        print("!! SETUP FAILURE: the engine has no _start_player to control the shims with")
        return 2
    p = start_player(24000)
    if p is None:
        print("!! SETUP FAILURE: _start_player started nothing")
        return 2
    p.stdin.write(b"\0" * 64)
    p.stdin.close()
    p.wait(10)
    if not harness.wait_for(lambda: players_logged(), 3.0):
        print("!! SETUP FAILURE: the engine's own player start left no line in the shim log")
        return 2
    print(f"  ok   H0a control: the engine's player start was logged: {players_logged()[0][:60]}")
    open(PLAYER_LOG, "w").close()

    # --- H0 (b): an unclaimed playback is seen by the claim check.
    mod.speech_tts.tts("Z0 an unclaimed control")
    z = started(chunks, "Z0")
    if not z or any(c["claimed"] for c in z):
        print(f"!! SETUP FAILURE: the claim check did not flag a tts() with no claim ({len(z)} chunks)")
        return 2
    print(f"  ok   H0b control: a tts() with no claim reads unclaimed ({len(z)} chunks)")
    del chunks[:]

    # --- H1: queue path, D-Bus Stop mid-speech.
    for tag in ("A1", "B1", "C1"):
        svc.enqueue_speech(f"{tag} queued words")
    if not harness.wait_for(lambda: started(chunks, "A1"), 5.0):
        print("!! SETUP FAILURE: the dispatcher never started A1")
        return 2
    svc.stop()
    t_stopped = time.monotonic()
    time.sleep(CHUNKS * CHUNK_S + 0.5)
    a1 = started(chunks, "A1")
    check(all(c["claimed"] for c in a1), f"H1 every chunk of A1 starts under the claim that holds the wire ({len(a1)} chunks)")
    late = [f"{c['tag']}#{c['i']}" for c in chunks if c["t"] > t_stopped]
    check(not late, f"H1 no chunk starts after stop() returned (late: {late or 'none'})")
    check(not started(chunks, "B1") and not started(chunks, "C1"), "H1 B1 and C1 never start")
    settle(svc)

    # --- H2: queue path, skip; the next item gets a fresh claim.
    del chunks[:]
    for tag in ("A2", "B2"):
        svc.enqueue_speech(f"{tag} queued words")
    if not harness.wait_for(lambda: started(chunks, "A2"), 5.0):
        print("!! SETUP FAILURE: the dispatcher never started A2")
        return 2
    a2_tok = started(chunks, "A2")[0]["tok"]
    svc.skip_current()
    harness.wait_for(lambda: started(chunks, "B2"), 5.0)
    b2 = started(chunks, "B2")
    check(bool(b2), "H2 B2 plays after A2 is skipped")
    check(bool(b2) and all(c["claimed"] for c in b2), "H2 every chunk of B2 starts under the claim that holds the wire")
    check(bool(b2) and all(c["tok"] is not a2_tok for c in b2), "H2 B2's claim is a new token, never A2's stale one")
    a2 = started(chunks, "A2")
    check(all(c["claimed"] for c in a2), f"H2 every chunk of A2 starts under the claim ({len(a2)} chunks)")
    settle(svc)

    # --- H3: the direct path.
    del chunks[:]
    svc.speak("D3 direct words")
    if not harness.wait_for(lambda: started(chunks, "D3"), 5.0):
        print("!! SETUP FAILURE: speak() never started D3")
        return 2
    svc.stop()
    t_stopped = time.monotonic()
    time.sleep(CHUNKS * CHUNK_S + 0.5)
    d3 = started(chunks, "D3")
    check(all(c["claimed"] for c in d3), f"H3 every chunk of D3 starts under the claim that holds the wire ({len(d3)} chunks)")
    late = [f"{c['tag']}#{c['i']}" for c in chunks if c["t"] > t_stopped]
    check(not late, f"H3 no chunk starts after stop() returned (late: {late or 'none'})")
    check(len(d3) < CHUNKS, f"H3 the stop cut D3 short ({len(d3)} of {CHUNKS} chunks)")

    # --- H4: no player process anywhere above.
    logged = players_logged()
    check(not logged, f"H4 no player process was started in H1-H3 (logged: {logged[:3] or 'none'})")

    if failures:
        print(f"FAIL: {len(failures)} rule D check(s) red")
        return 1
    print("PASS: every speech path played under its own claim; a Stop started no later chunk; no player process")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        threading.Event().wait(0)
    sys.exit(rc)
