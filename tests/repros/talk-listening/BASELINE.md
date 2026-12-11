# `talk-listening` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `talk-listening` | #194 | `69d3553` | T1 (no `listening` in the reply window), T3 (no `State` property) fail; exits 2 before T4 (never reaches `listening`) |
