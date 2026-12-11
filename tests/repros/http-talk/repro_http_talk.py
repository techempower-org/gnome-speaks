#!/usr/bin/env python3
"""POST /talk (#196): D-Bus Talk(text) -> reply on the loopback API, for the
plan's voice questions. One process, the real handler on an ephemeral port,
speech_tts.talk_fullduplex replaced by a fake (no mic, no Azure).

  K1  400s: missing text, listen not an object, listen.seconds a bool /
      zero / over the cap, silence_timeout over the cap
  K2  a reply: 200 {ok, heard: true, reply, ms}; listen.seconds and
      listen.silence_timeout reach talk_fullduplex; the chronicle line
      carries the caller's source
  K3  silence: the library hears nothing -> 200 heard false, reply ""
  K4  one conversation at a time: a second POST /talk while one runs -> 409
      and the fake is entered once
  K5  never interrupts: a queued /speak item that is playing ENDS (not
      cancelled) before the Talk starts; the Talk then runs
  K6  a queue that never goes quiet within wait_seconds -> 503, nothing said
  K7  quiet hours -> 503 and talk_fullduplex is never reached
  K8  stop() during the exchange -> 200 heard false, cancelled true; the
      state returns to idle and the user-speech hold is released
  K9  D-Bus talk() arriving while the queue speaks returns (it used to call
      stop() INSIDE _talk_lock, and stop() takes that lock: a deadlock)

A tree without talk_seam() is reported as FAILING. exit 0/1.
"""
import datetime as dt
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

    def req(method, path, payload=None, timeout=15):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        body = json.dumps(payload).encode() if payload is not None else None
        c.request(method, path, body=body, headers={"Content-Type": "application/json"})
        r = c.getresponse(); out = json.loads(r.read()); c.close()
        return r.status, out
    return srv, req


class FakeTalk:
    """Stands in for speech_tts.talk_fullduplex: records each call, answers
    `reply`, takes `seconds_to_run`, and honours the shared cancel wire the
    way the library does."""

    def __init__(self, mod, t0):
        self.mod, self.t0 = mod, t0
        self.calls = []
        self.reply = "yes please"
        self.seconds_to_run = 0.1
        self.entered = threading.Event()

    def __call__(self, text, **kw):
        self.calls.append((text, kw, time.monotonic() - self.t0))
        self.entered.set()
        deadline = time.monotonic() + self.seconds_to_run
        while time.monotonic() < deadline:
            if self.mod.state._cancel_event.is_set():
                return {"spoken": False, "cancelled": True, "text": ""}
            time.sleep(0.01)
        return {"spoken": True, "text": self.reply}


