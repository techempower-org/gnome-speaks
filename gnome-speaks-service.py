#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# GNOME Speaks — TTS/STT floating badge for GNOME Shell
# Copyright (C) 2025 JP Hein
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""
GNOME Speaks — Session DBus service providing TTS and STT via Azure Speech Services.

Bus name:    org.gnome.Speaks
Object path: /org/gnome/Speaks
Interface:   org.gnome.Speaks

Uses speech-to-cli modules for all audio optimizations:
prewarmed recorder, persistent WebSocket, noise calibration caching,
HTTP session pooling, VAD, energy-gated silence detection.
"""

import argparse
import http.server
import datetime
import errno
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import itertools
from collections import deque
from dataclasses import dataclass
import queue

import spellbook
from injector import Injector

# The IBus backend is optional at runtime: a machine without the IBus typelib,
# or a partial install, must still start on ydotool rather than not at all.
try:
    from ibus_injector import IbusInjector, restore_prior_engine
except Exception as _ibus_exc:  # pragma: no cover - platform dependent
    IbusInjector = None

    def restore_prior_engine(reason="startup"):
        return False
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import uuid

import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

# Deprecation-free platform bindings (#114). Every start used to log three
# deprecation lines, and the noise hid real warnings in the first ten journal
# lines. Both replacements fall back on hosts that predate them -- the
# extension supports GNOME 46-50, i.e. GLib 2.80-2.88.
#
# * GLib 2.80 split the Unix-only API into GLibUnix, and PyGObject 3.56 warns
#   on every ACCESS of GLib.unix_signal_add (twice: SIGTERM and SIGINT).
#   GLibUnix.signal_add has the same shape: (priority, signum, handler,
#   user_data) -> source id; measured delivering a real signal with its
#   user_data on GLib 2.88.
# * GLib 2.84 deprecated g_dbus_connection_register_object_with_closures --
#   the C function Python's DBusConnection.register_object shadows -- for
#   register_object_with_closures2, and not cosmetically: the old closure
#   was handed an owned GDBusMethodInvocation that nothing released.
#   MEASURED on PyGObject 3.56.2 / GLib 2.88: ~1.5 kB leaked per D-Bus method
#   call through register_object (3012/2916/2796 kB per 2000 calls), flat
#   (0 kB) through register_object_with_closures2, identical dispatch of
#   method calls, property Get and error returns. So every GetState and hotkey
#   grew the service; the closures2 path is a fix, not a rename.
try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix as _GLibUnix
    _unix_signal_add = getattr(_GLibUnix, "signal_add", None)
except (ValueError, ImportError):
    _unix_signal_add = None
if _unix_signal_add is None:
    # Old host: the attribute access below is exactly what warns on new ones,
    # so it is taken only where there is nothing to warn about.
    _unix_signal_add = GLib.unix_signal_add


def _register_dbus_object(connection, object_path, interface_info,
                          method_call, get_property, set_property):
    """connection.register_object(...) without the deprecated (leaking) path."""
    register = getattr(Gio.DBusConnection, "register_object_with_closures2",
                       None) or Gio.DBusConnection.register_object
    return register(connection, object_path, interface_info,
                    method_call, get_property, set_property)

# ---------------------------------------------------------------------------
# Import speech modules from speech-to-cli
# ---------------------------------------------------------------------------

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_SPEECH_ENGINE = os.environ.get("SPEECH_ENGINE_PATH", os.path.expanduser("~/Projects/speech-to-cli"))
if not os.path.isdir(_SPEECH_ENGINE):
    print(f"Error: speech-to-cli not found at {_SPEECH_ENGINE}", file=sys.stderr)
    print("Set SPEECH_ENGINE_PATH or clone https://github.com/techempower-org/speech-to-cli", file=sys.stderr)
    sys.exit(1)
sys.path.insert(0, _SPEECH_ENGINE)

# ---------------------------------------------------------------------------
# Import cloud-chat-assistant path for LLM providers
# ---------------------------------------------------------------------------

_CCA_PATH = os.environ.get("CLOUD_CHAT_PATH", os.path.expanduser("~/Projects/cloud-chat-assistant"))

# Import unified LLM streaming library from cloud-chat-assistant
if os.path.isdir(_CCA_PATH):
    if _CCA_PATH not in sys.path:
        sys.path.insert(0, _CCA_PATH)
    try:
        from llm_stream import stream_chat, LLMStreamError  # noqa: E402
    except ImportError:
        stream_chat = None  # noqa: E402
        LLMStreamError = Exception  # noqa: E402
else:
    stream_chat = None
    LLMStreamError = Exception

import state  # noqa: E402
from state import CONFIG, HAS_VAD, HAS_WS, HAS_WHISPER, FRAME_BYTES, FRAME_MS, SAMPLE_RATE  # noqa: E402
import wyoming as wyoming_mod  # noqa: E402  (speech-to-cli engine module)
import spiel_provider  # noqa: E402  (imports state/wyoming — needs sys.path above)
from audio import (  # noqa: E402
    _take_prewarmed_rec, _build_rec_cmd, calibrate_noise,
    is_speech_energy, rms_energy, _schedule_warmup, _prewarm_recorder,
    _discard_prewarmed_rec,
    detect_audio_output, has_echo_cancel, _refresh_audio_detection,
)
from stt import (  # noqa: E402
    stt as stt_dispatch,
    _get_stt_ws, _invalidate_stt_ws, _init_stt_ws_session,
    _make_ws_audio_msg, _parse_ws_msg, _rest_stt_fallback,
    _check_end_word, _strip_end_word,
)
import speech_tts  # noqa: E402
import inspect as _inspect  # noqa: E402
# Older speech-to-cli has no stop_when on stt(); detect once, never guess.
_STT_HAS_STOP_WHEN = "stop_when" in _inspect.signature(stt_dispatch).parameters
# Live partials on the batch (VAD) route -- speech-to-cli re-transcribes the
# utterance so far against Wyoming and calls back (2026-09-12). Absent on an
# older tree: the batch path then behaves as before (final text only).
_STT_HAS_PARTIAL_CB = "partial_cb" in _inspect.signature(stt_dispatch).parameters

if HAS_VAD:
    import webrtcvad  # noqa: E402
if HAS_WS:
    import websocket  # noqa: E402

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    stream=sys.stderr,
    level=logging.DEBUG,
    format="%(asctime)s [gnome-speaks] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("gnome-speaks")


# The rule of speech-to-cli's state.llm_policy (2026-11-17), applied HERE
# unconditionally so it never depends on the installed version: every
# provider that can host Claude under any name is refused, and a
# Claude-named model is allowed on "anthropic" (direct) only. An installed
# state.llm_policy can refuse more, never less.
_MARKETPLACE = frozenset({"bedrock", "vertex", "azure", "foundry", "digitalocean", "puter", "openrouter"})
_CLAUDE_WORD = re.compile(r"claude|anthropic", re.I)


def _llm_policy(provider, model, api_key=""):
    p, m = str(provider or "").strip().lower(), str(model or "")
    refused = p in _MARKETPLACE or (p != "anthropic" and bool(_CLAUDE_WORD.search(m)))
    policy = getattr(state, "llm_policy", None)
    if not refused and policy is not None:
        try:
            refused = bool(policy(provider, model, api_key)[3])
        except Exception:
            refused = True   # a broken policy fails closed
    return ("local", "qwen36-coder", "", True) if refused else (provider, model, api_key, False)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BUS_NAME = "org.gnome.Speaks"
OBJECT_PATH = "/org/gnome/Speaks"
INTERFACE_NAME = "org.gnome.Speaks"

INACTIVITY_TIMEOUT_SEC = int(
    os.environ.get("GNOME_SPEAKS_INACTIVITY_TIMEOUT_SEC", "600")
)  # 10 minutes default; set to 0 to disable (e.g. when the HTTP API must stay reachable)

MAX_LISTEN_SECONDS = 30
# Continuous dictation: this many CONSECUTIVE STT error cycles (not silence)
# stop the loop for the current run, with one toast naming the route (#117).
LOOP_ERROR_CAP = 3
# Continuous dictation: a loop restart that loses the idle gap to the speech
# queue ("error: busy (speaking)") waits for the queue to go quiet and tries
# again, this many times, each wait bounded -- then stops the run with ONE
# toast (#173). Never a hot retry: every retry is preceded by a wait.
LOOP_RESTART_RETRIES = 3
LOOP_RESTART_WAIT_SECONDS = 10.0
# POST /speak expires_in bound (Flow 6960b195): a caller value outside (0, max] is a 400, not a clamp.
SPEAK_EXPIRY_MAX_SECONDS = 86400
# POST /talk queues behind current speech, never interrupts (#196): it waits
# at most this long for the queue to play out and the state to go idle, then
# answers 503 having said nothing.
TALK_QUEUE_WAIT_SECONDS = 60.0
# POST /talk "listen" bounds: a caller value outside them is a 400, not a clamp.
TALK_MAX_LISTEN_SECONDS = 600
TALK_MAX_SILENCE_TIMEOUT = 30.0

# ---------------------------------------------------------------------------
# DBus introspection XML
# ---------------------------------------------------------------------------

INTROSPECTION_XML = """
<node>
  <interface name="org.gnome.Speaks">
    <method name="StartListening">
      <arg direction="out" type="s" name="result"/>
    </method>
    <method name="StopListening">
      <arg direction="out" type="s" name="transcription"/>
    </method>
    <method name="Speak">
      <arg direction="in" type="s" name="text"/>
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="SpeakClipboard">
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="SpeakSelection">
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="SetLanguage">
      <arg direction="in" type="s" name="language"/>
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="GetLanguage">
      <arg direction="out" type="s" name="language"/>
    </method>
    <method name="ToggleConversationMode">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="ToggleContinuousDictation">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="ToggleVoiceQuality">
      <arg direction="out" type="s" name="quality"/>
    </method>
    <method name="GetVoiceQuality">
      <arg direction="out" type="s" name="quality"/>
    </method>
    <method name="ToggleBargeIn">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="GetBargeIn">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="ToggleHandsFree">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="GetContinuousDictation">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="GetConversationMode">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="GetHandsFree">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="ToggleQuietHours">
      <arg direction="out" type="b" name="active"/>
    </method>
    <method name="GetQuietHours">
      <arg direction="out" type="b" name="active"/>
    </method>
    <method name="ToggleTerminalMode">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="GetTerminalMode">
      <arg direction="out" type="b" name="enabled"/>
    </method>
    <method name="Talk">
      <arg direction="in" type="s" name="text"/>
      <arg direction="out" type="s" name="reply"/>
    </method>
    <method name="GetAudioInfo">
      <arg direction="out" type="s" name="info"/>
    </method>
    <method name="SetSTTMode">
      <arg direction="in" type="s" name="mode"/>
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="GetSTTMode">
      <arg direction="out" type="s" name="mode"/>
    </method>
    <method name="GetSTTModes">
      <arg direction="out" type="s" name="modes"/>
    </method>
    <method name="PlaySound">
      <arg direction="in" type="s" name="sound_name"/>
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="Stop">
      <arg direction="out" type="b" name="success"/>
    </method>
    <method name="GetState">
      <arg direction="out" type="s" name="state"/>
    </method>
    <method name="GetChronicle">
      <arg direction="in" type="i" name="limit"/>
      <arg direction="out" type="s" name="entries_json"/>
    </method>
    <method name="Respeak">
      <arg direction="in" type="x" name="id"/>
      <arg direction="out" type="b" name="success"/>
    </method>
    <property name="State" type="s" access="read"/>
    <signal name="StateChanged">
      <arg type="s" name="state"/>
    </signal>
    <signal name="TranscriptionReady">
      <arg type="s" name="text"/>
    </signal>
    <signal name="PartialTranscription">
      <arg type="s" name="text"/>
    </signal>
    <signal name="SubtitleUpdate">
      <arg type="s" name="text"/>
      <arg type="d" name="duration"/>
      <arg type="i" name="percent"/>
    </signal>
    <signal name="AudioLevel">
      <arg type="d" name="level"/>
    </signal>
    <signal name="STTStatus">
      <arg type="b" name="speech_detected"/>
      <arg type="d" name="timeout_fraction"/>
    </signal>
    <signal name="Error">
      <arg type="s" name="message"/>
    </signal>
  </interface>
