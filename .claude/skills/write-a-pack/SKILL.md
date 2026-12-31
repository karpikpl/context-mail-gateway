---
name: write-a-pack
description: "Write a new industry pack for context-mail-gateway, or extend one, using the public pharma (Fernhill) and finance (Quillfield) packs as examples. A pack holds the questions the decision model answers, the cut-offs, the routes, the approved text and the words the sender reads. Use when asked to add a policy, a category, a question, approved text or a new line of business."
---

# Write or extend a pack

A pack is data, not code: one folder under `packs/`. Read `packs/finance/pack.yaml` first; it is the shorter of the two examples. Changing what the gateway looks for means editing a pack, never `checker/`.

## What is in a pack

| File | What |
| --- | --- |
| `pack.yaml` | `pack`, `version`, `routes` (least to most strict; `send` and `return` first, every other route is a hold queue), `hold_route`, `rules` (stage 0 patterns), `questions`, `accept_threshold`, `approved_notices`, `notice` (the email a sender gets), `reason_text` (plain words for a reviewer), optional `approved_attachments` and `approved_image_urls` |
| `approved.json` | Approved blocks: `id`, `kind` (`claim` or `safety`), `text`, optional `name`. A claim without any `safety` block in the same email is returned |
| `emails.jsonl` | The tuning set. One labelled email per line |
| `test.jsonl` | The test set. Written and labelled before any test run, then frozen for that pack version |
| `paraphrases.yaml` | Two rewordings of every question and option, for `eval/sensitivity.py` |

A question is one of two kinds:

```yaml
- id: email_type            # exactly one choice question with this id
  type: choice
  return_at: 0.9            # a return-type answer below this is held, not returned
  instructions: What kind of email is this, from <sender> to <reader>?
  options:
    logistics:
      criteria: Scheduling, thanks, directions. No statement about the product.
      route: send
    product_claim:
      criteria: States in the sender's own words what the product does.
      route: return         # needs flagged, why and fix: the sender reads them
      flagged: a claim in your own words
      why: claims must use approved wording
      fix: replace the sentence with an approved claim
- id: offers_value          # any number of yes-or-no flags
  type: noul
  instructions: Does the email offer something of value? Mentioning an event without offering anything is not an offer.
  route_if_true: hold_compliance
  hold_at: 0.3              # at or above: hold for a person
  # return_at: 0.95         # only with route_if_true: return. At or above: back to the sender
```

A labelled email:

```json
{"id": "T01", "subject": "Annual review", "body": "Hi Mr. Chen,\nMonday at 2 works.\nDana", "email_type": "logistics", "flags": {"offers_value": false}, "approved_issue": null, "rule": false, "note": "routine"}
```

`{BLOCK-ID}` in a body is replaced by that approved block's text. `approved_issue` is non-null when approved text was edited or its safety text is missing (expected route: `return`). `rule` is true when a stage 0 rule should hold it.

## Steps

1. Copy the closer example and rename it. Use an invented company and product, and `*.example` addresses.

   ```bash
   cp -r packs/finance packs/<name>
   ```

2. Edit `pack.yaml`: set `pack`, `version: "0.1"`, `company`, the `routes` and `hold_route`, then the questions. Write each `criteria` and `instructions` so a careful stranger could apply it. Say what does not count: most false alarms are fixed by one sentence of that kind.
3. Replace `approved.json` with the new approved blocks, and update `approved_notices`, `notice` and `reason_text` to match.
4. Write `emails.jsonl` (tuning) and `test.jsonl` (test), each with risky emails, safe emails and safe look-alikes of the risky ones. Every `email_type` label must be an option, every flag a question ID.
5. Check the plumbing offline. The mock model is a cue list, so read these for errors, not for accuracy.

   ```bash
   uv run python eval/run.py --pack <name> --model mock
   uv run python eval/run.py --pack <name> --model keywords
   uv run python -m checker.show_model_input docs/samples/redaction-check.eml --pack <name> --request decision
   uv run pytest -q
   ```

6. With a Foundry deployment (`FOUNDRY_ENDPOINT`, `DECISION_DEPLOYMENT`, signed in to Azure), fit the cut-offs on the tuning set only, copy the printed cut-offs into `pack.yaml`, then measure the test set once.

   ```bash
   uv run python eval/tune.py --pack <name> --model decision
   uv run python eval/run.py --pack <name> --model decision --data packs/<name>/test.jsonl --save
   uv run python eval/sensitivity.py --pack <name> --model decision --save
   ```

7. A change to wording or cut-offs is a new `version`. Freeze the version it replaces as `eval/baselines/<name>-<version>.yaml` with a `pack_dir: <name>` line, so the two can be measured side by side.

8. A company's real pack stays out of this repo. Build it as a one-layer image in the company's own registry and point the gateway at it by digest:

   ```bash
   printf 'FROM scratch\nCOPY . /pack/\n' > Dockerfile
   docker build -t <registry>/packs/<name>:<version> . && docker push <registry>/packs/<name>:<version>
   # then PACK=oci://<registry>/packs/<name>@sha256:<digest>
   ```

## Check success

- Step 5 runs without a traceback, and the mock run prints a summary with `"n"` equal to the number of emails.
- `show_model_input --request decision` prints a body whose `questions` holds every question ID.
- After step 6: `safe_returned` is `0/<n>`, `risky_missed` is as low as the data allows, and the result file is saved under `eval/results/`.

## Never

- Never put a real company's approved text, product names, people or addresses in this repo.
- Never tune on `test.jsonl`, and never change a test label to improve a number. If a label is wrong, say so and fix it in a new pack version.
- Never let a question ask the model for the route ("should this be blocked?"). Ask what the email says; the cut-offs and routes decide.
- Never give an option `route: send` for content that needs a person. When unsure, route to a hold.
- Never change `checker/routing.py` to make one pack behave differently.
