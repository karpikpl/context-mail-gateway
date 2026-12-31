# AGENTS.md

Instructions for coding agents working in this repository. People should start with [README.md](README.md) and [docs/code-tour.md](docs/code-tour.md).

## What this repo is

A reference implementation of a pre-delivery email check for Exchange Online. Exchange routes outbound mail to an SMTP gateway. The gateway reads the email as the recipient would, runs fixed rules, asks a decision model on Azure AI Foundry typed questions, and then sends the email, returns it to the sender with the reason, or holds it for a person. It goes with a white paper; it is not a product.

| Path | What |
| --- | --- |
| `gateway/` | SMTP front, delivery, hold store, notices, officer API, audit record |
| `checker/` | Extract, approved text, stage 0 rules, redaction, model clients, routing |
| `packs/` | Policy as data: questions, cut-offs, approved text, labelled emails. `pharma` (Fernhill Pharma) and `finance` (Quillfield Securities), both invented |
| `eval/` | Evaluation, tuning, adversarial set, result files |
| `infra/` | Bicep for `azd up`, and Exchange scripts an administrator runs |
| `tests/` | Mock model, no Azure, a few seconds |
| `docs/code-tour.md` | The code in the order an email meets it. Read it before changing behaviour |

## Build and test

```bash
uv sync                    # Python 3.11 or later
uv run ruff check .        # lint
uv run pytest -q           # mock model, no Azure
uv run python eval/run.py --pack pharma --model keywords --data packs/pharma/test.jsonl   # offline eval
uv run python eval/adversarial.py --model mock                                            # offline eval
```

All of these must pass before a push. CI runs the same commands (`.github/workflows/ci.yml`). Seven TLS tests are skipped where Python doesn't link OpenSSL as a shared library; that is expected outside the container image.

Run it: `MODEL=mock TLS_MODE=off uv run python -m gateway` (SMTP on 2525). See the skill `run-gateway-locally`.

## Conventions

- Python 3.11, standard library first, few dependencies. Azure packages are imported inside the functions that need them, so mock mode needs none.
- Line length 160. Ruff rules E, F, W, B and S.
- Docstrings and comments say why, in plain words. British spelling in code (`normalise`, `defences`).
- Tests are named as sentences: `test_model_down_is_a_temporary_failure`.
- Settings are environment variables, read in the `*_from_env` functions and `main`. The full list is in `docs/code-tour.md`.
- Docs are plain: short sentences, no em dashes, every number with a result file or a test behind it.
- Docs, comments and skills describe what the code does today. A measurement carries its date and commit, nothing else about the past.

## Rules that must not be broken

1. **Fail closed.** A new failure path answers `451` and sends nothing. Never add a path that sends an email when the check, the audit write, the hold write or the relay failed. Add a test that proves it.
2. **The model never picks the route.** It returns probabilities; `checker/routing.py` applies the pack's cut-offs.
3. **No private data.** Invented companies, people, addresses and hosts only (`*.example`). No real email, names, tenant or subscription IDs, host names, IP addresses or keys, in code, tests, docs, packs, result files or commit messages. A company's own pack stays in its own private registry (`PACK=oci://...`).
4. **No email text in logs, check records, audit records or result files.** IDs, routes, scores and timings only.
5. **Test sets are frozen.** Tune on `packs/*/emails.jsonl` only. Never tune on, or edit labels in, `packs/*/test.jsonl` to make a number better.
6. **Tests before push.** Lint, tests and the offline evals above, all green.
7. **Never deploy or change Exchange without being asked.** `azd up`, Container Apps changes and anything in `infra/exchange/` need a person's explicit request. The Exchange scripts are run by an Exchange administrator.
8. **No history in public text.** Describe current behaviour only, in docs, comments, skills and messages to users. Never write "until now", "previously", "no longer", "re-run", "used to", a version it "was fixed in", or "before ... now". History lives in git.
9. **Don't weaken a default.** `TLS_MODE=require`, `OFFICER_API_AUTH=entra` and `DEFENCES=all` stay the defaults. `off` values are for local tests only.

## Skills

Step-by-step skills for common tasks are in `.claude/skills/<name>/SKILL.md`, in the open Agent Skills format ([agentskills.io](https://agentskills.io/specification): YAML front matter with `name` and `description`, then Markdown).

Who loads them from there (vendor docs, checked 31 Dec 2026):

- Claude Code loads project skills from `.claude/skills/` only.
- GitHub Copilot loads project skills from `.github/skills`, `.claude/skills` or `.agents/skills`.
- In VS Code, the Claude harness reads `.claude/skills/`; the Copilot harness documents `.github/skills/`. If your editor doesn't list these skills, copy or link the folder to `.github/skills/`.
- Any other agent that reads this file can open a `SKILL.md` and follow it as plain instructions.

One folder, so there is one copy to keep right.

| Skill | Use it to |
| --- | --- |
| `run-gateway-locally` | Start the gateway and the officer API in mock mode and send a test email |
| `explain-a-decision` | Say why an email was sent, returned or held: what the model saw, the scores, the cut-offs, the route |
| `review-held-mail` | List, read, release or return held mail through the officer API |
| `write-a-pack` | Write or extend an industry pack, with the two public packs as examples |
| `add-a-rule-with-a-test` | Add a stage 0 rule to a pack and a test that proves it |
| `run-an-evaluation` | Run an evaluation and compare it with a same-day repeat |
| `deploy-to-azure-and-exchange` | Deploy with `azd` and hand over to Exchange: connectors, transport rule, certificate |
