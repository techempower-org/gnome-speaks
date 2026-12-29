#!/usr/bin/env python3
"""Speech expiry (Sen 2026-12-27 08:2x, Flow 6960b195): a queued utterance can carry an expiry. A dictation, a
pause or a call can HOLD the queue; an alarm that waited behind that hold then played late, saying something no
longer true. An expired item is dropped and counted, never played. An item with no expiry is unchanged.

POST /speak takes ONE of
  expires_at   unix seconds (a number), or ISO 8601 WITH an offset ("2026-12-27T08:30:00-08:00")
  expires_in   seconds from now (a number > 0, at most 86400)
Both at once, a bool, a non-finite number or an ISO time without an offset -> 400.

  X1  validation: both -> 400; expires_in 0 / -1 / true / "5" / 86401 / NaN -> 400; expires_at "soon" / naive ISO
      / true -> 400; the 400s enqueue nothing and count nothing
  X2  already expired at the door: 410, nothing enqueued, counted (GET /queue "expired"); a dry run gets the same
      410 and counts nothing
  X3  held by a dictation: an item with expires_in 0.4 queued during the hold never plays; once expired it leaves
      the pending list WHILE the hold lasts; outcome "expired"; counted. A sibling with no expiry, queued behind
      it, plays when the hold lifts (the control: the hold itself is what we think it is)
  X4  held by a pause: the same, with an ISO expires_at (offset form)
  X5  not expired: an item with expires_in 30 plays normally (outcome "done"); GET /queue showed its expires_at
      while pending, and POST /speak echoed it
  X6  enqueue_speech(expires_at=) is the seam the spell/HTTP paths share: an expired one queued in-process is
      dropped at dequeue, never played
  X7  no hold: an item that expires while 4 others play ahead of it is dropped at dequeue
  X8  after X7 the service is idle again: the last played item suppressed idle (X7's item was still queued), and
      dropping that item at dequeue must not leave the empty service "speaking" (CodeRabbit on #220)
  X9  the same when the HOLD-TIME sweep drops that last item: idle comes back (CodeRabbit r2 on #220)
  X10 a newer owner that claimed "speaking" but has not published its token yet keeps "speaking": the hand-back
      is fenced by the claim, not by the token alone (CodeRabbit r2 on #220)

A tree without the field reports FAILING (the item plays late). exit 0/1.
"""
import datetime
import http.client
import http.server
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "cancel-tokens"))
import harness  # noqa: E402

FAILS = []


def check(label, ok, msg):
    print(f"    {'ok  ' if ok else 'FAIL'}: {label} {msg}")
    if not ok:
        FAILS.append(label)


