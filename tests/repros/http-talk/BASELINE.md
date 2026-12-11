# `http-talk` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `http-talk` | #196 | `69d3553` | **verified** — the tree has no `talk_seam`; reported as the failure without serving a request. With only the D-Bus `talk()` fix reverted, K9 goes red: `talk()` called `stop()` inside `_talk_lock`, which `stop()` takes again (deadlock) |
