#!/usr/bin/env bash
# Model comparison on the frozen test sets: one model, three runs of each set.
#   eval/compare_models.sh decision
#   CHAT_DEPLOYMENT=gpt-6-sol eval/compare_models.sh chat
#   CHAT_DEPLOYMENT=eval-gpt-5-nano CHAT_REASONING_EFFORT=low eval/compare_models.sh chat
# Needs FOUNDRY_ENDPOINT, DECISION_DEPLOYMENT for `decision`, and an Azure sign-in.
# Writes eval/results/<stamp>-<pack>-<set>-<kind>[-<deployment>]-run<N>.json; the packs are not changed.
set -euo pipefail
cd "$(dirname "$0")/.."
kind="$1"; runs="${RUNS:-3}"
export MODEL_TIMEOUT="${MODEL_TIMEOUT:-60}"
for n in $(seq 1 "$runs"); do
  uv run -q --extra azure python eval/run.py --pack pharma --model "$kind" --data packs/pharma/test.jsonl --save --tag "run$n" >/dev/null
  uv run -q --extra azure python eval/run.py --pack finance --model "$kind" --data packs/finance/test.jsonl --save --tag "run$n" >/dev/null
  uv run -q --extra azure python eval/run.py --pack pharma --model "$kind" --data packs/pharma/offers.jsonl --save --tag "run$n" >/dev/null
  echo "$kind ${CHAT_DEPLOYMENT:-} run $n done"
done
