# Contributing

This is a reference implementation that goes with a paper. Small fixes and clear bug reports are welcome; large features are better discussed in an issue first.

## Set up and check

```bash
uv sync                 # Python 3.11 or later; installs the test and lint tools
uv run ruff check .     # lint: pycodestyle, pyflakes, bugbear and the bandit security rules
uv run pytest           # mock model, no Azure, a few seconds
```

CI runs the same three commands on Python 3.11 and 3.13, runs the tests again on the image's Python (where the TLS session tests are not skipped), builds `infra/main.bicep`, builds the container image, and runs the offline evals. A pull request needs all of them green.

## Rules of the house

- **Fail closed.** A new failure path must answer `451` and send nothing. Add a test that proves it.
- **The model never picks the route.** It returns probabilities; `checker/routing.py` applies the pack's cut-offs.
- **Test sets are frozen.** `packs/*/test.jsonl` are measured once per pack version. Tune on `packs/*/emails.jsonl` only, and say in the pull request which result files a change makes stale.
- **No email text in logs or result files.** IDs, routes, scores and timings only.
- **Invented data only.** No real email, names, addresses, tenant IDs or host names, in code, tests, docs or issues.
- **Every number in the docs has a result file or a test behind it.** If you change a number, change its source in the same pull request.

## Security problems

See [SECURITY.md](SECURITY.md). Please report them privately, not in an issue.
