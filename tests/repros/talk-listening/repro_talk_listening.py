#!/usr/bin/env python3
"""Issue #194: the badge must read "listening" while Talk() waits for the reply.

JP, 2026-11-11, during the first Talk() round: "I need the badge to switch, to
have an indicator." talk_fullduplex() plays the question and then records the
answer, but the service state read "speaking" for the whole call, so the badge
never told him when it was his turn.

  T1  states during one exchange: speaking -> listening (only AFTER the
      question's playback ended) -> idle when the reply is returned
  T2  the reply is returned unchanged
  T3  D-Bus: the State property answers what GetState answers, and
      StateChanged is mirrored as PropertiesChanged
  T4  a badge tap in that window (StopListening) stops the exchange, as a tap
      on the old "speaking" badge did, and the state ends idle
  T5  a cancelled exchange never claims "listening"

talk_fullduplex is a fake: no mic, no Azure, no audio. It stamps
state._last_tts_end at the end of "playback", exactly like the library.
exit 0 = all pass; 1 = a check failed; 2 = setup.
"""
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


def record_states(svc):
    """Every state the service actually entered, in order (both setters)."""
    seen = []
    real = svc._set_state_if

    def spy(new_state, expected=None):
        ok = real(new_state, expected=expected)
        if ok and (not seen or seen[-1] != new_state):
            seen.append(new_state)
        return ok

    svc._set_state_if = spy
    return seen


def install_fake_talk(mod, speak_s=0.4, listen_s=0.8, reply="yes please"):
    """A talk_fullduplex that 'plays' for speak_s, then 'records' for listen_s.

    Records what the service state was during each half, and honours the
    cancel wire the way the library does.
    """
    seen = {"during_tts": set(), "during_listen": set()}
    svc_box = {}

    def fake(text, **kw):
        svc = svc_box["svc"]
        end = time.monotonic() + speak_s
        while time.monotonic() < end:
            seen["during_tts"].add(svc.current_state)
            if mod.state._cancel_event.is_set():
                return {"spoken": False, "cancelled": True, "text": ""}
            time.sleep(0.02)
        mod.state._last_tts_end = time.monotonic()   # the library's stamp
        end = time.monotonic() + listen_s
        while time.monotonic() < end:
            seen["during_listen"].add(svc.current_state)
            if mod.state._cancel_event.is_set():
                return {"spoken": False, "cancelled": True, "text": ""}
            time.sleep(0.02)
        return {"spoken": True, "text": reply}

    mod.speech_tts.talk_fullduplex = fake
    return seen, svc_box


def main():
    print(f"service under test: {harness.SVC_PATH}")
    mod, _events, _inj = harness.load(fake_tts_seconds=0.1)
    if not hasattr(mod.state, "_last_tts_end"):
        print("SETUP: speech-to-cli has no state._last_tts_end")
        return 2
    mod._speech_ready = lambda *a, **k: None
    svc = harness.make_service(mod)
    states = record_states(svc)

    # ---- T1/T2 one healthy exchange -------------------------------------------
    seen, box = install_fake_talk(mod)
    box["svc"] = svc
    reply = svc.talk("Shall I merge it?")
    check("T1", states == ["speaking", "listening", "idle"],
          f"transitions {states}")
    check("T1", seen["during_tts"] == {"speaking"},
          f"state while the question plays: {sorted(seen['during_tts'])}")
    # The watcher polls every 100 ms; the first samples after the stamp may
    # still read speaking, but the window must be mostly "listening".
    check("T1", "listening" in seen["during_listen"]
          and seen["during_listen"] <= {"speaking", "listening"},
          f"state while recording the reply: {sorted(seen['during_listen'])}")
    check("T1", svc.current_state == "idle", f"ends {svc.current_state!r}")
    check("T2", reply == "yes please", f"reply {reply!r}")
    check("T1", getattr(svc, "_talk_listen_token", None) is None,
          "talk-listen token cleared")

    # ---- T3 D-Bus property ----------------------------------------------------
    handler = mod.DBusHandler(svc)
    getter = getattr(handler, "handle_get_property", lambda *a: None)
    v = getter(None, ":1.1", mod.OBJECT_PATH,
               mod.INTERFACE_NAME, "State")
    check("T3", v is not None and v.unpack() == svc.current_state,
          f"State property = {v.unpack() if v is not None else None!r}")
    node = mod.Gio.DBusNodeInfo.new_for_xml(mod.INTROSPECTION_XML)
    iface = node.lookup_interface(mod.INTERFACE_NAME)
    prop = iface.lookup_property("State")
    check("T3", prop is not None and prop.signature == "s",
          "introspection declares State (s, read)")
    emitted = []

    class FakeConn:
        def emit_signal(self, dest, path, iface_name, name, params):
            emitted.append((iface_name, name, params.unpack()))

    svc._connection = FakeConn()
    svc._emit_state_changed("listening")
    svc._connection = None
    pc = [e for e in emitted if e[1] == "PropertiesChanged"]
    check("T3", pc and pc[0][0] == "org.freedesktop.DBus.Properties"
          and pc[0][2][0] == mod.INTERFACE_NAME
          and pc[0][2][1].get("State") == "listening",
          f"PropertiesChanged emitted: {pc}")
    check("T3", any(e[1] == "StateChanged" for e in emitted),
          "StateChanged still emitted")

    # ---- T4 tap in the reply window ------------------------------------------
    del states[:]
    seen, box = install_fake_talk(mod, speak_s=0.2, listen_s=5.0)
    box["svc"] = svc
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", svc.talk("Ready?")),
                         daemon=True)
    t.start()
    reached = harness.wait_for(lambda: svc.current_state == "listening", 3.0)
    if not reached:
        print("  ! SETUP: the exchange never reached listening")
        return 2
    t0 = time.monotonic()
    svc.stop_listening()
    t.join(timeout=5.0)
    took = time.monotonic() - t0
    check("T4", not t.is_alive() and took < 3.0,
          f"tap ended the exchange in {took:.2f}s")
    check("T4", out.get("r") == "", f"reply {out.get('r')!r} (abandoned)")
    check("T4", svc.current_state == "idle", f"ends {svc.current_state!r}")

    # ---- T5 a cancelled exchange never claims listening -----------------------
    del states[:]
    seen, box = install_fake_talk(mod, speak_s=2.0, listen_s=0.5)
    box["svc"] = svc
    t = threading.Thread(target=lambda: svc.talk("Still there?"), daemon=True)
    t.start()
    harness.wait_for(lambda: svc.current_state == "speaking", 2.0)
    time.sleep(0.2)
    svc.stop()
    t.join(timeout=5.0)
    time.sleep(0.3)
    check("T5", "listening" not in states and svc.current_state == "idle",
          f"transitions {states}, ends {svc.current_state!r}")

    print("PASS" if not FAILS else f"FAIL: {sorted(set(FAILS))}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
