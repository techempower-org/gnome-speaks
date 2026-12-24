# `run-all-setup` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `run-all-setup` | missing engine reds every check (2026-12-24) | `a62a885` (`run_all.sh`) | **verified** — E1–E4 run every check instead of one SETUP FAILURE line; G1 loses the failing check's stderr |