def main():
    print(f"service under test: {harness.SVC_PATH}")
    mod, events, _inj = harness.load(fake_tts_seconds=0.8)
    if not hasattr(mod.GnomeSpeaksService, "talk_seam"):
        print("FAIL: this tree has no POST /talk (GnomeSpeaksService.talk_seam)")
        return 1
    svc = harness.make_service(mod)
    srv, req = serve(mod, svc)
    C = mod.CONFIG
    t0 = time.monotonic()
    fake = FakeTalk(mod, t0)
    mod.speech_tts.talk_fullduplex = fake
    chron = []
    real_append = mod._chronicle_append
    mod._chronicle_append = lambda kind, text, **kw: chron.append((kind, text, kw))

    def settle():
        return wait_for(lambda: svc.current_state == "idle"
                        and svc._speech_queue_quiet()
                        and not svc._user_speech_active.is_set(), 5.0)

    # ---- K1 -----------------------------------------------------------------
    bad = [({}, "text"), ({"text": "  "}, "text"),
           ({"text": "q", "listen": [1]}, "listen"),
           ({"text": "q", "listen": {"seconds": True}}, "seconds"),
           ({"text": "q", "listen": {"seconds": 0}}, "seconds"),
           ({"text": "q", "listen": {"seconds": 100000}}, "seconds"),
           ({"text": "q", "listen": {"silence_timeout": 999}}, "silence_timeout")]
    for body, word in bad:
        status, out = req("POST", "/talk", body)
        check("K1", status == 400 and word in out.get("error", ""), f"{body} -> {status} {out}")
    check("K1", not fake.calls, "no 400 reached talk_fullduplex")

    # ---- K2 -----------------------------------------------------------------
    status, out = req("POST", "/talk", {"text": "Ship the release?",
                                        "listen": {"seconds": 20, "silence_timeout": 3},
                                        "source": "plan"})
    check("K2", status == 200 and out.get("heard") is True and out.get("reply") == "yes please"
          and isinstance(out.get("ms"), int), f"-> {status} {out}")
    kw = fake.calls[-1][1] if fake.calls else {}
    check("K2", kw.get("seconds") == 20 and kw.get("silence_timeout") == 3,
          f"listen reached the library: seconds={kw.get('seconds')} "
          f"silence_timeout={kw.get('silence_timeout')}")
    spoken = [c for c in chron if c[0] == "spoken" and c[1] == "Ship the release?"]
    check("K2", spoken and spoken[-1][2].get("source") == "plan",
          f"chronicle source: {spoken and spoken[-1][2]}")
    check("K2", settle(), f"back to idle, hold released (state {svc.current_state})")
    status, out = req("POST", "/talk", {"text": "Defaults?"})
    kw = fake.calls[-1][1]
    check("K2", status == 200 and kw.get("seconds") == int(C.get("talk_max_seconds", 120))
          and kw.get("silence_timeout") is None,
          f"no listen -> talk_max_seconds and the library's silence default ({kw})")
    settle()

    # ---- K3 -----------------------------------------------------------------
    fake.reply = ""
    status, out = req("POST", "/talk", {"text": "Anyone there?"})
    check("K3", status == 200 and out.get("heard") is False and out.get("reply") == ""
          and not out.get("cancelled"), f"silence -> {status} {out}")
    fake.reply = "yes please"
    settle()

    # ---- K4 -----------------------------------------------------------------
    fake.seconds_to_run = 1.0
    fake.entered.clear()
    n0 = len(fake.calls)
    first = {}
    th = threading.Thread(target=lambda: first.update(
        r=req("POST", "/talk", {"text": "First question"})))
    th.start()
    fake.entered.wait(3)
    status, out = req("POST", "/talk", {"text": "Second question"})
    check("K4", status == 409 and "Talk" in out.get("error", ""), f"second -> {status} {out}")
    th.join(5)
    check("K4", first.get("r", (0,))[0] == 200 and len(fake.calls) == n0 + 1,
          f"first -> {first.get('r')}; library entered {len(fake.calls) - n0}x")
    fake.seconds_to_run = 0.1
    settle()

    # ---- K5 -----------------------------------------------------------------
    del events[:]
    status, _ = req("POST", "/speak", {"text": "Queued agent line", "source": "repro"})
    playing = wait_for(lambda: any(e[0] == "start" and e[1] == "Queued" for e in events), 3)
    n0 = len(fake.calls)
    status, out = req("POST", "/talk", {"text": "After the line?"})
    ends = [e for e in events if e[1] == "Queued"]
    talk_at = fake.calls[-1][2] if len(fake.calls) > n0 else None
    end_at = next((e[2] for e in ends if e[0] == "end"), None)
    check("K5", playing and status == 200 and out.get("heard") is True,
          f"/talk while an item plays -> {status} {out}")
    check("K5", not any(e[0] == "cancel" for e in ends) and end_at is not None
          and talk_at is not None and talk_at >= end_at,
          f"the item finished first (item {ends}, talk entered at {talk_at})")
    settle()

    # ---- K6 -----------------------------------------------------------------
    del events[:]
    n0 = len(fake.calls)
    req("POST", "/speak", {"text": "Long agent line", "source": "repro"})
    wait_for(lambda: any(e[0] == "start" for e in events), 3)
    status, out = svc.talk_seam("Too soon?", wait_seconds=0.2)
    check("K6", status == 503 and "quiet" in out.get("error", "") and len(fake.calls) == n0,
          f"-> {status} {out}")
    check("K6", wait_for(lambda: any(e[0] == "end" and e[1] == "Long" for e in events), 3),
          "the playing item was left alone")
    settle()

    # ---- K7 -----------------------------------------------------------------
    now = dt.datetime.now()
    C.update({"quiet_hours": True,
              "quiet_hours_start": (now - dt.timedelta(hours=1)).strftime("%H:%M"),
              "quiet_hours_end": (now + dt.timedelta(hours=1)).strftime("%H:%M")})
    svc._quiet_override = None
    n0 = len(fake.calls)
    status, out = req("POST", "/talk", {"text": "Quiet now?"})
    check("K7", status == 503 and "quiet hours" in out.get("error", "")
          and len(fake.calls) == n0, f"-> {status} {out}")
    C["quiet_hours"] = False

    # ---- K8 -----------------------------------------------------------------
    fake.seconds_to_run = 3.0
    fake.entered.clear()
    res = {}
    th = threading.Thread(target=lambda: res.update(r=req("POST", "/talk", {"text": "Stop me"})))
    th.start()
    fake.entered.wait(3)
    svc.stop()
    th.join(6)
    st, out = res.get("r", (0, {}))
    check("K8", st == 200 and out.get("heard") is False and out.get("cancelled") is True,
          f"stop mid-exchange -> {st} {out}")
    check("K8", settle(), f"idle and hold released after a stop (state {svc.current_state})")
    fake.seconds_to_run = 0.1

    # ---- K9 -----------------------------------------------------------------
    del events[:]
    req("POST", "/speak", {"text": "Busy agent line", "source": "repro"})
    wait_for(lambda: any(e[0] == "start" for e in events), 3)
    res = {}
    th = threading.Thread(target=lambda: res.update(r=svc.talk("Over D-Bus?")), daemon=True)
    th.start()
    th.join(8)
    check("K9", not th.is_alive() and res.get("r") == "yes please",
          f"D-Bus talk() while speaking returned {res.get('r')!r} (alive={th.is_alive()})")

    mod._chronicle_append = real_append
    srv.shutdown()
    if FAILS:
        print(f"FAIL: {len(FAILS)} check(s): {sorted(set(FAILS))}")
        return 1
    print("PASS: POST /talk asks out loud and returns the reply, waits behind the queue "
          "instead of cutting it off, refuses a second conversation, and obeys the agent gates")
    return 0


if __name__ == "__main__":
    sys.exit(main())
