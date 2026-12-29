# What the rep sees when an email comes back

A returned email is the gateway's most visible output. It reaches the sender within seconds, in the mail client they already use, with the original attached. Done well, it teaches; done badly, it reads like a server error and the rep calls the help desk.

## How it works

1. The check decides `return`: an edited approved block, a claim without its safety or risk text, or a finding the pack marks as something the rep can fix (a product claim in their own words, a promise about returns).
2. The gateway refuses the message during the SMTP session with one line: `550 5.7.1 <text>` (`checker/notice.py`).
3. Exchange Online fails the message and sends the rep a non-delivery report (NDR) with the original attached.

Exchange writes the NDR's top part itself, with generic text for a 5.7.1 rejection. The gateway's line appears in the report's error line and in the details for administrators ("Remote server returned '550 5.7.1 ...'"). A real report from a test tenant (28 Dec 2026, a test listener rather than this gateway) showed the listener's text that way. So the line has to carry everything:

| Part | Example (pharma) | Where it comes from |
| --- | --- | --- |
| What happened | Not sent: the compliance check returned this email to you. | Fixed |
| Flagged | A claim about Product A in your own words. | The finding's `flagged` text in `pack.yaml`; up to three findings |
| Why | Claims about a medicine must use approved wording so they match the label. | `why` |
| Fix | Replace the sentence with an approved claim from the content library in the CRM. Then send it again. | `fix` |
| Reference | Ref 1a2b3c4d | First 8 characters of the check ID, to find the check record |

Rules for the line: one line, ASCII only, under 450 characters (RFC 5321 caps a reply line at 512 octets), and no email content, only the finding. Tests: `tests/test_notice_holds.py`, `tests/test_gateway.py`.

## Samples

Rendered by `eval/ndr_sample.py` from two synthetic emails run through the real check with Microsoft-Decision-1.1. The layout is simplified; the gateway's line is exact.

![A sample non-delivery report for a pharma email with a product claim in the rep's own words](ndr/pharma-returned.png)

![A sample non-delivery report for a finance email with an implied guarantee](ndr/finance-returned.png)

Text versions: [pharma-returned.txt](ndr/pharma-returned.txt), [finance-returned.txt](ndr/finance-returned.txt).

## Held mail is different

A hold answers `250` to Exchange: the message is accepted and waits for a person, so the rep gets no NDR. This repo has no notice for holds.
