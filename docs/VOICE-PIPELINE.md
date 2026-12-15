# The live voice-to-text pipeline (as of 2026-12-15)

One page: what runs, with what settings, and where each knob lives. Written after JP's "misses the first part of what I say"
(plan-chat #4542/#4543/#4593). Numbers are from the STT A/B (Flow row a12cdafe); raw data is in the places listed at the end.

## Two paths, one model server

```
A. plan mic (JP's hands-free path)
   phone/desktop browser ──getUserMedia──▶ AudioContext 16 kHz ──pcm-worklet──▶ 16-bit mono WAV
        ──POST /api/chat/stt──▶ plan (the voice host) stt.py ──Wyoming──▶ ┐
B. gnome-speaks desktop (speech-to-cli engine)                      │
   mic ──VAD recorder / Azure WS──▶ Wyoming when speech_backend=local ┤  (Azure is the fallback)
                                                                    ▼
                          voice host :10300  wyoming-onnx-asr  = Parakeet TDT 0.6B v2, fp32, on the P102-100 GPU
                          (also serves Ember, the 2101 phone agent and scribe: ONE shared instance)
```

The phone keyboard's microphone is **neither path**: it is the phone's own dictation (Google/Apple) and is not our model.

## Path A, step by step

| Stage | What it does | Where it lives |
|---|---|---|
| Capture | `getUserMedia` with `channelCount: 1`, `echoCancellation: true`, `noiseSuppression: true`; `autoGainControl` unset, so the browser default (on). One mic per page, opened on the press, kept warm 45 s, 0.8 s pre-roll. | plan repo `src/plan_realm_watch/static/voice.js` (`Mic.open`) |
| Sample rate | `AudioContext({sampleRate: 16000})`; a browser that refuses (Firefox) records at its own rate and `resample()` box-averages down (no low-pass filter beyond the average). | same file |
| Chunking | `pcm-worklet.js` hands 2048-sample blocks to the page; "flush" sends the tail. | `static/pcm-worklet.js` |
| Wire | One lossless 16-bit, 16 kHz, mono RIFF WAV in a single POST. No codec. The server rejects any other shape. | `voice.js` `wav()`, plan `stt.py` `pcm_from_wav()` |
| Hop to the model | plan `stt.py` speaks Wyoming to `PLAN_STT_HOST:10300`; default host is the box the plan runs on. | plan `src/plan_realm_watch/stt.py`, `reach.py` |

## The model server (voice host :10300)

| Knob | Value now | Where to change it |
|---|---|---|
| Model | `parakeet-v2` (nvidia parakeet-tdt-0.6b-v2, English-optimised), via onnx-asr 0.12.0 | base unit `/etc/systemd/system/wyoming-onnx-asr.service`; source of truth: the private ops repo, `ops/systemd/units/wyoming-onnx-asr.service` |
| Device / precision | GPU, fp32 (int8 on the CUDA EP is ~14x slower). The drop-in `wyoming-onnx-asr.service.d/50-local-voice.conf` replaces ExecStart with the same command behind `lv-accel`, which drops `--cpu` and `--quantization`. **A flag change in the base unit must be repeated in the drop-in.** | drop-in comes from livekit-voice `deploy/local-voice` |
| VRAM cap and CPU fallback | ORT arena capped at 3300 MiB (`LV_CUDA_MEM_LIMIT_MB`, `kSameAsRequested`); a call that does not fit runs on a CPU twin and logs `LV-FALLBACK` (`~/.local/state/local-voice/fallback.log`). | `/opt/local-voice/bin/lv_ort_shim.py` |
| **VAD (Silero, CPU)** | **speech pad 300 ms, min speech 100 ms, min silence 600 ms, max segment 30 s** (flags `--vad-speech-pad-ms`, `--vad-min-speech-ms`, `--vad-min-silence-ms`, `--vad-max-speech-s`; they are the defaults, so the unit passes none). `--no-vad` turns it off. onnx-asr's own defaults are 30 / 250 / 100 / 20 s. | patch `ops/patches/wyoming-onnx-asr-vad-pad.patch` (ops repo PR 184), applied to `/opt/wyoming-onnx-asr/src/wyoming_onnx_asr.py` |
| End of speech | The server buffers until the client's `AudioStop` and transcribes once. `--endpoint-ms` is parsed and never read, so it tunes nothing. The VAD only segments a finished utterance and adds no endpoint delay. | the server source above |
| Pins | `onnxruntime-gpu 1.26.0` (1.27+ needs CUDA 13 = no Pascal kernels), `cudnn 9.10.2.21`. A pin change is a PR with bench numbers. | `/opt/local-voice/bin/versions.toml` |
| Patches on the server source | five, applied in order: save-audio, quantization, log-no-text, async-inference, vad-pad. A `git pull` there drops them. | `ops/patches/` in the ops repo |

Rollback for the VAD: restore `wyoming_onnx_asr.py.bak-vadpad-20261215` beside the source, or pass the four flags at 30 / 250 / 100 / 20, then
`sudo systemctl daemon-reload && sudo systemctl restart wyoming-onnx-asr` (a few seconds; Ember and 2101 share it, so check the journal for a call first).

## What was measured (73 LibriSpeech clips; clean / leading-quiet cut / 10 dB white noise; Parakeet v2 fp32 on CUDA)

| System | WER clean / cut / noisy | first 3 words wrong (clean) | p50 |
|---|---|---|---|
| v2, old VAD defaults | 3.45 / 4.14 / 8.71 % | 10/73 | 206 ms |
| **v2, padded VAD (live)** | **2.33 / 2.42 / 3.80 %** | **5/73** | 222 ms |
| v2, no VAD | 2.50 / 2.42 / 3.54 % | 7/73 | 147 ms |
| Parakeet v3, no VAD | 3.45 / 3.80 / 5.61 % | 11/73 | 147 ms |
| Whisper large-v3-turbo | 3.54 / 3.45 / 7.51 % | 9/73 | 613 ms |
| distil-large-v3.5 | 3.88 / 3.88 / 8.02 % | 11/73 | 576 ms |

Padded VAD under the production arena cap peaked at 3849 MiB against 3719 MiB for the old defaults, with equal latency. No-VAD was kept out for risk on long clips.

Capture side (headless Chrome with a fake mic playing the same 145 s speech at three levels, through the real getUserMedia / 16 kHz context / worklet chain, five constraint sets,
scored through the live VAD config): every condition landed at 2.3-3.6 % WER against 2.3-3.0 % for the unprocessed input, i.e. within 1-3 words of 303. The raw
(all-off) capture is sample-faithful. Browser auto-gain lifts a very quiet source from -51 to -23 dBFS and pushes a noisy one to full scale (peak 1.0), without a measurable WER change here.
This does **not** exercise a real microphone's echo or room: a test on JP's own phone is the one check still open.

## Not covered here

- Path B's own settings (speech-to-cli's VAD recorder, the Azure streaming route, the wake watcher) were not measured in this work; `CLAUDE.md` in this repo describes them.
- Ember's spoken wake-to-reply turn: only a recorded clip and a text turn were checked after the 09:09 restart (ha's report).

## Re-measuring after any change

- Bench: `bench_stt.py` and `HANDOFF.md` in `~/Projects/ha/scratch/stt-ab-20261215/`; run on the GPU bench host through the dreamteam GPU ledger (`dreamteam gpu claim`), never on the voice host's GPU. Results: the bench host, `~/work/stt-ab/ab-20261215.jsonl`.
- Capture harness (fake-mic Chrome, level and WER scoring): `capture-ab/` beside the bench, in `~/Projects/ha/scratch/stt-ab-20261215/` (has a README; `page.html`, `collector.py`, `run1.sh`, `matrix.sh`, `levels.py`, `score.py`).
- Quick live check: send a WAV (16 kHz mono) to the voice host on port 10300 with a Wyoming client and read `ASR RESULT` lines in `journalctl -u wyoming-onnx-asr` (text is not logged; only duration and character count).