def wait_for(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def serve(mod, svc):
    mod.SpeechHTTPHandler.service = svc
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mod.SpeechHTTPHandler)
    port = srv.server_address[1]
    assert port != 7710
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def req(method, path, payload=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps(payload).encode() if payload is not None else None
        c.request(method, path, body=body, headers={"Content-Type": "application/json"})
        r = c.getresponse(); out = json.loads(r.read()); c.close()
        return r.status, out
    return srv, req


def recent(svc, item_id):
    for e in list(svc._queue_recent):
        if e.get("id") == item_id:
            return e.get("outcome")
    return None


def started(events, word):
    return any(e[0] == "start" and e[1] == word for e in events)


def main():
    print(f"service under test: {harness.SVC_PATH}")
    mod, events, _inj = harness.load(fake_tts_seconds=0.2)
    svc = harness.make_service(mod)
    srv, req = serve(mod, svc)

    def expired_count():
        return req("GET", "/queue")[1].get("expired")

    def pending_ids():
        return [p["id"] for p in req("GET", "/queue")[1].get("pending", [])]

    # ---- X1 validation ---------------------------------------------------------------
    depth0 = svc._tts_queue.qsize()
    bad = [{"expires_at": time.time() + 60, "expires_in": 60},
           {"expires_in": 0}, {"expires_in": -1}, {"expires_in": True}, {"expires_in": "5"},
           {"expires_in": 86401}, {"expires_in": float("nan")},
           {"expires_at": "soon"}, {"expires_at": "2026-12-27T08:30:00"}, {"expires_at": True},
           {"expires_in": 10 ** 400}, {"expires_at": 10 ** 400}]   # too big for a float: 400, never a 500
    codes = []
    for extra in bad:
        body = {"text": "Bad expiry", "source": "repro", **extra}
        try:
            status, _out = req("POST", "/speak", body)
        except ValueError:          # json.dumps(NaN) is allowed; keep the case honest if it is not
            status = None
        codes.append(status)
    check("X1", all(c == 400 for c in codes), f"every malformed expiry -> 400 ({codes})")
    check("X1", svc._tts_queue.qsize() == depth0 and not started(events, "Bad"),
          "the 400s enqueued and played nothing")
    check("X1", expired_count() in (0, None) and expired_count() is not None,
          f"GET /queue carries an 'expired' count, 0 so far ({expired_count()!r})")

    # ---- X2 already expired at the door --------------------------------------------------
    status, out = req("POST", "/speak", {"text": "Stale alarm", "source": "repro",
                                         "expires_at": time.time() - 5, "dry_run": True})
    check("X2", status == 410 and expired_count() == 0, f"dry run, past expiry -> {status}, counted nothing")
    status, out = req("POST", "/speak", {"text": "Stale alarm", "source": "repro",
                                         "expires_at": time.time() - 5})
    time.sleep(0.4)
    check("X2", status == 410 and not started(events, "Stale") and expired_count() == 1,
          f"past expiry -> {status} {out}, not played, counted ({expired_count()!r})")

    # ---- X3 held by a dictation ----------------------------------------------------------------
    svc._hold_user_speech()
    s1, o1 = req("POST", "/speak", {"text": "Dictation alarm", "source": "repro", "expires_in": 0.4})
    s2, o2 = req("POST", "/speak", {"text": "Control line", "source": "repro2"})
    check("X3", s1 == 200 and s2 == 200, f"both queued during the hold ({s1}, {s2})")
    a, b = o1.get("id"), o2.get("id")
    gone = wait_for(lambda: a not in pending_ids(), 3.0)
    check("X3", gone and b in pending_ids() and not started(events, "Dictation"),
          f"expired item left the queue DURING the hold, the control still waits (pending={pending_ids()})")
    svc._release_user_speech()
    played = wait_for(lambda: recent(svc, b) == "done", 5.0)
    check("X3", played and started(events, "Control") and not started(events, "Dictation"),
          f"after the hold: control played, the expired item never did (events={[e[1] for e in events]})")
    check("X3", recent(svc, a) == "expired" and expired_count() == 2,
          f"outcome {recent(svc, a)!r}, expired count {expired_count()!r}")
    wait_for(lambda: svc.current_state == "idle", 3.0)

    # ---- X4 held by a pause (ISO with offset) ----------------------------------------------------
    mod.state._pause_event.set()
    try:
        soon = (datetime.datetime.now().astimezone() + datetime.timedelta(seconds=0.5)).isoformat()
        s1, o1 = req("POST", "/speak", {"text": "Paused alarm", "source": "repro", "expires_at": soon})
        a = o1.get("id")
        check("X4", s1 == 200, f"ISO expiry with offset accepted ({s1} {o1})")
        gone_paused = wait_for(lambda: a not in pending_ids(), 3.0)
    finally:
        mod.state._pause_event.clear()
    check("X4", gone_paused, "the expired item left the queue WHILE the pause lasted (the hold sweep, not the dequeue)")
    time.sleep(0.6)
    check("X4", recent(svc, a) == "expired" and not started(events, "Paused") and expired_count() == 3,
          f"paused item expired, not played (outcome {recent(svc, a)!r}, count {expired_count()!r})")

    # ---- X5 not expired: plays as before ----------------------------------------------------------
    svc._hold_user_speech()
    s1, o1 = req("POST", "/speak", {"text": "Fresh alarm", "source": "repro", "expires_in": 30})
    a = o1.get("id")
    q = req("GET", "/queue")[1]
    row = next((p for p in q.get("pending", []) if p["id"] == a), {})
    want = o1.get("expires_at")
    check("X5", s1 == 200 and isinstance(want, (int, float)) and abs(want - (time.time() + 30)) < 5
          and row.get("expires_at") == want,
          f"POST echoed expires_at and GET /queue lists it ({o1.get('expires_at')!r}, {row.get('expires_at')!r})")
    svc._release_user_speech()
    played = wait_for(lambda: recent(svc, a) == "done", 5.0)
    check("X5", played and started(events, "Fresh") and expired_count() == 3,
          f"an unexpired item plays (outcome {recent(svc, a)!r})")
    wait_for(lambda: svc.current_state == "idle", 3.0)

    # ---- X6 the in-process seam ---------------------------------------------------------------------
    try:
        svc._hold_user_speech()
        item_id, _p, _d = svc.enqueue_speech("Seam alarm", source="repro", expires_at=time.time() + 0.2)
        time.sleep(0.5)
        svc._release_user_speech()
        wait_for(lambda: recent(svc, item_id) is not None, 3.0)
        check("X6", recent(svc, item_id) == "expired" and not started(events, "Seam"),
              f"enqueue_speech(expires_at=) dropped, not played (outcome {recent(svc, item_id)!r})")
    except TypeError as exc:
        svc._release_user_speech()
        check("X6", False, f"enqueue_speech has no expires_at ({exc})")

    # ---- X7 expired behind ordinary speech, no hold ---------------------------------------------------
    # Only the dequeue check sees this one: nothing holds the queue, so the hold-loop sweep never runs.
    wait_for(lambda: svc.current_state == "idle" and svc._tts_queue.qsize() == 0, 3.0)
    ahead = [req("POST", "/speak", {"text": f"Ahead{n} line", "source": f"q{n}"})[1].get("id") for n in range(4)]
    s1, o1 = req("POST", "/speak", {"text": "Queued alarm", "source": "repro", "expires_in": 0.3})
    a = o1.get("id")
    wait_for(lambda: all(recent(svc, i) == "done" for i in ahead) and recent(svc, a) is not None, 6.0)
    check("X7", s1 == 200 and recent(svc, a) == "expired" and not started(events, "Queued")
          and expired_count() == 5,
          f"expired while 4 items played ahead: dropped at dequeue (outcome {recent(svc, a)!r}, "
          f"count {expired_count()!r})")
    # X8: the last item played with idle suppressed (one was still queued); that one then expired at dequeue. The
    # service must come back to idle, or start_listening() answers "busy (speaking)" with nothing left to say.
    check("X8", wait_for(lambda: svc.current_state == "idle", 2.0),
          f"idle again after the queue's last item expired at dequeue (state {svc.current_state!r})")

    # ---- X9 / X10 the hold-time sweep empties the queue after a suppressed-idle play (CodeRabbit r2 on #220) ----
    def suppressed_then_held(word, expires_in=0.6):
        """A plays with B queued (so A keeps 'speaking'); a hold lands while A plays, so B waits in the hold loop
        and expires there. Returns B's id once A is done and the hold is on."""
        wait_for(lambda: svc.current_state == "idle" and svc._tts_queue.qsize() == 0, 3.0)
        svc._hold_user_speech()          # both queued before A is dequeued, so A sees B waiting (suppress_idle)
        req("POST", "/speak", {"text": f"{word}A line", "source": f"{word}a"})
        b = req("POST", "/speak", {"text": f"{word}B alarm", "source": f"{word}b", "expires_in": expires_in})[1].get("id")
        svc._release_user_speech()
        wait_for(lambda: started(events, f"{word}A"), 2.0)
        svc._hold_user_speech()          # lands while A plays: B now waits in the hold loop
        wait_for(lambda: svc._queue_current is None, 2.0)
        return b

    b = suppressed_then_held("Sweep")
    control = recent(svc, b) is None and svc.current_state == "speaking"   # A kept 'speaking' for B
    expired = wait_for(lambda: recent(svc, b) == "expired", 3.0)
    idle = wait_for(lambda: svc.current_state == "idle", 2.0)
    check("X9", control, f"control: A finished with B still queued and kept 'speaking' (state {svc.current_state!r})")
    check("X9", expired and idle and not started(events, "SweepB"),
          f"the hold sweep dropped the last queued item and handed idle back (outcome {recent(svc, b)!r}, "
          f"state {svc.current_state!r})")
    svc._release_user_speech()

    # X10: the same, but a newer owner has claimed 'speaking' and not yet published its token (speak() and talk()
    # set the state first, the token after). The hand-back must not turn that new claim into idle.
    b = suppressed_then_held("Fence")
    svc._set_state("speaking")          # a newer owner's claim; its token is not published yet
    wait_for(lambda: recent(svc, b) == "expired", 3.0)
    time.sleep(0.5)                     # the hold loop runs every 0.2 s: give a wrong hand-back time to land
    check("X10", recent(svc, b) == "expired" and svc.current_state == "speaking",
          f"a newer claim on 'speaking' survives the hand-back (state {svc.current_state!r})")
    svc._set_state("idle")
    svc._release_user_speech()

    srv.shutdown()
    if FAILS:
        print(f"FAIL: {len(FAILS)} check(s): {sorted(set(FAILS))}")
        return 1
    print("PASS: an expired utterance is dropped and counted, never played; holds keep it out; no expiry = unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
