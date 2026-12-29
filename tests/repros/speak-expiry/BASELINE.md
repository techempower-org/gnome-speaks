# `speak-expiry` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `speak-expiry` | expiry on a queued utterance (Sen 2026-12-27, Flow 6960b195) | `b528add` | **verified** — 12 checks fail in X1–X6 (X7 added later): every malformed expiry is accepted (200), a past one is queued and played, items held by a dictation or a pause play late, GET /queue has no `expired` count, `enqueue_speech` has no `expires_at`. Perturbations on the fix: without the dequeue check X7 fails, without the hold sweep X3 fails |