</node>
"""

# ---------------------------------------------------------------------------
# Config file (shared with prefs.js and the speech-to-cli engine). Writes go
# through _save_config_flag: serialized by _config_write_lock and published
# with an atomic rename, because prefs.js merges on write and a torn read
# there costs the user every key in the file.
# ---------------------------------------------------------------------------

CONFIG_PATH = os.path.expanduser("~/.config/speech-to-cli/config.json")
_config_write_lock = threading.Lock()

# ---------------------------------------------------------------------------
# The Chronicle — append-only ledger of everything said (both directions).
# One JSON object per line; local-only (never enters git). Entries are
# respeakable via POST /respeak, the Respeak D-Bus method, or "cast echo".
# ---------------------------------------------------------------------------

CHRONICLE_PATH = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
    "gnome-speaks", "chronicle.jsonl")
# Every read walks backwards from EOF and stops once it has what it was asked
# for, so the common case (the badge's 8, the submenu's 12) touches one block.
# Rotation is the other half: it bounds the case a tail-read cannot short —
# a filtered search that matches nothing still has to walk the whole ledger,
# and without a cap "the whole ledger" grows forever.
_CHRONICLE_MAX_BYTES = int(os.environ.get(
    "GNOME_SPEAKS_CHRONICLE_MAX_BYTES", 2 * 1024 * 1024))
_CHRONICLE_GENERATIONS = 1  # chronicle.jsonl + chronicle.jsonl.1
_CHRONICLE_BLOCK = 65536
_chronicle_lock = threading.Lock()
_chronicle_last_id = 0
_chronicle_id_seeded = False
# Rotation runs on its own thread and is single-flight; the speech path only
# ever sets this flag. Cooldown keeps a broken archive from spawning a thread
# per utterance.
_chronicle_archiving = threading.Event()
_chronicle_archive_retry_after = 0.0
# Optional retention (#186 phase 1, item 7). The Chronicle's promise is
# "everything that was ever said", so the default (0) keeps it: nothing is
# ever pruned. A positive number of days drops every entry older than that
# from the hot generations AND the cold archive. Ids are wall-clock ms (see
# _chronicle_append), so an entry's id is its age. The prune runs on the
# rotation thread, under the same single-flight flag, at most once per
# _CHRONICLE_PRUNE_INTERVAL, and is kicked by an append (an idle service
# writes nothing new, so it waits for the next utterance).
#   GNOME_SPEAKS_CHRONICLE_RETENTION_DAYS=30
# Anything that is not a finite positive number ("inf", "nan", "-3", "x")
# means keep everything: "inf" reads as "forever", and an infinite cutoff
# would otherwise raise OverflowError on the append path.


_CHRONICLE_RETENTION_MAX_DAYS = 36500.0


def _parse_retention_days(raw):
    try:
        days = float(raw or 0)
    except ValueError:
        return 0.0
    # Over a century is "forever" too -- and keeps the cutoff arithmetic
    # (days * 86400 * 1000) far from float overflow (1e308 would overflow).
    return days if math.isfinite(days) and 0 < days <= _CHRONICLE_RETENTION_MAX_DAYS else 0.0


_CHRONICLE_RETENTION_DAYS = _parse_retention_days(
    os.environ.get("GNOME_SPEAKS_CHRONICLE_RETENTION_DAYS", "0"))
_CHRONICLE_PRUNE_INTERVAL = 3600.0
# No prune in a process's first minutes: a wall clock that is wrong FORWARD
# at boot (bad RTC before NTP syncs) would otherwise date the whole ledger
# as expired and delete it, irreversibly. Ids are wall-clock ms, so nothing
# inside the ledger can vouch for the clock; time is the only fix.
_CHRONICLE_PRUNE_GRACE = 600.0
_chronicle_prune_after = time.monotonic() + _CHRONICLE_PRUNE_GRACE
# The ledger is a transcript of the user's dictation: private to this uid.
# Files are created 0600 and the directory is held at 0700; files that an
# older build created under the umask (0664) are tightened at the first append.
_CHRONICLE_FILE_MODE = 0o600
_CHRONICLE_DIR_MODE = 0o700


def _chronicle_files():
    """HOT ledger files newest-first: the active one, then rotated generations.

    Bounded, and therefore the only thing the recent list ever reads. The cold
    archive is deliberately NOT here — see _chronicle_archive_path.
    """
    return [CHRONICLE_PATH] + [
        "%s.%d" % (CHRONICLE_PATH, i)
        for i in range(1, _CHRONICLE_GENERATIONS + 1)]


def _chronicle_archive_path():
    """The cold archive: append-only, never rotated, never deleted.

    The Chronicle's promise is everything that was ever said, so rotation
    moves the oldest generation in here instead of dropping it. Growth is
    ~11 MB/year at the observed rate, which is why only an explicit search
    (`q`) or an id lookup ever reads it — never the recent list.

    Derived from CHRONICLE_PATH at call time so there is one source of truth.
    """
    return os.path.join(os.path.dirname(CHRONICLE_PATH),
                        "chronicle-archive.jsonl")


def _chronicle_open_private(path, mode):
    """open() for a ledger file that is created 0600 (the umask can only
    narrow that, never widen it to the old 0664).

    `mode` is "ab" or "a" (append) or "wb" (a fresh prune output). An
    existing file keeps its mode here; _chronicle_tighten_locked() fixes
    files an older build left group/world-readable.
    """
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    flags |= os.O_TRUNC if mode.startswith("w") else os.O_APPEND
    fd = os.open(path, flags, _CHRONICLE_FILE_MODE)
    try:
        if "b" in mode:
            return os.fdopen(fd, mode)
        return os.fdopen(fd, mode, encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _chronicle_tighten_locked():
    """Make the ledger directory 0700 and its files 0600. Caller holds the lock.

    Only touches what this uid owns and what is not a symlink (lstat, never
    followed): a link planted in place of a ledger file is left alone rather
    than chmod'ing whatever it points at. Best-effort, like every chronicle
    write: a failure is logged, never raised into the speech path.
    """
    d = os.path.dirname(CHRONICLE_PATH)
    uid = os.getuid()
    for path, want in ([(d, _CHRONICLE_DIR_MODE)]
                       + [(p, _CHRONICLE_FILE_MODE)
                          for p in _chronicle_files() + [_chronicle_archive_path()]]):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            log.debug("Chronicle tighten: lstat %s failed", path, exc_info=True)
            continue
        if stat.S_ISLNK(st.st_mode) or st.st_uid != uid:
            continue
        if stat.S_IMODE(st.st_mode) & ~want:
            try:
                os.chmod(path, want)
            except OSError:
                log.warning("Chronicle tighten: chmod %s failed", path,
                            exc_info=True)


def _chronicle_prune_file(path, cutoff_id, count_only=False):
    """Drop entries whose id is below `cutoff_id` from one ledger file.

    Returns the number of lines dropped (with count_only: that would be).
    Rewrites through a fresh 0600 temp file (O_EXCL|O_NOFOLLOW) in the same
    directory and os.replace()s it in, so a crash mid-prune leaves either the
    old file or the new one, never a half-written ledger; a failed write
    removes the temp. A file with nothing to drop is not rewritten. Lines
    that carry no integer id (corrupt or foreign) are kept: they cannot be
    dated, and retention must never delete what it cannot judge.

    A ledger file that is a SYMLINK (say, an archive moved to another disk)
    is skipped with a warning: os.replace() would swap the link for a local
    file, leaving the real archive unpruned and splitting the history.
    """
    try:
        # O_NOFOLLOW on the open itself: no window between a link check and
        # the open (ELOOP = a symlink, skipped).
        fin = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW
                                | getattr(os, "O_CLOEXEC", 0)), "rb")
    except FileNotFoundError:
        return 0
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            log.warning("Chronicle retention: %s is a symlink -- not pruned", path)
            return 0
        raise
    # Per-process temp name: a second process (there should never be one --
    # the D-Bus name is single-owner) can never unlink or publish ours.
    tmp = "%s.prune-%d.tmp" % (path, os.getpid())
    dropped = 0
    keep = []
    with fin:
        for raw in fin:
            if not raw.strip():
                continue
            try:
                eid = json.loads(raw).get("id")
            except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
                eid = None
            if isinstance(eid, int) and not isinstance(eid, bool) and eid < cutoff_id:
                dropped += 1
                continue
            keep.append(raw if raw.endswith(b"\n") else raw + b"\n")
    if not dropped or count_only:
        return dropped
    try:
        os.unlink(tmp)   # stale: an earlier crash of THIS pid's prune
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                 | getattr(os, "O_CLOEXEC", 0), _CHRONICLE_FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as fout:
            fout.writelines(keep)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)   # never leave a partial copy of the dictation
        except OSError:
            pass
        raise
    _fsync_dir(os.path.dirname(path))
    return dropped


def _fsync_dir(d):
    """Persist a rename in `d` (best-effort: some filesystems refuse it)."""
    try:
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _chronicle_sweep_prune_temps():
    """Remove prune temps an earlier, crashed process left behind.

    Temps are named per pid (see _chronicle_prune_file), so a process killed
    mid-write leaves a 0600 partial copy of the dictation that no later
    prune would overwrite. Runs single-flight on the prune thread, so this
    process has no temp of its own in flight; a temp of a pid that is still
    alive is left alone (it is not ours to judge). Regular files only.

    Anchored to one directory fd (#191): listing, lstat and unlink all
    resolve against the directory that was checked, never a re-walked path,
    and the sweep is skipped unless that directory is ours and 0700.
    """
    d = os.path.dirname(CHRONICLE_PATH)
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        st = os.fstat(dfd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            log.warning("Chronicle retention: temp sweep skipped, the chronicle "
                        "directory is not ours with mode 0700 (uid %d, mode %o)",
                        st.st_uid, stat.S_IMODE(st.st_mode))
            return
        names = os.listdir(dfd)
        for name in names:
            m = re.fullmatch(r"chronicle(?:-archive)?\.jsonl(?:\.\d+)?\.prune-(\d+)\.tmp", name)
            if not m:
                continue
            pid = int(m.group(1))
            if pid != os.getpid():
                try:
                    os.kill(pid, 0)
                    continue          # alive: someone else's, leave it
                except ProcessLookupError:
                    pass
                except PermissionError:
                    continue          # alive, another user's
            try:
                if stat.S_ISREG(os.lstat(name, dir_fd=dfd).st_mode):
                    os.unlink(name, dir_fd=dfd)
                    log.info("Chronicle retention: removed a stale prune temp (%s)", name)
            except OSError:
                pass
    except OSError:
        return
    finally:
        os.close(dfd)


def _chronicle_prune_worker(cutoff_id):
    """Apply retention to every ledger file. Runs single-flight (the caller
    set _chronicle_archiving), like the rotation worker.

    The archive is rewritten WITHOUT _chronicle_lock (it can be large, and
    the lock fronts every append on the main loop); single-flight is what
    keeps rotation from appending to it meanwhile. The hot files are bounded
    by the rotation cap and are rewritten under the lock, because appends and
    renames touch them.
    """
    global _chronicle_prune_after
    try:
        _chronicle_sweep_prune_temps()
        dropped = _chronicle_prune_file(_chronicle_archive_path(), cutoff_id)
        for path in reversed(_chronicle_files()):
            # Parse once WITHOUT the lock (the lock fronts every append on
            # the main loop); only a file that has something to drop is
            # re-read and rewritten under it, where no append can be lost.
            if _chronicle_prune_file(path, cutoff_id, count_only=True):
                with _chronicle_lock:
                    dropped += _chronicle_prune_file(path, cutoff_id)
        if dropped:
            log.info("Chronicle retention: dropped %d entr%s older than %g day(s)",
                     dropped, "y" if dropped == 1 else "ies",
                     _CHRONICLE_RETENTION_DAYS)
    except Exception:
        log.warning("Chronicle retention prune failed", exc_info=True)
    finally:
        _chronicle_prune_after = time.monotonic() + _CHRONICLE_PRUNE_INTERVAL
        _chronicle_archiving.clear()


def _chronicle_prune_due_locked():
    """Kick a retention prune when one is configured and due. Caller holds
    _chronicle_lock. Returns True when a prune thread was started."""
    if _CHRONICLE_RETENTION_DAYS <= 0:
        return False
    if time.monotonic() < _chronicle_prune_after:
        return False
    if _chronicle_archiving.is_set():
        return False   # a rotation is running; the next append retries
    try:
        cutoff_id = int((time.time() - _CHRONICLE_RETENTION_DAYS * 86400) * 1000)
    except (OverflowError, ValueError):
        # _parse_retention_days caps the value, so this is a backstop only:
        # never raise into the append path.
        return False
    _chronicle_archiving.set()
    try:
        threading.Thread(target=_chronicle_prune_worker, args=(cutoff_id,),
                         daemon=True, name="chronicle-prune").start()
    except RuntimeError:
        # Could not start a thread: release the flag, or rotation and every
        # later prune would wait on a worker that never existed.
        _chronicle_archiving.clear()
        log.warning("Chronicle retention: could not start the prune thread")
        return False
    return True


def _iter_lines_reverse(path, block=None):
    """Yield complete lines newest-first, reading backwards from EOF.

    Holds one block plus the line straddling the block boundary — never the
    file. Partial trailing writes are impossible here (appends are one
    write() of one line under the lock), but a truncated final line would
    simply fail to parse and be skipped by the callers.
    """
    block = block or _CHRONICLE_BLOCK
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        carry = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            chunk = f.read(step) + carry
            lines = chunk.split(b"\n")
            carry = lines.pop(0)  # may be partial; completed next iteration
            for line in reversed(lines):
                if line.strip():
                    yield line
        if carry.strip():
            yield carry


def _chronicle_scan_locked(match, want, include_archive=False):
    """Collect up to `want` entries that `match` accepts, newest-first.

    Caller holds _chronicle_lock. Walks the hot generations first so history
    survives a rollover, and returns the moment it has enough.

    include_archive appends the cold archive as the LAST place to look, for
    the two callers that must reach the whole history: an id lookup (Respeak
    of a months-old line) and an explicit text search. Both run off the main
    loop. The recent list never sets it.

    Entries are deduplicated by id, because a crash between "archived" and
    "rotated" can leave one line in both the archive and a hot generation.
    Only ids seen in the HOT files are remembered — that is where the overlap
    lives, and it keeps the set bounded by the rotation cap instead of by the
    size of the archive.
    """
    out = []
    hot_ids = set()
    hot = _chronicle_files()
    paths = (hot + [_chronicle_archive_path()]) if include_archive else hot
    for path in paths:
        is_hot = path in hot
        try:
            for raw in _iter_lines_reverse(path):
                try:
                    entry = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                eid = entry.get("id")
                if isinstance(eid, int) and not isinstance(eid, bool):
                    if is_hot:
                        hot_ids.add(eid)
                    elif eid in hot_ids:
                        continue  # already returned from a hot generation
                if match(entry):
                    out.append(entry)
                    if len(out) >= want:
                        return out
        except FileNotFoundError:
            continue
        except OSError:
            log.warning("Chronicle read failed (%s)", path, exc_info=True)
            break
    return out


def _chronicle_newest_archived_id():
    """Highest id already in the cold archive, or None.

    The archive is append-only and its ids ascend (generations go in in order,
    and ids ascend globally — see _chronicle_seed_id_locked), so its newest
    line is its high-water mark. One bounded tail-read.
    """
    try:
        for raw in _iter_lines_reverse(_chronicle_archive_path()):
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            eid = entry.get("id")
            if isinstance(eid, int) and not isinstance(eid, bool):
                return eid
    except (FileNotFoundError, OSError):
        pass
    return None


def _chronicle_archive_generation(src):
    """Append `src` to the cold archive. True when its lines are safely there.

    Runs on the rotation thread WITHOUT _chronicle_lock: this is a copy of a
    whole generation, and holding the lock would put it in front of the next
    _chronicle_append — which is called from the main loop. Safe to run
    unlocked because rotation is single-flight (_chronicle_archiving), so
    nothing else writes `src` or the archive while this runs, and readers of
    either file are read-only.

    Lines already at or below the archive's high-water mark are skipped, so
    archiving the same generation twice is a no-op rather than a duplication.
    That matters because the step after this one can fail: if it does, `src`
    survives and will be offered again on the next rotation.
    """
    watermark = _chronicle_newest_archived_id()
    archive = _chronicle_archive_path()
    kept = skipped = 0
    try:
        with open(src, "rb") as fin, _chronicle_open_private(archive, "ab") as fout:
            for raw in fin:
                if not raw.strip():
                    continue
                if watermark is not None:
                    try:
                        eid = json.loads(raw).get("id")
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        eid = None
                    if (isinstance(eid, int) and not isinstance(eid, bool)
                            and eid <= watermark):
                        skipped += 1
                        continue
                if not raw.endswith(b"\n"):
                    raw += b"\n"  # never let two entries fuse into one line
                fout.write(raw)
                kept += 1
            fout.flush()
            os.fsync(fout.fileno())
    except FileNotFoundError:
        return True  # nothing to archive: this generation does not exist yet
    except OSError:
        # Refusing to rotate is the right failure: the active file grows past
        # its cap (slower searches) instead of history being deleted.
        log.warning("Chronicle archive append failed — rotation aborted",
                    exc_info=True)
        return False
    if kept or skipped:
        log.info("Chronicle archived %d line(s) (%d already archived)",
                 kept, skipped)
    return True


def _chronicle_rotate_worker():
    """Archive the oldest generation, then roll the generations.

    Order matters and is the reason this is safe to do in the background:
    the archive copy completes and is fsynced BEFORE the renames, so every
    line is readable from its hot generation for the whole copy and from the
    archive afterwards. There is no instant where a line is invisible — only
    a window where it is in both places, which reads deduplicate by id.
    """
    global _chronicle_archive_retry_after
    try:
        oldest = "%s.%d" % (CHRONICLE_PATH, _CHRONICLE_GENERATIONS)
        if not _chronicle_archive_generation(oldest):
            # Leave the generations alone: the active file grows past its cap
            # (slower searches) rather than history being deleted. Back off so
            # a persistently unwritable archive does not spawn a thread per
            # utterance.
            _chronicle_archive_retry_after = time.monotonic() + 60
            return
        with _chronicle_lock:
            for i in range(_CHRONICLE_GENERATIONS, 0, -1):
                src = (CHRONICLE_PATH if i == 1
                       else "%s.%d" % (CHRONICLE_PATH, i - 1))
                try:
                    os.replace(src, "%s.%d" % (CHRONICLE_PATH, i))
                except FileNotFoundError:
                    continue
                except OSError:
                    log.warning("Chronicle rotation failed", exc_info=True)
                    return
        log.info("Chronicle rotated past %d bytes", _CHRONICLE_MAX_BYTES)
    except Exception:
        log.warning("Chronicle rotation aborted", exc_info=True)
    finally:
        _chronicle_archiving.clear()


def _chronicle_rotate_locked():
    """Kick off a rotation if the active ledger has passed its cap.

    Detection only — the work happens on a background thread. Archiving a
    generation is a bounded copy, but "bounded" is _CHRONICLE_MAX_BYTES, and
    _chronicle_append runs on the GLib main loop (via
    _emit_transcription_ready): measured 4 ms at the 2 MB default and 117 ms
    with a 16 MB cap, all of it in front of the next utterance. Caller holds
    _chronicle_lock.
    """
    try:
        if os.path.getsize(CHRONICLE_PATH) < _CHRONICLE_MAX_BYTES:
            _chronicle_prune_due_locked()
            return
    except OSError:
        return
    if time.monotonic() < _chronicle_archive_retry_after:
        return
    if _chronicle_archiving.is_set():
        return  # single-flight: one rotation at a time, by design
    _chronicle_archiving.set()
    try:
        threading.Thread(target=_chronicle_rotate_worker, daemon=True,
                         name="chronicle-rotate").start()
    except RuntimeError:
        _chronicle_archiving.clear()   # see _chronicle_prune_due_locked
        log.warning("Chronicle rotation: could not start the rotate thread")


def _chronicle_seed_id_locked():
    """Adopt the newest id on disk so ids keep ascending across restarts.

    _chronicle_last_id starts at 0 every run and ids are wall-clock ms, so a
    backwards clock step (NTP correction, suspended laptop) could mint an id
    that already exists in the ledger — and Respeak would then have two
    entries answering to one id. One bounded tail-read at the first append
    closes that. Caller holds _chronicle_lock.
    """
    global _chronicle_last_id, _chronicle_id_seeded
    _chronicle_id_seeded = True
    # include_archive: if the hot files were cleared by hand, the archive is
    # still the record of which ids exist — minting an id it already holds
    # would give Respeak two answers for one lookup.
    recent = _chronicle_scan_locked(
        lambda e: isinstance(e.get("id"), int) and not isinstance(e["id"], bool),
        50, include_archive=True)
    if recent:
        _chronicle_last_id = max([_chronicle_last_id]
                                 + [e["id"] for e in recent])
        log.debug("Chronicle ids resume from %d", _chronicle_last_id)


def _chronicle_append(kind, text, voice=None, source=None):
    """Record one utterance. kind: 'you' (heard) or 'spoken' (played).

    Best-effort — a full disk must never take down the voice pipeline.
    """
    if not CONFIG.get("chronicle", True):
        return
    text = (text or "").strip()
    if not text:
        return
    global _chronicle_last_id
    entry = {"kind": kind, "text": text,
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if voice:
        entry["voice"] = voice
    if source:
        entry["source"] = source
    try:
        with _chronicle_lock:
            os.makedirs(os.path.dirname(CHRONICLE_PATH), mode=_CHRONICLE_DIR_MODE,
                        exist_ok=True)
            if not _chronicle_id_seeded:
                _chronicle_tighten_locked()
                _chronicle_seed_id_locked()
            # ms timestamp as id; bump on same-ms collisions so ids stay
            # unique without a persistent counter.
            eid = int(time.time() * 1000)
            if eid <= _chronicle_last_id:
                eid = _chronicle_last_id + 1
            _chronicle_last_id = eid
            entry["id"] = eid
            with _chronicle_open_private(CHRONICLE_PATH, "a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _chronicle_rotate_locked()
    except OSError:
        log.warning("Chronicle append failed", exc_info=True)


def _chronicle_read(limit=20, q=None, kind=None, include_archive=False):
    """Return the newest matching entries, oldest-first (ready to display).

    include_archive extends the walk into the cold archive once the hot
    generations are exhausted. Only an explicit text search sets it: the
    recent list (the badge, the submenu, GetChronicle) must stay a bounded
    read of the hot files, and it is the one caller that cannot afford to
    walk a year of history to fill twelve rows.
    """
    want = max(1, min(int(limit or 20), 500))
    needle = q.lower() if q else None

    def _match(entry):
        if kind and entry.get("kind") != kind:
            return False
        if needle and needle not in entry.get("text", "").lower():
            return False
        return True

    with _chronicle_lock:
        entries = _chronicle_scan_locked(_match, want,
                                        include_archive=include_archive)
    entries.reverse()  # collected newest-first; the display wants oldest-first
    return entries


def _chronicle_find(entry_id):
    """Return the entry with this id, or None.

    Searches newest-first, so on the (clock-step) chance of a duplicate id
    the most recent entry wins rather than the most ancient. Falls through to
    the cold archive last: respeaking a line from months ago has to work, and
    this runs off the main loop (Respeak goes through the D-Bus pool).
    """
    try:
        entry_id = int(entry_id)
    except (TypeError, ValueError):
        return None
    with _chronicle_lock:
        hits = _chronicle_scan_locked(lambda e: e.get("id") == entry_id, 1,
                                     include_archive=True)
    return hits[0] if hits else None


# ---------------------------------------------------------------------------
# Clipboard helpers (our own — do not import from speech-to-cli)
# ---------------------------------------------------------------------------

def _run_first_available(cmds, timeout, label):
    """Run each of `cmds` in turn, yielding the result of every one that RAN.

    The genuinely shared part of the THREE selection readers: try the Wayland
    tool, fall through to the X11 one when it is not installed, give up on one
    that hangs.

    It YIELDS rather than deciding, because the callers do not agree on what
    counts as success and that test sits INSIDE the loop:

      clipboard_read       timeout 5, exit 0 wins outright, stdout VERBATIM, ""
      selection_read       timeout 5, ditto, PRIMARY selection
      _get_clipboard_text  timeout 1, exit-0-but-EMPTY means TRY THE NEXT
                           TOOL, result STRIPPED and truncated to 200, None

    Deciding here would need a per-caller flag, which is the tell that the
    thing was never shared. So the loop is shared and the verdict is not.
    """
    for cmd in cmds:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=timeout)
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            log.debug("%s read timed out: %s", label, cmd[0])
            continue
        yield result


_CLIPBOARD_CMDS = [["wl-paste", "--no-newline"],
                   ["xclip", "-selection", "clipboard", "-o"]]
_PRIMARY_CMDS = [["wl-paste", "--primary", "--no-newline"],
                 ["xclip", "-selection", "primary", "-o"]]


def clipboard_read():
    """Read text from the clipboard (Wayland-first, X11 fallback)."""
    for result in _run_first_available(_CLIPBOARD_CMDS, 5, "Clipboard"):
        if result.returncode == 0:
            return result.stdout
    return ""


def clipboard_write(text):
    """Write text to the clipboard (Wayland-first, X11 fallback)."""
    for cmd in [["wl-copy"], ["xclip", "-selection", "clipboard"]]:
        try:
            subprocess.run(
                cmd, input=text.encode("utf-8"),
                check=True, timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except FileNotFoundError:
            continue
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            log.debug("Clipboard write failed with %s: %s", cmd[0], exc)
    return False


_TYPING_TOOL = None
_YDOTOOL_V1 = False  # True if ydotool >= 1.0 (daemon mode, different CLI flags)
_typing_tool_detected = False


def _detect_typing_tool():
    """Detect the best available typing tool. Lazy — runs once on first call."""
    global _typing_tool_detected
    if _typing_tool_detected:
        return
    _typing_tool_detected = True
    global _TYPING_TOOL, _YDOTOOL_V1
    if shutil.which("ydotool"):
        _TYPING_TOOL = "ydotool"
        _YDOTOOL_V1 = shutil.which("ydotoold") is not None or _is_ydotoold_running()
        if _YDOTOOL_V1:
            log.info("Typing tool: ydotool v1.0+ (daemon mode)")
        else:
            log.info("Typing tool: ydotool v0.x (no daemon)")
    elif shutil.which("xdotool"):
        _TYPING_TOOL = "xdotool"
        log.info("Typing tool: xdotool")
    else:
        _TYPING_TOOL = "clipboard"
        log.info("Typing tool: clipboard (install ydotool for live typing)")


def _is_ydotoold_running():
    """Check if ydotoold daemon is running."""
    try:
        result = subprocess.run(["pidof", "ydotoold"], capture_output=True, timeout=2)
        return result.returncode == 0
    except Exception as exc:
        log.debug("ydotoold check failed: %s", exc)
        return False


_ydotool_reset_lock = threading.Lock()


_YDOTOOLD_UNIT_CANDIDATES = ("ydotool.service", "ydotoold.service")


def _ydotoold_unit(proc_root="/proc"):
    """(scope, unit) of the systemd unit that owns the LIVE ydotoold, or None.

    Two units can exist on one machine -- the packaged user unit
    `ydotool.service` (/usr/bin/ydotoold) and fix-ydotool.sh's `ydotoold.service`
    (/usr/local/bin/ydotoold) -- and only one of them can hold the socket.
    Restarting the other one starts a second daemon that exits with "Another
    ydotoold is running with the same socket", trips the start limit, and
    never clears a stuck key (#102). So ask the kernel which unit owns the
    process: /proc/<pid>/exe (the executable, never a name pattern -- a cmdline
    scan matches its own shell) and /proc/<pid>/cgroup for the unit.
    scope is "user" or "system".
    """
    try:
        pids = [d for d in os.listdir(proc_root) if d.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            exe = os.readlink(os.path.join(proc_root, pid, "exe"))
        except OSError:
            continue
        if os.path.basename(exe) != "ydotoold":
            continue
        try:
            with open(os.path.join(proc_root, pid, "cgroup")) as fh:
                cg = fh.read()
        except OSError:
            continue
        m = re.search(r"/([^/\s]+\.service)\s*$", cg, re.M)
        if not m:
            continue
        scope = "user" if "/user.slice/" in cg or "user@" in cg else "system"
        return scope, m.group(1)
    return None


def _reset_ydotoold():
    """Restart ydotoold to clear any stuck key state on its virtual device.

    When a ydotool command is interrupted between a key-down and key-up event,
    the virtual uinput device retains that key as "pressed". The Wayland
    compositor then suppresses that key from all physical keyboards. Restarting
    the daemon destroys the old virtual device and creates a clean one.

    Restarts the unit that OWNS the live daemon (see _ydotoold_unit); with no
    daemon running, starts the first known unit that exists. Never restarts a
    unit by an assumed name -- that is how the reset became a no-op that left
    a failed unit behind (#102).

    Uses a lock to prevent two threads from restarting simultaneously.
    """
    if not _YDOTOOL_V1:
        return
    if not _ydotool_reset_lock.acquire(blocking=False):
        return  # another thread is already restarting
    try:
        owner = _ydotoold_unit()
        if owner is not None:
            scope, unit = owner
            if scope != "user":
                log.warning("ydotoold runs as system unit %s; cannot restart it "
                            "without privileges -- stuck keys need `sudo systemctl "
                            "restart %s`", unit, unit)
                return
            cmd = ["systemctl", "--user", "restart", unit]
        else:
            # No daemon at all: start (not restart) the first candidate that exists.
            unit = None
            for cand in _YDOTOOLD_UNIT_CANDIDATES:
                probe = subprocess.run(
                    ["systemctl", "--user", "cat", cand],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                if probe.returncode == 0:
                    unit = cand
                    break
            if unit is None:
                log.warning("No ydotoold running and no known unit to start")
                return
            cmd = ["systemctl", "--user", "start", unit]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=5)
        # Give ydotoold time to create the new virtual device
        time.sleep(0.1)
        log.info("Reset ydotoold (%s) to clear stuck key state", unit)
    except Exception as e:
        log.warning("Failed to restart ydotoold: %s", e)
    finally:
        _ydotool_reset_lock.release()


def _run_ydotool(args, **kwargs):
    """Run a ydotool command, resetting ydotoold if it fails or times out.

    Any interrupted ydotool key/type command can leave keys stuck on the
    virtual device. This wrapper catches failures and restarts the daemon
    to prevent permanent key loss.
    """
    try:
        subprocess.run(args, **kwargs)
    except subprocess.TimeoutExpired:
        log.warning("ydotool timed out (%s), resetting ydotoold", args[1])
        _reset_ydotoold()
    except Exception as e:
        log.warning("ydotool failed (%s): %s, resetting ydotoold", args[1], e)
        _reset_ydotoold()


def _send_backspaces(count):
    """Send N backspace keypresses via ydotool or xdotool. Blocks until complete."""
    if count <= 0:
        return
    if _TYPING_TOOL == "ydotool":
        if _YDOTOOL_V1:
            # v1.0+: -d for key-delay, repeat by listing key pairs N times
            # Listing all pairs is more reliable than --repeat which doesn't exist in v1
            keys = ["14:1", "14:0"] * count
            _run_ydotool(
                ["ydotool", "key", "-d", "1"] + keys,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
        else:
            # v0.1.x: --delay for device registration, --key-delay, --repeat
            _run_ydotool(
                ["ydotool", "key", "--delay", "50", "--key-delay", "0",
                 "--repeat", str(count), "14:1", "14:0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
    elif _TYPING_TOOL == "xdotool" and os.environ.get("DISPLAY"):
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers"] + ["BackSpace"] * count,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5,
        )


def _type_raw(text):
    """Type text at the cursor. Blocks until complete."""
    if not text:
        return
    if _TYPING_TOOL == "ydotool":
        if _YDOTOOL_V1:
            # v1.0+: pipe text via stdin to avoid argument-parsing space issues.
            # 12ms key delay — sweet spot for reliable terminal input without
            # feeling sluggish (~83 chars/sec). Lower values drop characters.
            _run_ydotool(
                ["ydotool", "type", "-d", "12", "--file", "-"],
                input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15,
            )
        else:
            # v0.1.x: --delay for device registration, --key-delay between chars
            _run_ydotool(
                ["ydotool", "type", "--delay", "50", "--key-delay", "0", "--", text],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10,
            )
    elif _TYPING_TOOL == "xdotool" and os.environ.get("DISPLAY"):
        subprocess.run(
            ["xdotool", "type", "--clearmodifiers", "--", text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10,
        )


def type_at_cursor(text):
    """Type text at the current cursor position using the pre-detected tool."""
    if not text:
        return False

    # Brief delay to let focus settle after badge interaction
    time.sleep(0.05)

    _type_raw(text)
    if _TYPING_TOOL in ("ydotool", "xdotool"):
        return True

    log.warning("No typing tool available (install ydotool), copying to clipboard instead")
    return clipboard_write(text)


def _clipboard_paste(text):
    """Copy text to clipboard and paste via Ctrl+Shift+V (terminals) or Ctrl+V."""
    try:
        subprocess.run(["wl-copy", "--", text], timeout=2,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        log.warning("Clipboard paste failed: %s", exc)
        return False
    time.sleep(0.01)
    if _TYPING_TOOL == "ydotool":
        if _YDOTOOL_V1:
            # Ctrl(29) + Shift(42) + V(47) — works in terminals and most apps
            _run_ydotool(
                ["ydotool", "key", "-d", "3",
                 "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
        else:
            _run_ydotool(
                ["ydotool", "key", "--delay", "50", "--key-delay", "3",
                 "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
    return True


def replace_typed_text(old_text, new_text):
    """Update live-typed text. Append-only when possible to avoid visual flicker.

    If new_text is an extension of old_text, just type the new suffix (fast, smooth).
    If it's a revision, only backspace the changed tail — find the common prefix
    and only delete/retype from where the texts diverge.
    """
    if _TYPING_TOOL not in ("ydotool", "xdotool"):
        return  # clipboard mode can't do live partials
    if old_text == new_text:
        return
    # Append-only: Azure hypotheses almost always extend the previous one
    if new_text.startswith(old_text):
        suffix = new_text[len(old_text):]
        if suffix:
            _type_raw(suffix)
    else:
        # Hypothesis revised — find common prefix, only backspace the changed tail.
        # This minimizes visual disruption (e.g., "hello how our" → "hello how are"
        # only backspaces 3 chars and types 3, not the full 13+13).
        common = 0
        while common < len(old_text) and common < len(new_text) and old_text[common] == new_text[common]:
            common += 1
        chars_to_delete = len(old_text) - common
        new_suffix = new_text[common:]
        if chars_to_delete > 0:
            _send_backspaces(chars_to_delete)
            time.sleep(0.01)
        if new_suffix:
            # Use clipboard paste for longer corrections (>15 chars) —
            # ydotool can drop characters in longer bursts.
            # Short suffixes use direct typing for lower latency.
            if len(new_suffix) > 15:
                _clipboard_paste(new_suffix)
            else:
                _type_raw(new_suffix)


# ---------------------------------------------------------------------------
# Injection seam
# ---------------------------------------------------------------------------
# Every path that puts text in front of the user's cursor goes through an
# Injector.  The contract lives in injector.py; the two backends are
# YdotoolInjector below (synthesized key events) and IbusInjector in
# ibus_injector.py (D-Bus text commits).
#
# YdotoolInjector delegates to the module-level functions above rather than
# absorbing them: it keeps their bodies byte-identical (so every timing quirk
# survives by construction) and keeps them patchable by name, which the test
# harnesses rely on to stay off the real uinput device.


class YdotoolInjector(Injector):
    """The original backend: ydotool (or xdotool), synthesizing key events.

    Thin adapter over the module-level typing functions above — same code,
    same timings, same quirks.
    """

    name = "ydotool"

    def prepare(self):
        _detect_typing_tool()
        _reset_ydotoold()

    def available(self):
        return _TYPING_TOOL in ("ydotool", "xdotool")

    def supports_preedit(self):
        return False

    def commit(self, text):
        return type_at_cursor(text)

    def type_text(self, text):
        return _type_raw(text)

    def press_enter(self):
        # Same underlying call as type_text for THIS backend only, because
        # ydotool types and presses keys through one tool. They stay separate
        # methods because no other backend can conflate them.
        return _type_raw("\n")

    def send_backspaces(self, count):
        return _send_backspaces(count)

    def replace_text(self, old_text, new_text):
        return replace_typed_text(old_text, new_text)

    def paste(self, text):
        return _clipboard_paste(text)

    def recover(self):
        return _reset_ydotoold()


_INJECTION_METHODS = ("ydotool", "ibus", "auto")

_injector = None
_injector_method = None
_injector_lock = threading.Lock()
# When "ibus"/"auto" resolved to the ydotool fallback because the daemon was
# not reachable (typically: the service started before ibus-daemon at login),
# remember when, so get_injector() can retry instead of caching the fallback
# for the whole session (#100). None = the cached backend is the one asked for.
_injector_fallback_since = None
_INJECTOR_RETRY_SECONDS = 15.0


def _make_injector():
    """Pick a backend from CONFIG['injection_method'].

    Falls back to ydotool for every failure: an unknown value, IBus bindings
    missing, the daemon unreachable, registration refused.  Never falls back
    to nothing — losing dictation to a misconfigured key is a worse outcome
    than ignoring the key.  (The key must also be whitelisted in
    speech-to-cli's state.py load_config(), or it reads "ydotool" forever.)
    """
    method = str(CONFIG.get("injection_method") or "ydotool").strip().lower()
    if method not in _INJECTION_METHODS:
        log.warning("Unknown injection_method %r (expected one of %s), using ydotool",
                    method, ", ".join(_INJECTION_METHODS))
        method = "ydotool"

    ydotool = YdotoolInjector()
    if method == "ydotool":
        return ydotool

    if IbusInjector is None:
        # "auto" resolving to ydotool because this machine has no IBus is the
        # designed outcome, not a fault — warning about it would cry wolf on
        # every non-GNOME session. An explicit "ibus" request is different:
        # the user asked for something they are not getting.
        if method == "ibus":
            log.warning("injection_method=ibus requested but the IBus backend "
                        "could not be imported; using ydotool")
        else:
            log.info("injection_method=auto: no IBus backend available, "
                     "using ydotool")
        return ydotool

    ibus = IbusInjector(fallback=ydotool)
    if ibus.available():
        return ibus
    if method == "ibus":
        log.warning("injection_method=ibus requested but IBus is unavailable; "
                    "using ydotool")
    else:
        log.info("injection_method=auto: IBus unavailable, using ydotool")
    return ydotool


_SPEECH_ROUTE_WORDS = {
    None: "Azure live",
    "forced": "forced offline: SPEECH_FORCE_OFFLINE is set, no Azure fallback",
    "prefer_local": "local preferred: speech_backend=local, Azure only as fallback",
    "azure_down": "Azure on cooldown after a failure",
}


def _speech_route_words(reason=None):
    """Human words for why Azure is (not) being used right now (#103)."""
    if reason is None:
        reason = wyoming_mod.skip_reason() if hasattr(wyoming_mod, "skip_reason") else None
    return _SPEECH_ROUTE_WORDS.get(reason, str(reason))


def speech_route():
    """Machine-readable routing state for GET /status and the startup log.

    backend        what config asks for: "azure" | "local"
    offline_reason None while Azure is live, else "forced" | "prefer_local" |
                   "azure_down" (see wyoming.skip_reason)
    local_down     the LAN server is on cooldown after a failure
    """
    reason = wyoming_mod.skip_reason() if hasattr(wyoming_mod, "skip_reason") else None
    return {
        "backend": str(CONFIG.get("speech_backend", "azure")).strip().lower(),
        "offline_reason": reason,
        "local_down": bool(getattr(wyoming_mod, "local_down", lambda: False)()),
        "forced_offline": bool(wyoming_mod.force_offline()),
        "wyoming_configured": bool(wyoming_mod.enabled()),
    }


# ---------------------------------------------------------------------------
# The extension is the master switch (JP, 2026-09-10).
#
# Every actuator lives in THIS process -- the wake watcher, the speech queue,
# D-Bus Speak/Talk/StartListening, loop restarts -- and none of them needed
# the extension. So on 2026-09-10, with the extension DISABLED, the wake model
# (streaming the room off a webcam mic) false-fired twice in 13 minutes, the
# persisted loop flag turned each into an open mic, and a private phone call
# was typed through ydotool for minutes with no badge, no Loop pill and no
# tap-to-stop: disabling the extension had removed every indicator and left
# every actuator running. Disabling the extension has to mean OFF.
#
# The instrument is the session-bus name the extension owns in enable() and
# releases in disable() (it vanishes with a shell crash too), so ownership IS
# "the extension is loaded". main() watches it; _extension_gate() is the ONE
# verdict every seam reads. An item that arrives while off is REFUSED or
# DROPPED, never held -- a burst of stale speech when the extension comes back
# is the coalescing rule's exact anti-goal. REQUIRE_EXTENSION is the seam for
# headless installs and for tests (isolation.pretend_extension()).
# ---------------------------------------------------------------------------
DESKTOP_BUS_NAME = "org.gnome.Speaks.Desktop"
REQUIRE_EXTENSION = os.environ.get("GS_REQUIRE_EXTENSION", "1") != "0"
_extension_present = False      # written by the name watch in main()
EXTENSION_OFF = ("GNOME Speaks extension is disabled (%s has no owner) -- "
                 "nothing listens, speaks or types while it is off"
                 % DESKTOP_BUS_NAME)


def _desktop_present():
    """Is the extension loaded (or is the requirement waived)?"""
    return (not REQUIRE_EXTENSION) or _extension_present


def _extension_gate():
    """None when the service may listen, speak or type; else the words."""
    return None if _desktop_present() else EXTENSION_OFF


# ---------------------------------------------------------------------------
# Quiet hours (JP, 2026-09-12): a scheduled window in which AGENT speech --
# POST /speak and POST /cast (#186; JP, 2026-10-04) -- is refused at the
# door with 503, the same "never 200 and then silence" contract as the
# extension gate. Everything the user does themself (dictation and spoken
# casts, D-Bus Speak, spell replies, AI answers, /respeak) is exempt: the
# user is present and asking. Items already in the queue at the boundary
# are left alone -- the gate is ingress only. The
# window is HH:MM local and may cross midnight; start is inclusive, end is
# exclusive; start == end is an empty window.
# ---------------------------------------------------------------------------
QUIET_HOURS_DEFAULT_START = "22:00"
QUIET_HOURS_DEFAULT_END = "08:00"


def _parse_hhmm(value, default):
    """'HH:MM' -> minutes since midnight; anything unparsable -> `default`
    (itself parsed), so a typo in prefs degrades to the default window and
    never to an exception at request time."""
    for cand in (value, default):
        try:
            hh, mm = str(cand).strip().split(":")
            hh, mm = int(hh), int(mm)
            if 0 <= hh < 24 and 0 <= mm < 60:
                return hh * 60 + mm
        except (ValueError, AttributeError):
            continue
    return 0


def _in_window(now_min, start_min, end_min):
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min       # overnight


# ---------------------------------------------------------------------------
# Call mute (JP, 2026-09-18): "nothing should ever speak when I'm on a video
# call". A call has a footprint this desktop can see without asking any app:
# another process holds a MICROPHONE capture stream (PipeWire, read through
# `pactl list source-outputs`) or a CAMERA device (/dev/video*, read through
# /proc/*/fd). Either one means speech from this service would go down the
# call. Measured 2026-09-18: pactl answers in ~0 ms, pw-dump in 20 ms; GNOME
# Settings' sound panel holds a "Peak detect" capture stream, so a bare
# "someone has the mic" rule misfires -- hence the ignore list, plus the
# service's own recorders (pw-record in this unit's cgroup). The rule fails
# TOWARD quiet: an unknown app with the mic counts as a call. Unlike quiet
# hours this mutes EVERYTHING that would play -- the queue is HELD (agent
# items wait for the call to end, new POSTs get 503), the user's own Speak,
# spell replies, Talk and AI replies are refused, the wake watcher parks --
# because the other end of the call hears all of them. Hotkey dictation
# still works: it types, it does not speak. Preference `mute_on_call`,
# default ON.
# ---------------------------------------------------------------------------
CALL_POLL_SECONDS = 2.0
CALL_IGNORE_BINARIES = frozenset({
    "gnome-control-center",   # Sound panel "Peak detect" level meter
    "pw-record", "pw-cat", "pw-play", "pw-loopback", "parecord", "parec",
    "pactl", "pavucontrol", "pipewire", "wireplumber", "pipewire-pulse",
    "speech-dispatcher", "gsd-media-keys",
})


def _parse_source_outputs(text):
    """`pactl list source-outputs` -> [{"binary","name","pid","corked"}]."""
    streams, cur = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Source Output #"):
            cur = {"binary": "", "name": "", "pid": 0, "corked": False}
            streams.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("Corked:"):
            cur["corked"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif " = " in line:
            key, val = line.split(" = ", 1)
            val = val.strip().strip('"')
            if key == "application.process.binary":
                cur["binary"] = val
            elif key == "application.name":
                cur["name"] = val
            elif key == "application.process.id":
                try:
                    cur["pid"] = int(val)
                except ValueError:
                    pass
    return streams


def _pid_in_own_unit(pid):
    """Is `pid` inside THIS service's cgroup (our recorders, the wake watcher's
    pw-record)? False on any doubt."""
    try:
        with open("/proc/%d/cgroup" % pid) as f:
            return "gnome-speaks.service" in f.read()
    except Exception:
        return False


def _call_ignored(binary, name, pid):
    b = (binary or name or "").strip()
    if not b:
        return True
    if b in CALL_IGNORE_BINARIES or b.startswith("pw-") or b.startswith("sd_"):
        return True
    return bool(pid) and (pid == os.getpid() or _pid_in_own_unit(pid))


def _speech_ready(need_azure=False):
    """Can the service speak or listen right now? None = yes, else the words
    for what is actually missing.

    The ONE owner of the "Azure Speech key not configured" verdict (#125). Six
    copy-pasted `if not CONFIG.get("key")` gates each refused a keyless install
    outright -- but with speech_backend=local (#108) or SPEECH_FORCE_OFFLINE the
    STT/TTS paths never touch Azure, so the key is not what is missing. The
    front door has to agree with the routing wyoming.skip_azure() applies
    downstream, or a complete offline install is refused at the door.

    need_azure=True is for the one caller that still has no local path: the
    agent talk seam (HTTP), which streams Azure both ways. The D-Bus Talk() has
    one since #195 (speech_tts.talk_fullduplex speaks through Wyoming then
    listens when wyoming.skip_azure()).
    """
    if CONFIG.get("key"):
        return None
    if need_azure:
        return ("Azure Speech key not configured (Talk is full-duplex Azure "
                "and has no local speech path)")
    if not wyoming_mod.enabled():
        return ("Azure Speech key not configured and no local speech server "
                "(wyoming_host) set")
    if wyoming_mod.skip_azure():
        # forced / prefer_local / azure_down: the LAN server takes the call
        return None
    if getattr(wyoming_mod, "prefer_local", lambda: False)():
        # prefer_local, but the LAN server is on cooldown: the fallback IS Azure
        return ("local speech server on cooldown after a failure, and no Azure "
                "Speech key to fall back to")
    return ("Azure Speech key not configured -- set speech_backend=local to "
            "use the local speech server")


def get_injector():
    """The process-wide injection backend (lazy, rebuilt when config changes)."""
    global _injector, _injector_method, _injector_fallback_since
    method = str(CONFIG.get("injection_method") or "ydotool").strip().lower()
    if _injector is not None and method == _injector_method and not _fallback_retry_due(rearm=False):
        return _injector
    with _injector_lock:
        if _injector is not None and method == _injector_method and not _fallback_retry_due(rearm=True):
            return _injector
        previous = _injector
        if previous is not None:
            # Hand the desktop back before swapping backends underneath it.
            try:
                previous.cancel()
            except Exception:
                log.debug("Previous injector cancel failed", exc_info=True)
        _injector = _make_injector()
        _injector_method = method
        wanted_ibus = method in ("ibus", "auto") and IbusInjector is not None
        if wanted_ibus and getattr(_injector, "name", "") == "ydotool":
            if _injector_fallback_since is None:
                _injector_fallback_since = time.monotonic()
        else:
            _injector_fallback_since = None
        log.info("Injection backend: %s (injection_method=%s)",
                 _injector.name, method)
        return _injector


def _fallback_retry_due(rearm):
    """True when the cached backend is an unwanted ydotool fallback and the
    retry interval has passed. Bounded: one retry per interval, never a spin.

    The lock-free fast path in get_injector() asks with rearm=False (a pure
    read); only the caller holding _injector_lock rearms, so several callers
    arriving together cost one attempt, and the fast path can never rearm the
    clock out from under the caller about to rebuild.
    """
    global _injector_fallback_since
    since = _injector_fallback_since
    if since is None:
        return False
    if time.monotonic() - since < _INJECTOR_RETRY_SECONDS:
        return False
    if rearm:
        _injector_fallback_since = time.monotonic()
    return True


class _LiveTyper:
    """Type streaming hypotheses off the WebSocket receive thread.

    ydotool types at 12 ms/char and is awaited synchronously, so typing a
    hypothesis inline in the recv loop starves ws.recv(): a 20-char suffix
    is ~240 ms against Azure hypotheses every 100-300 ms.  Later hypotheses
    queue in the socket, each stale one is typed and then partially erased
    by the next, and the lag grows with speaking speed.  Here the recv loop
    only drops the newest hypothesis into a one-slot mailbox; this worker
    types the diff against whatever is newest when it gets there and never
    sees the intermediates.

    `typed_holder[0]` remains the on-screen source of truth for the final
    commit arithmetic.  Only the worker writes it while the cycle is open;
    read it only after close() has joined the worker.

    `injector` is the backend PINNED by the cycle that owns this worker, not
    `get_injector()`.  A "cast typing engine" mid-utterance rebuilds the
    process-wide backend, and the half-typed hypothesis on screen belongs to
    the old one -- resolving the backend here would retract it with the new
    one (#46).
    """

    def __init__(self, typed_holder, log_fn, injector):
        self._typed = typed_holder
        self._log = log_fn
        self._inj = injector
        self._cv = threading.Condition()
        self._pending = None
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="live-typer")
        self._thread.start()

    def submit(self, text):
        """Make `text` the newest hypothesis; overwrites any untyped one."""
        with self._cv:
            self._pending = text
            self._cv.notify()

    def close(self, timeout=5.0):
        """Stop the worker, dropping anything not yet typed.

        The caller reconciles the screen against the final transcript
        itself, so an untyped intermediate is wasted keystrokes, not lost
        text.  Blocks until the in-flight replace (if any) has finished.
        """
        with self._cv:
            self._closed = True
            self._pending = None
            self._cv.notify()
        self._thread.join(timeout)
        if self._thread.is_alive():
            self._log("live typer still typing after close(); "
                      "typed_partial may be stale")

    def _run(self):
        while True:
            with self._cv:
                while self._pending is None and not self._closed:
                    self._cv.wait()
                if self._closed:
                    return
                text, self._pending = self._pending, None
            if text == self._typed[0]:
                continue
            try:
                self._inj.replace_text(self._typed[0], text)
                self._typed[0] = text
            except Exception as exc:
                # Screen state is unknown now; keep the last value we are
                # sure of rather than claim `text` is on screen.
                self._log(f"live typing failed: {exc}")


# ── Terminal-mode smart lowercasing ──────────────────────────────────────
# Lowercase by default but preserve correct casing for filesystem entries.
# Caches directory listings for 30s to avoid repeated disk I/O.

_fs_case_cache = {}   # {lowercase_name: correct_name}
_fs_case_time = 0.0

def _refresh_fs_case_cache():
    """Rebuild the case-correction lookup from common directories."""
    global _fs_case_cache, _fs_case_time
    now = time.monotonic()
    if now - _fs_case_time < 30.0:
        return
    _fs_case_time = now
    cache = {}
    for d in [os.path.expanduser("~/Projects"), os.path.expanduser("~"),
              "/etc", "/var", "/tmp"]:
        try:
            for name in os.listdir(d):
                cache[name.lower()] = name
        except OSError:
            pass
    # Also include configured phrase_list entries
    _pl = CONFIG.get("phrase_list", []) or []
    if isinstance(_pl, str):  # prefs stores an entry row as one string
        _pl = [p.strip() for p in _pl.split(",") if p.strip()]
    for phrase in _pl:
        for word in phrase.split():
            cache[word.lower()] = word
    _fs_case_cache = cache


def _terminal_lowercase(text):
    """Lowercase text but preserve casing for known filesystem entries and phrases."""
    _refresh_fs_case_cache()
    words = text.split()
    result = []
    for w in words:
        low = w.lower()
        # Check if this word matches a known filesystem entry or phrase
        corrected = _fs_case_cache.get(low)
        result.append(corrected if corrected else low)
    return " ".join(result)


def selection_read():
    """Read the currently highlighted/selected text (PRIMARY selection)."""
    for result in _run_first_available(_PRIMARY_CMDS, 5, "Selection"):
        if result.returncode == 0:
            return result.stdout
    return ""


# Voice commands: spoken punctuation → actual characters
_VOICE_COMMANDS = [
    (re.compile(r'\b(?:period|full stop)\b', re.I), '.'),
    (re.compile(r'\bcomma\b', re.I), ','),
    (re.compile(r'\bquestion mark\b', re.I), '?'),
    (re.compile(r'\bexclamation (?:mark|point)\b', re.I), '!'),
    (re.compile(r'\bcolon\b', re.I), ':'),
    (re.compile(r'\bsemicolon\b', re.I), ';'),
    (re.compile(r'\bnew line\b', re.I), '\n'),
    (re.compile(r'\bnew paragraph\b', re.I), '\n\n'),
    (re.compile(r'\bopen quote\b', re.I), '"'),
    (re.compile(r'\bclose quote\b', re.I), '"'),
    (re.compile(r'\bhyphen\b', re.I), '-'),
    (re.compile(r'\bdash\b', re.I), ' \u2014 '),
    (re.compile(r'\bellipsis\b', re.I), '...'),
    (re.compile(r'\btab key\b', re.I), '\t'),
]


# Terminal-mode spoken numbers. Azure lexical spells digits as words; a
# terminal wants digits. Two composition styles, both deterministic:
#   digit-run:  "one two seven" -> 127   (spelled digit by digit)
#   small grammar: "twenty two" -> 22, "four hundred" -> 400 (< 1000)
# Runs feed the symbol pass afterwards, so "one two seven dot zero dot
# zero dot one" -> 127.0.0.1 and "port colon eight zero eight zero"
# -> port:8080.
_NUM_UNITS = {"zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3,
              "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
              "nine": 9}
_NUM_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
              "fourteen": 14, "fifteen": 15, "sixteen": 16,
              "seventeen": 17, "eighteen": 18, "nineteen": 19}
_NUM_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
             "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


def _terminal_numbers(text):
    """Convert runs of spoken number words to digits (terminal mode)."""
    words = text.split()
    out, i = [], 0
    while i < len(words):
        w = words[i].lower()
        if w not in _NUM_UNITS and w not in _NUM_TEENS and w not in _NUM_TENS:
            out.append(words[i])
            i += 1
            continue
        # Collect the maximal run of number words.
        j = i
        run = []
        while j < len(words):
            lw = words[j].lower()
            if lw in _NUM_UNITS or lw in _NUM_TEENS or lw in _NUM_TENS or \
                    (lw == "hundred" and run):
                run.append(lw)
                j += 1
            else:
                break
        # Style 1: all single digits -> concatenate (127, 8080, versions).
        if all(r in _NUM_UNITS for r in run):
            out.append("".join(str(_NUM_UNITS[r]) for r in run))
        else:
            # Style 2: small-number grammar, segmenting greedily.
            # "twenty two" -> 22; "one hundred five" -> 105;
            # "twenty twenty six" -> 2026 (segments concatenate).
            segs, cur, k = [], None, 0
            while k < len(run):
                r = run[k]
                if r == "hundred":
                    cur = (cur if cur is not None else 1) * 100
                elif r in _NUM_TENS:
                    if cur is not None and cur % 100 == 0:
                        cur += _NUM_TENS[r]
                    else:
                        if cur is not None:
                            segs.append(cur)
                        cur = _NUM_TENS[r]
                elif r in _NUM_TEENS:
                    if cur is not None and cur % 100 == 0:
                        cur += _NUM_TEENS[r]
                    else:
                        if cur is not None:
                            segs.append(cur)
                        cur = _NUM_TEENS[r]
                else:  # unit
                    if cur is not None and cur % 10 == 0 and cur % 100 != 0:
                        cur += _NUM_UNITS[r]
                        segs.append(cur)
                        cur = None
                    elif cur is not None and cur % 100 == 0:
                        cur += _NUM_UNITS[r]
                        segs.append(cur)
                        cur = None
                    else:
                        if cur is not None:
                            segs.append(cur)
                        cur = _NUM_UNITS[r]
                k += 1
            if cur is not None:
                segs.append(cur)
            out.append("".join(str(s) for s in segs))
        i = j
    return " ".join(out)


# Terminal-mode spoken symbols. Azure's lexical form (terminal mode) spells
# symbols as words — "claude hyphen hyphen resume" — and the prose table in
# _VOICE_COMMANDS is wrong for a shell ("dash" becomes an em-dash, "- -"
# never fuses). This pass converts the shell alphabet with join rules:
#   both  — glue to both neighbours:  example dot com -> example.com
#   right — keep the space before, glue after:  ls hyphen la -> ls -la
# Adjacent symbols always fuse, so "hyphen hyphen resume" -> --resume.
# "enter"/"new line" are DELIBERATELY absent: a misheard word must never
# be able to execute a command.
_TERM_TWO_WORD = {
    ("hyphen", "hyphen"): ("--", "right"), ("dash", "dash"): ("--", "right"),
    ("at", "sign"): ("@", "both"), ("question", "mark"): ("?", "right"),
    ("forward", "slash"): ("/", "both"), ("back", "slash"): ("\\", "both"),
    ("open", "paren"): ("(", "right"), ("close", "paren"): (")", "both"),
    ("open", "bracket"): ("[", "right"), ("close", "bracket"): ("]", "both"),
    ("open", "brace"): ("{", "right"), ("close", "brace"): ("}", "both"),
    ("less", "than"): ("<", "right"), ("greater", "than"): (">", "right"),
    ("double", "quote"): ('"', "right"), ("single", "quote"): ("'", "right"),
    ("dollar", "sign"): ("$", "right"), ("percent", "sign"): ("%", "right"),
    ("exclamation", "mark"): ("!", "right"), ("exclamation", "point"): ("!", "right"),
    ("vertical", "bar"): ("|", "right"),
}
_TERM_ONE_WORD = {
    "dot": (".", "both"), "period": (".", "both"),
    "slash": ("/", "both"), "backslash": ("\\", "both"),
    "hyphen": ("-", "right"), "dash": ("-", "right"), "minus": ("-", "right"),
    "underscore": ("_", "both"), "equals": ("=", "both"),
    "colon": (":", "both"), "semicolon": (";", "right"),
    "comma": (",", "right"),
    "tilde": ("~", "right"), "pipe": ("|", "right"),
    "star": ("*", "right"), "asterisk": ("*", "right"),
    "ampersand": ("&", "right"), "percent": ("%", "right"),
    "hash": ("#", "right"), "dollar": ("$", "right"),
    "caret": ("^", "right"), "backtick": ("`", "right"),
    "bang": ("!", "right"),
}


def _terminal_symbols(text):
    """Convert spoken symbol words to characters with shell join rules."""
    words = text.split()
    out = []            # list of (chunk, is_symbol, glue)
    i = 0
    while i < len(words):
        w = words[i].lower()
        two = (w, words[i + 1].lower()) if i + 1 < len(words) else None
        if two in _TERM_TWO_WORD:
            ch, glue = _TERM_TWO_WORD[two]
            out.append((ch, True, glue))
            i += 2
            continue
        if w in _TERM_ONE_WORD:
            ch, glue = _TERM_ONE_WORD[w]
            out.append((ch, True, glue))
            i += 1
            continue
        out.append((words[i], False, None))
        i += 1

    result = []
    glue_next = False
    prev_symbol = False
    for chunk, is_symbol, glue in out:
        joined = glue_next or (is_symbol and (glue == "both" or prev_symbol))
        if result and not joined:
            result.append(" ")
        result.append(chunk)
        glue_next = is_symbol           # any symbol glues to what follows
        prev_symbol = is_symbol
    return "".join(result)


def apply_voice_commands(text):
    """Replace spoken punctuation commands with actual characters."""
    if not CONFIG.get("voice_commands", True):
        return text
    result = text
    for pattern, replacement in _VOICE_COMMANDS:
        result = pattern.sub(replacement, result)
    # Clean up whitespace before punctuation
    result = re.sub(r'\s+([.,?!:;])', r'\1', result)
    return result


_SERVICE_START_TIME = time.time()
_SERVICE_START_ISO = time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _bw_path():
    """The ``bw`` CLI to run, or None. A user unit started at boot, before any
    desktop login, has no ~/.local/bin on PATH (the GNOME session imports it
    later), so a bare "bw" was a FileNotFoundError there and the vault step
    failed silently (wakizashi, 2026-11-14). PATH first, then ~/.local/bin,
    where the vault-gate wrapper lives."""
    found = shutil.which("bw")
    if found:
        return found
    local = os.path.expanduser("~/.local/bin/bw")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return None


def _get_ha_token():
    """Home Assistant long-lived token for the spellbook's `assist` action.

    Resolution order: the ``HA_TOKEN`` environment variable, then a cache
    file, then a Vaultwarden/Bitwarden item via ``bw get password <item>``.
    The last two are DATA, not code (#129): ``CONFIG["ha_token_cache"]`` names
    the file and ``CONFIG["ha_token_item"]`` names the vault item, and both
    default to "" -- so a stock install never opens a personal path or shells
    out to a ``bw`` it does not have (that was a 10 s timeout on every
    "assist" cast before SpellUnreachable). Both keys are in ``_SYNC_FLAGS``,
    so a prefs edit applies at the next cast without a restart.

    Returns None when unavailable. The value is never logged.
    """
    token = os.environ.get("HA_TOKEN", "").strip()
    if token:
        return token
    cache = str(CONFIG.get("ha_token_cache") or "").strip()
    if cache:
        try:
            with open(os.path.expanduser(cache)) as f:
                token = f.read().strip()
            if token:
                return token
        except OSError:
            pass
    item = str(CONFIG.get("ha_token_item") or "").strip()
    bw = _bw_path() if item else None
    if bw:
        try:
            proc = subprocess.run([bw, "get", "password", item],
                                  capture_output=True, text=True, timeout=10)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def apply_auto_corrections(text):
    """Apply user-defined word corrections from config."""
    corrections = CONFIG.get("auto_corrections", {})
    if not corrections:
        return text
    for wrong, right in corrections.items():
        text = re.sub(r'\b' + re.escape(wrong) + r'\b', right, text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------------------
# Service implementation
# ---------------------------------------------------------------------------

class CancelToken:
    """One cancellable operation's private verdict.

    speech-to-cli exposes exactly one cancellation channel -- the process-wide
    ``state._cancel_event`` -- and every library call polls it.  A single bit
    cannot say *which* operation was cancelled, so the worker that starts next
    used to erase the cancel the previous one was still obeying (each worker
    opened with ``state._cancel_event.clear()``).  A token splits the two jobs
    the one bit was doing:

      * the global event stays the **wire**: the only thing that can interrupt
        a library call already in flight.  It is still set and cleared, and its
        meaning is unchanged for speech-to-cli's own CLI consumers.
      * the token is the **verdict**: set once, never reset, owned by exactly
        one operation.  Every decision the service makes about a finished
        operation -- type this transcript, record this outcome, restart the
        loop -- reads the token, so no later worker can un-cancel it.

    Same ownership shape as ``_speak_token``: the object identity *is* the
    claim, and a worker acts only on the token it was handed.
    """

    __slots__ = ("id", "label", "_event")

    def __init__(self, token_id, label):
        self.id = token_id
        self.label = label
        self._event = threading.Event()

    @property
    def cancelled(self):
        return self._event.is_set()

    def cancel(self):
        self._event.set()

    def wait_cancelled(self, timeout=None):
        return self._event.wait(timeout)

    def __repr__(self):
        mark = " cancelled" if self.cancelled else ""
        return f"<CancelToken {self.label}#{self.id}{mark}>"


class CancelRegistry:
    """Issues cancel tokens and projects them onto the one global wire.

    Lifecycle of an operation:

        token = registry.issue("stt")     # registered; cancellable from now on
        if not registry.begin(token):     # take the wire -- False if already
            ...                           #   cancelled, so never even start
        try:
            ...                           # library call polls the wire
        finally:
            registry.retire(token)        # deregister; drop the wire if ours

    ``issue`` deliberately does NOT touch the wire.  That closes the window in
    which an operation is visible to /stop but has not yet started: a cancel
    arriving there is remembered by the token, and ``begin`` then refuses.

    Only ``begin`` lowers the wire, and only for an operation that has not been
    cancelled -- so an operation can never un-cancel *itself*.  It can still
    lower a wire another live-but-cancelled operation was watching; that is the
    irreducible cost of one shared bit, and it is exactly what the verdict is
    for.  The warning logged there is the trace for "a worker outlived its
    stop".

    Lock order: the registry never calls back into the service, so its lock is
    always innermost (``_queue_current_lock -> registry`` is safe).

    This class is the ONLY place in the service that touches
    ``state._cancel_event``.  Everywhere else reads a token, so
    ``grep -n "_cancel_event" gnome-speaks-service.py`` returning only this
    class and prose is a usable check that no verdict is being taken from the
    wire again (issue #42).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._live = {}
        self._owner = None
        self._next_id = 0

    def issue(self, label):
        """Register a new operation. Cancellable immediately; not yet running."""
        with self._lock:
            self._next_id += 1
            token = CancelToken(self._next_id, label)
            self._live[token.id] = token
            return token

    def begin(self, token):
        """Hand the wire to this operation. False = cancelled before it began."""
        with self._lock:
            if token.cancelled:
                return False
            stale = [t for t in self._live.values()
                     if t is not token and t.cancelled]
            self._owner = token
            state._cancel_event.clear()
        if stale:
            log.warning("cancel: %r took the wire while %s still winding down "
                        "(their verdicts stand)", token,
                        ", ".join(repr(t) for t in stale))
        return True

    def retire(self, token):
        """Deregister a finished operation; never leave a stale cancel behind."""
        if token is None:
            return
        with self._lock:
            self._live.pop(token.id, None)
            if self._owner is token:
                self._owner = None
                state._cancel_event.clear()

    def cancel(self, token, kill_procs=True):
        """Record one operation's verdict and raise the wire."""
        if token is not None:
            token.cancel()
        self._raise_wire(kill_procs)

    def cancel_all(self, kill_procs=True):
        """Record every live operation's verdict and raise the wire.

        Verdicts are written BEFORE the wire goes up and before any join, so a
        worker that outlives its stop can still tell that it was stopped.
        """
        with self._lock:
            tokens = list(self._live.values())
        for token in tokens:
            token.cancel()
        self._raise_wire(kill_procs)
        return tokens

    def live(self):
        with self._lock:
            return list(self._live.values())

    @staticmethod
    def _raise_wire(kill_procs):
        if kill_procs:
            state.cancel_active()      # sets the wire AND terminates procs
        else:
            state._cancel_event.set()


@dataclass
class TTSQueueItem:
    """One queued HTTP speech request. Per-item overrides travel with the
    item so overlapping HTTP requests can't race on service globals."""
    id: int
    text: str
    voice: str | None = None        # Azure ShortName override
    quality: str | None = None      # "fast" | "hd" | None = service default
    output_file: str | None = None  # save-to-disk instead of playback
    enqueued_at: float = 0.0
    source: str | None = None       # coalescing key: "only my latest matters"
    drain_gen: int = 0              # _drain_gen when enqueued (see dispatcher)
    expires_at: float | None = None  # unix time; past it the item is dropped, never played


def _finite(v):
    """True for a number that is a finite float. JSON allows an int of any size (10**400): math.isfinite() raises
    OverflowError on one, and the handler would answer 500 where a bad expiry is a 400 (CodeRabbit on #220)."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _parse_speak_expiry(body, now):
    """POST /speak's expiry (Flow 6960b195) -> (expires_at unix seconds or None, error words or None).

    One of: ``expires_at`` (unix seconds, or ISO 8601 WITH an offset) or ``expires_in`` (seconds from now, in
    (0, SPEAK_EXPIRY_MAX_SECONDS]). Both at once, a bool, a non-finite number or a naive ISO time is an error: a
    sender that names an expiry wants it honoured, and a guess at the time zone could play an alarm hours late."""
    has_at, has_in = "expires_at" in body, "expires_in" in body
    if not has_at and not has_in:
        return None, None
    if has_at and has_in:
        return None, "give 'expires_at' or 'expires_in', not both"
    if has_in:
        v = body["expires_in"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v):
            return None, "'expires_in' must be a number of seconds"
        if not 0 < v <= SPEAK_EXPIRY_MAX_SECONDS:
            return None, f"'expires_in' must be in (0, {SPEAK_EXPIRY_MAX_SECONDS}] seconds"
        return now + float(v), None
    v = body["expires_at"]
    if isinstance(v, bool):
        return None, "'expires_at' must be unix seconds or ISO 8601 with an offset"
    if isinstance(v, (int, float)):
        if not _finite(v):
            return None, "'expires_at' must be a finite number"
        return float(v), None
    if isinstance(v, str):
        try:
            t = datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None, "'expires_at' is not an ISO 8601 time"
        if t.tzinfo is None or t.utcoffset() is None:
            return None, "'expires_at' needs an offset (e.g. -08:00 or Z): a naive time is ambiguous"
        return t.timestamp(), None
    return None, "'expires_at' must be unix seconds or ISO 8601 with an offset"


class _PreparedSentence:
    """One sentence of an AI reply whose synthesis is opened AHEAD of playback.

    #134: ``speech_tts.tts()`` synthesizes and plays in one call, so sentence
    N+1 could not even be *requested* until N had finished playing, and every
    sentence boundary paid the full synthesis round trip as a gap in the voice
    (Azure REST RTT, or Piper's 230-510 ms first chunk). This wraps
    speech-to-cli's two-phase seam -- ``tts_prepare()`` opens the network side
    (route selection, breakers, the Azure POST or the Wyoming stream up to
    ``audio-start``) and ``tts_play()`` runs the existing player loop -- so the
    streaming worker can prepare N+1 while N is still playing.

    Resolved through ``getattr`` at call time, never at import: an older
    speech-to-cli has no seam, and the repro harnesses stub ``speech_tts.tts``
    alone. Without the seam this degrades to a DEFERRED ``tts()`` call -- same
    audio, no prefetch, never a second copy of the player loop in this repo.

    ``close()`` is the cancel half. A handle that was prepared and then
    abandoned (a stop landed before its turn) holds an open connection with
    audio buffered behind it; it must be released, and it must never be
    played -- the verdict is the reply's CancelToken, read by the speaker
    before every ``play()``, never by this class.
    """

    __slots__ = ("text", "taken", "_kw", "_handle", "_play", "_done")

    def __init__(self, text, kw):
        self.text = text
        self.taken = threading.Event()   # set by the speaker on dequeue
        self._kw = kw
        self._handle = None
        self._play = None
        self._done = False
        prep = getattr(speech_tts, "tts_prepare", None)
        play = getattr(speech_tts, "tts_play", None)
        if prep is None or play is None:
            return
        try:
            self._handle = prep(text, **kw)
            self._play = play
        except Exception as exc:
            # The seam contract is "never raise from prepare"; if it does,
            # the deferred tts() below still speaks the sentence and reports
            # its own error the way it always has.
            log.warning("tts_prepare failed, deferring to tts(): %s", exc)
            self._handle = None
            self._play = None

    @property
    def prefetched(self):
        return self._handle is not None

    def play(self, audio_level_cb=None):
        """Play it (blocking). Exactly once; a closed handle plays nothing."""
        if self._done:
            return {"spoken": False, "cancelled": True}
        self._done = True
        handle, self._handle = self._handle, None
        if handle is not None:
            return self._play(handle, audio_level_cb=audio_level_cb)
        return speech_tts.tts(self.text, audio_level_cb=audio_level_cb,
                              **self._kw)

    def close(self):
        """Release a handle that will never be played."""
        if self._done:
            return
        self._done = True
        handle, self._handle = self._handle, None
        closer = getattr(handle, "close", None)
        if closer is not None:
            try:
                closer()
            except Exception as exc:
                log.debug("prepared sentence close failed: %s", exc)


# Frames the kernel pipe between the recorder and this process can hold:
# 65536 B / 960 B = 68 frames = 2.048 s of 16 kHz mono PCM (measured with
# F_GETPIPE_SZ). Used as the loop-mode carry-over bound below, so a tapped
# session keeps the same amount of inter-utterance audio the pipe used to
# keep on its own.
_PIPE_FRAMES = 65536 // FRAME_BYTES


class _RecorderTap:
    """Owns a recorder's stdout: a reader thread drains the pipe into memory
    from the moment recording starts, independent of what the session is
    doing upstream.

    Why this exists (#49): the pipe holds 2.048 s of audio and a WebSocket
    connect attempt can last 10 s. With nothing reading, the recorder blocks
    once the pipe fills and the audio of that interval is lost AT THE SOURCE
    -- no downstream handoff can recover what was never captured. The tap
    keeps the recorder unblocked, so a connect that ultimately fails can
    still hand the *whole* utterance to the offline recognizer.

    Consumers read frames exactly as they read the pipe before: the tap
    exposes `.stdout` (itself) and a `read(FRAME_BYTES)` that returns one
    frame, or b"" at EOF -- so `calibrate_noise(tap)` and the sender loop are
    unchanged apart from the object they read from. EOF still arrives as a
    short read AFTER the buffer drains, which is what #57/#48 wants: the
    words already captured are delivered, then the lost mic is reported.
    """

    def __init__(self, proc, frame_bytes=FRAME_BYTES, max_frames=None):
        self._proc = proc
        self._frame_bytes = frame_bytes
        if max_frames is None:
            # The honest bound. It has to cover a whole utterance PLUS the
            # longest connect window in front of it: 4 attempts x a 10 s
            # websocket connect timeout, plus 1+2+4 s of backoff = 47 s.
            # 90 s at 16 kHz mono is ~2.9 MB, and beyond it the OLDEST frames
            # go (counted in .dropped and logged) rather than the newest.
            max_frames = int((MAX_LISTEN_SECONDS + 60) * 1000 / FRAME_MS)
        self._buf = deque(maxlen=max_frames)
        self._cv = threading.Condition()
        self._eof = False
        self._closed = False
        self._dropped = 0
        self._thread = threading.Thread(
            target=self._pump, name="rec-tap", daemon=True)
        self._thread.start()

    # -- producer ---------------------------------------------------------
    def _pump(self):
        try:
            while not self._closed:
                chunk = self._proc.stdout.read(self._frame_bytes)
                if not chunk or len(chunk) < self._frame_bytes:
                    break
                with self._cv:
                    if len(self._buf) == self._buf.maxlen:
                        self._dropped += 1
                    self._buf.append(chunk)
                    self._cv.notify()
        except Exception as exc:
            log.debug("Recorder tap ended: %s", exc)
        finally:
            with self._cv:
                self._eof = True
                self._cv.notify_all()

    # -- consumer ---------------------------------------------------------
    @property
    def stdout(self):
        """calibrate_noise() takes a proc and reads proc.stdout."""
        return self

    def read(self, _n=None, timeout=10.0):
        """One frame, blocking; b"" at EOF. Mirrors proc.stdout.read(n).

        A live recorder delivers a frame every 30 ms, so the timeout only
        fires when it has genuinely stalled -- where reading the pipe would
        have blocked forever. Reported as EOF, and logged so a stall is
        distinguishable from a recorder that simply exited. Callers must not
        read a lost mic off this b"" alone: `proc.poll()` is the positive
        control (#57), and it stays valid because the tap never touches proc.
        """
        with self._cv:
            while not self._buf:
                if self._eof or self._closed:
                    return b""
                if not self._cv.wait(timeout=timeout):
                    log.warning("Recorder tap: no audio for %.0fs -- "
                                "treating as end of stream", timeout)
                    return b""
            return self._buf.popleft()

    def drain(self):
        """Every frame buffered right now, oldest first. Never blocks."""
        with self._cv:
            out = list(self._buf)
            self._buf.clear()
            return out

    def trim(self, keep):
        """Drop all but the newest `keep` frames. Returns how many went.

        Called between loop-mode cycles: audio recorded while the previous
        utterance was being processed (and its reply spoken) is not part of
        the next one, and buffering all of it would feed the recognizer the
        service's own TTS.
        """
        with self._cv:
            excess = max(0, len(self._buf) - keep)
            for _ in range(excess):
                self._buf.popleft()
            return excess

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    @property
    def dropped(self):
        return self._dropped



def _route_type_tokens(pending, in_type_tag, carry):
    """Split one streamed token into speakable text and <type> holdout.

    Returns (speak, in_type_tag, carry). `carry` is a partial "<type" / "</type"
    fragment that must be prepended to the NEXT token; it never reaches the
    speaker (2026-10-27: it used to be appended to the speech buffer, so a tag
    split across tokens was read aloud as "type" / "slash type" and its content
    was both spoken and typed).
    """
    pending = carry + pending
    speak = ""
    while pending:
        if in_type_tag:
            close_idx = pending.find("</type>")
            if close_idx >= 0:
                in_type_tag = False
                pending = pending[close_idx + 7:]
            else:
                # keep a trailing partial "</type" so the close is seen next token
                for i in range(1, min(7, len(pending) + 1)):
                    if "</type>"[:i] == pending[-i:]:
                        return speak, in_type_tag, pending[-i:]
                return speak, in_type_tag, ""
        else:
            open_idx = pending.find("<type>")
            if open_idx >= 0:
                speak += pending[:open_idx]
                in_type_tag = True
                pending = pending[open_idx + 6:]
            else:
                for i in range(1, min(6, len(pending) + 1)):
                    if "<type>"[:i] == pending[-i:]:
                        speak += pending[:-i]
                        return speak, in_type_tag, pending[-i:]
                speak += pending
                pending = ""
    return speak, in_type_tag, ""

class GnomeSpeaksService:
    """Core service logic using speech-to-cli building blocks."""

    STATES = ("idle", "listening", "processing", "speaking")

    def __init__(self):
        self._state = "idle"
        self._state_lock = threading.Lock()
        # Every claim on 'speaking' bumps this under _state_lock (see _set_state_if), and the claiming thread keeps
        # the number it got in _claim_local. A hand-back to idle fenced on it (fence=) cannot undo a newer claim:
        # speak() and talk() set 'speaking' BEFORE they publish _speak_token, so the token alone has a gap.
        self._speaking_gen = 0
        self._claim_local = threading.local()

        # Per-operation cancellation. The registry owns the verdicts; the
        # process-global state._cancel_event stays the wire (see CancelToken).
        self._cancels = CancelRegistry()

        # STT streaming state
        self._stop_event = threading.Event()  # our own, NOT state._cancel_event
        self._stt_thread = None
        self._stt_lock = threading.Lock()

        # TTS state
        self._speak_thread = None
        self._speak_lock = threading.Lock()

        # Talk (full-duplex TTS+STT) state
        self._talk_thread = None
        self._talk_lock = threading.Lock()
        # POST /talk: one conversation at a time (#196). Separate from
        # _talk_lock, which stop() takes, so the queue wait never blocks a stop.
        self._talk_seam_lock = threading.Lock()

        # STT mode selection (auto, streaming, whisper, vad, fixed)
        self._stt_mode = "auto"

        # Loop mode: consecutive batch STT ERROR cycles in this run (#117).
        # Reset by a fresh (non-quick) start, by any cycle that yields text or
        # silence, and when the cap fires. The streaming cycle loop keeps its
        # own counter -- its cycles never leave the worker.
        self._loop_error_cycles = 0

        # Inactivity timer (touched from every worker thread via _set_state)
        self._inactivity_source_id = None
        self._inactivity_lock = threading.Lock()
        self._inactivity_gen = 0
        self._quiet_override = None    # (forced: bool, until: datetime) or None
        self._on_call = None           # (binary, "microphone"|"camera", since) or None
        self._main_loop = None

        # DBus connection (set after registration)
        self._connection = None

        # Voice quality toggle (hd = DragonHD + eastus, fast = Neural + westus)
        self._voice_quality = "fast"
        self._original_tts_region = CONFIG.get("tts_region")
        self._original_tts_key = CONFIG.get("tts_key")

        # Conversation history (cleared when conversation mode toggled off)
        self._conversation_history = []
        self._conversation_lock = threading.Lock()

        # Partial transcription throttling (FIX 4)
        self._last_partial_time = 0
        self._last_partial_text = ""

        # Config file mtime cache (FIX 8)
        self._config_mtime = 0

        # Audio detection flag (FIX 12)
        self._audio_detected = False

        # Set by shutdown() and the SIGTERM handler before anything is torn
        # down. The wake watcher reads it: systemd's control-group SIGTERM ends
        # the watcher's pw-record (rc=1) at the same instant, and that EOF is
        # teardown, not a failure to retry (#137).
        self._shutting_down = False
        # shutdown() ran. main() reaches shutdown() twice on every stop -- from
        # the SIGTERM handler and again from loop.run()'s `finally` -- and each
        # step in it is a teardown that must run once (#177).
        self._shutdown_done = False

        # HTTP progress tracking for REST API status endpoint
        self._http_progress = {
            "text": "", "elapsed": 0.0, "estimated_duration": 0.0,
            "percent": 0, "started_at": 0.0,
            "pause_accumulated": 0.0, "pause_started": 0.0,
        }
        self._http_progress_lock = threading.Lock()

        # HTTP speech queue — agents on :7710 queue FIFO instead of stomping
        # each other. User speech paths set _user_speech_active to hold the
        # dispatcher (user outranks agents).
        self._tts_queue = queue.Queue(maxsize=32)
        self._tts_queue_seq = itertools.count(1)  # next() is atomic in CPython
        self._queue_current = None                # TTSQueueItem now playing
        self._queue_token = None                  # its CancelToken; same lock
        self._queue_current_lock = threading.Lock()
        # Refcounted, NOT a plain flag: user-speech paths overlap (a second
        # Speak preempting the first, a spell's Talk during an AI reply), and
        # a boolean would let the first one to finish unhold the queue while
        # the other is still playing. The Event is the dispatcher's cheap
        # read; _user_speech_depth is the truth. See _hold_user_speech.
        self._user_speech_active = threading.Event()
        self._user_speech_depth = 0
        self._user_speech_lock = threading.Lock()
        # Playback ownership token: each playback claims a fresh object();
        # a preempted worker's cleanup must not reset state it no longer owns.
        self._speak_token = None
        # The Talk() exchange whose reply window currently owns "listening"
        # (#194); None outside that window. See _watch_talk_listening.
        self._talk_listen_token = None
        # Terminal outcome per queue item (done/canceled/interrupted/error),
        # exposed on GET /queue so the /speak id isn't write-only. Exactly one
        # terminal outcome per item (Android-style invariant).
        self._queue_recent = deque(maxlen=16)
        # Utterances that expired before they could start (Flow 6960b195): refused at the door (410) or dropped
        # from the queue. Counted for GET /queue; never played. Incremented from HTTP and dispatcher threads.
        self._expired_count = 0
        self._expired_lock = threading.Lock()
        # Bumped by every drain. The dispatcher captures it before dequeuing
        # and re-reads it once it has the item, so a /stop that lands in the
        # gap between "off the queue" and "playing" still kills the item.
        # Plain int: increments race benignly (any bump is a mismatch).
        self._drain_gen = 0
        # Serializes coalesce-then-put so two concurrent bursts from the same
        # source can't interleave (drop, drop, put, put would leave two items
        # where the caller asked for one). Order is always _enqueue_lock ->
        # _tts_queue.mutex; never the reverse.
        self._enqueue_lock = threading.Lock()
        threading.Thread(target=self._tts_dispatcher, daemon=True,
                         name="tts-queue-dispatcher").start()

        # Voice spellbook (incantation layer) — "cast …" routes here instead
        # of typing/LLM. Repo default + user overlay, mtime hot-reload. The
        # overlay path is spellbook's seam, never a literal here (#152): the
        # repro harnesses pin it into scratch before constructing a service.
        self._spellbook_paths = (
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "spellbook.json"),
            spellbook.USER_SPELLBOOK_PATH,
        )
        self._spellbook = spellbook.load_spellbook(*self._spellbook_paths)
        self._spellbook_mtimes = self._spellbook_stat()
        self._spell_executor = spellbook.SpellExecutor(
            chime=self.play_sound, speak=self._spell_speak,
            dbus_self=self._spell_ctx_dbus, confirm=self.talk,
            ha_token=_get_ha_token)

        # Wake word watcher (idle-only; no-op until wake_word is enabled)
        threading.Thread(target=self._call_watcher, daemon=True,
                         name="call-watcher").start()
        threading.Thread(target=self._wake_watcher, daemon=True,
                         name="wake-watcher").start()

    # -- Config sync -------------------------------------------------------

    # Boolean flags that prefs.js can change on disk while the service runs.
    #
    # This is a SECOND config whitelist, and it must agree with the first:
    # every key here must also be in speech-to-cli's state.load_config(), or it
    # reaches CONFIG only through this side door -- which start_listening(
    # quick=True) (a wake-word-first session) never opens (#127). And every key
    # here must have a Python reader: extension.js-only keys were synced for
    # nobody. tests/repros/config-keys/verify_config_key_contract.py asserts
    # both (checks B and D; #120, #127).
    _SYNC_FLAGS = (
        # Speech provider (a STRING, applied verbatim -- the loop below does no
        # bool cast): "azure" | "local". Prefs flips it; a running service must
        # follow without a restart (#104).
        "speech_backend",
        # Mode flags
        "conversation_mode", "continuous_dictation", "dictation_mode",
        "terminal_mode", "skip_final_paste", "read_notifications",
        "wake_word", "wake_word_model", "llm_thinking",
        # Backend escape hatch: editing this key alone must be enough to get
        # off IBus, because the reason for getting off IBus may be that the
        # user cannot type.
        "injection_method",
        "speed", "pitch", "volume", "chronicle", "wake_word_secure_gate",
        # Quiet hours: a bool and two HH:MM STRINGS (applied verbatim), read
        # at request time by quiet_hours_active(); prefs edits land live.
        "quiet_hours", "quiet_hours_start", "quiet_hours_end",
        # Call mute (default ON): all speech output held while another app
        # holds the microphone or camera (see _call_watcher).
        "mute_on_call",
        # Home Assistant token source for the spellbook's `assist` action
        # (#129): two STRINGS, applied verbatim, read at cast time by
        # _get_ha_token().
        "ha_token_item", "ha_token_cache",
        # LLM provider config
        "llm_provider", "llm_model", "llm_api_key", "llm_system_prompt",
        # Chimes
        "chime_ready", "chime_processing", "chime_speak", "chime_done",
        "chime_hum", "chime_barge_in",
        # TTS voice settings (read per-call by speech_tts.py)
        "voice", "fast_voice",
        # STT / timing
        "language", "end_word", "voice_commands",
        "silence_timeout", "no_speech_timeout", "loop_silence_timeout",
        "conversation_silence_timeout", "talk_silence_timeout", "talk_max_seconds",
        "max_record_seconds",
        # Barge-in
        "enable_barge_in", "barge_in_frames", "barge_in_silence",
        # NOT the `show_*` visual toggles: only extension.js reads those (raw
        # config.json via _getConfigFlag); the service never does (#120, #127).
        # Debug
        "debug",
    )

    # How often the main loop polls CONFIG_PATH's mtime (#124). A stat every
    # 2 s is the whole cost; the parse only runs when the file changed.
    CONFIG_WATCH_SECONDS = 2

    def _reload_config_flags(self):
        """Re-read boolean mode flags from config file so prefs changes take effect.

        Skips JSON parse if file mtime is unchanged since last read.

        Two callers: the non-quick hotkey path in start_listening(), and the
        main-loop poll started by _start_config_watch() (#124). The poll is
        what makes prefs.js's "most settings apply live" true -- before it, a
        speech_backend / wake_word / chronicle flip sat on disk until the next
        NON-quick hotkey press, and wake-opened and loop sessions are quick.
        """
        try:
            mtime = os.path.getmtime(CONFIG_PATH)
            if mtime == self._config_mtime:
                return
            with open(CONFIG_PATH) as f:
                disk = json.load(f)
            # Cache the mtime only once the parse succeeded: caching it first
            # makes a failed read look like an up-to-date one, and the
            # prefs change is then never applied.
            self._config_mtime = mtime
            for key in self._SYNC_FLAGS:
                if key in disk:
                    CONFIG[key] = disk[key]
        except Exception as exc:
            log.debug("Config reload skipped: %s", exc)

    def _start_config_watch(self):
        """Poll CONFIG_PATH from the main loop so prefs changes land without a
        hotkey press (#124). Returns the GLib source id.

        A timer, not a Gio.FileMonitor: prefs.js and _save_config_flag both
        publish by rename, but a monitor still fires per event and a parse
        that fails mid-write would not be retried until the next one. The
        mtime gate in _reload_config_flags already makes polling free.
        """
        def _tick():
            self._reload_config_flags()
            return GLib.SOURCE_CONTINUE
        return GLib.timeout_add_seconds(self.CONFIG_WATCH_SECONDS, _tick)

    def _save_config_flag(self, key, value):
        """Write a single flag back to the config file so prefs stays in sync.

        Read-modify-write under _config_write_lock, published with an atomic
        rename. Both halves matter:

        - the lock keeps two service threads (a D-Bus toggle and an HTTP
          spell, say) from each merging onto the same base and dropping one
          another's flag;
        - the rename keeps readers out of the write. open(path, "w")
          truncates in place, and prefs.js's merge-on-write re-reads this
          file — on a parse failure it falls back to `onDisk = {}` and
          writes back a config.json holding only the key it was editing,
          taking the Azure credentials with it.
        """
        CONFIG[key] = value
        try:
            with _config_write_lock:
                try:
                    with open(CONFIG_PATH) as f:
                        disk = json.load(f)
                    if not isinstance(disk, dict):
                        raise ValueError("config.json is not an object")
                except FileNotFoundError:
                    disk = {}
                disk[key] = value
                tmp = f"{CONFIG_PATH}.tmp.{os.getpid()}"
                os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
                try:
                    with open(tmp, "w") as f:
                        json.dump(disk, f, indent=2)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, CONFIG_PATH)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
        except Exception as e:
            log.warning("Failed to save config flag %s: %s", key, e)

    # -- State management --------------------------------------------------

    @property
    def current_state(self):
        with self._state_lock:
            return self._state

    _VALID_TRANSITIONS = {
        "idle": {"listening", "speaking"},
        "listening": {"processing", "idle"},
        "speaking": {"idle", "listening"},  # listening: hands-free auto-restart
        "processing": {"idle", "speaking"},
    }

    def _set_state(self, new_state):
        """Set state and emit StateChanged on the main loop.

        Signal emission is queued inside the lock to prevent another thread
        from changing state between the assignment and the GLib.idle_add.
        """
        self._set_state_if(new_state)

    def _set_state_if(self, new_state, expected=None, fence=None):
        """Compare-and-set state. Returns True if the state is new_state on exit.

        fence: a claim number from _speaking_claim(); the transition happens only while no newer claim on
        'speaking' has been made (checked under the same lock as the write).

        expected: states the transition may start from; None = any (plain
        _set_state). With it, the read and the write are ONE step under
        _state_lock -- the fence two paths race for (#167): the queue
        dispatcher claims idle|speaking -> speaking, start_listening() claims
        idle -> listening. A check-then-act pair ("state is idle" ... later
        "_set_state") let listening land between the dispatcher's gate check
        and its claim: the agent item played over the opening mic and its
        worker then forced idle while the dictation ran (deterministic in
        tests/repros/cancel-tokens/repro_g_gate_vs_listen.py). Whoever claims
        first wins; the other sees a non-idle state and holds back.
        """
        with self._state_lock:
            if fence is not None and self._speaking_gen != fence:
                return False
            if self._state == new_state:
                if new_state == "speaking":
                    self._bump_speaking_claim()     # a re-claim is a claim: speak() over a queue item
                return True
            if expected is not None and self._state not in expected:
                return False
            if new_state == "speaking":
                self._bump_speaking_claim()
            allowed = self._VALID_TRANSITIONS.get(self._state, set())
            if new_state not in allowed:
                log.warning("Unexpected transition %s -> %s (forcing)", self._state, new_state)
            old = self._state
            self._state = new_state
            GLib.idle_add(self._emit_state_changed, new_state)
        log.info("State %s -> %s", old, new_state)
        if new_state == "idle":
            # Idle means no utterance is in flight, so it is the one place
            # every path — streaming, single-shot, conversation, error — is
            # guaranteed to pass through. end() is idempotent and flushes any
            # coalesced commit, so the IBus backend hands the user's input
            # method back here rather than depending on each call site to
            # remember. The watchdog covers the case where even this is missed.
            try:
                get_injector().end()
            except Exception:
                log.debug("Injector end() failed", exc_info=True)
        self._reset_inactivity_timer()
        return True

    def _bump_speaking_claim(self):
        """Caller holds _state_lock."""
        self._speaking_gen += 1
        self._claim_local.gen = self._speaking_gen

    def _speaking_claim(self):
        """The number of this thread's latest claim on 'speaking' (None if it never claimed)."""
        return getattr(self._claim_local, "gen", None)

    def _emit_state_changed(self, state_str):
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "StateChanged",
                GLib.Variant("(s)", (state_str,)),
            )
            # The same state as a readable property (#194): a mirror that
            # binds properties (a page, a status bar) gets it without polling
            # GetState.
            self._connection.emit_signal(
                None, OBJECT_PATH, "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (
                    INTERFACE_NAME, {"State": GLib.Variant("s", state_str)},
                    [])),
            )
        return False

    def _emit_transcription_ready(self, text):
        _chronicle_append("you", text)
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "TranscriptionReady",
                GLib.Variant("(s)", (text,)),
            )
        return False

    def _emit_partial_transcription(self, text):
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "PartialTranscription",
                GLib.Variant("(s)", (text,)),
            )
        return False

    def _throttled_partial_transcription(self, text):
        """Throttle partial transcription D-Bus signals during STT.

        Only emits if text has changed AND at least 150ms elapsed since last emit.
        Called from worker threads — schedules via GLib.idle_add when emitting.
        """
        now = time.monotonic()
        if text == self._last_partial_text:
            return
        if (now - self._last_partial_time) < 0.15:
            return
        self._last_partial_text = text
        self._last_partial_time = now
        GLib.idle_add(self._emit_partial_transcription, text)

    def _emit_subtitle_update(self, text, duration, percent):
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "SubtitleUpdate",
                GLib.Variant("(sdi)", (text, duration, percent)),
            )
        return False

    def _emit_audio_level(self, level):
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "AudioLevel",
                GLib.Variant("(d)", (level,)),
            )
        return False

    def _emit_stt_status(self, speech_detected, timeout_fraction):
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "STTStatus",
                GLib.Variant("(bd)", (speech_detected, timeout_fraction)),
            )
        return False

    def _emit_error(self, message):
        log.error("Error signal: %s", message)
        if self._connection is not None:
            self._connection.emit_signal(
                None, OBJECT_PATH, INTERFACE_NAME,
                "Error",
                GLib.Variant("(s)", (message,)),
            )
        return False

    # -- Inactivity timer --------------------------------------------------

    def _reset_inactivity_timer(self):
        """Restart the idle-exit timer. Called from every _set_state, i.e.
        from worker threads that transition state concurrently.

        Serialized: read-remove-add on _inactivity_source_id used to race,
        and two threads landing on the same id both removed it (GLib
        "Source ID N was not found") and then both stored theirs — orphaning
        a live 10-minute timer per collision. Each orphan later fires, and
        a fire that finds the service idle quits the main loop, so the
        service exits while it is still in use. Measured: 1144 orphaned
        timers from 3s of two-thread state churn.
        """
        with self._inactivity_lock:
            if self._inactivity_source_id is not None:
                GLib.source_remove(self._inactivity_source_id)
                self._inactivity_source_id = None
            if INACTIVITY_TIMEOUT_SEC <= 0:
                return
            self._inactivity_gen += 1
            self._inactivity_source_id = GLib.timeout_add_seconds(
                INACTIVITY_TIMEOUT_SEC, self._on_inactivity_timeout,
                self._inactivity_gen,
            )

    def _on_inactivity_timeout(self, gen):
        with self._inactivity_lock:
            if gen != self._inactivity_gen:
                # Superseded while we sat in the main-loop dispatch queue:
                # not ours to act on, and must not clobber the live handle.
                return False
            self._inactivity_source_id = None  # one-shot; already spent
        if self.current_state == "idle":
            log.info("Inactivity timeout reached, quitting.")
            if self._main_loop is not None:
                self._main_loop.quit()
            return False
        self._reset_inactivity_timer()
        return False

    # -- STT: Streaming WebSocket using speech-to-cli building blocks ------

    def start_listening(self, quick=False, wake=False):
        """Start microphone recording with STT. Returns 'ok' or error string.

        wake=True marks a session opened by the wake word (hands-free, no
        deliberate hotkey press) — see _wake_gate_blocks.

        If quick=True, skip config reload and audio detection refresh.
        Used for tight loop restarts where config hasn't changed.
        """
        # Master switch first: nothing below may run with the extension off
        # (wake, hotkey, loop restart, D-Bus -- every caller lands here).
        blocked = _extension_gate()
        if blocked:
            log.info("start_listening refused: %s", blocked)
            return f"error: {blocked}"
        # A quick restart continues the SAME session (loop cycle, AI+Loop
        # retry), so it inherits how that session was opened; only a fresh
        # start -- the hotkey -- clears the wake mark (#55).
        if wake:
            self._wake_initiated = True
        elif not quick:
            self._wake_initiated = False
        # Prevent concurrent STT threads from rapid clicks -- and from the
        # "stop, it didn't stop, press again" sequence: stop() keeps the
        # reference to a worker that outlived its join, so a second worker is
        # never spawned beside one that still owns the recorder and the WS.
        # For quick (loop) restarts, briefly wait for the old thread to finish
        # since the loop restart fires before the thread fully exits.  A
        # worker restarting from its own thread must not join itself.
        me = threading.current_thread()
        with self._stt_lock:
            prev = self._stt_thread
        if prev is not None and prev is not me and prev.is_alive():
            if quick:
                prev.join(timeout=1.0)
            if prev.is_alive():
                log.warning("STT thread already running, ignoring start_listening")
                return "error: STT thread already running"

        if not quick:
            self._reload_config_flags()
            # A deliberate start is a new run: an error streak from the last
            # one must not shorten this one (#117).
            self._loop_error_cycles = 0
            if not self._audio_detected:
                _refresh_audio_detection()
                self._audio_detected = True
        if self.current_state != "idle":
            return f"error: busy ({self.current_state})"

        # Determine effective mode
        mode = self._stt_mode
        if mode == "auto":
            if HAS_WS and HAS_VAD:
                mode = "streaming"
            elif HAS_VAD:
                mode = "vad"
            else:
                mode = "fixed"

        # Azure marked down (60 s breaker) or SPEECH_FORCE_OFFLINE: the
        # streaming path has no offline seam of its own, so the session goes
        # to the batch path, which carries the Wyoming fallback. Without this
        # every press during an outage paid the full WS backoff and lost the
        # speech (#49).
        if mode == "streaming" and wyoming_mod.skip_azure():
            mode = "vad" if HAS_VAD else "fixed"
            log.info("Skipping Azure STT (%s) — routing to %s via the local Wyoming server",
                     _speech_route_words(), mode)

        # Use non-streaming STT backends (whisper, vad, fixed)
        if mode in ("whisper", "vad", "fixed"):
            if mode == "whisper" and not HAS_WHISPER:
                GLib.idle_add(self._emit_error, "faster-whisper not installed")
                return "error: no whisper support"
            if mode != "whisper":
                missing = _speech_ready()
                if missing:
                    GLib.idle_add(self._emit_error, missing)
                    return "error: speech not configured"

            # Atomic idle -> listening (#167): the idle check above is a
            # snapshot; the dispatcher may have claimed "speaking" since.
            if not self._set_state_if("listening", expected=("idle",)):
                return f"error: busy ({self.current_state})"
            self._stop_event.clear()

            # Issued before the thread exists: a stop() arriving in the gap
            # between here and the worker's first instruction is remembered by
            # the token, and the worker then refuses to start.
            with self._stt_lock:
                self._stt_thread = threading.Thread(
                    target=self._batch_stt_worker,
                    args=(mode, self._cancels.issue("stt")),
                    daemon=True,
                )
                self._stt_thread.start()
            return "ok"

        # Streaming mode (default)
        missing = _speech_ready()
        if missing:
            GLib.idle_add(self._emit_error, missing)
            return "error: speech not configured"

        if not HAS_WS:
            GLib.idle_add(self._emit_error, "websocket-client not installed")
            return "error: no websocket support"

        # Atomic idle -> listening (#167), see the batch path above.
        if not self._set_state_if("listening", expected=("idle",)):
            return f"error: busy ({self.current_state})"
        self._stop_event.clear()

        with self._stt_lock:
            self._stt_thread = threading.Thread(
                target=self._streaming_stt_worker,
                args=(self._cancels.issue("stt-stream"),),
                daemon=True,
            )
            self._stt_thread.start()
        return "ok"

    def _idle_after_stt(self):
        """Return to idle only if the mic path still owns the state.

        The state fence for STT, mirroring _speak_token's for playback: a
        worker that outlived its stop must not pull a later utterance out of
        "speaking" on its way out.
        """
        with self._state_lock:
            owned = self._state in ("listening", "processing")
        if owned:
            self._set_state("idle")

    @staticmethod
    def _reap_recorder(proc):
        """Kill a recorder process and stop tracking it.

        pw-record ignores SIGTERM -- escalate to SIGKILL after a short wait.
        Safe to call on a process that already exited.
        """
        try:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                log.debug("Recorder ignored SIGTERM, sending SIGKILL")
                proc.kill()
                proc.wait(timeout=1.0)
        except Exception as exc:
            log.debug("Recorder cleanup error: %s", exc)
        state.unregister_proc(proc)

    def _batch_stt_worker(self, mode, cancel_token=None):
        """Background thread: batch STT using stt() dispatcher (whisper, vad, fixed).

        cancel_token is this listening session's verdict. It is consulted after
        stt_dispatch returns, because the library cannot be trusted to have
        seen the cancel: stt_fixed() checks is_cancelled() exactly once and
        then POSTs to Azure with a 30s timeout, and any worker that started in
        the meantime has taken the wire down. Without this check a transcript
        lands at the cursor after the user asked for silence.
        """
        if cancel_token is None:
            cancel_token = self._cancels.issue("stt")
        started = self._cancels.begin(cancel_token)
        try:
            if not started:
                log.info("STT cancelled before it began")
                GLib.idle_add(self._emit_transcription_ready, "")
                self._idle_after_stt()
                return
            # Live typing on the batch route (2026-09-12). With
            # speech_backend=local EVERY dictation lands here, and until now
            # this path delivered one final transcript after the utterance
            # ended -- the badge's live transcript and typing-as-you-speak,
            # both streaming-path features, silently did not exist on the
            # local route. speech-to-cli now re-transcribes the utterance so
            # far (stt_vad partial_cb) and each hypothesis goes where the
            # streaming path sends its own: the throttled PartialTranscription
            # signal (badge/subtitles) and the pinned backend's _LiveTyper.
            # Same rules as the streaming cycle: dictation mode, not
            # conversation, backend available, wake gate consulted ONCE before
            # the first partial (#55); the backend is PINNED for the utterance
            # (#46) and handed down so the final reconciles against what THIS
            # backend typed.
            inj = get_injector()
            typed_partial = [""]
            typer = None
            partial_cb = None
            if _STT_HAS_PARTIAL_CB and mode == "vad":
                live_typing = (CONFIG.get("dictation_mode", True)
                               and not CONFIG.get("conversation_mode", False)
                               and inj.available()
                               and not self._wake_gate_blocks())
                use_lexical = CONFIG.get("terminal_mode", False)
                if live_typing:
                    typer = _LiveTyper(typed_partial, log.debug, inj)

                def partial_cb(text, _typer=typer, _lex=use_lexical):
                    shown = _terminal_lowercase(text) if _lex else text
                    self._throttled_partial_transcription(shown)
                    if _typer is not None:
                        _typer.submit(shown)
            # stop_when: the dictation hotkey / a loop-mode badge tap sets
            # _stop_event, and the batch (VAD) recorder must FINISH on it --
            # keep the words, return -- not run on until silence or 30 s. The
            # cancel wire is deliberately not used here: that abandons (#110).
            kwargs = dict(stop_when=self._stop_event.is_set) if _STT_HAS_STOP_WHEN else {}
            if partial_cb is not None:
                kwargs["partial_cb"] = partial_cb
            try:
                result = stt_dispatch(mode=mode, **kwargs)
            finally:
                if typer is not None:
                    typer.close()      # joins: typed_partial[0] is now stable
            self._deliver_stt_result(result, mode, cancel_token, inj=inj,
                                     typed_partial=typed_partial[0] if typer else None)
        except Exception as exc:
            log.exception("Batch STT (%s) failed: %s", mode, exc)
            self._stt_error_exit(mode, str(exc), cancel_token)
        finally:
            self._cancels.retire(cancel_token)

    def _deliver_stt_result(self, result, mode, cancel_token, inj=None,
                            typed_partial=None):
        """Route one finished batch-STT result: spellbook, LLM, cursor, or
        clipboard, then idle/loop. Shared by the batch worker and the
        streaming path's offline fallback.

        `inj` is the backend the worker pinned for this utterance; `typed_partial`
        is what its _LiveTyper left on screen. Empty/None = nothing was live-typed
        (no partial arrived, or no typer), and the final goes through commit()
        exactly as before the seam.
        Every exit that does not deliver text erases it; the dictation exit
        reconciles it (replace_text, separator in loop mode, finalize) instead
        of committing a second copy -- the streaming cycle's rules."""
        if inj is None:
            inj = get_injector()

        def erase_live():
            if typed_partial:
                inj.send_backspaces(len(typed_partial))

        if cancel_token.cancelled or result.get("cancelled"):
            log.info("STT cancelled — transcript discarded (%d chars)",
                     len(result.get("text") or ""))
            erase_live()
            GLib.idle_add(self._emit_transcription_ready, "")
            self._idle_after_stt()
            _schedule_warmup()
            return

        # stt_vad()/stt_fixed() report a TOTAL failure -- Azure unreachable and
        # the Wyoming fallback failed too, or the recorder died -- as
        # {"error": ...} with no "text" key at all. Reading only "text" turned
        # that into "No speech detected" and a silent idle (#130); with
        # speech_backend=local every streaming dictation is routed here, so
        # this is the primary offline path, not a corner. Toast it like the
        # worker's own exception path does.
        error = result.get("error")
        if error:
            log.error("Batch STT (%s) failed: %s", mode, error)
            erase_live()
            self._stt_error_exit(mode, str(error), cancel_token)
            return

        # No frames at all is NOT silence -- silence has frames (the VAD
        # recorder keeps its calibration frames). stt_vad()/stt_whisper()
        # answer {"text": "", "status": "NoAudio"} when the recorder yielded
        # nothing -- a lost microphone -- and they answer in milliseconds.
        # Read as silence it was a quiet idle single-shot (the streaming path
        # toasts a lost mic, #57), and now that silence continues the loop
        # (#166) it would be a hot loop of recorder spawns. So it takes the
        # error exit: a toast at once single-shot, the #117 cap in a loop.
        if result.get("status") == "NoAudio":
            log.error("Batch STT (%s): recorder produced no audio", mode)
            erase_live()
            self._stt_error_exit(mode, "recorder produced no audio (microphone lost?)",
                                 cancel_token)
            return

        # Text or clean silence: the backend answered, so the error streak
        # (#117) is over whatever happens next.
        self._loop_error_cycles = 0
        user_text = result.get("text", "")

        self._set_state("processing")

        # Spell incantations ("cast …") short-circuit typing/LLM routing;
        # matched on the raw transcript before punctuation substitution.
        if user_text and typed_partial and self._is_cast(user_text):
            # A spoken incantation was live-typed while it was being said:
            # take it back before it runs, or "cast loop" leaves "cast loop"
            # in the field.
            erase_live()
            typed_partial = None
        if user_text and self._try_cast(user_text):
            GLib.idle_add(self._emit_transcription_ready, user_text)
            self._idle_after_stt()
            _schedule_warmup()
            return

        if user_text:
            user_text = apply_voice_commands(user_text)
            user_text = apply_auto_corrections(user_text)
            GLib.idle_add(self._emit_transcription_ready, user_text)
            log.info("Transcription (%s): %s", mode, user_text[:100])

            if CONFIG.get("conversation_mode", False):
                self._conversation_worker(user_text)
                # One-shot: turn off after AI responds
                if not CONFIG.get("continuous_dictation", False):
                    self._save_config_flag("conversation_mode", False)
                # Warmup + restart already handled inside _conversation_worker
                return

            if CONFIG.get("dictation_mode", True):
                if self._wake_gate_blocks():
                    erase_live()   # the gate refused at session start; nothing was typed
                elif typed_partial:
                    # Something was live-typed: reconcile it with the final,
                    # never type a second copy -- fix the divergent tail, then the loop's
                    # separator (a pre-edit backend restores its own between
                    # commits), then make the live text stick (#45 -- on IBus
                    # it is a volatile pre-edit that end() would discard).
                    if typed_partial != user_text:
                        inj.replace_text(typed_partial, user_text)
                    if (CONFIG.get("continuous_dictation", False)
                            and not inj.supports_preedit()):
                        inj.type_text(" ")
                    inj.finalize(user_text)
                else:
                    inj.commit(user_text)
            else:
                erase_live()
                clipboard_write(user_text)
        else:
            log.info("No speech detected (%s)", mode)
            erase_live()
            GLib.idle_add(self._emit_transcription_ready, "")

        self._idle_after_stt()
        _schedule_warmup()

        # Continuous dictation re-enters listening after text AND after clean
        # silence (#166). The streaming cycle loop always did -- a quiet cycle
        # is "no speech in loop cycle, continuing", and only a stop or the
        # error cap (#117) ends the run -- but here the restart was gated on
        # user_text, so a silent {"text": ""} went idle with no restart and no
        # toast, Loop pill still on. With speech_backend=local every session
        # is routed to this path, so "Loop" meant one utterance or one
        # NO_SPEECH_TIMEOUT of quiet, then silently off. A silent cycle is one
        # NO_SPEECH_TIMEOUT recording (7 s, speech-to-cli state.py) and one
        # STT round trip; the streaming loop streams audio through its 60 s
        # windows, so parity holds for cost as well as for semantics. Not a
        # hot loop: a recorder yielding no frames is NoAudio and took the
        # error exit above. The guard is the standard one and is re-checked
        # when the source fires (_restart_listening_cb): the loop flag and
        # _stop_event. A badge tap (#110) sets _stop_event before the recorder
        # returns, so a tapped-out cycle -- text or silence -- ends the run
        # here; a stop() never reaches this line (its token verdict returned
        # above).
        if CONFIG.get("continuous_dictation", False) and not self._stop_event.is_set():
            if not user_text:
                if self._wake_initiated:
                    # A hands-free session loops only while it hears words.
                    # The wake model has a false-positive rate (2026-09-10:
                    # two in 13 minutes, off a webcam mic), and with the loop
                    # flag persisted each one became an open mic that typed
                    # the room until someone found a stop. Quiet closes the
                    # mic; the Loop flag stays on for the hotkey.
                    log.info("Wake session: quiet cycle, closing the mic "
                             "(Loop stays on for the hotkey)")
                    return
                # Quiet cycle = the natural gap for starved queue items
                # (agent messages, spell replies) to play before the mic
                # reopens -- the same call the streaming loop makes on its
                # quiet cycles. No-op on an empty queue; bails on stop.
                log.info("Loop: no speech this cycle (%s), re-entering listening", mode)
                self._drain_speech_gap()
            GLib.idle_add(self._restart_listening_cb(
                lambda: (CONFIG.get("continuous_dictation", False)
                         and not self._stop_event.is_set())))

    def _stt_error_exit(self, mode, error, cancel_token):
        """One batch STT cycle ended in an ERROR -- not silence. The single
        exit for the worker's exception path and the {"error": ...} result
        (#130), so the two cannot drift.

        Single-shot: toast at once, as before. Continuous dictation: one
        error is not the end of the run -- a single Azure hiccup used to kill
        the loop -- so re-enter listening, but count it, and after
        LOOP_ERROR_CAP CONSECUTIVE error cycles stop this run with ONE toast
        that names the speech route (#117). The loop flag is left on: the next
        tap resumes the loop. Silence never counts.

        The restart is gated like every restart guard: on
        CONFIG['continuous_dictation'] AND _stop_event, re-checked when the
        source fires. _stop_event is set by stop_listening() -- the tap that
        ends a loop run (#110) -- and by stop(); the token is stop()'s verdict
        and is checked here too, so a session stop() abandoned can never
        re-open the mic.
        """
        GLib.idle_add(self._emit_transcription_ready, "")
        self._idle_after_stt()
        _schedule_warmup()
        looping = (CONFIG.get("continuous_dictation", False)
                   and not self._stop_event.is_set()
                   and not cancel_token.cancelled)
        if not looping:
            self._loop_error_cycles = 0
            GLib.idle_add(self._emit_error, f"STT failed: {error}")
            return
        self._loop_error_cycles += 1
        if self._loop_error_cycles >= LOOP_ERROR_CAP:
            cycles = self._loop_error_cycles
            self._loop_error_cycles = 0
            self._report_loop_error_cap(cycles, error)
            return
        log.warning("Loop: STT error %d/%d (%s: %s), re-entering listening",
                    self._loop_error_cycles, LOOP_ERROR_CAP, mode, error)
        GLib.idle_add(self._restart_listening_cb(
            lambda: (CONFIG.get("continuous_dictation", False)
                     and not self._stop_event.is_set())))

    def _report_loop_error_cap(self, cycles, error):
        """The single place the "loop stopped on errors" verdict reaches the
        user (#117): ONE toast naming the speech route -- the diagnosis -- and
        the last failure. Both loop shapes (batch restarts and the streaming
        cycle loop) report through here so the wording, and the once-ness,
        cannot drift apart. The loop flag is deliberately not touched: the
        next tap resumes continuous dictation.
        """
        route = _speech_route_words()
        log.warning("Loop stopped after %d consecutive STT errors (%s): %s",
                    cycles, route, error)
        self._report_loop_stopped(f"Continuous dictation paused after {cycles} STT "
                                  f"failures in a row ({route}): {error}")

    def _report_loop_stopped(self, message):
        """The one seam through which "this loop run has stopped" reaches the
        user: the #117 error cap and the #173 restart bound both end here, so
        a run can never end silently from a new path without a reviewer
        seeing that it bypassed this. ONE toast; the loop flag is left alone
        (the next tap resumes continuous dictation)."""
        GLib.idle_add(self._emit_error, message)

    def _report_recorder_dead(self, cycle):
        """The single place the lost-microphone verdict reaches the user.

        Reported ONCE per session and only after the words already captured
        have been delivered -- in addition to the text, never instead of it
        (#57/#48). Both session exits go through here so the wording, and the
        once-ness, cannot drift apart.
        """
        log.warning("Recorder exited mid-session (cycle %d) -- microphone lost",
                    cycle)
        GLib.idle_add(self._emit_error,
                      "Microphone disconnected — plug it in and press the hotkey")

    def _offline_stt_session(self, proc, tap, cancel_token, stopping, _log,
                             reason=None, recorder_dead=None):
        """Finish a streaming session whose WebSocket never came up.

        Takes over the recorder's tap and hands the audio to
        _rest_stt_fallback, which goes straight to Wyoming while Azure is
        marked down. `proc` is here ONLY as the liveness control (poll());
        the recorder is reaped by the cycle's teardown envelope, which owns
        it.

        ORDER MATTERS. The backlog the tap already holds -- everything
        recorded since the recorder started, including the whole connect
        attempt -- is drained FIRST and unconditionally. A stop request means
        "finish this utterance", not "throw it away": stop_listening() (the
        dictation hotkey) is the normal way a press ends while a connect is
        still pending, and it wants the words. Only stop() discards, it does
        so by cancelling the token, and that verdict is applied once, in
        _deliver_stt_result. Consulting stopping() before the drain handed
        the recognizer nothing but the calibration frames.
        """
        try:
            # Reads the head of the backlog (already buffered -- never
            # blocks) and gives those frames back, so the utterance stays in
            # order.
            energy_threshold, cal_frames = calibrate_noise(tap)
            frames = list(cal_frames) + tap.drain()
        except Exception as exc:
            log.exception("Offline STT drain failed: %s", exc)
            energy_threshold, frames = 500.0, []
        _log(f"offline: {len(frames)} frames buffered before handoff "
             f"({len(frames) * FRAME_MS / 1000.0:.2f}s)"
             + (f", {tap.dropped} dropped" if tap.dropped else ""))
        try:
            vad = webrtcvad.Vad(state.VAD_AGGRESSIVENESS) if HAS_VAD else None
            max_silence = int(state.SILENCE_TIMEOUT * 1000 / FRAME_MS)
            max_no_speech = int(state.NO_SPEECH_TIMEOUT * 1000 / FRAME_MS)
            min_speech = int(state.MIN_SPEECH_DURATION * 1000 / FRAME_MS)
            max_frames = int(MAX_LISTEN_SECONDS * 1000 / FRAME_MS)
            silence_frames = speech_frames = 0
            # Seed the VAD counters from the backlog: the utterance may
            # already be over (spoken and finished during a 10 s connect),
            # and a loop starting from zero would then sit through the
            # no-speech timeout before agreeing.
            for _f in frames:
                if is_speech_energy(_f, vad, energy_threshold):
                    speech_frames += 1
                    silence_frames = 0
                else:
                    silence_frames += 1
            total_frames = len(frames)
            done = ((speech_frames >= min_speech and silence_frames >= max_silence)
                    or (speech_frames == 0 and total_frames >= max_no_speech))
            while not done and not stopping() and total_frames < max_frames:
                chunk = tap.read(FRAME_BYTES)
                if not chunk or len(chunk) < FRAME_BYTES:
                    _log(f"offline: recorder EOF at frame {total_frames}")
                    # Same classification as the sender loop (#57): a quiet
                    # pipe is not proof of a lost mic, poll() is, and the
                    # token is the only signal that says we asked for it.
                    if recorder_dead is not None and not cancel_token.cancelled:
                        try:
                            proc.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            pass
                        if proc.poll() is not None:
                            _log("offline: recorder exited -- microphone lost")
                            recorder_dead.set()
                    break
                frames.append(chunk)
                total_frames += 1
                is_speech = is_speech_energy(chunk, vad, energy_threshold)
                if is_speech:
                    speech_frames += 1
                    silence_frames = 0
                else:
                    silence_frames += 1
                if total_frames % 3 == 0:
                    GLib.idle_add(self._emit_audio_level,
                                  min(rms_energy(chunk) / 10000.0, 1.0))
                    GLib.idle_add(self._emit_stt_status, is_speech,
                                  min(silence_frames / max_silence if speech_frames
                                      else total_frames / max_no_speech, 1.0))
                if speech_frames >= min_speech and silence_frames >= max_silence:
                    break
                if speech_frames == 0 and total_frames >= max_no_speech:
                    break
            _log(f"offline: REC END speech={speech_frames} total={total_frames}")
        except Exception as exc:
            # Keep whatever was already captured: a broken capture loop is no
            # reason to throw the user's words away as well.
            log.exception("Offline STT capture failed: %s", exc)
            GLib.idle_add(self._emit_error, f"STT failed: {exc}")
        finally:
            tap.close()

        text = ""
        if frames and not cancel_token.cancelled:
            self._set_state("processing")
            text = _rest_stt_fallback(frames, _log) or ""
        self._deliver_stt_result({"text": text}, "offline", cancel_token)

        # Report AFTER delivery, and at most one toast. A lost mic is the
        # actionable diagnosis and outranks "the websocket failed"; text that
        # actually landed outranks both (#57: in addition to the words, never
        # instead of them).
        dead = recorder_dead is not None and recorder_dead.is_set()
        if dead and not cancel_token.cancelled:
            self._report_recorder_dead(0)
        elif text:
            log.warning("Azure STT WebSocket unreachable (%s) — "
                        "recognized offline instead", reason)
        elif reason is not None and not cancel_token.cancelled:
            GLib.idle_add(self._emit_error, f"STT WebSocket failed: {reason}")

    def _streaming_stt_worker(self, cancel_token=None):
        """Thread entry: run one streaming STT session and always retire its
        cancel token, whichever of the cycle body's exits is taken."""
        if cancel_token is None:
            cancel_token = self._cancels.issue("stt-stream")
        try:
            self._streaming_stt_cycle(cancel_token)
        finally:
            self._cancels.retire(cancel_token)

    def _streaming_stt_cycle(self, cancel_token):
        """Streaming STT using speech-to-cli building blocks.

        cancel_token separates the two things _stop_event was being asked to
        mean at once. stop_listening() ends the utterance and KEEPS the text
        (the dictation hotkey); stop() -- D-Bus Stop, POST /stop, "cast stop",
        every user-speech preemption -- ABANDONS it. Both set _stop_event, and
        _stop_event is also cleared by the next start_listening(), so it can
        neither express the difference nor survive a restart. Only stop()
        cancels the token, and only the token gates the transcript.

        In continuous dictation (loop) mode, keeps the recorder process AND
        WebSocket session alive across multiple utterances — only the sender
        thread and per-cycle state are reset between cycles.  This eliminates
        WS session reinit (~50ms), recorder startup, and thread-creation
        overhead that the old start_listening(quick=True) path incurred.
        """
        if not self._cancels.begin(cancel_token):
            log.info("Streaming STT cancelled before it began")
            GLib.idle_add(self._emit_transcription_ready, "")
            self._idle_after_stt()
            return

        def _stopping():
            """This cycle must wind down. Says nothing about keeping the text."""
            return self._stop_event.is_set() or cancel_token.cancelled

        _log_tag = "stt-gnome"
        _dbg = "/tmp/speech-debug.log" if (os.environ.get("SPEECH_DEBUG") or CONFIG.get("debug")) else None
        _DBG_MAX_SIZE = 5 * 1024 * 1024  # 5 MB

        def _log(msg):
            log.debug("STT: %s", msg)
            if _dbg:
                try:
                    if os.path.getsize(_dbg) > _DBG_MAX_SIZE:
                        os.rename(_dbg, _dbg + ".old")
                except OSError:
                    pass
                with open(_dbg, "a") as f:
                    f.write(f"[{_log_tag} {time.strftime('%H:%M:%S')}] {msg}\n")

        end_word = CONFIG.get("end_word", "over")
        # Re-read each cycle (see loop bottom): captured once, a Loop toggle
        # mid-session silently did nothing until the NEXT session — which
        # reads as "the loop is broken" to anyone flipping the pill or
        # casting the spell while the mic is open.
        is_loop = CONFIG.get("continuous_dictation", False)

        # 1. Get prewarmed recorder (or start fresh) — reused across all
        #    cycles in loop mode.
        proc = _take_prewarmed_rec()
        _stale_rc = proc.poll() if proc is not None else None
        if _stale_rc is not None:
            # The prewarm hands over whatever it started and never polls it
            # again; pw-record exits immediately when the (on-demand USB) mic
            # is absent.  Without this the session opens on a corpse and the
            # failure below is diagnosed against a recorder that died minutes
            # ago, in a different device state.
            _log(f"prewarmed recorder already exited (rc={_stale_rc}), discarding")
            proc = None
        if proc is None:
            try:
                proc = subprocess.Popen(
                    _build_rec_cmd(),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
            except FileNotFoundError as exc:
                GLib.idle_add(self._emit_error, f"Recorder not found: {exc}")
                self._set_state("idle")
                _schedule_warmup()
                return

        state.register_proc(proc)

        # Drain the recorder into memory from right here -- before the WS
        # connect, not after it. A connect attempt can hold this thread for
        # 10 s and the pipe only holds 2.048 s, so anything spoken after that
        # used to be destroyed at the source while the connect was still
        # pending. See _RecorderTap.
        tap = _RecorderTap(proc)

        # Everything from here to the end of the cycle loop holds the
        # recorder.  Any raise past this point -- the WS, the REST fallback,
        # the spellbook, the injector, the LLM worker -- used to skip the
        # teardown below: pw-record leaked, the badge stuck on
        # listening/processing, and start_listening() answered busy until a
        # panic stop.  Same envelope as _batch_stt_worker.
        cycle = 0
        user_text = ""       # set each cycle; needed in cleanup for conversation_mode check
        natural_end = False  # set each cycle; needed in cleanup for single-shot restart
        # The recorder died under us -- USB mic yanked, pw-record gone.  A
        # property of the SESSION, not of a cycle, and bound HERE beside the
        # other two for the same reason: the WS-init failure `break` below
        # leaves the cycle loop before any per-cycle state exists, and the
        # cleanup after it reads this flag.
        recorder_dead = threading.Event()
        failed = None
        inj = None           # pinned backend; bound below, released in cleanup
        # Loop mode: consecutive cycles that ended in a WS ERROR with no text
        # (#117). Step 9 used to read "no phrases" as "no speech" and re-enter
        # listening forever when the socket died inside a cycle -- silently,
        # one reconnect per cycle. `loop_error_stop` is (cycles, last error)
        # once the cap fires; it is reported after cleanup, once.
        error_cycles = 0
        loop_error_stop = None
        try:
            # 2. Get persistent WebSocket (with exponential backoff retry).
            ws = None
            ws_fresh = False
            # With a Wyoming fallback configured, one failed connect trips
            # the breaker (the batch paths' one-strike rule) instead of
            # spending 1+2+4 s of backoff on a wire already known to be down.
            # The tap keeps recording throughout either way.
            _ws_max_attempts = 1 if wyoming_mod.enabled() else 4
            _ws_backoff = 1.0  # seconds, doubles each attempt, caps at 30s
            for attempt in range(_ws_max_attempts):
                try:
                    ws, ws_fresh = _get_stt_ws()
                    break
                except Exception as exc:
                    _log(f"WS connect attempt {attempt + 1}/{_ws_max_attempts} failed: {exc}")
                    _invalidate_stt_ws()
                    if attempt == _ws_max_attempts - 1:
                        # Azure is unreachable: trip the breaker so the next
                        # presses skip the WS entirely, and finish THIS
                        # session offline instead of dropping words that are
                        # already recorded. It owns its own reporting --
                        # delivery first, then at most one toast.
                        wyoming_mod.mark_azure_down()
                        self._offline_stt_session(
                            proc, tap, cancel_token, _stopping, _log,
                            reason=exc, recorder_dead=recorder_dead)
                        return
                    # Exponential backoff before next attempt
                    delay = min(_ws_backoff, 30.0)
                    _log(f"WS retry in {delay:.1f}s")
                    time.sleep(delay)
                    _ws_backoff *= 2

            # --- Mode flags (stable across cycles) ---
            # Pin the injection backend. Everything this cycle puts in front
            # of the cursor goes through `inj`, never through a fresh
            # get_injector() -- see the re-pin at the top of the loop.
            inj = get_injector()
            live_typing = (CONFIG.get("dictation_mode", True)
                           and not CONFIG.get("conversation_mode", False)
                           and inj.available())
            # Wake gate (spec §4.3): ONE verdict per session, taken before the
            # first partial is typed. Gating only the final paste left
            # live-typed partials and the Keep-Live-Text path
            # (skip_final_paste, default on) ungated, so in the default config
            # the gate never fired (#55).  Scoped to the dictation branches:
            # conversation mode types nothing at the cursor, so it must never
            # even ask -- an unknown field is not its business.
            wake_blocked = (CONFIG.get("dictation_mode", True)
                            and not CONFIG.get("conversation_mode", False)
                            and self._wake_gate_blocks())
            if wake_blocked:
                live_typing = False
            use_lexical = CONFIG.get("terminal_mode", False)

            # ---------------------------------------------------------------
            # Main cycle loop — runs once in single-shot mode, loops in
            # continuous dictation mode.  Recorder and WS stay alive.
            # ---------------------------------------------------------------
            while True:
                cycle += 1
                if cycle > 1:
                    # Audio recorded while the PREVIOUS utterance was being
                    # processed (and its reply spoken) is not part of this
                    # one. Trim to what the kernel pipe used to hold on its
                    # own, so loop turnaround keeps its old behaviour instead
                    # of feeding the recognizer the service's own TTS.
                    dropped = tap.trim(_PIPE_FRAMES)
                    if dropped:
                        _log(f"trimmed {dropped} inter-cycle frames")
                # Pick up a mid-session Loop toggle in BOTH directions.
                is_loop = CONFIG.get("continuous_dictation", False)

                # Re-pin between utterances -- and ONLY between utterances.
                # "cast typing engine" flips CONFIG['injection_method'] on the
                # spell thread; get_injector() would then hand the NEW backend
                # the job of retracting text the OLD one typed (ibus->ydotool
                # sends real Backspaces into the user's document, ydotool->ibus
                # leaves the incantation on screen -- #46).
                #
                # The rebuild only cancel()s the outgoing backend, and every
                # text path re-acquires (_ensure_session -> acquire), so the
                # backend being dropped has to be handed back HERE or it sits
                # on the user's input method until SESSION_MAX_SECONDS. end()
                # is idempotent (injector.py), and gating on an actual identity
                # change keeps the 0.4 s FOCUS_WAIT re-acquire off the common
                # no-swap path.
                nxt = get_injector()
                if nxt is not inj:
                    # getattr, not attribute access: `name` has a default on
                    # the Injector base precisely so a partial backend
                    # degrades instead of crashing (injector.py). Taking the
                    # whole STT cycle down for a LOG LINE is the worst
                    # possible trade, and this line sits on a path whose only
                    # job is to hand a backend back cleanly.
                    _log(f"injection backend swapped mid-session: "
                         f"{getattr(inj, 'name', '?')} -> "
                         f"{getattr(nxt, 'name', '?')}")
                    try:
                        inj.end()
                    except Exception:
                        log.debug("Outgoing injector end() failed", exc_info=True)
                    inj = nxt

                _log(f"=== cycle {cycle} (loop={is_loop}) ===")

                # 3. Init new WS session for this utterance
                request_id = uuid.uuid4().hex
                try:
                    _init_stt_ws_session(ws, request_id, drain=not ws_fresh)
                except Exception as exc:
                    _log(f"WS session init failed (cycle {cycle}): {exc}")
                    _invalidate_stt_ws()
                    # Try to reconnect once before giving up
                    try:
                        ws, ws_fresh = _get_stt_ws()
                        _init_stt_ws_session(ws, request_id, drain=not ws_fresh)
                    except Exception as exc2:
                        _log(f"WS reconnect also failed: {exc2}")
                        _invalidate_stt_ws()
                        GLib.idle_add(self._emit_error, f"STT session init failed: {exc2}")
                        break  # fall through to cleanup
                ws_fresh = False  # subsequent cycles always drain

                # 4. Per-cycle shared state — reset partial throttle for new utterance
                self._last_partial_text = ""
                self._last_partial_time = 0
                phrases = []
                partial_holder = [""]
                end_word_event = threading.Event()
                sender_done = threading.Event()
                raw_frames = []
                cycle_errors = []    # WS send/recv failures this cycle (#117)
                typed_partial = [""]
                raw_partial = [""]
                typer = _LiveTyper(typed_partial, _log, inj) if live_typing else None

                # 5. Sender thread: calibrate noise, send audio with VAD.
                #    A new sender thread is created each cycle, but the same proc
                #    (recorder) feeds it.  The sender does NOT terminate proc —
                #    that is handled by the outer cleanup below.
                def send_audio(_req_id=request_id, _raw_frames=raw_frames,
                               _end_word_event=end_word_event,
                               _sender_done=sender_done,
                               _rec_dead=recorder_dead,
                               _cycle_errors=cycle_errors):
                    try:
                        # Calibrate noise threshold (cached — reads only 1 frame after first call)
                        energy_threshold, cal_frames = calibrate_noise(tap)
                        _log(f"calibrated: threshold={energy_threshold:.0f}, cal_frames={len(cal_frames)}")

                        # Send buffered calibration frames to Azure
                        for frame in cal_frames:
                            ws.send(_make_ws_audio_msg(_req_id, frame), opcode=websocket.ABNF.OPCODE_BINARY)
                            _raw_frames.append(frame)

                        vad = webrtcvad.Vad(state.VAD_AGGRESSIVENESS) if HAS_VAD else None
                        silence_frames = 0
                        speech_frames = 0
                        total_frames = 0
                        # In loop mode, use tighter silence timeout for faster turnaround.
                        # Conversation mode gets a longer timeout (2.5s default) since
                        # natural speech has longer thinking pauses than dictation (1.2s).
                        if is_loop and CONFIG.get("conversation_mode", False):
                            silence_sec = CONFIG.get("conversation_silence_timeout", 2.5)
                        elif is_loop:
                            silence_sec = CONFIG.get("loop_silence_timeout", 1.2)
                        else:
                            silence_sec = state.SILENCE_TIMEOUT
                        max_silence = int(silence_sec * 1000 / FRAME_MS)
                        # In loop mode, wait much longer for speech before cycling.
                        # Default 7s causes ~8 restarts/min of silence, each with WS
                        # session re-init overhead. 60s keeps the session alive and
                        # responsive while burning near-zero resources in silence.
                        # A wake-opened loop gets the single-shot quiet window:
                        # 60 s of open hands-free mic per silent cycle is the
                        # 2026-09-10 runaway, one cycle at a time.
                        no_speech_sec = (60.0 if is_loop and not self._wake_initiated
                                         else state.NO_SPEECH_TIMEOUT)
                        max_no_speech = int(no_speech_sec * 1000 / FRAME_MS)
                        min_speech = int(state.MIN_SPEECH_DURATION * 1000 / FRAME_MS)
                        max_frames = int(MAX_LISTEN_SECONDS * 1000 / FRAME_MS)

                        _log(f"limits: max_silence={max_silence} max_no_speech={max_no_speech} min_speech={min_speech}")

                        while not _stopping():
                            chunk = tap.read(FRAME_BYTES)
                            if not chunk or len(chunk) < FRAME_BYTES:
                                _log(f"recorder EOF at frame {total_frames}")
                                # A short read on this pipe is EOF, and
                                # pw-record closes stdout only when it exits --
                                # but "the pipe went quiet" is not by itself
                                # proof of a lost mic, so poll() is the
                                # positive control for the claim.
                                #
                                # cancel_token is the only signal that says WE
                                # asked for this death: stop() cancels every
                                # live token BEFORE it kills the procs.
                                # _stop_event cannot serve -- stop_listening()
                                # sets it, and so does turn.end in single-shot
                                # mode, which is exactly how the report ends up
                                # masked by the session's own natural end.
                                if not cancel_token.cancelled:
                                    try:
                                        proc.wait(timeout=0.5)
                                    except subprocess.TimeoutExpired:
                                        pass
                                    _rc = proc.poll()
                                    if _rc is not None:
                                        _log(f"recorder exited rc={_rc}"
                                             f" -- microphone lost")
                                        _rec_dead.set()
                                break

                            # Only buffer frames after speech starts (saves memory in loop idle)
                            if speech_frames > 0 or not is_loop:
                                _raw_frames.append(chunk)

                            try:
                                ws.send(_make_ws_audio_msg(_req_id, chunk), opcode=websocket.ABNF.OPCODE_BINARY)
                            except Exception as exc:
                                _log(f"WS send error at frame {total_frames}: {exc}")
                                _cycle_errors.append(f"WS send error: {exc}")
                                break

                            energy = rms_energy(chunk)
                            total_frames += 1

                            is_speech = is_speech_energy(chunk, vad, energy_threshold)
                            if is_speech:
                                speech_frames += 1
                                silence_frames = 0
                            else:
                                silence_frames += 1

                            # Emit audio level for badge visualization (~90ms interval).
                            # In loop idle (no speech yet), throttle to every 27 frames
                            # (~270ms) to reduce D-Bus traffic while waiting.
                            emit_interval = 3 if speech_frames > 0 else 9
                            if total_frames % emit_interval == 0:
                                GLib.idle_add(self._emit_audio_level, min(energy / 10000.0, 1.0))
                                # STT status: VAD state + timeout progress
                                if speech_frames > 0:
                                    # During speech: show silence countdown
                                    tf = silence_frames / max_silence if max_silence > 0 else 0
                                else:
                                    # Waiting for speech: show no-speech countdown
                                    tf = total_frames / max_no_speech if max_no_speech > 0 else 0
                                # Also treat high energy as "speech" for visual feedback
                                # even if VAD hasn't confirmed — gives instant response
                                visual_speech = is_speech or (energy / 10000.0) > 0.15
                                GLib.idle_add(self._emit_stt_status, visual_speech, min(tf, 1.0))

                            if _end_word_event.is_set():
                                _log(f"STOP: end word '{end_word}' detected. speech={speech_frames}")
                                break
                            if speech_frames >= min_speech and silence_frames >= max_silence:
                                _log(f"STOP: silence timeout. speech={speech_frames} silence={silence_frames}/{max_silence}")
                                break
                            if speech_frames == 0 and total_frames >= max_no_speech:
                                _log(f"STOP: no speech timeout. total={total_frames}/{max_no_speech}")
                                break
                            if total_frames >= max_frames:
                                _log(f"STOP: max duration. total={total_frames}")
                                break

                        _log(f"REC END: speech={speech_frames} total={total_frames}")
                    except Exception as exc:
                        _log(f"sender exception: {exc}")
                        _cycle_errors.append(f"sender error: {exc}")
                    finally:
                        # Send end-of-audio marker for this utterance
                        try:
                            ws.send(_make_ws_audio_msg(_req_id, b""), opcode=websocket.ABNF.OPCODE_BINARY)
                        except Exception as exc:
                            _log(f"WS final audio send failed: {exc}")
                        # Do NOT terminate proc here — the outer loop handles cleanup.
                        _sender_done.set()

                sender = threading.Thread(target=send_audio, daemon=True)
                sender.start()

                # 6. Receive WS messages (on this thread)
                deadline = time.time() + MAX_LISTEN_SECONDS + 5
                got_phrase = False
                natural_end = False

                try:
                    while time.time() < deadline and not _stopping():
                        try:
                            ws.settimeout(1.0)
                            msg = ws.recv()
                        except websocket.WebSocketTimeoutException:
                            if sender_done.is_set():
                                if got_phrase:
                                    break
                                try:
                                    ws.settimeout(2.0)
                                    msg = ws.recv()
                                except Exception as exc:
                                    _log(f"WS recv after sender done: {exc}")
                                    break
                            else:
                                continue
                        except Exception as exc:
                            _log(f"WS recv error: {exc}")
                            cycle_errors.append(f"WS recv error: {exc}")
                            break

                        mtype = _parse_ws_msg(msg, phrases, partial_holder, end_word_event, end_word, _log,
                                              raw_partial_holder=raw_partial, use_lexical=use_lexical)

                        if mtype == "hypothesis":
                            text = partial_holder[0]
                            if text:
                                self._throttled_partial_transcription(
                                    _terminal_lowercase(text) if use_lexical else text)
                                if typer is not None:
                                    # Terminal mode: smart lowercase (preserves filesystem casing)
                                    raw = _terminal_lowercase(raw_partial[0]) if use_lexical else raw_partial[0]
                                    # Off-thread: ydotool would otherwise hold this
                                    # loop for 12 ms/char while hypotheses pile up.
                                    typer.submit(raw)
                        elif mtype == "phrase":
                            got_phrase = True
                            text = partial_holder[0]
                            if text:
                                GLib.idle_add(self._emit_partial_transcription, text)
                            if sender_done.is_set():
                                try:
                                    ws.settimeout(0.5)
                                    ws.recv()  # drain final message
                                except Exception as exc:
                                    _log(f"WS drain after phrase (expected): {exc}")
                                break
                        elif mtype == "turn_end":
                            _log(f"turn.end received (phrases={len(phrases)})")
                            got_phrase = True
                            natural_end = True
                            # Signal sender to stop reading audio for this cycle.
                            # In loop mode we use a local flag instead of _stop_event
                            # so the outer loop can continue.
                            if is_loop:
                                end_word_event.set()  # reuse end_word_event to stop sender
                            else:
                                self._stop_event.set()
                            break
                finally:
                    # Everything below reads typed_partial synchronously, so the
                    # worker must be idle before the final-commit arithmetic.
                    if typer is not None:
                        typer.close()

                # Wait for sender thread to finish this cycle
                if self._stop_event.is_set() and not sender_done.is_set():
                    sender.join(timeout=2)
                elif not sender_done.is_set():
                    sender.join(timeout=2)
                else:
                    sender.join(timeout=0.5)

                # Drain any remaining WS messages after sender is done
                if sender_done.is_set():
                    drain_deadline = time.time() + 1.0
                    while time.time() < drain_deadline:
                        try:
                            ws.settimeout(0.5)
                            msg = ws.recv()
                        except Exception as exc:
                            _log(f"WS post-sender drain done: {exc}")
                            break
                        mtype = _parse_ws_msg(msg, phrases, partial_holder, end_word_event, end_word, _log,
                                              raw_partial_holder=raw_partial, use_lexical=use_lexical)
                        if mtype == "phrase":
                            got_phrase = True
                            text = partial_holder[0]
                            if text:
                                GLib.idle_add(self._emit_partial_transcription, text)
                        elif mtype == "turn_end":
                            got_phrase = True
                            break

                # 7. Final text
                user_text = " ".join(phrases).strip()

                # The stop that means "abandon". Everything downstream of here
                # puts text somewhere the user can see it -- the REST fallback,
                # the spellbook, the LLM, the cursor -- so this is the one gate
                # that has to hold. _stop_event cannot serve: stop_listening()
                # sets it too, and it wants the text typed.
                if cancel_token.cancelled:
                    _log(f"cancelled — discarding transcript ({len(user_text)} chars)")
                    if live_typing and typed_partial[0]:
                        inj.send_backspaces(len(typed_partial[0]))
                        typed_partial[0] = ""
                    GLib.idle_add(self._emit_transcription_ready, "")
                    user_text = ""
                    break

                # A recorder can also die without the sender seeing EOF: the
                # cycle may have ended on the end word or the silence timeout
                # first.  Latch it HERE, because _reap_recorder() in the
                # cleanup below kills proc -- after that poll() can no longer
                # tell a lost mic from a routine teardown.
                if not recorder_dead.is_set() and not cancel_token.cancelled:
                    _rc = proc.poll()
                    if _rc is not None:
                        _log(f"recorder gone outside EOF (rc={_rc})"
                             f" -- microphone lost")
                        recorder_dead.set()

                if not user_text and raw_frames and not got_phrase:
                    _log(f"WS returned nothing, falling back to REST STT (frames={len(raw_frames)})")
                    user_text = _rest_stt_fallback(raw_frames, _log) or ""
                elif not user_text and got_phrase:
                    _log(f"WS analyzed audio but found no speech (skipping REST fallback)")

                user_text = _strip_end_word(user_text, end_word)
                if use_lexical and user_text:
                    user_text = _terminal_lowercase(user_text)
                    user_text = _terminal_numbers(user_text)
                    user_text = _terminal_symbols(user_text)
                _log(f"FINAL: {repr(user_text[:100])}")

                # Spell incantations ("cast …") short-circuit typing/LLM routing;
                # matched on the raw transcript before punctuation substitution.
                # In loop mode the cycle continues listening; replies queue until
                # the mic closes (never TTS over an open mic).
                if user_text and self._try_cast(user_text):
                    error_cycles = 0    # recognized text: the backend works (#117)
                    if live_typing and typed_partial[0]:
                        inj.send_backspaces(len(typed_partial[0]))
                    GLib.idle_add(self._emit_transcription_ready, user_text)
                    if (is_loop and not _stopping()
                            and not recorder_dead.is_set()
                            and CONFIG.get("continuous_dictation", False)):
                        # Let the spell's spoken reply play before re-opening the mic
                        self._drain_speech_gap()
                        if _stopping():
                            break
                        self._set_state("listening")
                        continue
                    break

                # 8. Post-process: voice commands and auto-corrections.
                # Terminal text already went through _terminal_symbols — the
                # prose table would mangle it ("dash" -> em-dash).
                if user_text:
                    if not use_lexical:
                        user_text = apply_voice_commands(user_text)
                    user_text = apply_auto_corrections(user_text)

                # 9. Emit results and type/copy
                # In loop mode, skip the "processing" flicker if nothing was said —
                # just silently re-enter listening on the next cycle.
                # A cycle that produced text, or ended in clean silence, is a
                # working backend: the error streak (#117) is over.
                if user_text or not cycle_errors:
                    error_cycles = 0
                if (is_loop and not user_text and not cycle_errors
                        and self._wake_initiated):
                    # Hands-free session, clean silence: close the mic (see
                    # _deliver_stt_result, the batch twin). Dropping is_loop
                    # sends this cycle down the single-shot exits below --
                    # "No speech detected", step 10 breaks. Error cycles keep
                    # the #117 cap: bounded, and they name the route.
                    _log("wake session: quiet cycle, closing the mic")
                    is_loop = False
                if (is_loop and not user_text and not _stopping()
                        and not recorder_dead.is_set()):
                    if live_typing and typed_partial[0]:
                        inj.send_backspaces(len(typed_partial[0]))
                    if cycle_errors:
                        # Not silence: the socket failed and nothing was
                        # recognized. Re-enter listening (the next cycle's
                        # session init reconnects), but only LOOP_ERROR_CAP
                        # times in a row -- then stop this run, once, with the
                        # route named (#117). Reported after cleanup.
                        error_cycles += 1
                        _log(f"WS error cycle {error_cycles}/{LOOP_ERROR_CAP}: "
                             f"{cycle_errors[-1]}")
                        if error_cycles >= LOOP_ERROR_CAP:
                            loop_error_stop = (error_cycles, cycle_errors[-1])
                            GLib.idle_add(self._emit_transcription_ready, "")
                            break
                    else:
                        _log("no speech in loop cycle, continuing")
                    # Quiet cycle = natural gap for starved queue items (agent
                    # messages, spell replies) to play before the mic reopens.
                    self._drain_speech_gap()
                    self._set_state("listening")
                    continue

                self._set_state("processing")
                if user_text:
                    GLib.idle_add(self._emit_transcription_ready, user_text)
                    log.info("Transcription: %s", user_text[:100])

                    # Conversation mode: send to LLM then speak response
                    if CONFIG.get("conversation_mode", False):
                        if live_typing:
                            inj.send_backspaces(len(typed_partial[0]))
                            time.sleep(0.02)
                        # The pin is handed down so the reply's <type> paste
                        # uses THIS utterance's backend: one utterance, one
                        # backend, the same rule that put the pin into
                        # _LiveTyper (#46/#61).
                        #
                        # ⚠️ This depends on the call being SYNCHRONOUS on the
                        # cycle thread. The cleanup below releases `inj`, and
                        # it only runs after this returns. Make the reply
                        # async and inj.end() lands BEFORE the paste -- the
                        # paste would then go through an ended backend, which
                        # is worse than the fresh get_injector() this replaced.
                        # (Note that every reply repro drives the worker on
                        # its own thread, so none of them would catch it.)
                        self._conversation_worker(user_text, inj)
                        if not CONFIG.get("continuous_dictation", False):
                            self._save_config_flag("conversation_mode", False)
                        # _conversation_worker handles its own restart/warmup
                        break  # exit cycle loop; cleanup below

                    # Type at cursor (dictation mode) or just copy to clipboard
                    if CONFIG.get("dictation_mode", True):
                        if wake_blocked:
                            pass  # refused at session start; nothing was live-typed either
                        elif live_typing and (is_loop or CONFIG.get("skip_final_paste", False)):
                            if is_loop and typed_partial[0]:
                                # Final correction: if Azure's final differs from what
                                # was live-typed, surgically fix the divergent tail.
                                if typed_partial[0] != user_text:
                                    inj.replace_text(typed_partial[0], user_text)
                                # Separator before the next utterance. A pre-edit
                                # backend's coalescer restores its own between
                                # commits; typing one here would double it.
                                if not inj.supports_preedit():
                                    inj.type_text(" ")
                            # Keep the live text: on ydotool it is already really
                            # typed (no-op); on IBus it is still a volatile pre-edit
                            # that end() would DISCARD at idle, so commit it (#45).
                            inj.finalize(user_text)
                        elif live_typing:
                            inj.send_backspaces(len(typed_partial[0]))
                            time.sleep(0.02)
                            inj.paste(user_text)
                        else:
                            inj.commit(user_text)
                    else:
                        if live_typing and typed_partial[0]:
                            inj.send_backspaces(len(typed_partial[0]))
                        clipboard_write(user_text)
                else:
                    log.info("No speech detected")
                    if live_typing and typed_partial[0]:
                        inj.send_backspaces(len(typed_partial[0]))
                    GLib.idle_add(self._emit_transcription_ready, "")

                # 10. Decide whether to loop or exit.  A dead recorder ends
                # the session: there is nothing left to listen with, and the
                # loop would otherwise read every EOF as "no speech" and spin.
                if is_loop and not _stopping() and not recorder_dead.is_set():
                    # Re-check continuous_dictation in case user toggled it mid-session
                    if not CONFIG.get("continuous_dictation", False):
                        _log("continuous_dictation toggled off, exiting loop")
                        break
                    self._drain_speech_gap()
                    # Reset state to "listening" for the next cycle
                    self._set_state("listening")
                    _log(f"cycle {cycle} done, continuing loop")
                    continue

                # Single-shot mode or stop requested — exit
                break
        except Exception as exc:
            failed = exc
            log.exception("Streaming STT failed: %s", exc)
            _invalidate_stt_ws()  # session state is unknown; reconnect next time
        finally:
            # ---------------------------------------------------------------
            # Cleanup: the recorder was kept alive across cycles.
            # ---------------------------------------------------------------
            tap.close()
            self._reap_recorder(proc)
            # Hand the pinned backend back. Safe here, and only here: every
            # path that delivers text has already run by the time the cycle
            # loop is left -- step 9's finalize/paste/commit, and #57's
            # latched dead-recorder verdict, which delivers through that same
            # path and only then reports. end() FLUSHES the IBus coalescer
            # ("flush what is buffered, then hand the IME back"); cancel() is
            # the one that discards.
            #
            # It cannot be left to the idle hook: that ends whatever
            # get_injector() returns NOW, which after a mid-session swap is a
            # different object from the one this cycle typed through -- and
            # that one would hold the user's input method until
            # SESSION_MAX_SECONDS. Once per session, not per cycle: on the
            # no-swap path this is the same object the idle hook is about to
            # end anyway and end() is idempotent, whereas ending every cycle
            # would force a restore + 0.4 s FOCUS_WAIT re-acquire on each
            # loop utterance.
            if inj is not None:
                try:
                    inj.end()
                except Exception:
                    log.debug("Pinned injector end() failed", exc_info=True)

        # Reported ONCE per session, and only here: after every exit above
        # has already delivered whatever Azure did recognize.  A mic yanked
        # mid-utterance must not cost the user the words that were already
        # transcribed -- the report is additional to the text, never instead
        # of it.  Gated on the token, not on _stopping(): by this point a
        # single-shot turn.end has set _stop_event and would silence it.
        if recorder_dead.is_set() and not cancel_token.cancelled:
            self._report_recorder_dead(cycle)

        if failed is not None:
            # A dead recorder is upstream of most ways this cycle can raise;
            # a second toast about the symptom buries the actionable one.
            if not recorder_dead.is_set():
                GLib.idle_add(self._emit_error, f"STT failed: {failed}")
            self._idle_after_stt()
            _schedule_warmup()
            return

        # If we exited due to conversation_mode, it already set state + scheduled warmup
        if CONFIG.get("conversation_mode", False) and user_text:
            return

        self._idle_after_stt()

        # The loop-error cap (#117): once, after idle, gated on the token like
        # the recorder report above -- a stop() that abandoned this session
        # owns its own silence.
        if loop_error_stop is not None and not cancel_token.cancelled:
            self._report_loop_error_cap(*loop_error_stop)

        # If stop_event was set by turn_end (natural_end) in single-shot mode,
        # and continuous dictation is on, restart via start_listening (legacy path
        # for non-loop mode, e.g. conversation_mode toggled on mid-session).
        if (not is_loop and not cancel_token.cancelled
                and not recorder_dead.is_set()
                and CONFIG.get("continuous_dictation", False)
                and (natural_end or not self._stop_event.is_set())):
            if natural_end:
                self._stop_event.clear()
            self.start_listening(quick=True)
            return

        _schedule_warmup()

    def stop_listening(self):
        """Stop recording but keep accumulated text. Returns transcription."""
        if self.current_state != "listening":
            return ""
        if self._talk_owns_listening():
            # A Talk() reply window (#194). talk_fullduplex has no
            # finish-early seam, so the badge tap does what it did when this
            # window still read "speaking": stop the exchange. The agent
            # backlog survives (user preemption, like talk() itself).
            self.stop(drain_queue=False)
            return ""

        # Signal our sender to stop (NOT state._cancel_event — that would kill the WS too)
        self._stop_event.set()

        # Wait for the STT worker thread to finish (it drains remaining WS messages)
        with self._stt_lock:
            thread = self._stt_thread
        if thread is not None:
            thread.join(timeout=10)
            with self._stt_lock:
                if self._stt_thread is thread and not thread.is_alive():
                    self._stt_thread = None

        # The worker thread already emitted TranscriptionReady and set state to idle.
        # Return empty here — the result was emitted via signal.
        return ""

    # -- TTS: Using speech_tts.tts() directly ------------------------------

    def enqueue_speech(self, text, voice=None, quality=None, output_file=None,
                       source=None, coalesce=False, expires_at=None):
        """Create and enqueue an HTTP speech item for serial playback.

        Args:
            source: optional key identifying the producer, so it can coalesce
                its own backlog without touching anyone else's speech.
            coalesce: when True (requires source), drop this source's older
                UNSPOKEN items first — the newest status wins. The item that
                is currently PLAYING is never killed by coalescing; use /skip
                or interrupt for that.
            expires_at: optional unix time. An item still waiting at that time
                (behind a dictation, a pause, a call or a long queue) is dropped
                and counted, never played. One that has started plays to its end.

        Returns (item_id, position, dropped_ids) where position is the number
        of items ahead (0 = will play next). Raises queue.Full at capacity.
        """
        item = TTSQueueItem(
            id=next(self._tts_queue_seq),
            text=text.strip(),
            voice=voice,
            quality=quality,
            output_file=output_file,
            enqueued_at=time.time(),
            source=source,
            drain_gen=self._drain_gen,
            expires_at=expires_at,
        )
        with self._enqueue_lock:
            dropped = (self._coalesce_source(source)
                       if coalesce and source else [])
            with self._queue_current_lock:
                busy = self._queue_current is not None
            position = self._tts_queue.qsize() + (1 if busy else 0)
            self._tts_queue.put_nowait(item)
        return item.id, position, dropped

    def respeak(self, entry_id=None):
        """Re-enqueue a chronicle entry for playback. None = newest 'spoken'.

        Returns the entry dict on success, None when nothing matches.
        A 'spoken' entry replays in its original voice; a 'you' entry is
        read back in the default voice.
        """
        if entry_id:
            entry = _chronicle_find(entry_id)
        else:
            last = _chronicle_read(limit=1, kind="spoken")
            entry = last[0] if last else None
        if not entry:
            return None
        try:
            self.enqueue_speech(entry["text"], voice=entry.get("voice"),
                                source="chronicle")
        except queue.Full:
            return None
        return entry

    def _coalesce_source(self, source):
        """Drop this source's not-yet-started items. Returns the dropped ids.

        Removes from the middle of the Queue, which has no public API for it,
        so we edit the underlying deque under the Queue's own mutex — the same
        access pattern GET /queue already uses for a snapshot. Safe because
        every producer here uses put_nowait (no blocked putter needs waking)
        and qsize()/maxsize read len(queue) live, so freed slots are real.
        (unfinished_tasks goes stale, which is inert: nothing calls
        task_done()/join() on this queue.)
        """
        dropped = []
        with self._tts_queue.mutex:
            keep = deque()
            for item in self._tts_queue.queue:
                if item.source == source:
                    dropped.append(item.id)
                else:
                    keep.append(item)
            if dropped:
                # clear()+extend() keeps the deque identity that Queue's own
                # methods close over — do not rebind self._tts_queue.queue.
                self._tts_queue.queue.clear()
                self._tts_queue.queue.extend(keep)
        for dropped_id in dropped:
            # Same terminal vocabulary as /stop's drain: never started.
            self._queue_recent.append({"id": dropped_id,
                                       "outcome": "canceled"})
        if dropped:
            log.info("Coalesced source %r: dropped %d unspoken item(s): ids %s",
                     source, len(dropped), dropped)
        return dropped

    def _count_expired(self, n=1):
        with self._expired_lock:
            self._expired_count += n

    def _expire_item(self, item, now):
        """Record one queued item as expired: never played, counted, one terminal outcome."""
        self._count_expired()
        self._queue_recent.append({"id": item.id, "outcome": "expired"})
        log.info("Speech queue: item %d expired %.1f s ago (source %r) -- dropped, not played",
                 item.id, now - item.expires_at, item.source)

    def _idle_after_drop(self, last_token, last_claim):
        """The last item this dispatcher played ran with suppress_idle (another was queued) and kept the state at
        'speaking' for it. When that next item is dropped instead (expired at dequeue or in the hold-time sweep, or
        suppressed by the master switch) and the queue is now empty, nothing will ever end the 'speaking':
        start_listening() would answer "busy (speaking)" with nothing left to say (CodeRabbit on #220). Hand idle
        back, but only from 'speaking' (a listening or thinking state is not ours) and only while that 'speaking'
        is still this dispatcher's claim: the fence is checked under _state_lock with the write, because a newer
        speak()/talk() sets 'speaking' before it publishes its token (CodeRabbit r2 on #220)."""
        if last_token is None or last_claim is None or not self._tts_queue.empty():
            return
        if self._speak_token is not last_token:
            return
        self._set_state_if("idle", expected=("speaking",), fence=last_claim)

    def _drop_expired_queued(self, now=None):
        """Drop every waiting item whose expiry has passed (Flow 6960b195). Returns the dropped ids.

        Runs while the queue is HELD (a dictation, a pause, a call), so an expired item leaves GET /queue and is
        counted when it expires, not when the hold lifts. Same deque edit under the Queue's own mutex as
        _coalesce_source (see there for why that is safe)."""
        now = time.time() if now is None else now
        gone = []
        with self._tts_queue.mutex:
            q = self._tts_queue.queue
            if not any(i.expires_at is not None and now >= i.expires_at for i in q):
                return []
            keep = deque()
            for item in q:
                if item.expires_at is not None and now >= item.expires_at:
                    gone.append(item)
                else:
                    keep.append(item)
            q.clear()
            q.extend(keep)
        for item in gone:
            self._expire_item(item, now)
        return [i.id for i in gone]

    def _drain_tts_queue(self):
        """Remove all pending speech-queue items. Returns the count cleared."""
        cleared = 0
        ids = []
        # Bump first: an item the dispatcher pulled microseconds ago is no
        # longer in the queue, so draining cannot reach it. The generation
        # tells the dispatcher "a drain crossed your dequeue — drop it".
        self._drain_gen += 1
        while True:
            try:
                item = self._tts_queue.get_nowait()
                ids.append(item.id)
                self._queue_recent.append({"id": item.id, "outcome": "canceled"})
                cleared += 1
            except queue.Empty:
                if cleared:
                    # Blast-radius trace: when two agents fight over the
                    # voice, this line is the whole debugging story.
                    log.info("Drained %d queued speech item(s): ids %s",
                             cleared, ids)
                return cleared

    def _hold_user_speech(self):
        """Claim the agent-queue hold for one user-speech path (refcounted).

        Every claim must be matched by exactly one _release_user_speech, or
        the queue stays silent forever / starts narrating too early.
        """
        with self._user_speech_lock:
            self._user_speech_depth += 1
            self._user_speech_active.set()

    def _release_user_speech(self):
        """Drop one claim; the hold lifts only when the last one is gone."""
        with self._user_speech_lock:
            if self._user_speech_depth > 0:
                self._user_speech_depth -= 1
            else:
                log.warning("User-speech hold released more often than held")
            if self._user_speech_depth == 0:
                self._user_speech_active.clear()

    def _queue_hold_reason(self):
        """Why the dispatcher must not start an item right now (or None).

        Pause is queue-level (unanimous across Web Speech/.NET/Apple): a
        paused service must not start the next item either.
        """
        if self._user_speech_active.is_set():
            return "user speech"
        if state._pause_event.is_set():
            return "paused"
        if self._call_muted():
            return "on a call"      # HELD, not dropped: it plays when the call ends
        st = self.current_state
        if st in ("listening", "processing"):
            return st
        return None

    def _tts_dispatcher(self):
        """Daemon thread: plays queued HTTP speech items serially.

        Holds while user speech is active or the mic/LLM is busy. Its own
        'speaking' state between back-to-back items does NOT hold it (the
        idle flap is suppressed via suppress_idle to avoid badge flicker).
        """
        last_token = None   # the token of the last item this thread played (see _idle_after_drop)
        last_claim = None   # this thread's claim on 'speaking' for that item (the hand-back's fence)
        while True:
            # Wait until clear BEFORE dequeuing, so held items stay visible
            # in GET /queue and remain drainable by /stop during user speech.
            while self._queue_hold_reason() is not None:
                if self._drop_expired_queued():   # a held item that expires is dropped now, never played later
                    self._idle_after_drop(last_token, last_claim)
                time.sleep(0.2)
            try:
                item = self._tts_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            # Expiry (Flow 6960b195) before anything else: an item whose time has passed is never played, whatever
            # held it. Checked at every dequeue, so an item handed back by a failed claim (below) is checked again.
            # It only ever drops: no output, voice or device choice is changed by it.
            now = time.time()
            if item.expires_at is not None and now >= item.expires_at:
                self._expire_item(item, now)
                self._idle_after_drop(last_token, last_claim)
                continue
            # Master switch: an item that reaches the head of the queue while
            # the extension is off is dropped, not held -- holding would burst
            # stale agent speech the moment the extension came back.
            blocked = _extension_gate()
            if blocked:
                log.info("Speech queue: item %d suppressed — %s", item.id, blocked)
                self._queue_recent.append({"id": item.id,
                                           "outcome": "suppressed"})
                self._idle_after_drop(last_token, last_claim)
                continue
            # Issue the cancel token BEFORE publishing the claim, so the token
            # and _queue_current become visible to /skip in the same critical
            # section. Issuing does not touch the wire; a /skip landing between
            # here and playback is remembered by the token and _speak_worker
            # then refuses to start.
            token = self._cancels.issue("queue")
            # The gate above is a check-then-act: this thread parks inside
            # get() with the hold clear, and put_nowait wakes it the instant
            # an item arrives — by which time the mic may be open. Re-check
            # under the claim lock and hand the item back rather than talking
            # over an open mic (or over a /stop that crossed the dequeue).
            # "Drained" is judged against the generation the ITEM was enqueued
            # under, never against a snapshot this thread took before parking
            # in get(): interrupt drains and then enqueues, and a snapshot from
            # before the drain made the dispatcher drop the interrupting item
            # itself as "drained" (measured 10/10 while idle, #132).
            with self._queue_current_lock:
                hold = self._queue_hold_reason()
                drained = self._drain_gen != item.drain_gen
                if hold is None and not drained:
                    # The gate and the state claim are ONE step (#167). The
                    # gate above reads state; start_listening() writes it with
                    # no lock in common, so "hold is None" alone let a
                    # dictation begin between this check and a later
                    # _set_state("speaking") -- the item then played over the
                    # open mic and its worker forced idle mid-dictation.
                    # Claiming speaking under _state_lock, conditional on
                    # idle|speaking, closes that: if the user got there first
                    # the claim fails and the item is held back like any hold.
                    if self._set_state_if("speaking",
                                          expected=("idle", "speaking")):
                        self._queue_current = item
                        self._queue_token = token
                    else:
                        hold = self.current_state
            if drained:
                self._cancels.retire(token)
                log.info("Speech queue: item %d dropped — drained mid-claim",
                         item.id)
                self._queue_recent.append({"id": item.id,
                                           "outcome": "canceled"})
                continue
            if hold is not None:
                self._cancels.retire(token)
                # Front of the deque, not the tail: FIFO order is the contract.
                with self._tts_queue.mutex:
                    self._tts_queue.queue.appendleft(item)
                    self._tts_queue.not_empty.notify()
                log.debug("Speech queue: item %d held back (%s)",
                          item.id, hold)
                continue
            try:
                # State was claimed with the item, above.
                # One object is both the playback claim and the cancel verdict.
                self._speak_token = token
                last_token = token
                has_next = not self._tts_queue.empty()
                _chronicle_append("spoken", item.text, voice=item.voice,
                                  source=item.source or "queue")
                # Runs synchronously in this thread — playback is the wait.
                outcome = self._speak_worker(item.text, voice=item.voice,
                                             quality=item.quality,
                                             output_file=item.output_file,
                                             user_initiated=False,
                                             suppress_idle=has_next,
                                             owner_token=token)
                # The token, not the wire: a worker that started after this
                # one has already lowered the wire, but it cannot rewrite this
                # item's verdict. (_speak_worker returns "interrupted" itself.)
                self._queue_recent.append({"id": item.id,
                                           "outcome": outcome or "done"})
            except Exception:
                log.exception("Speech queue: item %d failed, continuing", item.id)
                self._queue_recent.append({"id": item.id, "outcome": "error"})
            finally:
                # _speak_worker normally retires the token; this covers the
                # paths where it never ran (a raise in _chronicle_append or
                # _set_state) so a token can never leak into the live set.
                self._cancels.retire(token)
                last_claim = self._speaking_claim()   # read after the worker: its own claim counts
                with self._queue_current_lock:
                    self._queue_current = None
                    self._queue_token = None

    def speak(self, text, voice=None):
        """Synthesize and play text via speech_tts.tts(). Returns True on success.

        Args:
            text: Text to speak.
            voice: Optional Azure ShortName (e.g. 'en-US-JennyNeural') for a
                per-utterance voice override. When None, falls back to the
                configured fast/HD voice in CONFIG.
        """
        if not self._audio_detected:
            _refresh_audio_detection()
            self._audio_detected = True
        if not text or not text.strip():
            return False
        blocked = _extension_gate() or self._call_mute_reason()
        if blocked:
            log.info("speak() refused: %s", blocked)
            return False

        # Hold the queue dispatcher before preempting (user outranks agents).
        # The worker's finally releases this; early exits must release here.
        self._hold_user_speech()

        # Stop outside lock to prevent deadlock (stop() acquires multiple locks)
        # drain_queue=False: user preemption drops only the current utterance,
        # the agent backlog survives and resumes after user speech.
        if self.current_state not in ("idle",):
            self.stop(drain_queue=False)

        missing = _speech_ready()
        if missing:
            GLib.idle_add(self._emit_error, missing)
            self._release_user_speech()
            return False

        with self._speak_lock:
            self._set_state("speaking")
            _chronicle_append("spoken", text, voice=voice, source="direct")
            # Issued AFTER the preempting stop() above, or cancel_all() would
            # cancel the very utterance the user just asked for.
            token = self._cancels.issue("speech")
            self._speak_token = token
            self._speak_thread = threading.Thread(
                target=self._speak_worker,
                args=(text.strip(), voice),
                kwargs={"owner_token": token},
                daemon=True,
            )
            try:
                self._speak_thread.start()
            except Exception:
                # Nobody else will run the worker's finally — releasing the
                # hold (and retiring the token) here is the difference between
                # a failed utterance and a permanently silent speech queue.
                self._cancels.retire(token)
                self._release_user_speech()
                raise
            return True

    def _tts_level_cb(self, level):
        """Emit AudioLevel from TTS audio stream for badge VU effect."""
        GLib.idle_add(self._emit_audio_level, level)

    def _run_subtitle_progress(self, text, estimated_duration, stop_event,
                               token):
        """Emit SubtitleUpdate signals every 200ms during TTS playback.

        Runs in a daemon thread alongside TTS. Respects pause and cancel.

        The cancel it respects is its OWN utterance's verdict, never the
        process-global wire (``state._cancel_event``). The wire belongs to
        whichever operation last called ``CancelRegistry.begin()``, so reading
        it here meant two wrong answers: another operation's cancel froze this
        subtitle mid-word, and a later ``begin()`` lowering the wire let a
        cancelled utterance still emit its 100 % "finished" frame. The token is
        set once and never reset, so neither can happen (issue #42).

        Args:
            text: Full text being spoken.
            estimated_duration: Estimated speech duration in seconds.
            stop_event: threading.Event — set when TTS finishes.
            token: CancelToken of the utterance being spoken — this thread's
                only cancellation verdict. None means "no verdict available"
                and is treated as not cancelled.
        """
        start_time = time.monotonic()
        pause_accumulated = 0.0
        pause_start = None
        while not stop_event.is_set():
            if token is not None and token.cancelled:
                break
            # Handle pause
            if state._pause_event.is_set():
                if pause_start is None:
                    pause_start = time.monotonic()
                stop_event.wait(timeout=0.2)
                continue
            elif pause_start is not None:
                pause_accumulated += time.monotonic() - pause_start
                pause_start = None

            elapsed = time.monotonic() - start_time - pause_accumulated
            pct = min(99, int((elapsed / estimated_duration) * 100)) if estimated_duration > 0 else 0
            GLib.idle_add(self._emit_subtitle_update, text, estimated_duration, pct)
            stop_event.wait(timeout=0.2)

        # Final emission at 100% — only if THIS utterance really finished.
        if token is None or not token.cancelled:
            GLib.idle_add(self._emit_subtitle_update, text, estimated_duration, 100)

    def _subtitle_queue_worker(self, subtitle_q):
        """Single subtitle thread that processes subtitle items from a queue.

        Items are ``(text, estimated_duration, stop_event, token)``; the token
        travels with the sentence so each progress run judges by the reply's
        own verdict rather than the shared wire (issue #42).

        Eliminates per-sentence thread creation overhead (~5-10ms each).
        Reads from subtitle_q until a None sentinel is received.
        """
        while True:
            item = subtitle_q.get()
            if item is None:
                break
            text, estimated_duration, stop_event, token = item
            self._run_subtitle_progress(text, estimated_duration, stop_event,
                                        token)

    def _speak_worker(self, text, voice=None, quality=None, output_file=None,
                      user_initiated=True, suppress_idle=False,
                      owner_token=None):
        """TTS using speech_tts.tts().

        Runs as a background thread for user speech (speak()) and
        synchronously inside the queue dispatcher for HTTP items.
        Returns "done", "error" or "interrupted".

        owner_token is a CancelToken: it is simultaneously the playback claim
        (the _speak_token fence) and this utterance's cancel verdict. Whoever
        issued it hands it over; retiring it is this worker's job, because the
        issuer may have returned long before the audio finishes.
        """
        outcome = "done"
        token = (owner_token if isinstance(owner_token, CancelToken)
                 else self._cancels.issue("speech"))
        started = self._cancels.begin(token)
        try:
            if not started:
                # Cancelled between the claim and the first note: never start,
                # but fall through the finally so the state fence, the hold and
                # the token are all released exactly as after a real playback.
                outcome = "interrupted"
                return outcome
            q = quality or self._voice_quality
            # Update HTTP progress tracking
            with self._http_progress_lock:
                self._http_progress["text"] = text[:80]
                self._http_progress["started_at"] = time.time()
                self._http_progress["estimated_duration"] = max(1.0, len(text) / 22.0)
                self._http_progress["pause_accumulated"] = 0.0
                self._http_progress["pause_started"] = 0.0
            # Show text being spoken as live subtitle on badge
            GLib.idle_add(self._emit_partial_transcription, text)

            # Start subtitle progress thread for progressive reveal
            speed_factor = 22.0 if q == "fast" else 15.0
            est_dur = max(1.0, len(text) / speed_factor)
            sub_stop = threading.Event()
            sub_thread = threading.Thread(
                target=self._run_subtitle_progress,
                args=(text, est_dur, sub_stop, token),
                daemon=True,
            )
            sub_thread.start()

            try:
                result = speech_tts.tts(text, quality=q, progress_token=None,
                                        voice=voice,
                                        speed=CONFIG.get("speed", 1.0),
                                        pitch=CONFIG.get("pitch", "default"),
                                        volume=CONFIG.get("volume", "default"),
                                        audio_level_cb=self._tts_level_cb,
                                        output_file=output_file)
                if result.get("error"):
                    GLib.idle_add(self._emit_error, result["error"])
                    outcome = "error"
            finally:
                # Always stop subtitle thread, even if TTS raises
                sub_stop.set()
                sub_thread.join(timeout=1.0)
        except Exception as exc:
            log.exception("Speak failed: %s", exc)
            GLib.idle_add(self._emit_error, f"Speak failed: {exc}")
            outcome = "error"
        finally:
            # Drop the wire first: everything below (warmup, loop restart) runs
            # with no stale cancel pending.
            self._cancels.retire(token)
            if token.cancelled:
                outcome = "interrupted"   # killed mid-play (skip/stop/preempt)
            # Clear HTTP progress to idle state
            with self._http_progress_lock:
                self._http_progress = {
                    "text": "", "elapsed": 0.0, "estimated_duration": 0.0,
                    "percent": 0, "started_at": 0.0,
                    "pause_accumulated": 0.0, "pause_started": 0.0,
                }
            # Only transition to idle if we're still in speaking state.
            # Read state under lock, then call _set_state outside (it acquires its own lock).
            with self._state_lock:
                still_speaking = self._state == "speaking"
            if (still_speaking and not suppress_idle
                    and self._speak_token is token):
                self._set_state("idle")
            _schedule_warmup()
            if user_initiated:
                self._release_user_speech()

            # Hands-free loop: after TTS finishes in conversation mode,
            # automatically restart listening if continuous_dictation is enabled.
            # user_initiated guard: queued agent chatter must not re-open the mic.
            if (user_initiated
                    and CONFIG.get("continuous_dictation", False)
                    and CONFIG.get("conversation_mode", False)
                    and not self._stop_event.is_set()):
                log.info("Hands-free: auto-restarting listening after TTS")
                GLib.idle_add(self._restart_listening_cb(
                    lambda: (CONFIG.get("continuous_dictation", False)
                             and CONFIG.get("conversation_mode", False)
                             and not self._stop_event.is_set())))
        return outcome

    def speak_clipboard(self):
        """Read clipboard and speak its contents."""
        text = clipboard_read()
        if not text or not text.strip():
            GLib.idle_add(self._emit_error, "Clipboard is empty")
            return False
        return self.speak(text)

    def speak_selection(self):
        """Read the currently selected/highlighted text and speak it."""
        text = selection_read()
        if not text or not text.strip():
            GLib.idle_add(self._emit_error, "No text selected")
            return False
        return self.speak(text)

    # -- PlaySound (non-blocking chime playback) ----------------------------

    def play_sound(self, sound_name):
        """Play a realm sound chime by name via ~/.realmwatch/sounds/play.sh.

        Supported names: quest_complete, level_up, xp_gain, threat_alert
        Non-blocking — fires and forgets.
        """
        import subprocess
        import os
        script = os.path.expanduser("~/.realmwatch/sounds/play.sh")
        if not os.path.isfile(script):
            log.warning("Sound script not found: %s", script)
            return False
        try:
            subprocess.Popen([script, sound_name],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except Exception as e:
            log.exception("PlaySound failed for %s: %s", sound_name, e)
            return False

    # -- Voice spellbook -----------------------------------------------------

    def skip_current(self, item_id=None):
        """Cancel the current queued utterance only; the next one plays.

        item_id: when given, skip ONLY if that id is the item actually
            playing, else no-op returning None. Closes the positional race:
            agent A posts /skip meaning "kill mine", but by arrival A's item
            has finished and B's is playing — unscoped, A silently kills B.

        The id check and the cancel happen under _queue_current_lock together.
        The dispatcher takes that same lock to claim and to clear the current
        item, so holding it here means the item we verified cannot be swapped
        out from under the cancel. The registry never calls back into the
        service (its lock is innermost) and cancel_active() only sets an event
        and signals tracked subprocesses, so there is no deadlock path.

        Cancelling the item's own token — not just the shared wire — is what
        makes the skip stick: the item records "interrupted" even if a later
        worker takes the wire down first, and an item cancelled between the
        claim and its first note never starts at all.
        """
        with self._queue_current_lock:
            current = self._queue_current
            if current is None:
                return None
            if item_id is not None and current.id != item_id:
                return None
            self._cancels.cancel(self._queue_token)
            return current.id

    def preview_queue(self, source=None):
        """A read-only snapshot for the HTTP dry runs (lexicon#54 no_dry_run, gnome-speaks#203): the id of the item
        playing (or None), the ids waiting in order, and those of `source`. Changes nothing.

        One instant, both locks held (xreview r1 on #210): _queue_current_lock, then the Queue's mutex inside it.
        Nothing takes them the other way round (the dispatcher's get() releases the mutex before it claims under
        _queue_current_lock, and its hand-back takes the mutex after releasing that lock), so this order cannot
        deadlock. An item can never show as both waiting and playing; one the dispatcher is claiming at that
        instant (off the queue, not yet current) shows as neither. A real request a moment later can see a
        different queue; the preview is what would happen NOW."""
        with self._queue_current_lock:
            current = self._queue_current.id if self._queue_current is not None else None
            with self._tts_queue.mutex:
                waiting = [(item.id, item.source) for item in self._tts_queue.queue]
        return {"current": current,
                "waiting": [i for i, _s in waiting],
                "source_waiting": [i for i, s in waiting if source is not None and s == source],
                "capacity_left": (self._tts_queue.maxsize - len(waiting)
                                  if self._tts_queue.maxsize > 0 else None)}

    def _spell_speak(self, text, voice=None):
        """Spell replies ride the speech queue — same ordering/preemption
        contract as agent speech; a chatty spell can't stomp dictation."""
        if not text:
            return
        try:
            self.enqueue_speech(text, voice=voice)
        except queue.Full:
            log.warning("Spell reply dropped: speech queue full")

    def _wake_gate_blocks(self):
        """spec §4.3 (opt-in, wake_word_secure_gate): a wake-word session types
        only into a focused field the app has NOT declared password/PIN.

        A deliberate hotkey press is the user vouching for the target; a wake
        word is not. Only the IBus backend sees a purpose at all (ydotool never
        can), so the gate needs injection_method ibus/auto.

        What this does NOT do — measured, not assumed:

        * ibus-daemon (1.5.34) forwards SetContentType to a freshly created
          engine unconditionally, so after acquire()'s FOCUS_WAIT +
          CONTENT_TYPE_GRACE a focused engine has ALWAYS seen a content-type.
          purpose_known() therefore reduces to "focused and not PASSWORD/PIN".
        * A client that never declares a purpose arrives as (0, 0) — bit-for-bit
          identical to a declared FREE_FORM. So the gate FAILS OPEN on an
          undeclared field and CANNOT detect an undeclared password box.
        * It is not X11-only. On GNOME 50 native Wayland the purpose does
          arrive (journal 2026-09-01T07:39:11: "IBus content type purpose=10
          hints=0", wayland session). Any claim that this refuses all
          hands-free typing on Wayland is false.

        Default is OFF.
        """
        if not getattr(self, "_wake_initiated", False):
            return False
        if not CONFIG.get("wake_word_secure_gate", False):
            return False
        inj = get_injector()
        inj.acquire()  # idempotent; lets content-type arrive before we ask
        if inj.purpose_known():
            return False
        # A refused session must not leave the IME swapped in for nothing;
        # idle's end() would also do this, but a loop session never idles.
        try:
            inj.end()
        except Exception:
            log.debug("Injector end() after gate refusal failed", exc_info=True)
        log.info("Wake-word gate: field purpose unknown — not typing")
        self._spell_speak("Unknown field — press the hotkey to dictate here.")
        return True

    def _toggle_config_flag(self, key, default=False):
        """Flip a boolean mode flag, persist it, and return the NEW value.

        Only the flip-and-persist is shared. What stays at each call site:
        the spoken reply (some are one template, some are two distinct
        sentences), and subtitles_toggle's extra GSettings dual-write.

        `default` is a PARAMETER, not a constant: live_subtitles and
        chronicle default to True and the rest to False, so a wrong default
        here would silently invert which way a spell toggles on first use.

        Always goes through _save_config_flag, never `CONFIG[key] = ...`:
        that is the seam keeping the runtime dict and config.json from
        drifting (CLAUDE.md, config dual-write).
        """
        new = not CONFIG.get(key, default)
        self._save_config_flag(key, new)
        return new

    def _spell_ctx_dbus(self, op):
        """Self-directed spell operations (dbus_self action type)."""
        if op == "stop":
            self.stop()
        elif op == "skip":
            self.skip_current()
        elif op == "terminal_mode":
            self._save_config_flag("terminal_mode", True)
            self._save_config_flag("conversation_mode", False)
        elif op == "ai_mode":
            self._save_config_flag("conversation_mode", True)
            self._save_config_flag("terminal_mode", False)
        elif op == "type_mode":
            self._save_config_flag("conversation_mode", False)
            self._save_config_flag("terminal_mode", False)
        elif op == "read_notifications_toggle":
            new = self._toggle_config_flag("read_notifications")
            return "The notification herald is %s." % ("on" if new else "off")
        elif op == "injection_toggle":
            # The spell is the voice-recoverable way out of an IBus trial, so
            # "auto" (which may already be on IBus) must leave to ydotool, not
            # re-request ibus and change nothing (#56). Unknown values are
            # ydotool in _make_injector(), so they toggle to ibus.
            cur = str(CONFIG.get("injection_method") or "ydotool").strip().lower()
            new = "ydotool" if cur in ("ibus", "auto") else "ibus"
            self._save_config_flag("injection_method", new)
            # Report what was actually built, not what was asked for: an
            # "ibus" request falls back to ydotool when IBus is unreachable.
            if get_injector().name == "ibus":
                return ("Typing through the input method — no key can stick. "
                        "Say the same words to go back.")
            if new == "ibus":
                return ("The input method is unreachable — still typing "
                        "through the virtual keyboard.")
            return "Typing through the virtual keyboard."
        elif op == "press_enter":
            # Hands-free Enter. Deliberately a SPELL ("cast run it") and not
            # a bare voice-command word: the "cast" prefix + pattern match
            # means a misheard mid-sentence word can never execute a command.
            # Silent on success — the command's own output is the feedback.
            # NB for the IBus backend: this is a KEYSTROKE, not a text
            # commit. IBus commit_text("\n") inserts a newline character
            # into the field; it does not press Return, so a shell never
            # runs the command. This site must stay on a key-event backend
            # (spec 5.4, "non-text targets") even after IBus lands.
            get_injector().press_enter()
            return None
        elif op == "loop_toggle":
            new = self._toggle_config_flag("continuous_dictation")
            if new:
                return ("The loop is woven — I will keep listening "
                        "after each phrase.")
            return "The loop is broken — one phrase at a time."
        elif op == "wake_word_toggle":
            new = self._toggle_config_flag("wake_word")
            return "The waking watch is %s." % ("on" if new else "off")
        elif op == "quiet_hours_toggle":
            new = self.toggle_quiet_hours()
            until = self.quiet_hours_info().get("override_until")
            if new:
                return ("Quiet hours begin — the agents hold their tongues"
                        + (" until %s." % until if until else "."))
            return ("Quiet hours lifted — the agents may speak"
                    + (" until %s." % until if until else "."))
        elif op == "thinking_toggle":
            new = self._toggle_config_flag("llm_thinking")
            if new:
                return ("Deep thought engaged — replies will be slow "
                        "and thorough.")
            return "Deep thought off — fast replies."
        elif op == "subtitles_toggle":
            new = self._toggle_config_flag("live_subtitles", default=True)
            # Dual-write: the extension gates its overlay on GSettings —
            # keep both layers in sync (see the config dual-write gotcha).
            schema_dir = os.path.expanduser(
                "~/.local/share/gnome-shell/extensions/"
                "gnome-speaks@jphein/schemas")
            try:
                subprocess.run(
                    ["gsettings", "--schemadir", schema_dir,
                     "set", "org.gnome.shell.extensions.gnome-speaks",
                     "live-subtitles", "true" if new else "false"],
                    capture_output=True, timeout=5)
            except Exception:
                log.warning("Subtitles gsettings sync failed")
            return "Subtitles %s." % ("on" if new else "off")
        elif op == "echo":
            entry = self.respeak(None)
            if entry is None:
                return "The chronicle holds nothing to echo."
            return None  # the respeak itself is the reply
        elif op == "chronicle_recent":
            entries = _chronicle_read(limit=3)
            if not entries:
                return "The chronicle is empty."
            parts = []
            for e in entries:
                who = "You said" if e["kind"] == "you" else "I said"
                text = e["text"]
                if len(text) > 120:
                    text = text[:120] + "…"
                parts.append(f"{who}: {text}")
            return " … ".join(parts)
        elif op == "chronicle_toggle":
            new = self._toggle_config_flag("chronicle", default=True)
            if new:
                return "The chronicle records once more."
            return "The chronicle is sealed — nothing will be written."
        else:
            raise ValueError(f"unknown dbus_self op: {op}")
        return None

    # Retry cadence after a FAILED wake cycle -- recorder EOF, server error,
    # anything else. The first failures after a start are usually transient:
    # at login the LAN name may not resolve yet (measured 2026-09-07
    # 09:20:20.383, a WyomingError 15 ms after "Starting", then a 60 s sleep
    # with the wake word dead) and PipeWire may not have the capture device.
    # So they retry fast and log at DEBUG. A failure that outlives the ramp
    # gets the steady cadence #41 established, UNCHANGED: 10 s recorder /
    # 60 s server, one WARNING per 5 min. The ramp is bounded (5 retries,
    # 15.5 s in total) and a healthy stream resets it, so it can never become
    # the pre-#41 storm; a permanently missing mic or server still costs one
    # spawn per 10 s / one connect per 60 s (#137).
    _WAKE_RETRY_RAMP = (0.5, 1.0, 2.0, 4.0, 8.0)
    _WAKE_STEADY_RECORDER = 10
    _WAKE_STEADY_SERVER = 60

    @classmethod
    def _wake_retry_delay(cls, failures, steady):
        """Sleep before retry number `failures` (1-based) of a failing wake
        cycle: the ramp while it lasts, then `steady`; never above `steady`."""
        if failures <= len(cls._WAKE_RETRY_RAMP):
            return min(cls._WAKE_RETRY_RAMP[failures - 1], steady)
        return steady

    @staticmethod
    def _stderr_tail(errf, limit=200):
        """Last line the recorder wrote to stderr, as ', stderr: ...', or ''.
        Makes an rc self-explaining in the warning (#137 could not say why
        rc=1 because stderr went to DEVNULL)."""
        try:
            errf.seek(0, os.SEEK_END)
            errf.seek(max(0, errf.tell() - 2048))
            lines = errf.read().decode("utf-8", "replace").strip().splitlines()
        except Exception:
            return ""
        if not lines:
            return ""
        return ", stderr: " + lines[-1][-limit:]

    def _wake_watcher(self):
        """Daemon thread: streams mic audio to the Wyoming wake-word server
        while idle; a detection acts like the dictation hotkey."""
        last_fail_log = 0.0
        failures = 0        # consecutive failed cycles; a healthy one resets it
        while True:
            if self._shutting_down:
                return
            if (not CONFIG.get("wake_word", False)
                    or not CONFIG.get("wyoming_host", "")
                    or not CONFIG.get("wake_word_model", "")
                    or not _desktop_present()     # master switch: no mic, no LAN stream
                    or self._call_muted()         # a false positive would type into the call
                    or self.current_state != "idle"):
                time.sleep(0.5)
                continue
            host = CONFIG.get("wyoming_host", "")
            port = int(CONFIG.get("wyoming_wake_port", 10400))
            model = CONFIG.get("wake_word_model", "")
            proc = None
            errf = None
            recorder_eof = False
            failed = None       # (steady_delay, reason) when this cycle failed
            try:
                # stderr to a temp FILE, not a pipe: nothing drains a pipe
                # while the stream runs, and a chatty client could fill the
                # 64 KB and stall the recorder. Read back only on failure.
                errf = tempfile.TemporaryFile()
                proc = subprocess.Popen(_build_rec_cmd(),
                                        stdout=subprocess.PIPE,
                                        stderr=errf)

                def _chunks():
                    nonlocal recorder_eof
                    while (CONFIG.get("wake_word", False)
                           and _desktop_present()
                           and not self._call_muted()
                           and self.current_state == "idle"
                           and not self._shutting_down):
                        data = proc.stdout.read(3200)  # ~100 ms @ 16 kHz s16
                        if not data:
                            recorder_eof = True
                            return
                        yield data

                name = wyoming_mod.detect_stream(host, port, model, _chunks())
                if (name and self.current_state == "idle" and _desktop_present()
                        and not self._call_muted()):
                    log.info("Wake word detected (%s) — opening mic", name)
                    GLib.idle_add(lambda: (self.start_listening(quick=True,
                                                                wake=True),
                                           False)[-1])
                    time.sleep(2.0)  # cooldown; state flips to listening anyway
                elif recorder_eof:
                    # Success-shaped failure: pw-record exited or yielded no
                    # audio (mic unplugged, stale mic_source). Without a sleep
                    # this loop respawns the recorder and reconnects to the
                    # wake server as fast as it can (#41).
                    failed = (self._WAKE_STEADY_RECORDER,
                              "recorder produced no audio (rc=%s%s)"
                              % (proc.poll(), self._stderr_tail(errf)))
            except wyoming_mod.WyomingError as e:
                failed = (self._WAKE_STEADY_SERVER, str(e))
            except Exception:
                log.exception("Wake watcher error")
                failed = (self._WAKE_STEADY_RECORDER, "error (traceback above)")
            finally:
                if proc is not None:
                    proc.kill()  # pw-record ignores SIGTERM
                    try:
                        proc.wait(timeout=1)
                    except Exception:
                        pass
                if errf is not None:
                    errf.close()
            if self._shutting_down:
                # Teardown, not a failure: systemd's control-group SIGTERM ended
                # pw-record with rc=1 and detect_stream waited its 0.5 s for a
                # verdict. Measured on 5/5 restarts of 2026-09-07 -- the old
                # pid logged "retrying every 10s" mid-Stopping, which #137
                # misread as the NEW pid failing at start. Promise no retry.
                return
            if failed is None:
                failures = 0
                continue
            failures += 1
            steady, reason = failed
            delay = self._wake_retry_delay(failures, steady)
            if delay < steady:
                log.debug("Wake watcher: %s (retry %d/%d in %.1fs)", reason,
                          failures, len(self._WAKE_RETRY_RAMP), delay)
            else:
                now = time.time()
                if now - last_fail_log > 300:
                    log.warning("Wake watcher: %s (retrying every %ds)",
                                reason, steady)
                    last_fail_log = now
            time.sleep(delay)

    def _drain_speech_gap(self, max_seconds=20):
        """Loop-mode gap: hold the mic closed until queued speech plays out.

        Without this, continuous listening keeps state==listening ~100% of
        the time and the queue's never-speak-over-an-open-mic rule starves
        spell replies and agent messages forever. No-op when the queue is
        empty; bails immediately on stop."""
        if self._speech_queue_quiet():
            return
        self._set_state("idle")
        self._wait_speech_gap(max_seconds)

    def _speech_queue_quiet(self):
        """No item playing, none waiting, and nobody holding "speaking"."""
        with self._queue_current_lock:
            busy = self._queue_current is not None
        return (not busy and self._tts_queue.empty()
                and self.current_state != "speaking")

    def _wait_speech_gap(self, max_seconds):
        """Block until the speech queue is quiet, a stop lands, or max_seconds.

        Returns True if the queue went quiet. The wait half of
        _drain_speech_gap(), shared with the loop-restart re-arm (#173) so the
        two loop shapes judge "the queue is done" the same way. Reads the
        queue, never the cancel wire, and touches no state."""
        deadline = time.time() + max_seconds
        while time.time() < deadline and not self._stop_event.is_set():
            if self._speech_queue_quiet():
                return True
            time.sleep(0.2)
        return self._speech_queue_quiet()

    def _spellbook_stat(self):
        return tuple(os.path.getmtime(p) if os.path.isfile(p) else 0
                     for p in self._spellbook_paths)

    def _maybe_reload_spellbook(self):
        mtimes = self._spellbook_stat()
        if mtimes != self._spellbook_mtimes:
            self._spellbook = spellbook.load_spellbook(*self._spellbook_paths)
            self._spellbook_mtimes = mtimes

    def _is_cast(self, text):
        """Would _try_cast consume `text`? Same matcher, no side effects --
        the batch path asks BEFORE casting so a live-typed incantation can be
        retracted while the field that received it still has focus."""
        self._maybe_reload_spellbook()
        return spellbook.match(text, self._spellbook)[0] != "miss"

    def _try_cast(self, text):
        """Route 'cast …' utterances to the spellbook. True = consumed
        (the text must not be typed or sent to the LLM)."""
        self._maybe_reload_spellbook()
        kind, spell, remainder = spellbook.match(text, self._spellbook)
        if kind == "miss":
            return False
        if kind == "fizzle":
            log.info("CAST | fizzle | nothing matched %r",
                     (remainder or "")[:60])
            self._spell_speak(spellbook.FIZZLE_TEXT)
            return True
        # Execute off-thread: actions may block on network/confirm, and the
        # caller is an STT worker that needs to wrap up its cycle.
        threading.Thread(target=self._spell_executor.cast,
                         args=(spell, remainder), daemon=True,
                         name=f"spell-{spell['name']}").start()
        return True

    # -- Talk (full-duplex TTS+STT) ----------------------------------------

    def talk(self, text):
        """Speak text and listen for user reply via full-duplex TTS+STT.

        Returns the user's spoken reply text, or an error string prefixed
        with 'error:'.
        """
        if not text or not text.strip():
            return "error: no text provided"

        # Talk blocks until the exchange completes, so one try/finally holds
        # the speech queue for the whole call (user outranks agents).
        self._hold_user_speech()
        try:
            # Outside _talk_lock: stop() takes that lock to join _talk_thread,
            # and threading.Lock is not reentrant -- calling it from inside
            # the `with` deadlocked a Talk that arrived while anything spoke.
            if self.current_state not in ("idle",):
                self.stop(drain_queue=False)
            with self._talk_lock:
                # Talk has a local path since speech-to-cli routes it via Wyoming
                # when skip_azure() (#195): the plain readiness verdict applies.
                missing = _speech_ready()
                if missing:
                    GLib.idle_add(self._emit_error, missing)
                    return "error: speech not configured"
                blocked = _extension_gate() or self._call_mute_reason()
                if blocked:
                    log.info("talk() refused: %s", blocked)
                    return f"error: {blocked}"

                self._stop_event.clear()
                self._set_state("speaking")
                # Claim playback ownership so a preempted queue worker's
                # cleanup can't reset our speaking state. The same object is
                # this exchange's cancel verdict.
                token = self._cancels.issue("talk")
                self._speak_token = token

                # Use an event to pass the result back from the worker thread
                result_holder = {"reply": ""}
                done_event = threading.Event()

                self._talk_thread = threading.Thread(
                    target=self._talk_worker,
                    args=(text.strip(), result_holder, done_event, token),
                    daemon=True,
                )
                self._talk_thread.start()

                # Wait for the worker to complete (blocks the D-Bus call)
                done_event.wait()
                return result_holder["reply"]
        finally:
            self._release_user_speech()

    def _talk_owns_listening(self):
        """True while a live Talk() exchange owns the "listening" state."""
        token = self._talk_listen_token
        return token is not None and not token.cancelled

    def _watch_talk_listening(self, token, tts_end_before, done):
        """Switch the badge to "listening" when Talk()'s question ends (#194).

        talk_fullduplex() records from the start, but until this the state
        read "speaking" for the whole call, so JP could not tell when the
        service was waiting for his answer. The library has no callback for
        the end of playback; it stamps state._last_tts_end (monotonic) at that
        moment and at no other point in the call, so a change of that stamp
        is the instrument. An older speech-to-cli without the stamp: never
        fires, the badge keeps reading "speaking" (the pre-#194 behaviour).
        """
        while not done.wait(0.1):
            if getattr(state, "_last_tts_end", tts_end_before) == tts_end_before:
                continue
            if token.cancelled or self._speak_token is not token:
                return
            self._talk_listen_token = token
            self._set_state_if("listening", expected=("speaking",))
            return

    def _talk_worker(self, text, result_holder, done_event, token=None,
                     seconds=None, silence_timeout=None, source="talk"):
        """Background thread: full-duplex TTS+STT via speech_tts.talk_fullduplex().

        result_holder["reply"] keeps the D-Bus contract (reply text, "" when
        cancelled, "error: ..." on failure); "error" and "cancelled" carry the
        same verdicts as fields for POST /talk (#196)."""
        if token is None:
            token = self._cancels.issue("talk")
        started = self._cancels.begin(token)
        watch_done = threading.Event()
        watcher = None
        try:
            if not started:
                result_holder["reply"] = ""
                result_holder["cancelled"] = True
                return
            # Show text being spoken as live subtitle on badge
            GLib.idle_add(self._emit_partial_transcription, text)

            # Start subtitle progress thread for progressive reveal during TTS
            speed_factor = 22.0 if self._voice_quality == "fast" else 15.0
            est_dur = max(1.0, len(text) / speed_factor)
            sub_stop = threading.Event()
            sub_thread = threading.Thread(
                target=self._run_subtitle_progress,
                args=(text, est_dur, sub_stop, token),
                daemon=True,
            )
            sub_thread.start()

            # The Talk() path bypasses the queue, so log the spoken side here too
            # (JP 2026-11-11 10:38: his replies were in the chronicle, the questions were not).
            _chronicle_append("spoken", text, voice=self._voice_quality,
                              source=source or "talk")
            watcher = threading.Thread(
                target=self._watch_talk_listening,
                args=(token, getattr(state, "_last_tts_end", None), watch_done),
                daemon=True,
            )
            watcher.start()
            result = speech_tts.talk_fullduplex(
                text, quality=self._voice_quality,
                # The library default of 30 s counts from the start of the question, so a
                # 15 s question + an 8 s pause left JP cut off mid-sentence (2026-11-11 10:41,
                # 'gnome should listen for longer if i am in the middle of talking').
                seconds=int(seconds or CONFIG.get("talk_max_seconds", 120)),
                # None = the library's talk_silence_timeout (POST /talk may override).
                silence_timeout=silence_timeout,
                audio_level_cb=self._tts_level_cb,
                partial_cb=lambda t: GLib.idle_add(self._emit_partial_transcription, t),
            )

            # Stop subtitle progress thread
            sub_stop.set()
            sub_thread.join(timeout=1.0)

            if result.get("error"):
                GLib.idle_add(self._emit_error, result["error"])
                result_holder["reply"] = f"error: {result['error']}"
                result_holder["error"] = str(result["error"])
            elif result.get("cancelled") or token.cancelled:
                # token.cancelled outranks the library's verdict: a worker that
                # started after this one may already have taken the wire down.
                result_holder["reply"] = ""
                result_holder["cancelled"] = True
            else:
                user_reply = result.get("text", "")
                result_holder["reply"] = user_reply
                if user_reply:
                    GLib.idle_add(self._emit_transcription_ready, user_reply)
        except Exception as exc:
            log.exception("Talk failed: %s", exc)
            GLib.idle_add(self._emit_error, f"Talk failed: {exc}")
            result_holder["reply"] = f"error: {exc}"
            result_holder["error"] = f"Talk failed: {exc}"
        finally:
            # The watcher ends before idle, so it can never claim "listening"
            # after this exchange has given the state back.
            watch_done.set()
            if watcher is not None:
                watcher.join(timeout=1.0)
            self._talk_listen_token = None
            self._cancels.retire(token)
            self._set_state("idle")
            _schedule_warmup()
            done_event.set()

    def talk_seam(self, text, seconds=None, silence_timeout=None, source=None,
                  wait_seconds=None):
        """POST /talk (#196): ask one question out loud, return the reply.

        Returns (http_status, payload). The exchange is D-Bus Talk's own
        (_talk_worker), admitted as an AGENT seam:

        * one conversation at a time: another Talk (HTTP or D-Bus) -> 409;
        * never interrupts: talk() stop()s whatever is running; this waits for
          the speech queue to play out and the state to go idle, then claims
          idle -> speaking under the dispatcher's claim lock (#167), so neither
          a queued item nor a dictation lands between the check and the claim.
          Not quiet within wait_seconds -> 503, nothing spoken;
        * master switch, call mute, quiet hours -> 503, read at the door and
          again at the claim (a window may open during the wait);
        * a stop() or user preemption while it waits or talks cancels its
          token: heard false, cancelled true.

        No lock is held across the wait or the exchange: stop() takes
        _talk_lock to join _talk_thread, and a minute-long wait under it would
        stall every panic stop for that long.
        """
        t0 = time.monotonic()
        missing = _speech_ready(need_azure=True) or self._agent_seam_refusal()
        if missing:
            return 503, {"ok": False, "error": missing}
        if not self._talk_seam_lock.acquire(blocking=False):
            return 409, {"ok": False, "error": "busy: another Talk is running"}
        try:
            if self._talk_lock.locked():   # a D-Bus Talk is mid-exchange
                return 409, {"ok": False, "error": "busy: another Talk is running"}
            return self._talk_seam_claimed(
                text.strip(), seconds, silence_timeout, source or "talk", t0,
                TALK_QUEUE_WAIT_SECONDS if wait_seconds is None else wait_seconds)
        finally:
            self._talk_seam_lock.release()

    def _talk_seam_claimed(self, text, seconds, silence_timeout, source, t0,
                           wait_seconds):
        """talk_seam() past the one-conversation gate: wait, claim, talk."""
        def ms():
            return int((time.monotonic() - t0) * 1000)

        def unheard(**extra):
            return 200, dict({"ok": True, "heard": False, "reply": "",
                              "ms": ms()}, **extra)

        token = self._cancels.issue("talk")
        handed = held = False
        try:
            deadline = time.monotonic() + wait_seconds
            while True:
                if token.cancelled:
                    return unheard(cancelled=True)
                if time.monotonic() >= deadline:
                    return 503, {"ok": False, "error":
                                 "busy: speech did not go quiet within %gs"
                                 % wait_seconds}
                if self._speech_queue_quiet() and self.current_state == "idle":
                    # Hold first: the dispatcher re-reads the hold under
                    # _queue_current_lock before it claims, so once both are
                    # ours no queued item can start under this exchange.
                    self._hold_user_speech()
                    held = True
                    with self._queue_current_lock:
                        claimed = (self._queue_current is None
                                   and self._set_state_if(
                                       "speaking", expected=("idle",)))
                    if claimed:
                        break
                    self._release_user_speech()
                    held = False
                time.sleep(0.1)
            refused = self._agent_seam_refusal()
            if refused or token.cancelled:
                self._set_state("idle")
                if refused:
                    return 503, {"ok": False, "error": refused}
                return unheard(cancelled=True)
            self._speak_token = token
            self._stop_event.clear()
            result_holder = {"reply": "", "error": None, "cancelled": False}
            done_event = threading.Event()
            worker = threading.Thread(
                target=self._talk_worker,
                args=(text, result_holder, done_event, token),
                kwargs={"seconds": seconds, "silence_timeout": silence_timeout,
                        "source": source},
                daemon=True, name="talk-http")
            with self._talk_lock:
                self._talk_thread = worker
            handed = True          # the worker retires the token from here on
            worker.start()
            done_event.wait()
            if result_holder["error"]:
                return 502, {"ok": False, "error": result_holder["error"],
                             "ms": ms()}
            if result_holder["cancelled"]:
                return unheard(cancelled=True)
            reply = (result_holder["reply"] or "").strip()
            return 200, {"ok": True, "heard": bool(reply), "reply": reply,
                         "ms": ms()}
        finally:
            if not handed:
                self._cancels.retire(token)
            if held:
                self._release_user_speech()

    def set_language(self, language):
        """Change the STT language at runtime.

        Persist it: "language" is in _SYNC_FLAGS, so a bare CONFIG write is
        overwritten from disk by the next start_listening()'s
        _reload_config_flags() (#133).
        """
        self._save_config_flag("language", language)
        log.info("Language set to: %s", language)
        _invalidate_stt_ws()
        return True

    def get_language(self):
        return CONFIG.get("language", "en-US")

    def toggle_conversation_mode(self):
        current = CONFIG.get("conversation_mode", False)
        self._save_config_flag("conversation_mode", not current)
        if current:
            # Turning off — clear conversation history
            with self._conversation_lock:
                self._conversation_history.clear()
        log.info("Conversation mode: %s", not current)
        # If currently listening, restart so live_typing is recalculated.
        # Signal stop non-blocking, then poll for idle before restarting.
        if self.current_state == "listening" and not self._talk_owns_listening():
            log.info("Restarting listen for conversation mode change")
            self._stop_event.set()
            # Same authority as a stop: the in-flight utterance is being
            # abandoned, so its transcript must not surface after the restart.
            self._cancels.cancel_all()
            def _restart_when_idle():
                if self.current_state not in ("idle", "processing"):
                    return True  # keep polling
                if self.current_state == "processing":
                    return True  # still winding down
                self.start_listening()
                return False  # stop polling
            GLib.timeout_add(50, _restart_when_idle)
        return not current

    def toggle_continuous_dictation(self):
        current = CONFIG.get("continuous_dictation", False)
        self._save_config_flag("continuous_dictation", not current)
        log.info("Continuous dictation: %s", not current)
        return not current

    def toggle_barge_in(self):
        current = CONFIG.get("enable_barge_in", False)
        self._save_config_flag("enable_barge_in", not current)
        log.info("Barge-in: %s", not current)
        return not current

    def get_barge_in(self):
        return CONFIG.get("enable_barge_in", False)

    def get_continuous_dictation(self):
        return CONFIG.get("continuous_dictation", False)

    def get_conversation_mode(self):
        return CONFIG.get("conversation_mode", False)

    # -- Call mute -----------------------------------------------------------

    def _list_capture_streams(self):
        """[{"binary","name","pid","corked"}] of live mic capture streams."""
        try:
            out = subprocess.run(["pactl", "list", "source-outputs"],
                                 capture_output=True, text=True, timeout=3).stdout
        except Exception:
            return []
        return _parse_source_outputs(out)

    def _list_camera_holders(self):
        """[(comm, pid)] of processes holding a /dev/video* device."""
        holders = []
        try:
            for pid_s in os.listdir("/proc"):
                if not pid_s.isdigit():
                    continue
                fd_dir = "/proc/%s/fd" % pid_s
                try:
                    fds = os.listdir(fd_dir)
                except Exception:
                    continue
                for fd in fds:
                    try:
                        target = os.readlink("%s/%s" % (fd_dir, fd))
                    except Exception:
                        continue
                    if target.startswith("/dev/video"):
                        try:
                            with open("/proc/%s/comm" % pid_s) as f:
                                comm = f.read().strip()
                        except Exception:
                            comm = "?"
                        holders.append((comm, int(pid_s)))
                        break
        except Exception:
            pass
        return holders

    def _probe_call(self):
        """(binary, "microphone"|"camera") of the first foreign holder, or None.
        Corked (paused) capture streams still count: a muted Meet tab keeps
        its stream, and the safe failure direction is quiet."""
        for st in self._list_capture_streams():
            if not _call_ignored(st.get("binary"), st.get("name"), st.get("pid")):
                return (st.get("binary") or st.get("name"), "microphone")
        for comm, pid in self._list_camera_holders():
            if not _call_ignored(comm, comm, pid):
                return (comm, "camera")
        return None

    def _call_watcher(self):
        """Daemon thread: keeps self._on_call current, every CALL_POLL_SECONDS."""
        while not self._shutting_down:
            if not CONFIG.get("mute_on_call", True):
                # Pref off: no probing at all (no pactl every 2 s, and a
                # harness that counts Popen calls never sees ours -- the
                # dead-recorder suite did, 2026-09-18).
                if self._on_call is not None:
                    self._on_call = None
                    log.info("Call watch off (mute_on_call=false)")
                time.sleep(CALL_POLL_SECONDS)
                continue
            try:
                hit = self._probe_call()
            except Exception:
                log.exception("Call watcher probe failed")
                hit = None
            cur = self._on_call
            if hit and cur is None:
                self._on_call = (hit[0], hit[1], time.time())
                log.info("On a call: %s holds the %s -- %s", hit[0], hit[1],
                         "speech muted" if CONFIG.get("mute_on_call", True)
                         else "mute_on_call is off, not muting")
            elif hit is None and cur is not None:
                self._on_call = None
                log.info("Call ended (%s released the %s after %d s) -- speech resumes",
                         cur[0], cur[1], int(time.time() - cur[2]))
            time.sleep(CALL_POLL_SECONDS)

    def _call_muted(self):
        return bool(CONFIG.get("mute_on_call", True)) and self._on_call is not None

    def _call_mute_reason(self):
        """None when speech may play, else the words for the refusal/hold."""
        if not self._call_muted():
            return None
        binary, what, _since = self._on_call
        return "on a call (%s holds the %s) -- speech is muted" % (binary, what)

    def call_info(self):
        cur = self._on_call
        info = {"active": cur is not None,
                "mute_on_call": bool(CONFIG.get("mute_on_call", True))}
        if cur is not None:
            info.update({"by": cur[0], "what": cur[1], "since": int(cur[2])})
        return info

    # -- Quiet hours ---------------------------------------------------------

    def _quiet_window(self):
        """(enabled, start_min, end_min) from CONFIG, tolerant of bad input."""
        return (bool(CONFIG.get("quiet_hours", False)),
                _parse_hhmm(CONFIG.get("quiet_hours_start"), QUIET_HOURS_DEFAULT_START),
                _parse_hhmm(CONFIG.get("quiet_hours_end"), QUIET_HOURS_DEFAULT_END))

    def _quiet_next_boundary(self, now):
        """The next scheduled start or end after `now` (a datetime), or None
        when the schedule is off -- the moment a manual override expires."""
        enabled, start_min, end_min = self._quiet_window()
        if not enabled or start_min == end_min:
            return None
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        cands = []
        for day in (0, 1):
            for m in (start_min, end_min):
                t = base + datetime.timedelta(days=day, minutes=m)
                if t > now:
                    cands.append(t)
        return min(cands)

    def quiet_hours_scheduled(self, now=None):
        """Is `now` inside the configured window? Ignores any override."""
        now = now or datetime.datetime.now()
        enabled, start_min, end_min = self._quiet_window()
        return enabled and _in_window(now.hour * 60 + now.minute, start_min, end_min)

    def quiet_hours_active(self, now=None):
        """The verdict POST /speak reads: a live manual override wins until
        the next scheduled boundary (or 24 h when there is no schedule);
        otherwise the schedule."""
        now = now or datetime.datetime.now()
        ov = self._quiet_override
        if ov is not None:
            forced, until = ov
            if now < until:
                return forced
            self._quiet_override = None
        return self.quiet_hours_scheduled(now)

    def toggle_quiet_hours(self, now=None):
        """The 'cast quiet hours' spell and the panel switch: force the
        opposite of the current verdict until the next boundary. Returns the
        NEW verdict."""
        now = now or datetime.datetime.now()
        new = not self.quiet_hours_active(now)
        until = self._quiet_next_boundary(now) or (now + datetime.timedelta(hours=24))
        self._quiet_override = (new, until)
        log.info("Quiet hours %s by override until %s", "ON" if new else "OFF",
                 self._fmt_until(until, now))
        return new

    def get_quiet_hours(self):
        return self.quiet_hours_active()

    @staticmethod
    def _fmt_until(t, now):
        """HH:MM, prefixed with the weekday when it is not today -- an
        override with no schedule lasts 24 h, and "until 21:17" alone reads
        as a few minutes from now."""
        if t.date() == now.date():
            return t.strftime("%H:%M")
        return t.strftime("%a %H:%M")

    def quiet_hours_info(self, now=None):
        """GET /status: the verdict and how it was reached."""
        now = now or datetime.datetime.now()
        enabled, start_min, end_min = self._quiet_window()
        active = self.quiet_hours_active(now)
        info = {"active": active, "enabled": enabled,
                "scheduled": self.quiet_hours_scheduled(now),
                "window": "%02d:%02d-%02d:%02d" % (start_min // 60, start_min % 60,
                                                  end_min // 60, end_min % 60),
                "override": self._quiet_override is not None}
        if self._quiet_override is not None:
            info["override_until"] = self._fmt_until(self._quiet_override[1], now)
        if active:
            end = self._quiet_override[1] if self._quiet_override else self._quiet_next_boundary(now)
            info["until"] = self._fmt_until(end, now) if end else None
        return info

    def _agent_seam_refusal(self):
        """The ONE admission verdict for agent seams (POST /speak, POST
        /cast): None when an agent may act, else the 503 words. Master
        switch first, then call mute, then quiet hours."""
        return (_extension_gate() or self._call_mute_reason()
                or self._quiet_hours_refusal())

    def _quiet_hours_refusal(self, now=None):
        """None when agent speech may be enqueued, else the 503 words."""
        now = now or datetime.datetime.now()
        if not self.quiet_hours_active(now):
            return None
        info = self.quiet_hours_info(now)
        until = info.get("until")
        return ("quiet hours%s -- agent speech is muted%s; use a durable channel"
                % (" (%s)" % info["window"] if info["enabled"] else " (manual)",
                   " until %s" % until if until else ""))

    def get_hands_free(self):
        conv = CONFIG.get("conversation_mode", False)
        cont = CONFIG.get("continuous_dictation", False)
        return conv and cont

    def toggle_terminal_mode(self):
        current = CONFIG.get("terminal_mode", False)
        self._save_config_flag("terminal_mode", not current)
        log.info("Terminal mode: %s", not current)
        return not current

    def get_terminal_mode(self):
        return CONFIG.get("terminal_mode", False)

    def toggle_hands_free(self):
        """Toggle hands-free mode: enables both continuous_dictation + conversation_mode together."""
        # If either is off, turn both on; if both are on, turn both off
        conv = CONFIG.get("conversation_mode", False)
        cont = CONFIG.get("continuous_dictation", False)
        if conv and cont:
            self._save_config_flag("conversation_mode", False)
            self._save_config_flag("continuous_dictation", False)
            with self._conversation_lock:
                self._conversation_history.clear()
            log.info("Hands-free mode: off")
            return False
        else:
            self._save_config_flag("conversation_mode", True)
            self._save_config_flag("continuous_dictation", True)
            log.info("Hands-free mode: on")
            return True

    def toggle_voice_quality(self):
        """Toggle between HD (DragonHD, eastus) and Fast (Neural, westus) voice modes.

        Returns the new quality string: 'fast' or 'hd'.
        """
        current = self._voice_quality
        if current == "hd":
            self._voice_quality = "fast"
            # Use STT region for faster TTS latency
            CONFIG["tts_region"] = None
            CONFIG["tts_key"] = None
            log.info("Voice quality: fast (%s, region=%s)",
                     CONFIG["fast_voice"], CONFIG["region"])
        else:
            self._voice_quality = "hd"
            # Restore HD region for DragonHD voices
            CONFIG["tts_region"] = self._original_tts_region
            CONFIG["tts_key"] = self._original_tts_key
            log.info("Voice quality: hd (%s, region=%s)",
                     CONFIG["voice"], CONFIG.get("tts_region") or CONFIG["region"])
        return self._voice_quality

    def get_voice_quality(self):
        return self._voice_quality

    def get_audio_info(self):
        """Return JSON string with detected audio device and echo cancellation info."""
        import json as _json
        _refresh_audio_detection()
        dev_type = CONFIG.get("_detected_output", "unknown")
        dev_info = CONFIG.get("_detected_output_info", {})
        ec = has_echo_cancel()
        return _json.dumps({
            "device_type": dev_type,
            "echo_cancel": ec,
            "half_duplex": CONFIG.get("half_duplex", False),
            "description": dev_info.get("description", ""),
        })

    def set_stt_mode(self, mode):
        """Set the STT mode. Valid: auto, streaming, whisper, vad, fixed."""
        valid = ("auto", "streaming", "whisper", "vad", "fixed")
        if mode not in valid:
            log.warning("Invalid STT mode: %s (valid: %s)", mode, ", ".join(valid))
            return False
        self._stt_mode = mode
        log.info("STT mode set to: %s", mode)
        return True

    def get_stt_mode(self):
        return self._stt_mode

    def get_stt_modes(self):
        """Return comma-separated list of available STT modes."""
        modes = ["auto"]
        if HAS_WS and HAS_VAD:
            modes.append("streaming")
        if HAS_WHISPER:
            modes.append("whisper")
        if HAS_VAD:
            modes.append("vad")
        modes.append("fixed")
        return ",".join(modes)

    # -- Conversation mode (voice -> LLM -> TTS) --------------------------

    _TYPE_TAG_RE = re.compile(r'<type>(.*?)</type>', re.DOTALL)

    _INTENT_PATTERNS = {
        'time_query': re.compile(
            r'\b(what time|what\'s the time|current time|what day'
            r'|what is today|what date|when is it|today\'s date)\b', re.I),
        'clipboard': re.compile(
            r'\b(clipboard|paste|pasted|copied|what I copied)\b', re.I),
        'app_context': re.compile(
            r'\b(this window|this app|what app|what window|focused'
            r'|current app|screen|what am I (using|running|in))\b', re.I),
    }

    _BASE_SYSTEM_PROMPT = (
        "You are a voice assistant. Be terse \u2014 short sentences, no filler, no preamble. "
        "Answer directly.\n"
        "When asked to type, write, or draft text, wrap it in <type>...</type> tags. "
        "Everything else is spoken aloud.\n"
        "Only use <type> tags when the user explicitly asks you to type or write something."
    )

    # Parses gdbus Eval output like "(true, 'some-app')" → 'some-app'
    _GDBUS_EVAL_RE = re.compile(r"\(true,\s*'([^']*)'\)")

    def _detect_intents(self, text):
        """Return list of intent keys matched by keyword patterns."""
        return [k for k, pat in self._INTENT_PATTERNS.items() if pat.search(text)]

    def _get_focused_app(self):
        """Focused window WM_CLASS (+ title) via the extension's
        org.gnome.Speaks.Desktop interface. GNOME locked down Shell.Eval
        (gnome-speaks#7), so the extension answers from inside the Shell.
        Returns None when the extension isn't loaded — headless still works."""
        try:
            result = subprocess.run(
                ["gdbus", "call", "--session",
                 "--dest", "org.gnome.Speaks.Desktop",
                 "--object-path", "/org/gnome/Speaks/Desktop",
                 "--method", "org.gnome.Speaks.Desktop.GetFocusedApp"],
                capture_output=True, text=True, timeout=2,
            )
            if result.returncode == 0:
                parts = re.findall(r"'((?:[^'\\]|\\.)*)'", result.stdout)
                wm_class = parts[0] if parts else ""
                title = parts[1] if len(parts) > 1 else ""
                if wm_class and title:
                    return f"{wm_class} — {title}"
                return wm_class or None
        except Exception as exc:
            log.debug("Failed to get focused app: %s", exc)
        return None

    def _get_clipboard_text(self):
        """Get clipboard text (Wayland first, X11 fallback), truncated to 200 chars."""
        # Its own timeout (1 s, not 5), its own success test (an exit-0 but
        # EMPTY read means "try the next tool" here), its own sentinel (None,
        # not ""), and its own trimming. Only the loop is shared.
        for result in _run_first_available(_CLIPBOARD_CMDS, 1, "Clipboard"):
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()[:200]
        return None

    def _build_context(self, user_text):
        """Build system prompt with dynamic context. Returns (system_prompt, history)."""
        from datetime import datetime
        from concurrent.futures import ThreadPoolExecutor, as_completed

        custom = CONFIG.get("llm_system_prompt", "")
        parts = [custom] if custom else [self._BASE_SYSTEM_PROMPT]

        # Terminal mode: inject command-generation context
        if CONFIG.get("terminal_mode", False):
            parts.append(
                "TERMINAL MODE IS ON. The user is working in a terminal. "
                "When they describe something to run, wrap the exact command in <type>...</type> tags. "
                "Keep explanations extremely brief — prefer just the command. "
                "Use lowercase, no markdown, no code fences. "
                "If they ask a general question, answer normally (spoken aloud)."
            )

        # Intent-based dynamic context injection
        intents = self._detect_intents(user_text)

        if 'time_query' in intents:
            parts.append(f"Current time: {datetime.now().strftime('%I:%M %p, %A %B %d, %Y')}")

        # Run subprocess-based context fetches in parallel
        futures = {}
        need_app = 'app_context' in intents
        need_clip = 'clipboard' in intents
        if need_app or need_clip:
            with ThreadPoolExecutor(max_workers=2) as pool:
                if need_app:
                    futures['app'] = pool.submit(self._get_focused_app)
                if need_clip:
                    futures['clip'] = pool.submit(self._get_clipboard_text)
            if 'app' in futures:
                app = futures['app'].result()
                if app:
                    parts.append(f"Focused application: {app}")
            if 'clip' in futures:
                clip = futures['clip'].result()
                if clip:
                    parts.append(f"Clipboard content: {clip}")

        system_prompt = "\n".join(parts)

        # Trim history to last 20 exchanges (40 messages)
        with self._conversation_lock:
            history = list(self._conversation_history[-40:])
        return system_prompt, history

    def _restart_listening_cb(self, still_wanted, retries=None):
        """A one-shot GLib source callback that restarts listening.

        Collapses `lambda: (self.start_listening(quick=True), False)[-1] if
        <guard> else False`, which appeared four times. The tuple-index trick
        exists only to force the False that makes a GLib source fire once, and
        it is easy to get subtly wrong -- that is what is worth having in one
        place.

        What deliberately STAYS at each call site:
          * the guard, because all four differ (loop only; loop AND
            conversation; stop-event only), and
          * the scheduler, because `idle_add` and `timeout_add(2000)` are a
            timing decision, not boilerplate.

        `still_wanted` is re-checked HERE, when the source fires, not when it
        was scheduled: between the two the user can stop or toggle the loop
        off, and the restart must not happen then. That re-check is why the
        guard is passed as a callable.

        Losing the idle gap (#173): between the STT worker's _set_state("idle")
        and this source firing, the speech-queue dispatcher may claim
        idle -> speaking for an agent item (atomic since #167/#168), and
        start_listening() then answers "error: busy (speaking)". That answer
        used to be dropped on the floor -- the loop ended, no toast, no retry,
        Loop pill still on. The silence branch never had the gap because it
        calls _drain_speech_gap() first (#171); here the mic is already
        closed, so the parity move is to WAIT for the same gap and try again,
        bounded (LOOP_RESTART_RETRIES x LOOP_RESTART_WAIT_SECONDS), then stop
        the run with one toast through the #117 reporting seam. Only
        "speaking" re-arms: "listening"/"processing" means another session
        already owns the mic and the loop is not dead.
        """
        if retries is None:
            retries = LOOP_RESTART_RETRIES

        def _cb():
            if not still_wanted():
                return False
            rc = self.start_listening(quick=True)
            if rc == "error: busy (speaking)":
                self._rearm_loop_restart(still_wanted, retries)
            elif rc != "ok":
                log.info("Loop restart refused: %s", rc)
            return False
        return _cb

    def _rearm_loop_restart(self, still_wanted, retries):
        """The restart lost the idle gap to the speech queue (#173): wait off
        the main loop for the queue to go quiet, then schedule the restart
        again with one fewer retry. Out of retries -> ONE toast, idle, the
        loop flag untouched. The wait bails on stop, and `still_wanted` is
        re-checked when the rescheduled source fires, so a stop() during the
        wait ends the run exactly as it would have anywhere else."""
        if retries <= 0:
            waited = LOOP_RESTART_RETRIES * LOOP_RESTART_WAIT_SECONDS
            log.warning("Loop stopped: the speech queue held the microphone closed "
                        "through %d restart attempts (%.0f s)",
                        LOOP_RESTART_RETRIES, waited)
            self._report_loop_stopped(
                f"Continuous dictation paused: queued speech kept the microphone "
                f"closed for {waited:.0f} s")
            return
        log.info("Loop restart lost the idle gap to the speech queue; re-arming "
                 "(%d retr%s left)", retries, "y" if retries == 1 else "ies")

        def _wait_then_retry():
            self._wait_speech_gap(LOOP_RESTART_WAIT_SECONDS)
            GLib.idle_add(self._restart_listening_cb(still_wanted, retries - 1))
        threading.Thread(target=_wait_then_retry, daemon=True,
                         name="loop-restart-rearm").start()

    def _maybe_loop_restart(self):
        """Restart listening in AI+Loop mode. Called from worker thread."""
        if (CONFIG.get("continuous_dictation", False)
                and CONFIG.get("conversation_mode", False)
                and not self._stop_event.is_set()):
            log.info("AI+Loop: quick-restart listening")
            _schedule_warmup()
            # Direct call from worker thread — skip config reload and
            # audio detection since nothing changed within the loop.
            # Use GLib.idle_add because start_listening touches state
            # that must be set from the main thread context.
            GLib.idle_add(self._restart_listening_cb(
                lambda: not self._stop_event.is_set()))
        else:
            _schedule_warmup()

    def _parse_type_tags(self, reply):
        """Extract <type>...</type> content and remaining spoken text.

        Returns (type_text, speak_text). type_text is the concatenated
        content of all <type> tags (to be typed at cursor). speak_text
        is everything else (to be spoken aloud).
        """
        type_parts = self._TYPE_TAG_RE.findall(reply)
        type_text = "\n".join(type_parts) if type_parts else ""
        speak_text = self._TYPE_TAG_RE.sub("", reply).strip()
        # Clean up leftover whitespace from tag removal
        speak_text = re.sub(r'\s{2,}', ' ', speak_text)
        return type_text, speak_text

    # -- Sentence splitting for streaming TTS ------------------------------

    _SENTENCE_BOUNDARY_RE = re.compile(
        r'(?<=[.!?])'   # lookbehind for sentence-ending punctuation
        r'(?:\s+|$)'    # followed by whitespace or end-of-string
    )
    # The buffer ENDS on a boundary: punctuation then whitespace. Split above
    # consumes that whitespace, so it must be recognised before splitting or
    # the last part comes back looking like an unfinished sentence (#154).
    _SENTENCE_TAIL_RE = re.compile(r'[.!?]\s+$')

    def _split_sentences(self, buffer):
        """Split buffer into (complete_sentences_list, remaining_buffer).

        A sentence is complete when it ends with . ! or ? followed by
        whitespace. The last part is the leftover ONLY when the buffer does
        not end on such a boundary; the split consumes the boundary
        whitespace, so a leftover taken from a buffer ending in ". " came
        back as "Beta two follows." and the next token fused onto it
        ("follows.Gamma" -- spoken and subtitled as one sentence, #154).
        Whitespace is never part of a returned sentence, and the boundary
        it marked is never carried into the leftover: the caller strips and
        joins, so the spoken text is the reply with single spaces between
        sentences. Returns (list_of_sentences, leftover_buffer).
        """
        parts = self._SENTENCE_BOUNDARY_RE.split(buffer)
        # Filter out empty strings from split
        parts = [p for p in parts if p.strip()]
        if not parts:
            return [], buffer
        if self._SENTENCE_TAIL_RE.search(buffer):
            # Every part is complete -- including the last one, whose
            # boundary whitespace the split just ate. Nothing to hold back.
            return parts, ""
        if len(parts) <= 1:
            return [], buffer  # no complete sentence yet
        # All but the last part are complete sentences
        complete = parts[:-1]
        remaining = parts[-1]
        return complete, remaining

    # -- Streaming LLM response with incremental TTS ----------------------

    def _stream_conversation_worker(self, user_text, inj=None):
        """Stream LLM response and start TTS on each complete sentence.

        Uses the unified llm_stream library for all providers (including bedrock).

        `inj` is the caller's PINNED backend when there is one. The streaming
        cycle calls this synchronously from inside its pinned scope (the line
        above the call is `inj.send_backspaces(...)`), so the `<type>` paste
        below belongs to that utterance and must use that utterance's backend
        -- the same rule that put the pin into _LiveTyper (#46/#61). Callers
        with no pin (the batch/offline `_deliver_stt_result`) pass nothing and
        get the current backend, which is correct for them.
        """
        # AI replies are user-initiated speech: hold the agent speech queue
        # for the whole turn (LLM streaming + sentence TTS).
        self._hold_user_speech()
        # Issued at the first spoken sentence, exactly where the old code
        # cleared the wire — before that point a stop is carried by
        # _stop_event and the LLM stream, not by the TTS wire.
        cancel_token = None
        speaker = None          # the speaker thread, while it is running
        speech_q = None
        try:
            provider = CONFIG.get("llm_provider", "anthropic")
            model = CONFIG.get("llm_model", "claude-opus-4.6")
            api_key = CONFIG.get("llm_api_key", "")
            # Claude is never called through a marketplace (Bedrock, Vertex,
            # Foundry bill it as Marketplace). Checked HERE, at the call,
            # because a live prefs edit reaches CONFIG through
            # _reload_config_flags() without speech-to-cli's load_config().
            provider, model, api_key, refused = _llm_policy(provider, model, api_key)
            if refused:
                log.warning("LLM: Claude on a marketplace provider refused; using local %s", model)

            system_prompt, history = self._build_context(user_text)

            # Build messages and config for stream_chat
            messages = list(history) + [{"role": "user", "content": user_text}]
            cfg = {"api_key": api_key}
            cfg.update(self._load_cca_config())
            if refused:   # after every merge: a refused call carries no provider key at all (xreview)
                for k in ("api_key", "llm_api_key"):
                    cfg.pop(k, None)
            if provider == "local":
                # llm_thinking (config + "cast deep thought") decides whether
                # a reasoning model may think before answering — off = fast
                # voice replies, on = slower but deeper. Overrides only the
                # enable_thinking key; other local_extra_body fields survive.
                extra = dict(cfg.get("local_extra_body") or {})
                ctk = dict(extra.get("chat_template_kwargs") or {})
                ctk["enable_thinking"] = bool(CONFIG.get("llm_thinking", False))
                extra["chat_template_kwargs"] = ctk
                cfg["local_extra_body"] = extra

            try:
                token_iter = stream_chat(
                    provider=provider,
                    model=model,
                    messages=messages,
                    system_prompt=system_prompt,
                    config=cfg,
                )
            except LLMStreamError as exc:
                GLib.idle_add(self._emit_error, str(exc))
                self._set_state("idle")
                return

            # --- Consume token stream, buffer sentences, speak incrementally ---
            #
            # #134: two threads, one sentence ahead. This (producer) thread
            # reads LLM tokens, splits sentences and PREPARES each one -- the
            # synthesis is opened now, while the previous sentence is still
            # playing on the speaker thread -- then hands it over and waits
            # until the speaker TAKES it. That rendezvous is the bound: at any
            # moment at most one sentence is playing and one is prepared and
            # waiting, so one connection is held and one synthesis is in
            # flight. Everything that is keyed to PLAYBACK (the claim/begin()
            # refusal, the "speaking" state, the partial transcription, the
            # subtitle run) moves to the speaker; only synthesis moves earlier.

            full_reply = []     # all tokens for conversation history
            buffer = ""         # accumulates tokens until sentence boundary
            in_type_tag = False # True while inside <type>...</type>
            type_carry = ""
            first_sentence = True
            spoke_anything = False
            aborted = False     # begin() refused: a stop beat the first note
            # Set by the speaker once nothing more may be played: the token
            # was cancelled, begin() refused, or a stop landed. The producer
            # stops PREPARING at that point (no synthesis started after a
            # stop), and the speaker closes -- never plays -- whatever was
            # already prepared.
            playback_over = False

            def _claim_playback():
                """Issue this reply's token and take the wire.

                False means begin() refused because a stop landed between the
                claim and the first note. Every other path in the service
                treats that as "never even start" (_speak_worker returns
                "interrupted" without playing, _streaming_stt_cycle returns
                before opening the mic); this one used to ignore the answer and
                speak anyway, so a reply the user had already stopped was
                spoken in full (#79).

                Runs on the SPEAKER thread, at the first sentence's playback --
                a prepared-ahead synthesis is not a note, so it claims nothing.
                """
                nonlocal cancel_token, first_sentence
                # One object claims playback AND carries the verdict.
                cancel_token = self._cancels.issue("ai-reply")
                self._speak_token = cancel_token
                if not self._cancels.begin(cancel_token):
                    log.info("AI reply cancelled before its first note — "
                             "nothing spoken")
                    return False
                # Only now: announcing "speaking" for a reply that will never
                # be spoken puts the badge in the same disagreement the token
                # exists to prevent. The queue hold does not depend on this —
                # _hold_user_speech() has held since the turn began.
                self._set_state("speaking")
                # On headphones, prewarm recorder during TTS
                if not CONFIG.get("half_duplex", False):
                    _schedule_warmup()
                first_sentence = False
                return True

            # Single subtitle thread for the entire conversation (Fix 7).
            # cancel_token (issued at the first spoken sentence) rides the
            # queue with every sentence, so a subtitle run judges by this
            # reply's verdict and not the shared wire (issue #42). It is None
            # until then, which _run_subtitle_progress reads as "not
            # cancelled" — the same answer the wire gave before it is issued.
            subtitle_q = queue.Queue()
            subtitle_thread = threading.Thread(
                target=self._subtitle_queue_worker,
                args=(subtitle_q,), daemon=True)
            subtitle_thread.start()

            def _speak_prepared(item):
                """Play one prepared sentence, in order, on the speaker thread.

                The verdict is read HERE, at playback, off the token (and the
                stop event before a token exists -- the same carrier the old
                code used between sentences): a sentence prepared before the
                stop and dequeued after it is closed, not played. That is the
                cancel case of #134 -- an abandoned reply must not leave a
                prefetched synthesis playing.
                """
                nonlocal spoke_anything, aborted, playback_over
                if (playback_over or self._stop_event.is_set()
                        or (cancel_token is not None and cancel_token.cancelled)):
                    playback_over = True
                    item.close()
                    return
                if first_sentence and not _claim_playback():
                    aborted = True
                    playback_over = True
                    item.close()
                    return
                spoke_anything = True
                log.info("Streaming TTS sentence%s: %s",
                         " (prefetched)" if item.prefetched else "",
                         item.text[:80])
                GLib.idle_add(self._emit_partial_transcription, item.text)
                _sf = 22.0 if self._voice_quality == "fast" else 15.0
                _sd = max(1.0, len(item.text) / _sf)
                _ss = threading.Event()
                subtitle_q.put((item.text, _sd, _ss, cancel_token))
                try:
                    if self._call_muted():
                        # The other end of the call would hear the reply.
                        _log("on a call: reply sentence not played")
                        item.close()
                    else:
                        item.play(audio_level_cb=self._tts_level_cb)
                finally:
                    _ss.set()
                if self._stop_event.is_set() or cancel_token.cancelled:
                    playback_over = True

            def _speaker():
                nonlocal playback_over
                while True:
                    item = speech_q.get()
                    if item is None:
                        break
                    # Hand the one-ahead slot back BEFORE playing: the producer
                    # may now open the next sentence's synthesis, which is the
                    # whole point -- it overlaps this one's playback.
                    item.taken.set()
                    try:
                        _speak_prepared(item)
                    except Exception as exc:
                        log.exception("AI reply sentence failed: %s", exc)
                        GLib.idle_add(self._emit_error, f"TTS failed: {exc}")
                        playback_over = True
                        item.close()

            speech_q = queue.Queue()
            speaker = threading.Thread(target=_speaker, daemon=True,
                                       name="ai-reply-speaker")
            speaker.start()

            def _enqueue_sentence(text):
                """Prepare one sentence NOW and hand it to the speaker.

                Blocks until the speaker takes it -- i.e. until the previous
                sentence has finished playing -- so exactly one sentence is
                ever prepared ahead. Returns False once nothing more should be
                prepared (stop landed, begin() refused, speaker gone).
                """
                if playback_over or self._stop_event.is_set():
                    return False
                text = re.sub(r'</?type>', '', text).strip()
                if not text:
                    return not playback_over
                item = _PreparedSentence(text, dict(
                    quality=self._voice_quality,
                    speed=CONFIG.get("speed", 1.0),
                    pitch=CONFIG.get("pitch", "default"),
                    volume=CONFIG.get("volume", "default")))
                speech_q.put(item)
                while not item.taken.wait(0.2):
                    if not speaker.is_alive():
                        item.close()
                        return False
                return not playback_over

            for token in token_iter:
                if self._stop_event.is_set():
                    log.info("Streaming aborted — stop event set")
                    break
                full_reply.append(token)

                # Track <type> tag state so we don't speak tagged content; a tag split
                # across tokens rides in `type_carry`, never in the speech buffer.
                spoken_part, in_type_tag, type_carry = _route_type_tokens(
                    token, in_type_tag, type_carry)
                buffer += spoken_part

                # Check for complete sentences in the buffer
                sentences, buffer = self._split_sentences(buffer)
                for sentence in sentences:
                    sentence = sentence.strip()
                    if not sentence:
                        continue
                    if not _enqueue_sentence(sentence):
                        break

                if playback_over:
                    break

            # Speak any remaining buffered text after stream ends. The claim
            # for a remainder-only reply happens in the speaker, exactly as
            # for a first sentence (#79's second site, repro k).
            remainder = buffer.strip()
            if (remainder and not aborted and not playback_over
                    and not self._stop_event.is_set()):
                log.info("Streaming TTS remainder: %s", remainder[:80])
                _enqueue_sentence(remainder)
            # A reply wrapped in <type> without being asked to type (coder models do
            # this to whole answers) is an answer, not a paste: speak it.
            _typed_wanted = bool(CONFIG.get("terminal_mode", False)) or bool(
                re.search(r'\b(type|write|draft|paste|dictate)\b', user_text or "", re.I))
            _early_type, _ = self._parse_type_tags("".join(full_reply))
            if (_early_type and not _typed_wanted and not aborted and not playback_over
                    and not self._stop_event.is_set()):
                log.info("<type> block not requested: speaking it (%d chars)", len(_early_type))
                for _sent in self._split_sentences(_early_type + " ")[0] or [_early_type]:
                    if not _enqueue_sentence(_sent.strip()):
                        break

            # Let the speaker finish the sentence it holds, then stop it. The
            # old code blocked in tts() on this very thread for the same span.
            speech_q.put(None)
            speaker.join()
            speaker = None

            # Stop subtitle queue worker and wait for it to finish
            subtitle_q.put(None)
            subtitle_thread.join(timeout=2.0)

            # --- Post-stream: history, type tags, state transitions ---

            reply = "".join(full_reply)
            if reply:
                # Whole reply as one chronicle entry — the sentence-level TTS
                # calls above would fragment it into respeak-useless shards.
                _chronicle_append("spoken", reply, source="assistant")
                with self._conversation_lock:
                    self._conversation_history.append({"role": "user", "content": user_text})
                    self._conversation_history.append({"role": "assistant", "content": reply})
                    if len(self._conversation_history) > 100:
                        self._conversation_history = self._conversation_history[-100:]

                # Handle <type> tags from accumulated reply (terminal mode)
                type_text, _speak_text = self._parse_type_tags(reply)
                if type_text and not _typed_wanted:
                    type_text = ""  # spoken above instead
                if type_text and not (cancel_token is not None
                                      and cancel_token.cancelled):
                    log.info("Typing %d chars at cursor (from streamed reply)", len(type_text))
                    # The utterance's backend, not whatever is current: a
                    # "cast typing engine" mid-reply rebuilds the process-wide
                    # injector, and this paste belongs to the cycle that is
                    # still holding the old one.
                    (inj or get_injector()).paste(type_text)
                elif type_text:
                    log.info("AI reply cancelled — %d chars NOT typed",
                             len(type_text))

            # Half-duplex drain
            if spoke_anything and CONFIG.get("half_duplex", False):
                time.sleep(0.5)

            self._set_state("idle")
            self._maybe_loop_restart()

        except Exception as exc:
            log.exception("Streaming conversation failed: %s", exc)
            GLib.idle_add(self._emit_error, f"LLM error: {exc}")
            self._set_state("idle")
            # Still try to restart the loop after a brief delay so a transient
            # error (network blip, rate limit) doesn't kill the conversation.
            if (CONFIG.get("continuous_dictation", False)
                    and CONFIG.get("conversation_mode", False)
                    and not self._stop_event.is_set()):
                log.info("AI+Loop: retry after error (2s delay)")
                GLib.timeout_add(2000, self._restart_listening_cb(
                    lambda: not self._stop_event.is_set()))
        finally:
            if speaker is not None and speech_q is not None:
                # An exception above left the speaker running: let it finish
                # (or refuse) what it holds, then retire the token it carries.
                speech_q.put(None)
                speaker.join()
            self._cancels.retire(cancel_token)
            self._release_user_speech()

    # -- Conversation worker ------------------------------------------------

    def _conversation_worker(self, user_text, inj=None):
        """Send transcribed text to an LLM and speak the response.

        All providers (including bedrock) now stream via llm_stream.

        `inj`: see _stream_conversation_worker. Optional and TRAILING on
        purpose -- five repros across two suites call this as
        `Thread(target=svc._conversation_worker, args=(text,))`, and a
        required or leading parameter would break every one of them.
        """
        if not stream_chat:
            GLib.idle_add(self._emit_error, "LLM streaming library not available (llm_stream not found)")
            self._set_state("idle")
            return
        return self._stream_conversation_worker(user_text, inj)

    def _load_cca_config(self):
        """Load cloud-chat-assistant config."""
        path = os.path.expanduser("~/.config/cloud-chat-assistant/config.json")
        try:
            with open(path) as f:
                import json as _json
                return _json.load(f)
        except Exception as exc:
            log.debug("CCA config load failed: %s", exc)
            return {}

    # -- Stop --------------------------------------------------------------

    def stop(self, drain_queue=True):
        """Stop any current operation and return to idle.

        drain_queue: also flush pending HTTP speech-queue items (panic stop —
        D-Bus Stop and POST /stop). User preemption passes False so the agent
        backlog survives and resumes afterwards.
        """
        log.info("Stop requested (current state: %s)", self.current_state)
        if drain_queue:
            self._drain_tts_queue()

        # Signal our stop event for the STT sender loop
        self._stop_event.set()

        # Record the verdict on every live operation, then kill active procs
        # and raise the wire. Verdicts first, and before the joins below: a
        # worker that outlives its 3s join can still tell that it was stopped,
        # which is the difference between "the transcript is discarded" and
        # "the transcript is typed after the user asked for silence".
        cancelled = self._cancels.cancel_all()
        if cancelled:
            log.info("Stop: cancelled %s",
                     ", ".join(repr(t) for t in cancelled))

        # Wait for threads to finish with short timeouts
        # Skip joining the current thread (e.g. conversation mode calls speak() from STT thread)
        #
        # A reference is dropped only once its worker is really gone. A join
        # that timed out (stt_fixed is mid-POST to Azure for up to 30s and
        # never sees the stop) leaves a zombie that still owns the recorder
        # and the shared WebSocket; forgetting it would let the next hotkey
        # spawn a second worker beside it (#40). Keeping the reference makes
        # start_listening() refuse until the zombie exits, and lets a later
        # stop() join it again.
        me = threading.current_thread()

        with self._stt_lock:
            stt_t = self._stt_thread
        if stt_t is not None and stt_t is not me:
            stt_t.join(timeout=3)
            if stt_t.is_alive():
                log.warning("STT thread did not finish in 3s")
        with self._stt_lock:
            if self._stt_thread is stt_t and stt_t is not None and not stt_t.is_alive():
                self._stt_thread = None

        with self._speak_lock:
            speak_t = self._speak_thread
        if speak_t is not None and speak_t is not me:
            speak_t.join(timeout=3)
            if speak_t.is_alive():
                log.warning("Speak thread did not finish in 3s")
        with self._speak_lock:
            if self._speak_thread is speak_t and speak_t is not None and not speak_t.is_alive():
                self._speak_thread = None

        with self._talk_lock:
            talk_t = self._talk_thread
        if talk_t is not None and talk_t is not me:
            talk_t.join(timeout=3)
            if talk_t.is_alive():
                log.warning("Talk thread did not finish in 3s")
        with self._talk_lock:
            if self._talk_thread is talk_t and talk_t is not None and not talk_t.is_alive():
                self._talk_thread = None

        self._set_state("idle")
        return True

    # -- Cleanup -----------------------------------------------------------

    def shutdown(self):
        """Clean up resources on exit. Idempotent.

        main() calls this from the signal handler AND from loop.run()'s
        `finally`, so every stop ran it twice (measured: 36 "Shutting down"
        for 18 stops, #177). Twice meant recover() twice -- two IBus probes
        (each one libibus warning) and two ydotoold resets per stop.
        """
        if self._shutdown_done:
            return
        self._shutdown_done = True
        log.info("Shutting down")
        self._shutting_down = True
        self.stop()
        get_injector().recover()
        _discard_prewarmed_rec()
        _invalidate_stt_ws()


# ---------------------------------------------------------------------------
# HTTP REST API for browser-based TTS control
# ---------------------------------------------------------------------------

# Request admission (#186, phase 1). Binding to loopback keeps other machines
# out, but a web page in a browser on this desktop is a loopback client too.
# Agents and curl send no Origin header and a loopback Host, so they pass
# untouched; a browser always sends Origin, and only origins listed here get
# an answer (and CORS headers). Empty by default.
#   GS_HTTP_ALLOWED_ORIGINS="https://app.example, http://localhost:3000"
# Two spellings are never accepted as entries, whatever their case, spacing
# or trailing slash: "null" (the Origin of sandboxed iframes and file:// pages)
# and "*" (this is an exact-match list, not a pattern). A bad entry is DROPPED
# with a warning, never fatal: the rest of the list still applies.
_REFUSED_ORIGIN_ENTRIES = frozenset({"null", "*"})


def _parse_origin_allowlist(raw):
    allowed = set()
    for entry in re.split(r"[,\s]+", raw or ""):
        norm = entry.strip().rstrip("/").lower()
        if not norm:
            continue
        if norm in _REFUSED_ORIGIN_ENTRIES:
            log.warning("GS_HTTP_ALLOWED_ORIGINS: ignoring %r -- not an "
                        "allowable origin", entry)
            continue
        allowed.add(norm)
    return frozenset(allowed)


HTTP_ALLOWED_ORIGINS = _parse_origin_allowlist(
    os.environ.get("GS_HTTP_ALLOWED_ORIGINS", ""))
# Host names a loopback client can legitimately put in the Host header. A
# request naming any other host (with or without the port) is refused.
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")

# ---------------------------------------------------------------------------
# Per-install token (#186 phase 2). Phase 1 keeps web pages out; the token
# keeps out what phase 1 cannot see: OTHER LOCAL ACCOUNTS and processes that
# send no Origin. The service writes a random token to
# $XDG_CONFIG_HOME/gnome-speaks/token (0600, dir 0700) on first run; a
# same-user caller reads it, so no secret is ever distributed. It is accepted
# as `Authorization: Bearer <token>` or `X-Speaks-Token: <token>` on every
# endpoint except GET /health (and CORS preflights, which browsers send
# without credentials and which have no side effect).
#
# Beside it, curl.conf (0600) holds the same token as a curl config line, so a
# shell caller can authenticate with `curl -K ~/.config/gnome-speaks/curl.conf`
# and the token never appears in argv (/proc/<pid>/cmdline is world-readable).
#
# GNOME_SPEAKS_REQUIRE_TOKEN is the migration flag. Default OFF (grace): a
# request with NO token is still admitted (and counted under GET /status
# `auth.tokenless`) so existing agents keep working; a WRONG or malformed
# token is refused either way. Set it to 1 once `tokenless` stops growing.
# With it on and no usable token file, every gated endpoint answers 401 --
# it fails closed.
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,256}")
_TOKEN_BYTES = 32          # secrets.token_urlsafe(32) -> 43 characters
_TOKEN_EXEMPT = frozenset({("GET", "/health")})


def _env_truthy(name, default=False):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


HTTP_REQUIRE_TOKEN = _env_truthy("GNOME_SPEAKS_REQUIRE_TOKEN", False)
HTTP_TOKEN = None   # set by main() through _load_or_create_token()


def _token_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "gnome-speaks")


def _token_path():
    return os.path.join(_token_dir(), "token")


def _curl_conf_path():
    return os.path.join(_token_dir(), "curl.conf")


def _read_private_file(path):
    """Read a small secret file that must be OURS: a regular file owned by
    this uid, opened O_NOFOLLOW (a symlink raises ELOOP, never read through).

    Returns (bytes, exposed). `exposed` is True when the file carried any
    group/other permission bit: whatever it holds may already have been
    copied, so a caller ROTATES such a secret rather than just chmod'ing it.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError("%s is not a regular file owned by this user" % path)
        return os.read(fd, 4096), bool(stat.S_IMODE(st.st_mode) & 0o077)
    finally:
        os.close(fd)


def _write_all(fd, data):
    """os.write() may write less than asked; a short token must never be
    published (a 32+ character prefix would still pass validation)."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write")
        view = view[n:]


def _write_private_file(path, data, exclusive=False):
    """Write `data` to `path` as a 0600 file, atomically.

    The bytes go to a fresh O_EXCL temp file first and are fsynced, so no
    reader ever sees a partial token. exclusive=True publishes with link(),
    which fails if `path` exists (two first-runs racing: the loser adopts the
    winner's token); otherwise os.replace() overwrites.
    """
    d = os.path.dirname(path)
    tmp = os.path.join(d, ".%s.%d.%s.tmp" % (os.path.basename(path), os.getpid(),
                                             secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                 | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
            tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    _fsync_dir(d)


def _prepare_token_dir():
    """Create $XDG_CONFIG_HOME/gnome-speaks 0700, or tighten it. It must be a
    directory owned by this uid (a symlinked dir is the user's own layout and
    is judged on its target, like the output dir's parent)."""
    d = _token_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.stat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError("%s is not a directory owned by this user" % d)
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(d, 0o700)


def _sync_curl_conf(token):
    """Keep curl.conf (0600) holding exactly this token. A convenience for
    shell callers: a failure is a warning, never a reason to drop the token.
    A curl.conf that is not ours (symlink, foreign owner) is replaced by
    rename, which never writes through the link."""
    want = ('header = "X-Speaks-Token: %s"\n' % token).encode()
    try:
        try:
            have, exposed = _read_private_file(_curl_conf_path())
            if exposed:
                have = None   # rewrite it 0600 (the token itself was rotated)
        except OSError:
            have = None   # missing, a symlink (ELOOP) or foreign: replace it
        if have != want:
            _write_private_file(_curl_conf_path(), want)
    except OSError as exc:
        log.warning("HTTP token: could not write %s: %s", _curl_conf_path(), exc)


def _load_or_create_token():
    """Return this install's token, creating it on first run; None if unusable.

    A token file that is not a valid token (empty, truncated, hand-edited)
    or that was readable by group/other (it may already have been copied) is
    ROTATED: unlinked and re-created exclusively, so two services racing the
    same repair converge on one token. A token file that is a symlink or
    owned by someone else is NOT replaced and NOT read: that is somebody
    else's layout, and the HTTP API then has no token (it fails closed when
    GNOME_SPEAKS_REQUIRE_TOKEN is on). Never logs the token.
    """
    path = _token_path()
    try:
        _prepare_token_dir()
        token = None
        try:
            raw, exposed = _read_private_file(path)
            cand = raw.decode("ascii", "replace").strip()
            if _TOKEN_RE.fullmatch(cand) and not exposed:
                token = cand
            else:
                log.warning("HTTP token file %s is %s -- rotating it", path,
                            "readable by other users" if exposed else "not a valid token")
                os.unlink(path)
                raise FileNotFoundError(path)
        except FileNotFoundError:
            try:
                _write_private_file(path, (secrets.token_urlsafe(_TOKEN_BYTES) + "\n").encode(),
                                    exclusive=True)
                log.info("HTTP token created at %s (0600)", path)
            except FileExistsError:
                pass   # a concurrent run won: adopt its token below
        if token is None:
            raw, exposed = _read_private_file(path)
            if exposed:
                raise PermissionError("token file is readable by other users")
            cand = raw.decode("ascii", "replace").strip()
            if not _TOKEN_RE.fullmatch(cand):
                raise ValueError("token file still invalid after rewrite")
            token = cand
        _sync_curl_conf(token)
        return token
    except (OSError, ValueError) as exc:
        log.error("HTTP token unavailable (%s): %s -- %s", path, exc,
                  "every gated endpoint will answer 401" if HTTP_REQUIRE_TOKEN
                  else "tokenless callers are still admitted (grace)")
        return None


def _output_dir():
    """The ONE directory `POST /speak {output_file}` may write into."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "gnome-speaks", "out")


def _prepare_output_dir():
    """Create or tighten _output_dir(); returns (realpath, None) or (None, words).

    makedirs(mode=0o700) only applies to a directory it CREATES, so an out/
    that already exists is checked on every use: it must be a real directory
    (lstat -- never followed) owned by this uid, and it is tightened to 0700
    through an O_NOFOLLOW descriptor, so the chmod can never follow a link
    swapped in after the check. A symlinked or foreign-owned out/ is refused.
    A symlinked PARENT (e.g. $XDG_CACHE_HOME itself a link) is allowed: it
    is the user's own layout, and confinement is judged on the resolved path.
    """
    d = _output_dir()
    os.makedirs(os.path.dirname(d), exist_ok=True)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        log.warning("output_file refused: %s is not a real directory", d)
        return None, "output directory is a symlink or not a directory"
    if st.st_uid != os.getuid():
        log.warning("output_file refused: %s is owned by uid %d", d, st.st_uid)
        return None, "output directory is owned by another user"
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fst = os.fstat(fd)
        if fst.st_uid != os.getuid():
            return None, "output directory is owned by another user"
        if stat.S_IMODE(fst.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return os.path.realpath(d), None


def _confine_output_file(requested):
    """Resolve a caller's output_file inside _output_dir().

    Returns (path, None, None) or (None, status, words). Relative names land
    in the directory; an absolute path is accepted only when it already lies
    in it. realpath() resolves `..` and every symlink on the way, so a name
    that escapes by either route is refused (400) before anything is
    written. An unusable directory (see _prepare_output_dir) is a 503.
    """
    if not isinstance(requested, str) or not requested.strip() or "\0" in requested:
        return None, 400, "'output_file' must be a non-empty file name"
    try:
        root, bad = _prepare_output_dir()
    except OSError as exc:
        log.warning("output_file refused: %s", exc)
        return None, 503, "output directory unusable: %s" % exc.strerror
    if bad:
        return None, 503, bad
    resolved = os.path.realpath(os.path.join(root, requested))
    if os.path.commonpath([root, resolved]) != root or resolved == root:
        return None, 400, ("'output_file' must name a file inside %s" % root)
    return resolved, None, None


def _preview_output_file(requested):
    """_confine_output_file for a dry run: the same name check and the same 400 for a name that escapes, resolved
    against _output_dir() without creating, tightening or checking the directory (that is the real path's job, and
    its 503s are not previewed). Returns (path, None, None) or (None, 400, words)."""
    if not isinstance(requested, str) or not requested.strip() or "\0" in requested:
        return None, 400, "'output_file' must be a non-empty file name"
    root = os.path.realpath(_output_dir())
    resolved = os.path.realpath(os.path.join(root, requested))
    if os.path.commonpath([root, resolved]) != root or resolved == root:
        return None, 400, ("'output_file' must name a file inside %s" % root)
    return resolved, None, None


class SpeechHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Lightweight REST handler exposing TTS control to localhost callers."""

    service = None  # set to GnomeSpeaksService instance before server starts
    timeout = 10  # seconds — prevents slow/hung clients from blocking worker threads

    # Voices cache: (data, timestamp)
    _voices_cache = (None, 0.0)
    _VOICES_CACHE_TTL = 300  # 5 minutes

    # /api/version payload, built once on the first request (see
    # _handle_version).  No TTL: the git facts in it describe the code this
    # process loaded, so they cannot change while it runs.  ThreadingHTTPServer
    # can land two pollers at once, hence the lock.
    _version_cache = None
    _version_cache_lock = threading.Lock()

    def log_message(self, format, *args):
        """Route HTTP log messages through the existing logger instead of stderr."""
        log.debug("HTTP %s", format % args)

    # -- CORS helpers ------------------------------------------------------

    def _set_cors_headers(self):
        # Only an allowlisted origin is told it may read the answer; there is
        # no wildcard. Requests without an Origin (agents, curl) need none.
        origin = self.headers.get("Origin") if self.headers else None
        if origin is None or not self._origin_allowed(origin):
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, Authorization, X-Speaks-Token")

    # -- Admission (#186) ----------------------------------------------------

    @staticmethod
    def _origin_allowed(origin):
        return origin.strip().rstrip("/").lower() in HTTP_ALLOWED_ORIGINS

    def _host_allowed(self):
        hosts = self.headers.get_all("Host") or []
        if not hosts:
            return True     # HTTP/1.0 clients may omit it; browsers never do
        if len(hosts) > 1:
            return False
        host = hosts[0].strip().lower()
        port = self.server.server_address[1]
        return any(host in (h, "%s:%d" % (h, port)) for h in _LOOPBACK_HOSTS)

    def _admission_refusal(self):
        """None when the request may reach a handler, else (status, words).

        Runs before every handler, so a refused request has no side effect.
        """
        if not self._host_allowed():
            return 403, "Host not allowed: this API answers loopback names only"
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1 or (origins and not self._origin_allowed(origins[0])):
            return 403, ("Origin not allowed (set GS_HTTP_ALLOWED_ORIGINS to "
                         "permit a browser origin)")
        if self.command == "POST" and origins:
            # Browser requests (they carry an Origin) must be JSON, so even an
            # allowlisted page cannot send a no-preflight "simple request"
            # with a body. Origin-less callers -- agents, curl -d (form-encoded
            # by default), speak.sh -- are not browsers and are not checked.
            # A bodyless POST with no Content-Type is not a form submission.
            ctype = self.headers.get("Content-Type")
            has_body = (self.headers.get("Content-Length", "0").strip() not in ("", "0")
                        or "Transfer-Encoding" in self.headers)
            if ctype is not None:
                if ctype.split(";")[0].strip().lower() != "application/json":
                    return 415, "Content-Type must be application/json"
            elif has_body:
                return 415, "Content-Type must be application/json"
        return None

    # -- Token (#186 phase 2) ------------------------------------------------

    # Grace-mode bookkeeping: how many requests arrived WITHOUT a token, and
    # the last one -- the instrument for "is it safe to require the token
    # yet?" (GET /status `auth`). Paths only, never bodies or headers.
    _auth_lock = threading.Lock()
    _tokenless_count = 0
    _tokenless_last = None
    _tokenless_seen = set()

    def _presented_token(self):
        """("absent"|"token"|"malformed", token-or-None) from the headers.

        Exactly one credential is accepted: one `Authorization: Bearer <t>`
        OR one `X-Speaks-Token: <t>`. Two credentials (even equal ones), a
        non-Bearer Authorization, or an empty value is malformed -- a client
        that sends ambiguous credentials is refused, never guessed at.
        """
        creds = []
        for value in self.headers.get_all("Authorization") or []:
            scheme, _, cred = value.strip().partition(" ")
            if scheme.lower() != "bearer" or not cred.strip():
                return "malformed", None
            creds.append(cred.strip())
        for value in self.headers.get_all("X-Speaks-Token") or []:
            if not value.strip():
                return "malformed", None
            creds.append(value.strip())
        if not creds:
            return "absent", None
        if len(creds) > 1:
            return "malformed", None
        return "token", creds[0]

    @staticmethod
    def _token_matches(presented):
        expected = HTTP_TOKEN
        if not expected or not isinstance(presented, str):
            return False
        # Constant-time: the comparison must not leak how many leading
        # characters matched.
        return hmac.compare_digest(presented.encode("utf-8", "replace"),
                                   expected.encode("utf-8"))

    def _auth_refusal(self):
        """None when the request may proceed, else (401, words).

        Runs after _admission_refusal (Host/Origin first: a browser page gets
        its 403 before it learns anything about tokens). Never echoes or logs
        a presented token.
        """
        path = self.path.split("?")[0]
        if self.command == "OPTIONS" or (self.command, path) in _TOKEN_EXEMPT:
            return None
        kind, presented = self._presented_token()
        if kind == "malformed":
            return 401, ("Malformed credentials: send exactly one "
                         "'Authorization: Bearer <token>' or 'X-Speaks-Token: <token>'")
        if kind == "token":
            if self._token_matches(presented):
                return None
            if HTTP_TOKEN is None:
                return 401, "This service has no usable token (see its journal)"
            return 401, "Wrong token"
        # absent
        if HTTP_REQUIRE_TOKEN:
            if HTTP_TOKEN is None:
                return 401, "Token required, and this service has no usable token (see its journal)"
            return 401, ("Token required: send the contents of %s as "
                         "'X-Speaks-Token' or 'Authorization: Bearer'" % _token_path())
        cls = SpeechHTTPHandler
        key = "%s %s" % (self.command, path[:80])
        with cls._auth_lock:
            cls._tokenless_count += 1
            cls._tokenless_last = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                   "request": key}
            first = key not in cls._tokenless_seen and len(cls._tokenless_seen) < 64
            if first:
                cls._tokenless_seen.add(key)
        if first:
            log.info("HTTP %s admitted without a token (grace; set "
                     "GNOME_SPEAKS_REQUIRE_TOKEN=1 to refuse)", key)
        return None

    @classmethod
    def auth_info(cls):
        with cls._auth_lock:
            return {"token": HTTP_TOKEN is not None,
                    "required": HTTP_REQUIRE_TOKEN,
                    "tokenless": cls._tokenless_count,
                    "tokenless_last": cls._tokenless_last}

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self._replied = True   # headers go out below; _dispatch must not add a 500
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if status == 401:
            self.send_header("WWW-Authenticate", 'Bearer realm="gnome-speaks"')
        self._set_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status, message):
        self._send_json({"ok": False, "error": message}, status=status)

    # -- Routing -----------------------------------------------------------

    def do_OPTIONS(self):
        self._dispatch(self._handle_options)

    def _handle_options(self):
        # Reached only past _admission_refusal: no Origin, or an allowlisted
        # one (which _set_cors_headers then approves).
        self._replied = True
        self.send_response(204)
        self._set_cors_headers()
        self.end_headers()

    # Every request gets a JSON answer, including the ones that blow up (#128).
    # BaseHTTPRequestHandler lets an exception escape do_GET/do_POST straight
    # into socketserver, which prints a traceback and closes the socket with
    # NO response -- agents saw curl's "Empty reply from server" instead of an
    # error they could parse, and the only trace was a stack dump in the
    # journal. The envelope is the contract: a handler that raises is a bug,
    # but the caller still gets {"ok": false, "error": ...} and a 500.
    _replied = False

    def _dispatch(self, handler):
        self._replied = False   # per request: one handler instance may serve several
        try:
            refusal = self._admission_refusal()
            if refusal is not None:
                log.info("HTTP %s %s refused: %s", self.command,
                         self.path.split("?")[0][:80], refusal[1])
                self._send_error_json(*refusal)
                return
            refusal = self._auth_refusal()
            if refusal is not None:
                log.info("HTTP %s %s refused: %s", self.command,
                         self.path.split("?")[0][:80], refusal[1])
                self._send_error_json(*refusal)
                return
            handler()
        except Exception as exc:  # noqa: BLE001 -- the envelope IS the point
            log.exception("HTTP %s %s failed", self.command, self.path)
            if self._replied:
                return  # headers already on the wire; nothing sane to add
            try:
                self._send_error_json(
                    500, f"internal error: {type(exc).__name__}: {exc}")
            except OSError:
                pass  # client already gone

    def do_GET(self):
        self._dispatch(self._route_get)

    def do_POST(self):
        self._dispatch(self._route_post)

    def _route_get(self):
        path = self.path.split("?")[0]
        if path == "/health":
            # Token-exempt (#186 phase 2): liveness only, no state, no facts.
            self._send_json({"ok": True})
        elif path == "/api/version":
            self._handle_version()
        elif path == "/status":
            self._handle_status()
        elif path == "/voices":
            self._handle_voices()
        elif path == "/queue":
            self._handle_queue()
        elif path == "/chronicle":
            self._handle_chronicle()
        else:
            self._send_error_json(404, f"Unknown endpoint: {path}")

    def _route_post(self):
        path = self.path.split("?")[0]
        if path == "/speak":
            self._handle_speak()
        elif path == "/stop":
            self._handle_stop()
        elif path == "/pause":
            self._handle_pause()
        elif path == "/resume":
            self._handle_resume()
        elif path == "/skip":
            self._handle_skip()
        elif path == "/cast":
            self._handle_cast()
        elif path == "/respeak":
            self._handle_respeak()
        elif path == "/talk":
            self._handle_talk()
        else:
            self._send_error_json(404, f"Unknown endpoint: {path}")

    # -- Request body parsing ----------------------------------------------

    def _query_dry_run(self):
        """True only for `?dry_run=1` or `?dry_run=true` in the request line (POST /stop?dry_run=1). Reads no body."""
        from urllib.parse import urlparse, parse_qs
        vals = parse_qs(urlparse(self.path).query).get("dry_run", [])
        return len(vals) == 1 and vals[0].lower() in ("1", "true")

    def _read_json_body(self):
        """Read and parse JSON request body. Returns dict or None on error.

        Every handler does `body.get(...)` on the result, so a body that parses
        but is not an object (a bare list, string, number) is a 400 here, not
        an AttributeError three lines later.
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._send_error_json(400, "Invalid Content-Length header")
            return None
        if content_length == 0:
            return {}
        try:
            raw = self.rfile.read(content_length)
            body = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            self._send_error_json(400, f"Invalid JSON: {exc}")
            return None
        if not isinstance(body, dict):
            self._send_error_json(
                400, f"JSON body must be an object, got {type(body).__name__}")
            return None
        return body

    # -- Endpoint handlers -------------------------------------------------

    def _handle_speak(self):
        body = self._read_json_body()
        if body is None:
            return  # error already sent
        text = body.get("text", "")
        if not isinstance(text, str) or not text.strip():
            self._send_error_json(400, "Missing or empty 'text' field")
            return

        # Reject up front rather than enqueueing items doomed to fail —
        # a service that cannot speak must not answer 200 and then say nothing.
        svc = self.service
        missing = _speech_ready() or svc._agent_seam_refusal()
        if missing:
            self._send_error_json(503, missing)
            return

        # Per-item overrides travel inside the TTSQueueItem — no service-global
        # swaps, so overlapping requests can't race. Voice is an Azure ShortName
        # (e.g. en-US-JennyNeural), sanitized downstream in _prepare_tts.
        quality = body.get("quality") if body.get("quality") in ("fast", "hd") else None
        voice = body.get("voice") or None
        output_file = body.get("output_file") or None
        dry = body.get("dry_run") is True
        if output_file is not None:
            # Confined to one cache directory (#186): a caller names a file,
            # never a place on disk. A dry run resolves the name the same way but
            # creates and tightens nothing (xreview r1 on #210).
            output_file, status, bad = (_preview_output_file(output_file) if dry
                                        else _confine_output_file(output_file))
            if bad:
                self._send_error_json(status, bad)
                return

        # Per-source coalescing: "only my latest status matters". With N agents
        # narrating, a deep FIFO guarantees you hear STALE speech; dropping a
        # source's own unspoken backlog fixes that at the root instead of
        # choosing an overflow victim.
        source = body.get("source") or None
        if source is not None:
            source = str(source)[:64]  # bound the key; it lands in logs
        kind = body.get("kind") or None
        # kind:"progress" is coalescing plus SSIP's end-of-burst guarantee
        # ("Completed 100%" must always be heard). In a strict FIFO that
        # guarantee is free: dropping older same-source items always leaves
        # the newest, and the newest is always spoken. So it is the same
        # machinery — documented equivalence, no separate class to maintain.
        coalesce = bool(body.get("coalesce")) or kind == "progress"
        if coalesce and not source:
            self._send_error_json(
                400, "'coalesce'/'kind' requires a 'source' key")
            return

        # Expiry (Flow 6960b195): validated like every other field, dry run included. An utterance already past its
        # expiry is refused here (410) and counted; it is never queued. A dry run counts nothing.
        expires_at, bad = _parse_speak_expiry(body, time.time())
        if bad:
            self._send_error_json(400, bad)
            return
        if expires_at is not None and time.time() >= expires_at:
            if not dry:
                svc._count_expired()
                log.info("Speech queue: POST /speak refused -- already expired (source %r)", source)
            self._send_error_json(410, "already expired: not queued, not played")
            return

        if dry:
            # Preview (gnome-speaks#203): the same validation and refusals (400/503/429) as the real request, then
            # what it WOULD do. Nothing is enqueued, flushed, cut or coalesced, and nothing is written or created
            # on disk: an output_file is resolved by _preview_output_file, which does not prepare the directory,
            # so the real path's directory-state refusals (a symlinked or foreign out/: 503) are not previewed.
            peek = svc.preview_queue(source if coalesce else None)
            flush = list(peek["waiting"]) if body.get("interrupt") else []
            cut = peek["current"] if body.get("interrupt") else None
            coalesced = [] if body.get("interrupt") else peek["source_waiting"]
            ahead = len(peek["waiting"]) - len(flush) - len(coalesced) + (
                1 if peek["current"] is not None and cut is None else 0)
            if peek["capacity_left"] is not None and peek["capacity_left"] + len(flush) + len(coalesced) <= 0:
                self._send_error_json(429, "queue full")
                return
            would = {"enqueue": {"position": ahead,
                                 "state": "speaking" if ahead == 0 and (
                                     cut is not None or svc.current_state == "idle") else "queued"}}
            if body.get("interrupt"):
                would["flush"] = flush
                would["cut"] = cut
                if svc._user_speech_active.is_set():
                    would["held"] = "user speech"
                elif svc.current_state in ("listening", "processing"):
                    would["held"] = svc.current_state
            if coalesce:
                would["coalesce"] = coalesced
            resp = {"ok": True, "dry_run": True, "would": would}
            if output_file is not None:
                resp["output_file"] = output_file
            self._send_json(resp)
            return

        # interrupt: true — flush everything and speak now (panic + speak).
        # flushed reports the blast radius: this deletes OTHER callers'
        # queued speech (Android hides this ability entirely; we expose it
        # but make it leave a trace).
        flushed = None
        held = None
        if body.get("interrupt"):
            flushed = svc._drain_tts_queue()
            # User outranks agents -- on THIS path too (#132). This used to
            # call stop(drain_queue=False), and stop() runs cancel_all(): every
            # live token, including a begun dictation (its transcript is then
            # discarded and the state forced idle), or the user's own
            # SpeakClipboard/Talk. Gating stop() on a snapshot of current_state
            # was not enough either: a start_listening() landing between the
            # read and cancel_all() still lost its stt-stream token (measured
            # 21/300 at a 0-4 ms offset; 0/80 serialized). So this path never
            # calls stop() at all. It cancels exactly one token -- the queue's
            # CURRENT item, read together with the item under
            # _queue_current_lock -- and the dispatcher only ever publishes
            # tokens it issued itself (label "queue"), so an agent seam
            # structurally cannot reach a user token, whatever the timing.
            # The agent backlog is flushed above; the playing agent item is
            # cut off here; the new item queues, and if the user is (or by
            # then becomes) busy the dispatcher's hold speaks it afterwards.
            cut = svc.skip_current()
            if cut is not None:
                log.info("Speech queue: interrupt cut off item %d", cut)
                # The dispatcher clears _queue_current moments after the
                # cancel; wait briefly so position/state in the response
                # reflect the flush.
                deadline = time.time() + 1.0
                while time.time() < deadline:
                    with svc._queue_current_lock:
                        if svc._queue_current is None:
                            break
                    time.sleep(0.02)
            # `held` is an ANNOTATION of the response, not a decision: it
            # tells the caller why its item will not play right now. Nothing
            # above depends on it, so a session that starts a microsecond
            # after this read is simply held by the dispatcher unannounced.
            if svc._user_speech_active.is_set():
                held = "user speech"
            elif svc.current_state in ("listening", "processing"):
                held = svc.current_state
            if held is not None:
                log.info("Speech queue: interrupt held (%s) -- user session "
                         "kept, %d queued item(s) flushed", held, flushed)

        try:
            item_id, position, dropped = svc.enqueue_speech(
                text, voice=voice, quality=quality, output_file=output_file,
                source=source, coalesce=coalesce, expires_at=expires_at)
        except queue.Full:
            self._send_error_json(429, "queue full")
            return

        state_str = ("speaking" if position == 0
                     and svc.current_state == "idle" else "queued")
        resp = {"ok": True, "id": item_id,
                "position": position, "state": state_str}
        if output_file is not None:
            resp["output_file"] = output_file
        if expires_at is not None:
            resp["expires_at"] = expires_at
        if flushed is not None:
            resp["flushed"] = flushed
        if held is not None:
            resp["held"] = held
        if coalesce:
            # Blast radius, same spirit as interrupt's `flushed` — but scoped
            # to the caller's own source, so it can never surprise a peer.
            resp["coalesced"] = dropped
        self._send_json(resp)

    def _handle_stop(self):
        svc = self.service
        if self._query_dry_run():
            # The dry run is a QUERY flag here, never a body (xreview r1 on #210): /stop is the panic button and
            # still never reads its body, so no slow, withheld or malformed body can delay or refuse a stop.
            peek = svc.preview_queue()
            self._send_json({"ok": True, "dry_run": True,
                             "would": {"clear": peek["waiting"], "stop_current": peek["current"],
                                       "state": svc.current_state}})
            return
        cleared = svc._drain_tts_queue()
        svc.stop(drain_queue=False)
        self._send_json({"ok": True, "state": "idle", "cleared": cleared})

    def _handle_skip(self):
        """Cancel the current queued utterance only; the next one plays.

        Optional {"id": N} scopes the skip to that item — a no-op if it is not
        the one playing. Bodyless /skip keeps the old positional behaviour
        ("move on" is inherently positional when a human says it).
        """
        body = self._read_json_body()
        if body is None:
            return  # error already sent
        item_id = body.get("id")
        if item_id is not None:
            try:
                item_id = int(item_id)
            except (TypeError, ValueError):
                self._send_error_json(400, "'id' must be an integer")
                return
        if body.get("dry_run") is True:
            current = self.service.preview_queue()["current"]
            would = current if current is not None and (item_id is None or item_id == current) else None
            self._send_json({"ok": True, "dry_run": True, "would": {"skip": would}})
            return
        self._send_json({"ok": True,
                         "skipped": self.service.skip_current(item_id)})

    def _handle_cast(self):
        """Text seam for the spellbook: same matcher and executor as spoken
        casts. Lets agents cast spells and makes every spell curl-testable.

        It is an AGENT seam, so it is admitted by the same verdict as
        POST /speak (#186; JP, 2026-10-04): the master switch, call mute and
        quiet hours. A spoken cast is not -- the user is present, and
        start_listening() has already read the master switch.
        """
        body = self._read_json_body()
        if body is None:
            return
        text = body.get("text", "")
        if not isinstance(text, str) or not text.strip():
            self._send_error_json(400, "Missing or empty 'text' field")
            return
        refused = self.service._agent_seam_refusal()
        if refused:
            self._send_error_json(503, refused)
            return
        handled = self.service._try_cast(text)
        self._send_json({"ok": True, "handled": handled})

    def _handle_talk(self):
        """POST /talk (#196): Talk(text) -> reply over the loopback API.

        Body: {"text": ..., "listen": {"seconds": N, "silence_timeout": S},
        "source": ...}; listen and source are optional. Answer:
        {"ok": true, "heard": bool, "reply": str, "ms": N} -- heard false is
        silence or noise only (and, with "cancelled": true, a stop). Blocks
        for the whole exchange; this server is threaded. 409 while another
        Talk runs; 503 refused (quiet hours, call, master switch, no Azure
        key) or the queue never went quiet; 502 the exchange itself failed.
        """
        body = self._read_json_body()
        if body is None:
            return
        text = body.get("text", "")
        if not isinstance(text, str) or not text.strip():
            self._send_error_json(400, "Missing or empty 'text' field")
            return
        listen = body.get("listen")
        if listen is None:
            listen = {}
        if not isinstance(listen, dict):
            self._send_error_json(400, "'listen' must be an object")
            return

        def number(key, low, high):
            v = listen.get(key)
            if v is None:
                return None, None
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not low < v <= high:
                return None, f"'listen.{key}' must be a number in ({low:g}, {high:g}]"
            return v, None

        seconds, bad = number("seconds", 0, TALK_MAX_LISTEN_SECONDS)
        if bad is None:
            silence_timeout, bad = number("silence_timeout", 0,
                                          TALK_MAX_SILENCE_TIMEOUT)
        if bad:
            self._send_error_json(400, bad)
            return
        if seconds is not None:
            seconds = max(1, int(round(seconds)))
        source = body.get("source") or None
        if source is not None:
            source = str(source)[:64]  # bound the key; it lands in the chronicle
        status, payload = self.service.talk_seam(
            text, seconds=seconds, silence_timeout=silence_timeout,
            source=source)
        self._send_json(payload, status=status)

    def _handle_queue(self):
        svc = self.service
        with svc._queue_current_lock:
            cur = svc._queue_current
        current = None
        if cur is not None:
            current = {"id": cur.id, "text": cur.text[:80], "voice": cur.voice,
                       "source": cur.source, "enqueued_at": cur.enqueued_at,
                       "expires_at": cur.expires_at}
        with svc._tts_queue.mutex:
            items = list(svc._tts_queue.queue)
        pending = [{"id": i.id, "text": i.text[:80], "voice": i.voice,
                    "source": i.source, "enqueued_at": i.enqueued_at,
                    "expires_at": i.expires_at}
                   for i in items]
        with svc._expired_lock:
            expired = svc._expired_count
        self._send_json({"current": current, "pending": pending,
                         "depth": len(pending),
                         "recent": list(svc._queue_recent),
                         "expired": expired})

    def _handle_chronicle(self):
        """GET /chronicle?limit=20&q=text&kind=you|spoken — newest last.

        A `q` search reaches back into the cold archive (whole history, this
        handler runs on an HTTP worker thread); without it this is the recent
        list and stays a bounded read of the hot generations. `archive`
        reports which one you got, so a caller can tell "not in the last few
        thousand lines" from "not in the Chronicle at all".
        """
        from urllib.parse import urlparse, parse_qs
        params = parse_qs(urlparse(self.path).query)
        try:
            limit = int(params.get("limit", ["20"])[0])
        except ValueError:
            limit = 20
        kind = params.get("kind", [None])[0]
        if kind not in (None, "you", "spoken"):
            self._send_error_json(400, "kind must be 'you' or 'spoken'")
            return
        q = params.get("q", [None])[0]
        entries = _chronicle_read(limit=limit, q=q, kind=kind,
                                  include_archive=bool(q))
        self._send_json({"entries": entries, "count": len(entries),
                         "enabled": CONFIG.get("chronicle", True),
                         "archive": bool(q)})

    def _handle_respeak(self):
        """POST /respeak {"id": N} — omit id to replay the last spoken line."""
        body = self._read_json_body()
        if body is None:
            return  # error already sent
        entry = self.service.respeak(body.get("id") or None)
        if entry is None:
            self._send_error_json(404, "Nothing to respeak (bad id, empty "
                                        "chronicle, or queue full)")
            return
        self._send_json({"ok": True, "respeaking": {
            "id": entry["id"], "kind": entry["kind"],
            "text": entry["text"][:80]}})

    def _handle_pause(self):
        svc = self.service
        state.pause_active()
        # Track pause start time for elapsed calculation
        with svc._http_progress_lock:
            if svc._http_progress["started_at"] > 0:
                svc._http_progress["pause_started"] = time.time()
        self._send_json({"ok": True, "paused": True})

    def _handle_resume(self):
        svc = self.service
        state.resume_active()
        # Accumulate pause duration
        with svc._http_progress_lock:
            ps = svc._http_progress["pause_started"]
            if ps > 0:
                svc._http_progress["pause_accumulated"] += time.time() - ps
                svc._http_progress["pause_started"] = 0.0
        self._send_json({"ok": True, "paused": False})

    def _handle_version(self):
        """GET /api/version — realm-sigil version contract (falls back to a
        minimal payload when realm-sigil isn't installed).

        The payload is built once and reused.  hash/branch/dirty describe the
        code this process loaded and cannot change while it runs, so deriving
        them per request forked three git processes — one of them a full
        working-tree scan — on every poll of the status board (#53).  Only
        `uptime` is live, and it is refreshed *in place* so the key order the
        realm-sigil contract ships with is untouched.
        """
        cls = SpeechHTTPHandler
        with cls._version_cache_lock:
            if cls._version_cache is None:
                cls._version_cache = self._build_version_payload()
            payload = dict(cls._version_cache)
        payload["uptime"] = int(time.time() - _SERVICE_START_TIME)
        self._send_json(payload)

    @staticmethod
    def _build_version_payload():
        """The once-per-process half of /api/version: three git reads, the
        realm-sigil call, and the process facts. No hostname (#186): the
        contract marks `host` optional, and this API answers loopback only."""
        repo_dir = os.path.dirname(os.path.abspath(__file__))

        def _git(*args):
            try:
                return subprocess.run(
                    ["git", "-C", repo_dir] + list(args),
                    capture_output=True, text=True, timeout=5,
                ).stdout.strip()
            except Exception:
                return ""

        hash_ = _git("rev-parse", "--short", "HEAD") or "dev"
        branch = _git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
        dirty = bool(_git("status", "--porcelain"))
        uptime = int(time.time() - _SERVICE_START_TIME)
        try:
            sys.path.insert(0, os.path.expanduser("~/Projects/realm-sigil/python"))
            try:
                from realm_sigil import version_dict
            finally:
                sys.path.pop(0)
            payload = version_dict(
                "gnome-speaks", "GNOME Shell voice extension service",
                "fantasy", "https://github.com/techempower-org/gnome-speaks",
                hash=hash_, branch=branch, dirty=dirty,
                built=_SERVICE_START_ISO, started=_SERVICE_START_ISO,
                uptime=uptime,
                runtime="python%d.%d" % sys.version_info[:2],
                pid=os.getpid(),
            )
        except ImportError:
            payload = {"name": "gnome-speaks", "version": hash_,
                       "hash": hash_, "branch": branch, "dirty": dirty,
                       "uptime": uptime}
        return payload

    def _handle_status(self):
        svc = self.service
        current = svc.current_state
        route = speech_route()
        paused = state._pause_event.is_set() if hasattr(state, '_pause_event') else False

        progress = None
        with svc._http_progress_lock:
            p = svc._http_progress
            if p["started_at"] > 0 and current == "speaking":
                pause_acc = p["pause_accumulated"]
                # If currently paused, include ongoing pause time
                if p["pause_started"] > 0:
                    pause_acc += time.time() - p["pause_started"]
                elapsed = time.time() - p["started_at"] - pause_acc
                elapsed = max(0.0, elapsed)
                est = p["estimated_duration"]
                pct = min(100, int((elapsed / est) * 100)) if est > 0 else 0
                progress = {
                    "elapsed": round(elapsed, 1),
                    "estimated_duration": round(est, 1),
                    "percent": pct,
                    "text": p["text"],
                }

        result = {
            "state": current, "paused": paused,
            "speech": route,
            "extension": _desktop_present(),
            "quiet": svc.quiet_hours_info(),
            "call": svc.call_info(),
            "auth": SpeechHTTPHandler.auth_info(),
            "queue_depth": svc._tts_queue.qsize()}
        if progress is not None:
            result["progress"] = progress
        self._send_json(result)

    def _handle_voices(self):
        now = time.time()
        data, ts = SpeechHTTPHandler._voices_cache
        if data is not None and (now - ts) < self._VOICES_CACHE_TTL:
            self._send_json(data)
            return
        try:
            voices = speech_tts.get_voices()
            SpeechHTTPHandler._voices_cache = (voices, now)
            self._send_json(voices)
        except Exception as exc:
            log.warning("Failed to fetch voices: %s", exc)
            self._send_error_json(500, f"Failed to fetch voices: {exc}")


# ---------------------------------------------------------------------------
# DBus method dispatch
# ---------------------------------------------------------------------------

class DBusHandler:
    """Handles incoming DBus method calls and dispatches to the service."""

    def __init__(self, service):
        self.service = service
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dbus")

    def _run_async(self, invocation, variant_type, fn, *args):
        """Run fn(*args) in the thread pool; return result via GLib.idle_add."""
        def _worker():
            try:
                result = fn(*args)
                GLib.idle_add(
                    lambda: invocation.return_value(
                        GLib.Variant(variant_type, (result,))
                    ) or False
                )
            except Exception as exc:
                log.exception("Async D-Bus call failed: %s", exc)
                GLib.idle_add(
                    lambda: invocation.return_dbus_error(
                        "org.gnome.Speaks.Error", str(exc)
                    ) or False
                )
        self._pool.submit(_worker)

    def handle_get_property(self, connection, sender, object_path,
                            interface_name, property_name):
        """GDBus property getter. State = what GetState answers (#194)."""
        if property_name == "State":
            return GLib.Variant("s", self.service.current_state)
        return None

    def handle_method_call(self, connection, sender, object_path, interface_name,
                           method_name, parameters, invocation):
        """GDBus method call handler."""
        try:
            if method_name == "StartListening":
                result = self.service.start_listening()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "StopListening":
                self._run_async(invocation, "(s)", self.service.stop_listening)

            elif method_name == "Speak":
                text = parameters.unpack()[0]
                self._run_async(invocation, "(b)", self.service.speak, text)

            elif method_name == "SpeakClipboard":
                self._run_async(invocation, "(b)", self.service.speak_clipboard)

            elif method_name == "SpeakSelection":
                self._run_async(invocation, "(b)", self.service.speak_selection)

            elif method_name == "Talk":
                text = parameters.unpack()[0]
                self._run_async(invocation, "(s)", self.service.talk, text)

            elif method_name == "SetLanguage":
                lang = parameters.unpack()[0]
                result = self.service.set_language(lang)
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetLanguage":
                result = self.service.get_language()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "ToggleConversationMode":
                result = self.service.toggle_conversation_mode()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "ToggleContinuousDictation":
                result = self.service.toggle_continuous_dictation()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "ToggleVoiceQuality":
                result = self.service.toggle_voice_quality()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "GetVoiceQuality":
                result = self.service.get_voice_quality()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "ToggleBargeIn":
                result = self.service.toggle_barge_in()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetBargeIn":
                result = self.service.get_barge_in()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "ToggleHandsFree":
                result = self.service.toggle_hands_free()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "ToggleQuietHours":
                result = self.service.toggle_quiet_hours()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetQuietHours":
                result = self.service.get_quiet_hours()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetContinuousDictation":
                result = self.service.get_continuous_dictation()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetConversationMode":
                result = self.service.get_conversation_mode()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetHandsFree":
                result = self.service.get_hands_free()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "ToggleTerminalMode":
                result = self.service.toggle_terminal_mode()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetTerminalMode":
                result = self.service.get_terminal_mode()
                invocation.return_value(GLib.Variant("(b)", (result,)))

            # Shells out to wpctl (3 s timeout) on every call, pw-dump when the
            # sink changed and pw-cli until the EC probe is cached -- the same
            # probes #50 measured at 3.9 s while PipeWire was still coming up.
            # The extension calls this at proxy init and on every
            # bus-name-appeared, i.e. exactly that window, so it goes to the
            # pool like every other blocking method (#135).
            elif method_name == "GetAudioInfo":
                self._run_async(invocation, "(s)", self.service.get_audio_info)

            elif method_name == "SetSTTMode":
                mode = parameters.unpack()[0]
                result = self.service.set_stt_mode(mode)
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "GetSTTMode":
                result = self.service.get_stt_mode()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "GetSTTModes":
                result = self.service.get_stt_modes()
                invocation.return_value(GLib.Variant("(s)", (result,)))

            elif method_name == "PlaySound":
                sound_name = parameters.unpack()[0]
                result = self.service.play_sound(sound_name)
                invocation.return_value(GLib.Variant("(b)", (result,)))

            elif method_name == "Stop":
                self._run_async(invocation, "(b)", self.service.stop)

            elif method_name == "GetState":
                result = self.service.current_state
                invocation.return_value(GLib.Variant("(s)", (result,)))

            # Both of these touch the ledger, so they go to the pool like
            # every other blocking method. A tail-read is fast, but the cases
            # it cannot short — a filtered search that matches nothing, a
            # cold-cache read off a spun-down disk — would still stall
            # StateChanged/SubtitleUpdate/AudioLevel for their whole duration.
            # extension.js calls both through the async proxy
            # (GetChronicleRemote/RespeakRemote), so a reply that arrives a
            # beat later is invisible to it.
            elif method_name == "GetChronicle":
                limit = parameters.unpack()[0]
                self._run_async(
                    invocation, "(s)",
                    lambda n: json.dumps(_chronicle_read(limit=n)),
                    limit if limit > 0 else 20)

            elif method_name == "Respeak":
                entry_id = parameters.unpack()[0]
                self._run_async(
                    invocation, "(b)",
                    lambda i: self.service.respeak(i) is not None,
                    entry_id or None)

            else:
                invocation.return_dbus_error(
                    "org.gnome.Speaks.UnknownMethod",
                    f"Unknown method: {method_name}",
                )
        except Exception as exc:
            log.exception("Error handling %s", method_name)
            invocation.return_dbus_error(
                "org.gnome.Speaks.InternalError",
                str(exc),
            )


# ---------------------------------------------------------------------------
# Bus ownership callbacks
# ---------------------------------------------------------------------------

SPIEL_BUS_NAME = "org.gnome.Speaks.Speech.Provider"
SPIEL_OBJECT_PATH = "/org/gnome/Speaks/Speech/Provider"
SPIEL_INTERFACE_XML = """
<node>
  <interface name="org.freedesktop.Speech.Provider">
    <method name="Synthesize">
      <arg direction="in" type="h" name="pipe_fd"/>
      <arg direction="in" type="s" name="text"/>
      <arg direction="in" type="s" name="voice_id"/>
      <arg direction="in" type="d" name="pitch"/>
      <arg direction="in" type="d" name="rate"/>
      <arg direction="in" type="b" name="is_ssml"/>
      <arg direction="in" type="s" name="language"/>
    </method>
    <property name="Name" type="s" access="read"/>
    <property name="Voices" type="a(ssstas)" access="read"/>
  </interface>
</node>"""


def _spiel_method_call(connection, sender, object_path, interface_name,
                       method_name, parameters, invocation):
    """Synthesize: pull the pipe fd out of the fd list, ACK the call, and
    write PCM on a per-request thread (the contract expects concurrency)."""
    if method_name != "Synthesize":
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod", "Unknown method")
        return
    handle, text, voice_id, _pitch, _rate, _is_ssml, _lang = \
        parameters.unpack()
    fd_list = invocation.get_message().get_unix_fd_list()
    if fd_list is None or handle >= fd_list.get_length():
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.InvalidArgs", "missing pipe fd")
        return
    fd = fd_list.get(handle)  # returns a dup we own
    invocation.return_value(None)
    threading.Thread(target=spiel_provider.synthesize_to_fd,
                     args=(fd, text, voice_id, CONFIG), daemon=True,
                     name="spiel-synth").start()


def _spiel_get_property(connection, sender, object_path, interface_name,
                        property_name):
    if property_name == "Name":
        return GLib.Variant("s", "GNOME Speaks")
    if property_name == "Voices":
        return GLib.Variant("a(ssstas)",
                            spiel_provider.build_voices(CONFIG))
    return None


def _on_spiel_bus_acquired(connection, name):
    node = Gio.DBusNodeInfo.new_for_xml(SPIEL_INTERFACE_XML)
    _register_dbus_object(
        connection, SPIEL_OBJECT_PATH,
        node.lookup_interface("org.freedesktop.Speech.Provider"),
        _spiel_method_call, _spiel_get_property, None)
    log.info("Spiel provider registered as %s", name)


def on_bus_acquired(connection, name, service, handler):
    """Called when we have a connection to the session bus."""
    log.info("Bus acquired: %s", name)

    node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
    interface_info = node_info.lookup_interface(INTERFACE_NAME)

    _register_dbus_object(
        connection,
        OBJECT_PATH,
        interface_info,
        handler.handle_method_call,
        handler.handle_get_property,
        None,  # set_property
    )

    service._connection = connection
    log.info("Object registered at %s", OBJECT_PATH)


def on_name_acquired(connection, name):
    """Called when we successfully own the bus name."""
    log.info("Name acquired: %s", name)


def on_name_lost(connection, name, loop):
    """Called when we lose the bus name (another instance took over, or error)."""
    log.warning("Name lost: %s — exiting", name)
    loop.quit()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="GNOME Speaks DBus service")
    parser.add_argument(
        "--replace", action="store_true",
        help="Replace an existing instance of the service",
    )
    parser.add_argument(
        "--http-port", type=int,
        default=int(os.environ.get("GNOME_SPEAKS_HTTP_PORT", "7710")),
        help="HTTP REST API port (default: 7710, env: GNOME_SPEAKS_HTTP_PORT)",
    )
    parser.add_argument(
        "--restore-ime", action="store_true",
        help="Restore a stranded IBus global engine and exit (ExecStopPost hook)",
    )
    args = parser.parse_args()

    # Crash recovery for the IBus backend, BEFORE anything else happens.
    # Deliberately unconditional -- not gated on injection_method: the run that
    # stranded the engine is not the run that has to clean up after it, and by
    # now the user may well have flipped the config back to ydotool precisely
    # BECAUSE their input method is broken. Measured on GNOME 50.1: a crash
    # mid-session leaves NO global engine and the daemon does not auto-revert,
    # so on a desktop where the keymap comes from an IBus engine this is the
    # difference between self-healing and no working keyboard.
    if args.restore_ime:
        # ExecStopPost= path: restore and exit, never start a service.
        restore_prior_engine("service stop")
        return
    restore_prior_engine("service start")

    # Validate config
    missing = _speech_ready()
    if missing:
        log.error(
            "%s. Set AZURE_SPEECH_KEY or configure ~/.config/speech-to-cli/config.json",
            missing,
        )
        # Continue anyway — we will emit Error signals on method calls
    elif not CONFIG.get("key"):
        log.info("No Azure Speech key: running local-first on the Wyoming server")

    log.info(
        "Starting GNOME Speaks service (speech=%s, region=%s, vad=%s, ws=%s, whisper=%s)",
        _SPEECH_ENGINE, CONFIG.get("region"), HAS_VAD, HAS_WS, HAS_WHISPER,
    )
    log.info("Speech route at start: %s", _speech_route_words())

    # Detect typing tool in background to avoid blocking startup with
    # shutil.which() + pidof subprocess calls (~100-200ms).
    def _init_typing():
        get_injector().prepare()
    threading.Thread(target=_init_typing, daemon=True).start()

    # Pre-warm STT WebSocket and TTS HTTP connection in background
    def _prewarm_connections():
        try:
            if HAS_WS:
                _get_stt_ws()
                log.info("STT WebSocket pre-warmed")
        except Exception as exc:
            log.warning("STT WebSocket pre-warm failed (will retry on first use): %s", exc)
        try:
            session = state.get_http_session()
            tts_region = CONFIG.get("tts_region") or CONFIG.get("region")
            if tts_region:
                session.head(f"https://{tts_region}.tts.speech.microsoft.com", timeout=3)
                log.info("TTS HTTP session pre-warmed")
        except Exception as exc:
            log.warning("TTS HTTP pre-warm failed (will retry on first use): %s", exc)
    threading.Thread(target=_prewarm_connections, daemon=True).start()

    # Create service and handler
    service = GnomeSpeaksService()
    handler = DBusHandler(service)

    # Detect audio output, auto-enable echo cancellation, and prewarm the
    # recorder in background. These shell out to wpctl/pw-dump/pw-cli (3 s
    # timeout each) and measured 3.9 s at login while PipeWire was still
    # coming up; run synchronously they held back Gio.bus_own_name and the
    # HTTP bind, so systemd (Type=dbus) and the extension saw no service for
    # the whole window (#50). start_listening()/speak() lazily refresh
    # detection via _audio_detected until this finishes, and every helper
    # here is lock-guarded, so a hotkey racing the thread is harmless.
    def _init_audio():
        _refresh_audio_detection()
        dev_type = CONFIG.get("_detected_output", "unknown")
        ec_present = has_echo_cancel()
        if ec_present and dev_type == "headphones":
            CONFIG["enable_echo_cancel"] = True
            log.info("Auto-enabled echo cancellation (headphones + PipeWire EC detected)")
        log.info("Audio output: %s, echo_cancel=%s, half_duplex=%s",
                 dev_type, ec_present, CONFIG.get("half_duplex", False))
        service._audio_detected = True
        # Prewarm recorder so the first listen is instant. Same order as the
        # old synchronous startup: detection and the EC decision first.
        _prewarm_recorder()
    threading.Thread(target=_init_audio, daemon=True).start()

    # Set up main loop
    loop = GLib.MainLoop()
    service._main_loop = loop

    # The extension is the master switch: watch the name it owns while enabled.
    # The vanished callback also fires at install time when nobody owns it, so
    # a service started with the extension disabled starts muted. Losing the
    # name mid-session is the kill switch -- stop() abandons the dictation,
    # cuts the current utterance and drains the queue; it joins worker threads
    # (up to 3 s), so it runs off the main loop.
    def _ext_appeared(conn, name, owner):
        global _extension_present
        _extension_present = True
        log.info("Extension present (%s owned by %s): listening, speech and "
                 "typing enabled", name, owner)

    def _ext_vanished(conn, name):
        global _extension_present
        was = _extension_present
        _extension_present = False
        if REQUIRE_EXTENSION:
            log.info("Extension absent (%s has no owner): muted -- nothing "
                     "listens, speaks or types until it is enabled", name)
            if was:
                threading.Thread(target=service.stop, daemon=True,
                                 name="extension-kill-switch").start()
        else:
            log.info("Extension absent (%s has no owner); GS_REQUIRE_EXTENSION=0, "
                     "not gating", name)

    Gio.bus_watch_name(Gio.BusType.SESSION, DESKTOP_BUS_NAME,
                       Gio.BusNameWatcherFlags.NONE, _ext_appeared, _ext_vanished)

    # Request bus name
    flags = Gio.BusNameOwnerFlags.NONE
    if args.replace:
        flags = Gio.BusNameOwnerFlags.REPLACE

    # Spiel speech provider: second bus name, config-gated. The ".Speech.
    # Provider" suffix is how libspiel clients discover providers.
    if CONFIG.get("spiel_provider", False):
        Gio.bus_own_name(
            Gio.BusType.SESSION, SPIEL_BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            _on_spiel_bus_acquired, None,
            lambda conn, name: log.warning("Spiel name lost: %s", name))

    owner_id = Gio.bus_own_name(
        Gio.BusType.SESSION,
        BUS_NAME,
        flags,
        lambda conn, name: on_bus_acquired(conn, name, service, handler),
        lambda conn, name: on_name_acquired(conn, name),
        lambda conn, name: on_name_lost(conn, name, loop),
    )

    # Start inactivity timer
    service._reset_inactivity_timer()

    # Apply prefs.js edits to config.json while idle (#124). Without this the
    # only reload was a side effect of the non-quick dictation hotkey.
    service._start_config_watch()

    # Start HTTP REST API server (optional — gracefully skip if port in use)
    http_server = None
    SpeechHTTPHandler.service = service
    global HTTP_TOKEN
    HTTP_TOKEN = _load_or_create_token()   # before the first request can land
    log.info("HTTP token %s; GNOME_SPEAKS_REQUIRE_TOKEN=%s",
             "loaded" if HTTP_TOKEN else "UNAVAILABLE",
             "1 (tokenless requests refused)" if HTTP_REQUIRE_TOKEN
             else "0 (grace: tokenless requests admitted and counted)")
    try:
        http_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", args.http_port), SpeechHTTPHandler,
        )
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        log.info("HTTP server listening on http://127.0.0.1:%d", args.http_port)
    except OSError as e:
        log.warning("HTTP server failed to start on port %d: %s (continuing without HTTP)", args.http_port, e)

    # Handle SIGTERM/SIGINT
    def _on_signal(signum):
        log.info("Received signal %d, shutting down", signum)
        service._shutting_down = True   # before the 0.5 s http_server.shutdown() wait
        if http_server:
            http_server.shutdown()
        service.shutdown()
        loop.quit()
        return GLib.SOURCE_REMOVE

    _unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, _on_signal, signal.SIGTERM)
    _unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, _on_signal, signal.SIGINT)

    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        if http_server:
            http_server.shutdown()
        service.shutdown()
        Gio.bus_unown_name(owner_id)
        log.info("Exited cleanly")


if __name__ == "__main__":
    main()
