# `rule-mechanisms` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `rule-mechanisms` | #205 | `69d3553` + red controls | **no historical red in-repo** — the fixed scratch paths of 2026-09-06 predate the suites' move into the repo (`3dcb8fe`, which scans clean: 59 files). Red controls instead, each verified on `69d3553`: one `console.debug(` in extension.js turned into `log(` → A fails; `proc.kill()` removed from `_reap_recorder` → B fails; `PLANTED = "/var/tmp/shared-state"` appended to `isolation.py` → C fails (3 violations, rc=1). Every detector also runs its own planted sample first; a miss is exit 2 |
