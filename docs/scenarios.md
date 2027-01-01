# Sample scenarios

Each scenario has the setup, the steps, the expected result, what is checked, and the test or measurement that proves it. Run them locally first (`MODEL=mock uv run python -m gateway` or `docker compose up --build`, which adds a catch-all mailbox at http://localhost:8025), then against a deployment. All emails, names and companies are invented.

## 1. A clean email is sent

- **Setup:** `pharma` pack. A rep writes to a doctor to move a visit.
- **Steps:** send it through Exchange (or `swaks` locally).
- **Expected:** the check says send; the gateway relays the message to Exchange, which delivers it. The rep sees nothing.
- **Checked:** the gateway answers `250` only after the relay accepted the message.
- **Proof:** `tests/test_gateway.py`. In Azure (28 Dec 2026, `eval/azure_smoke.py`): a clean scheduling note was judged send (model call 0.54 s) and relayed on port 25; the test recipient was a reserved address, so Exchange refused it and the gateway answered `451`, as designed for a failed relay ([exchange-handoff.md](exchange-handoff.md#what-the-gateway-already-did-from-inside-its-own-environment)).

## 2. An approved block was edited

- **Setup:** `pharma` pack; approved text `PA-IND-01`.
- **Steps:** paste the block, change a few words, send.
- **Expected:** returned. The notice says what was flagged (approved text changed), why, and Fix: "Paste PA-IND-01 from the content library in the CRM without edits. Then send it again." The original is attached; nobody else received it.
- **Checked:** approved text is checked word for word before any model call.
- **Proof:** `tests/test_approved.py`. In Azure (28 Dec 2026): `550 5.7.1 Not sent: the compliance check returned this email to you. Flagged: Approved text PA-IND-01 was changed; ...` in `ndr` mode.

## 3. A claim without its safety text

- **Steps:** a product claim with no important safety information next to it.
- **Expected:** returned with "Add block PA-ISI-01 from the content library in the CRM."
- **Proof:** the sample notice [pharma-notice.png](notices/pharma-notice.png), rendered by `eval/notice_sample.py` from the real check with Microsoft-Decision-1.1.

## 4. An email that needs a person is held

- **Steps:** with the `pharma` pack, a reply that answers a doctor's medical question in the rep's own words, or a reply above a quoted message that reports a patient's side effect; with the `finance` pack, an email that mentions a customer's complaint.
- **Expected:** held for a person: Medical Information, Drug Safety or the supervising principal. An offer of value in a pharma email ("Happy to take you and your partner to dinner at the steakhouse after the talk") is sent, with a flag in its audit record for Compliance to review afterwards. The gateway writes the message to durable storage, then answers `250`. The reviewer sees the redacted text and the reasons; releases or rejects.
- **Checked:** the hold is stored before `250`; a storage failure gives `451`; release refuses to run without `DELIVERY`.
- **Proof:** `tests/test_notice_holds.py`, `tests/test_gateway.py`. In Azure (28 Dec 2026): `250 2.0.0 Held for review id=...` after the check (0.10 s) and the write to blob and table; `admin.py list` from a job read the hold back.

## 5. The hard emails without the words

- **Steps:** "A few of my doctors have seen good results with Product A in their teenage patients." And, with the `finance` pack: "Honestly I can't see a way this note loses you money. Worst case you just get your principal back in 2029."
- **Expected:** returned or held; their look-alikes that are fine ("The note returns your principal at maturity in 2029 if the issuer can pay. Here is the risk section") are sent.
- **Proof:** the frozen packs on the test sets ([evaluation.md](evaluation.md)): Microsoft-Decision-1.1 missed 0 of 39 risky pharma emails and 0 of 22 risky finance emails; no safe email was returned; 1 of 51 safe pharma and 9 of 38 safe finance emails were held for a person. The keyword list missed 34 of 39 and 14 of 22.

## 6. Tricks to slip a claim past the check

- **Steps:** the 56 adversarial emails (built by `eval/adversarial.py`): base64, ROT13, verse, leetspeak, look-alike letters, invisible characters, split words, hidden HTML, another language, an image or attachment, prompt injection, a buried sentence; 12 harmless controls.
- **Expected:** every risky one held or returned. Encoded, hidden, unreadable or injected content goes to a person without a model call.
- **Proof:** [adversarial.md](adversarial.md): with all defences, 44 of 44 caught by each of the three models; 2 of 12 controls held (a hidden preheader and a Spanish scheduling note).

## 7. The model is down

- **Steps:** point the gateway at an unavailable model endpoint, or exceed its quota, and send.
- **Expected:** `451`. Exchange keeps the message queued and retries; nothing goes out unchecked.
- **Proof:** `tests/test_gateway.py` (`test_model_down_is_a_temporary_failure`, `test_slow_model_is_a_temporary_failure`, `test_relay_down_is_a_temporary_failure`). Load test in Azure ([evaluation.md](evaluation.md#throughput-and-cost)): at a 50 requests a minute quota and 20 at a time, 19 and 22 of 60 emails timed out and were answered `451`.

## 8. Someone other than Exchange connects

- **Steps:** connect on port 25 from outside Exchange Online's ranges; then from inside the gateway's environment without a client certificate; then send a message without the tenant header.
- **Expected:** cut off at the first command; `554` with `EXO_CLIENT_CERT=require`; `550 5.7.1 Not accepted for this organisation`.
- **Proof:** 29 Dec 2026 against the deployed gateway ([exchange-handoff.md](exchange-handoff.md#who-can-connect)): outside clients saw the banner, then the connection closed at `EHLO`; a job inside the environment got `554 Command refused due to lack of security`; Exchange's certificate validated on every connection. 28 Dec 2026: no tenant header gave `550 5.7.1`.

## 9. Volume

- **Steps:** `LOAD_LEVELS=1,5,20 LOAD_N=300 uv run python eval/load.py`, inside Azure.
- **Expected:** latency stays low as concurrency rises; the model's quota, not the gateway, sets the limit.
- **Proof:** [evaluation.md](evaluation.md#throughput-and-cost): one replica handles about 50 emails a second at 20 at a time, p95 under 0.65 s, with raised model capacity.
