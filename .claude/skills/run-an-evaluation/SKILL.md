---
name: run-an-evaluation
description: "Run a context-mail-gateway evaluation on a pack's labelled emails and compare it with a same-day repeat, so run-to-run variation is told apart from a real change. Covers the offline keyword and mock runs, model runs against Azure AI Foundry, and comparing two result files. Use when asked to evaluate, measure, re-run the tables, compare models or pack versions, or check that a change didn't move results."
---

# Run an evaluation and compare it with a same-day repeat

`eval/run.py` runs the same `Checker` the gateway runs over a pack's labelled emails. Method and current numbers: `docs/evaluation.md`.

## Steps

1. Offline first. These need no Azure and reproduce the keyword rows of the README.

   ```bash
   uv run python eval/run.py --pack pharma --model keywords --data packs/pharma/test.jsonl
   uv run python eval/run.py --pack finance --model keywords --data packs/finance/test.jsonl
   uv run python eval/adversarial.py --model mock
   ```

   `--model mock` runs a cue list in place of the model. It tests the scoring code, not a model.

2. For a model run, set the deployment and sign in. The identity needs Cognitive Services User on the Foundry resource.

   ```bash
   uv sync --extra azure
   az login
   export FOUNDRY_ENDPOINT=https://<foundry-resource>.services.ai.azure.com
   export DECISION_DEPLOYMENT=<decision-deployment>
   ```

3. Run it and save the result. Without `--data` the tuning set (`emails.jsonl`) is used; pass `test.jsonl` for the test set.

   ```bash
   uv run python eval/run.py --pack finance --model decision --data packs/finance/test.jsonl --save
   ```

   It prints the summary and `saved eval/results/<UTC time>-finance-test-decision.json`.

4. Run the same command again as the repeat: same code, same pack, same data, same day. The file name carries the time to the minute, so wait a minute first, or the repeat overwrites the first file. Then mark it:

   ```bash
   mv eval/results/<second file>.json eval/results/<second file, with -repeat before .json>
   ```

5. Compare the two files, email by email.

   ```bash
   uv run python - eval/results/<first>.json eval/results/<repeat>.json <<'PY'
   import json, sys
   a, b = (json.load(open(p)) for p in sys.argv[1:3])
   ra, rb = ({e["id"]: e["route"] for e in r["per_email"]} for r in (a, b))
   moved = sorted(i for i in ra if ra[i] != rb.get(i))
   print(f"routes that differ: {len(moved)} of {len(ra)}", moved)
   for k in ("risky_missed", "risky_returned", "risky_held", "safe_returned", "safe_held", "held_share"):
       print(f"{k:16} {a['summary'].get(k)}  |  {b['summary'].get(k)}")
   PY
   ```

6. Read it this way. The number of routes that differ between a run and its repeat is the noise. A difference between two packs, two models or two commits counts as a change only when it is larger than that. The decision model gave 0 of 60 on both packs in the recorded repeats; the general models did not.

7. To compare a change (new wording, a new pack version, a code change), run before and after on the same day, each with its repeat, and use the same snippet across them. Frozen pack versions for comparison are in `eval/baselines/`: `--pack eval/baselines/finance-0.2.yaml`.

8. If a number in `README.md` or `docs/evaluation.md` changes, update it in the same change and name the result file it comes from. `uv run python eval/report.py --list` prints the tables and the files behind them.

Runs from inside Azure (`eval/azure_eval.py` as a Container Apps job, for latency without a laptop's network) and the load test (`eval/load.py`) change or use deployed resources. Do them only when a person asks.

## Check success

- Step 1 prints a JSON summary with `"n": 60` for each test set, and the adversarial run ends without a traceback.
- Step 3 ends with `saved eval/results/...json`, and in the summary `parse_failures` and `unavailable` are both 0.
- Step 5 prints one line of differing routes and six summary lines for both files.
- You can state the noise (routes that differ in the repeat) next to any difference you report.

## Never

- Never tune wording or cut-offs on `test.jsonl`, and never edit its labels. Tune with `eval/tune.py`, which reads `emails.jsonl` only.
- Never report a difference without its same-day repeat.
- Never quote a mock or keyword number as the decision model's.
- Never add email text to a result file. They hold IDs, routes, probabilities, tokens and timings.
- Never delete or rewrite result files that a table in the docs cites. Add new ones.
- Never read these numbers as a rate on real mail: every email and label is synthetic.
