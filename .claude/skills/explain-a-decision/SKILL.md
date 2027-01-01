---
name: explain-a-decision
description: "Explain why context-mail-gateway sent, returned or held one email, from its audit record or by replaying the email offline. Covers what the model saw, each score, the cut-offs applied and the route. Use when asked why an email was held or returned, what the model received, or to reproduce or audit a decision."
---

# Explain a decision

Two sources. Use the audit record when the email went through a running gateway. Use the offline replay when you have the email as a `.eml` file.

## A. From the audit record

1. Find the records. They are grouped by the SHA-256 of the email's `Message-ID`.

   ```bash
   # Through the officer API (needs a token in Azure; none with OFFICER_API_AUTH=off locally)
   curl -s --get "http://localhost:8080/api/audit" --data-urlencode "message_id=<Message-ID with angle brackets>"

   # From a file store (AUDIT_STORE=file): one folder per Message-ID hash
   ls "$AUDIT_DIR"/*/
   ```

2. Read the `checked` record in this order and say each part in plain words.

   | Field | What to say |
   | --- | --- |
   | `outcome`, `route` | What happened: `send`, `return`, or `hold` and which queue |
   | `reasons` | Each finding that set or affected the route: `source` is `approved` (approved text), `rules` (a fixed rule), `signal` (hidden or unreadable content) or `model`; `soft: true` is a close call |
   | `model.called` | `false` means a stage 0 finding held the email and the model was never asked |
   | `questions[].scores`, `.top`, `.cutoffs` | For each question, the model's probabilities and the cut-offs the code applied. At or above `return_at`: return. Between `hold_at` and `return_at`: hold. For `email_type`, a top score under `accept_threshold` means unsure, so hold. A choice question with `send_if` (the pharma pack's `own_words`) sends only when that option is at or above `at`; else the strictest other option at or above `floor` decides |
   | `flags` | Findings that stopped nothing (`flag_if_true`): the email was sent and listed for that queue to review afterwards |
   | `approved_blocks` | Approved texts found word for word (`matched`) and found edited (`changed`) |
   | `signals` | Tricks undone before the check, such as `base64_text` or `homoglyphs` |
   | `pack`, `questions_sha256`, `model.served_by` | The exact policy and model version that decided |

3. A later record with `event` `released`, `returned` or `rejected` is the reviewer's decision; `decided_by` says who.

4. The route rule: the strictest route among all reasons wins (`routes` in the pack, later is stricter), except that a sure `return` beats a `soft` hold. The code is `final_route` and `model_reasons` in `checker/routing.py`.

## B. Offline, from the email

1. Print exactly what the model would receive. No model is called.

   ```bash
   uv run python -m checker.show_model_input message.eml --pack pharma
   uv run python -m checker.show_model_input message.eml --pack pharma --request decision   # the whole request body
   ```

   It prints the text after approved-text masking, trick removal and redaction, the token map, and the signals. If it says "Stage 0 holds or returns this email, so the model is not called at all", the reason is a rule or a signal, not the model.

2. Get the reasons and the route with the mock model (plumbing only), or with the real model if `FOUNDRY_ENDPOINT` and `DECISION_DEPLOYMENT` are set and you are signed in to Azure (`MODEL=decision`).

   ```bash
   MODEL=mock uv run python - message.eml <<'PY'
   import sys
   from email import message_from_bytes, policy
   from pathlib import Path
   from checker.check import Checker

   v = Checker(pack="pharma").check_message(message_from_bytes(Path(sys.argv[1]).read_bytes(), policy=policy.default))
   print(v.outcome, v.route, "model called:", v.model_called)
   for r in v.reasons:
       print(f"  {r.source}:{r.id} -> {r.route}{' (close call)' if r.soft else ''}: {r.text}")
   for q, scores in v.answers.items():
       print(f"  {q}: " + ", ".join(f"{k} {p:.2f}" for k, p in sorted(scores.items(), key=lambda x: -x[1])[:3]))
   PY
   ```

## Check success

- You can name the reason that set the route, its source, and for a model reason the score and the cut-off it crossed.
- For a `.eml`, `show_model_input` ran without "internal error" and the text you quote is its output, not the original email.
- The explanation matches the record: same route, same pack version.

## Never

- Never present mock scores as the decision model's.
- Never paste the original email or the token map into a ticket, a log or a commit. Quote the redacted text only.
- Never explain a decision from memory of the pack: read the `cutoffs` in the record, because the pack may have changed since.
- The audit record holds no email text by design. Don't add any.
