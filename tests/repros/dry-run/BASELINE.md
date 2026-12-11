# `dry-run` — baseline

The pinned SHA(s) this suite discriminates against and what fails there.
`tests/repros/gen_readme.sh` collects the table rows below (every line that
starts with `| ` except the header and separator) into the generated block in
`tests/repros/README.md` — edit THIS file, then run the generator. Pin SHAs,
never branch names (see README, "Baselines are pinned SHAs").

| suite | issue / PR | baseline | expected there |
|---|---|---|---|
| `dry-run` | #203 (lexicon#54 no_dry_run) | `69d3553` | **verified** — the tree has no `preview_queue`; reported as the failure without serving a request (2026-12-11, exit 1) |
