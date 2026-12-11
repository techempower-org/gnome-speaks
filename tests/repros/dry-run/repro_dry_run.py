#!/usr/bin/env python3
"""HTTP dry runs (gnome-speaks#203, lexicon#54 no_dry_run): POST /speak, /stop and /skip with "dry_run": true answer
what the request WOULD do and change nothing.

  D1  /speak dry_run: would.enqueue.position counts the playing item and every waiting one; the queue, the playing
      item and the enqueue path are untouched
  D2  /speak dry_run + interrupt: would.flush lists every waiting id, would.cut the playing id; nothing is flushed or
      cut (the playing item still plays to its end)
  D3  /speak dry_run + coalesce: would.coalesce lists exactly the source's waiting ids; none is dropped
  D4  /speak dry_run validates like the real request: empty text -> 400, coalesce without source -> 400
  D5  /skip dry_run: would.skip is the playing id; with another id it is null; nothing is skipped
  D6  /stop?dry_run=1 (a QUERY flag): would.clear lists the waiting ids and would.stop_current the playing one;
      nothing is cleared
  D7  /stop is the panic button and never reads its body: a malformed body, a non-object, "dry_run": "yes",
      even {"dry_run": true} in the BODY, and a Content-Length whose body never arrives all STOP at once
  D9  /speak dry_run with output_file creates and tightens nothing on disk; a name escaping out/ is still a 400
  D8  positive controls: the same requests without dry_run do enqueue, skip and clear

Hermetic: an ephemeral port (asserted != 7710), no live service, the shared harness's isolated config and scratch.
exit 0 = all hold; 1 = a violation.
"""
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


def check(label, ok, msg=""):
    print(f"    {'ok  ' if ok else 'FAIL'}: {label} {msg}")
    if not ok:
        FAILS.append(label)


