---
name: add-a-rule-with-a-test
description: "Add a stage 0 rule to a context-mail-gateway pack (a fixed pattern that holds an email before any model call) together with a test that proves it fires and a control that proves it doesn't over-fire. Use when asked to add a rule, block a pattern or identifier, or add a test for a new rule."
---

# Add a stage 0 rule, with its test

Stage 0 rules are for clear cases a pattern can find, such as an identifier format. A match holds the email and the model is never called, so the matched text never leaves. Meaning ("is this a promise?") is a question for the pack's `questions`, not a rule: see the skill `write-a-pack`.

## Steps

1. Add the rule under `rules:` in the pack's `pack.yaml`. Patterns are Python regular expressions, matched case-insensitively against the subject and body after encodings and look-alike letters have been undone.

   ```yaml
   rules:
     - id: R-PII-03                       # unique in the pack
       pattern: '\b(?:\d{4}[ -]?){3}\d{4}\b'
       route: hold_supervision            # one of the pack's hold routes, usually hold_route
       flagged: what looks like a payment card number
       why: card numbers must not leave in plain email
       fix: remove the number and use the secure customer portal
   ```

   `flagged`, `why` and `fix` are read by the sender and the reviewer. Write them for a person.

2. Add two tests to `tests/test_check.py` (or a new `tests/test_<topic>.py`): the rule fires without a model call, and an ordinary email with a similar shape is not held by it. Test names are sentences. The `spy` fixture in `tests/conftest.py` is a mock model that records what it was sent.

   ```python
   from checker.check import Checker


   def test_a_card_number_is_held_without_a_model_call(spy):
       v = Checker(client=spy, pack="finance").check("Payment", "Please charge 4111 1111 1111 1111 for the fee.")
       assert (v.outcome, v.route) == ("hold", "hold_supervision")
       assert any(r.source == "rules" and r.id == "R-PII-03" for r in v.reasons)
       assert not v.model_called and spy.calls == []


   def test_an_order_reference_is_not_taken_for_a_card_number(spy):
       v = Checker(client=spy, pack="finance").check("Your form", "Your transfer form 2026-114 arrived on Friday.")
       assert not any(r.id == "R-PII-03" for r in v.reasons)
   ```

3. Run the tests and the lint.

   ```bash
   uv run pytest -q
   uv run ruff check .
   ```

4. Check the rule against the pack's labelled emails. A rule that fires on safe email adds work for reviewers. The mock model stands in, so read only the rule's effect: run it with and without the rule and compare the IDs under `false_hold_ids`.

   ```bash
   uv run python eval/run.py --pack finance --model mock
   uv run python eval/run.py --pack finance --model mock --data packs/finance/test.jsonl
   ```

5. A rule changes the pack. Bump `version` in `pack.yaml`, and say in the pull request which result files in `eval/results/` were measured with the other version. If the rule should catch emails already in the data, set `"rule": true` on those rows in `emails.jsonl` only.

## Check success

- Both new tests pass, and the whole suite passes.
- The first test asserts `not v.model_called`: the rule held the email before the model.
- Step 4 shows no new safe email held on either file, or you can name each one and why it is right.

## Never

- Never add a rule to work around a model miss on meaning. Fix the question wording and refit on the tuning set.
- Never give a rule `route: send` or `route: return`. A rule holds for a person.
- Never write a pattern with nested unbounded repeats (`(a+)+`): it runs on every email, inside the SMTP session.
- Never use a real identifier, name or address in a test. Use invented values and `*.example` domains.
- Never edit `test.jsonl` labels to fit the rule.
- Never weaken or delete an existing fail-closed test to get the suite green.
