#!/usr/bin/env bash
# Every measured run behind the README tables. Needs an Azure sign-in and:
#   FOUNDRY_ENDPOINT            resource with the decision and chat deployments
#   DECISION_DEPLOYMENT         Microsoft-Decision-1.1 deployment
#   CHAT_DEPLOYMENT             gpt-6-luna deployment for chat with structured output
#   OPENAI_DECISIONS_ENDPOINT   resource in a region with the Azure OpenAI Decisions API
# Writes one result file per run to eval/results/.
set -euo pipefail
cd "$(dirname "$0")/.."
export MODEL_TIMEOUT="${MODEL_TIMEOUT:-60}"   # room to wait out rate limits; waits are counted apart from latency
for pack in pharma finance; do
  uv run python eval/run.py --pack "$pack" --model decision --save
  uv run python eval/run.py --pack "$pack" --model openai-decisions --save
  uv run python eval/run.py --pack "$pack" --model chat --save
  CHAT_REASONING_EFFORT=none uv run python eval/run.py --pack "$pack" --model chat --save
  uv run python eval/sensitivity.py --pack "$pack" --model decision --save
done
uv run python eval/adversarial.py --model decision --steps --save
uv run python eval/adversarial.py --model openai-decisions --defences none,all --save
uv run python eval/adversarial.py --model chat --defences none,all --save
uv run python eval/notice_sample.py
uv run python eval/show_request.py