def main():
    print(f"service under test: {harness.SVC_PATH}")
    mod, events, _inj = harness.load(fake_tts_seconds=1.5)
    svc = harness.make_service(mod)
    if not hasattr(svc, "preview_queue"):
        print("FAIL: this tree has no HTTP dry run (preview_queue)")
        return 1
    mod.SpeechHTTPHandler.service = svc
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mod.SpeechHTTPHandler)
    port = srv.server_address[1]
    assert port != 7710
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    enq = []
    real_enqueue = svc.enqueue_speech

    def spy_enqueue(*a, **k):
        enq.append((a, k))
        return real_enqueue(*a, **k)
    svc.enqueue_speech = spy_enqueue

    def post(path, payload=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
        headers = {"Content-Type": "application/json"}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        c.request("POST", path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data) if data else None
        except ValueError:
            return r.status, None

    def fill():
        """One item playing (A1), three waiting: A2 and A3 from source a, B1 from source b."""
        svc.enqueue_speech("A1 one", source="a")
        if not harness.wait_for(lambda: svc.preview_queue()["current"] is not None, timeout=5):
            print("SETUP: no item started playing")
            sys.exit(2)
        svc.enqueue_speech("A2 two", source="a")
        svc.enqueue_speech("B1 three", source="b")
        svc.enqueue_speech("A3 four", source="a")
        enq.clear()

    def drain():
        post("/stop")
        harness.wait_for(lambda: svc.preview_queue()["current"] is None and not svc.preview_queue()["waiting"], 5)

    fill()
    before = svc.preview_queue()
    cur, waiting = before["current"], before["waiting"]
    check("setup", cur is not None and len(waiting) == 3, f"current={cur} waiting={waiting}")

    s, r = post("/speak", {"text": "Z1 probe", "source": "z", "dry_run": True})
    check("D1 dry /speak 200", s == 200 and r and r.get("dry_run") is True, f"{s} {r}")
    check("D1 position", r and r["would"]["enqueue"]["position"] == 4, f"{r}")
    check("D1 nothing enqueued", not enq and svc.preview_queue() == before, f"enq={enq} q={svc.preview_queue()}")

    s, r = post("/speak", {"text": "Z1 probe", "dry_run": True, "interrupt": True})
    check("D2 would flush/cut", r and r["would"].get("flush") == waiting and r["would"].get("cut") == cur, f"{r}")
    check("D2 nothing flushed or cut", svc.preview_queue() == before and not enq, f"{svc.preview_queue()}")

    s, r = post("/speak", {"text": "A9 probe", "source": "a", "coalesce": True, "dry_run": True})
    a_ids = [waiting[0], waiting[2]]
    check("D3 would coalesce a", r and r["would"].get("coalesce") == a_ids, f"want {a_ids}: {r}")
    check("D3 position after coalesce", r and r["would"]["enqueue"]["position"] == 2, f"{r}")
    check("D3 nothing dropped", svc.preview_queue() == before, f"{svc.preview_queue()}")

    s, _ = post("/speak", {"text": "  ", "dry_run": True})
    check("D4 empty text 400", s == 400, f"{s}")
    s, _ = post("/speak", {"text": "x", "coalesce": True, "dry_run": True})
    check("D4 coalesce without source 400", s == 400, f"{s}")

    s, r = post("/skip", {"dry_run": True})
    check("D5 would skip current", r and r["would"]["skip"] == cur, f"{r}")
    s, r = post("/skip", {"dry_run": True, "id": cur + 1000})
    check("D5 other id -> null", r and r["would"]["skip"] is None, f"{r}")
    check("D5 nothing skipped", svc.preview_queue() == before, f"{svc.preview_queue()}")

    s, r = post("/stop?dry_run=1")
    check("D6 would clear", r and r["would"]["clear"] == waiting and r["would"]["stop_current"] == cur, f"{r}")
    check("D6 nothing cleared", svc.preview_queue() == before, f"{svc.preview_queue()}")
    played_out = harness.wait_for(lambda: any(e[0] == "end" and e[1] == "A1" for e in events), timeout=5)
    check("D2/D5/D6 the playing item played to its end", played_out, f"{events}")

    s, r = post("/speak", {"text": "Z2 real", "source": "z"})
    check("D8 real /speak enqueues", s == 200 and len(enq) == 1, f"{s} {r} enq={len(enq)}")
    s, r = post("/stop")
    check("D8 real /stop clears", s == 200 and r and r.get("cleared", 0) >= 1, f"{s} {r}")
    drain()

    for label, raw in (("malformed", b"{not json"), ("non-object", b"[1,2]"), ("string flag", b'{"dry_run": "yes"}'),
                       ("body dry_run", b'{"dry_run": true}')):
        fill()
        n = len(svc.preview_queue()["waiting"])
        s, r = post("/stop", raw=raw)
        check(f"D7 /stop with a {label} body stops", s == 200 and r and r.get("cleared") == n and not r.get("dry_run"),
              f"{s} {r}")
        drain()

    fill()
    cur = svc.preview_queue()["current"]
    s, r = post("/skip", {"id": cur})
    check("D8 real /skip skips", s == 200 and r and r.get("skipped") == cur, f"{s} {r}")
    drain()

    # D7 (withheld body, xreview r1 on #210): headers promise 64 bytes that never come; the stop must answer at once.
    fill()
    n = len(svc.preview_queue()["waiting"])
    import socket
    sk = socket.create_connection(("127.0.0.1", port), timeout=5)
    sk.sendall(b"POST /stop HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
               b"Content-Length: 64\r\n\r\n" % port)
    t0 = time.monotonic()
    head, took = "", None
    while time.monotonic() - t0 < 3.0 and '"cleared"' not in head:   # headers and body may arrive apart
        try:
            chunk = sk.recv(4096)
        except OSError as exc:
            head += f"<{type(exc).__name__}>"
            break
        if not chunk:
            break
        head += chunk.decode("latin-1", "replace")
        if took is None:
            took = time.monotonic() - t0
    took = took if took is not None else time.monotonic() - t0
    sk.close()
    check("D7 /stop with a withheld body stops at once", head.startswith("HTTP/1.") and " 200 " in head
          and f'"cleared": {n}' in head and took < 2.0, f"{took:.2f}s {head[:120]!r}")
    drain()

    # D9: a dry run with output_file touches nothing on disk (xreview r1 on #210).
    out_dir = mod._output_dir()
    cache = os.path.dirname(os.path.dirname(out_dir))
    os.environ["XDG_CACHE_HOME"] = os.path.join(harness.SCRATCH, "fresh-cache")
    fresh_out = mod._output_dir()
    s, r = post("/speak", {"text": "W1 file", "output_file": "w1.wav", "dry_run": True})
    check("D9 dry output_file answers its path", s == 200 and r and str(r.get("output_file", "")).endswith("w1.wav"),
          f"{s} {r}")
    check("D9 dry output_file created nothing", not os.path.exists(os.path.dirname(fresh_out)), fresh_out)
    s, r = post("/speak", {"text": "W2 file", "output_file": "../escape.wav", "dry_run": True})
    check("D9 an escaping name is still a 400", s == 400, f"{s} {r}")
    os.environ["XDG_CACHE_HOME"] = cache
    check("D9 nothing enqueued", not enq or all("W" not in str(a) for a in enq), f"{enq}")

    srv.shutdown()
    print(f"  {'all hold' if not FAILS else 'FAILED: ' + ', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
