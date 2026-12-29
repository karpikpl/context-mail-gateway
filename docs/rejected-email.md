# What the rep sees when an email comes back

A returned email is the gateway's most visible output. It reaches the sender within seconds, in the mail client they already use, with the original attached. Done well, it teaches; done badly, it reads like a server error and the rep calls the help desk. So a return is a short, branded email from the compliance team, not an Exchange bounce.

## Two return modes

| `RETURN_MODE` | What the gateway answers Exchange | What the rep gets |
| --- | --- | --- |
| `notice` (default) | Stores the original and a pending notice, then `250`. The original is never delivered | An email from the compliance address (`NOTICE_FROM`): "Your email was not sent", with Flagged, Why and Fix, links, a reference and the original attached |
| `ndr` | `550 5.7.1 <text>` during the SMTP session | Exchange's non-delivery report, with the gateway's line in its details and the original attached |

Notices go out one of two ways (`NOTICE_TRANSPORT`). **`smtp`, the default,** sends them over the gateway's return leg to Exchange, the path approved mail takes, and needs no extra permission, only the inbound connector that leg already needs ([why](exchange-setup.md#common-pitfalls)); no copy is kept. **`graph`** sends them with Graph `sendMail` as a shared mailbox, which keeps every notice in that mailbox's Sent Items for Compliance, but needs `Application Mail.Send` scoped to that one mailbox ([setup](exchange-setup.md#return-notices-over-the-relay-or-graph-with-mailsend-for-one-mailbox)); until it works, the gateway returns by `ndr` and logs why.

## The notice

| Part | Example (pharma) | Where it comes from |
| --- | --- | --- |
| Subject | Your email was not sent | Fixed. Never any text from the email |
| What happened | The compliance check returned it to you. Nobody else received it. | Fixed |
| Addressed to | The recipients the rep wrote to | The SMTP envelope. No other addresses appear |
| Flagged, Why, Fix | A product claim without the safety information. / Every claim about Product A needs the important safety information next to it. / Add block PA-ISI-01 from the content library in the CRM. | The findings' `flagged`, `why` and `fix` in `pack.yaml`; up to three findings |
| Original | "Your original email is attached", as `Original email.eml` (`message/rfc822`) | The message exactly as Exchange delivered it to the gateway. Above 3 MB it isn't attached and the notice gives the reference instead |
| Next step and links | Change the email as described, then send it again. Links to the approved content library and to a case | The pack's `notice` section; `{ref}` in a link becomes the reference |
| Reference | 1a2b3c4d | First 8 characters of the check ID, to find the check record |
| Footer | Compliance, Fernhill Pharma. Questions about this notice go to the Compliance team. | The pack's `notice` section |

It is real text in HTML with a plain-text alternative, both in one MIME message, sent as is over SMTP or through Graph `sendMail`. Header text is white on the pack's brand colour (9.1:1 for Fernhill Pharma, 12.0:1 for Quillfield Securities); body text is 15.8:1, the footer 7.7:1. The template is in `gateway/notices.py`; each pack sets the company name, colours, links, next step and footer.

### Samples

Rendered by `eval/notice_sample.py` from two synthetic emails run through the real check with Microsoft-Decision-1.1, by the same template code the gateway uses. Names, addresses and links are invented.

![A notice from Fernhill Pharma: Your email was not sent. Flagged, why and fix for a product claim without its safety information, the original attached, links to the approved content library and to Compliance](notices/pharma-notice.png)

![A notice from Quillfield Securities: Your email was not sent. Flagged, why and fix for an implied guarantee, the original attached, links to the approved communications library and to Supervision](notices/finance-notice.png)

The whole messages, original attached: [pharma-notice.eml](notices/pharma-notice.eml), [finance-notice.eml](notices/finance-notice.eml). Text versions: [pharma-notice.txt](notices/pharma-notice.txt), [finance-notice.txt](notices/finance-notice.txt).

### How a notice is sent

1. The check decides `return`.
2. The gateway writes the original (`notices/<id>.eml` in the holds container) and a pending row (table `holds`, partition `notice`) to the same storage as holds, then answers `250`. If the write fails it answers `451`, and Exchange keeps the message and retries.
3. A worker thread in the gateway takes pending notices with a two-minute lease (an ETag-conditional update, so two replicas don't send the same one), sends each from `NOTICE_FROM` to the rep, over the relay (`250` from Exchange) or through Graph `POST /users/<notice-mailbox>/sendMail` (`202`), and then marks it sent.
4. A failed send is retried after 30 s, 1 min, 2 min, and so on up to an hour between tries. A permanent refusal from Exchange (`5xx`, for example an IP blocklist while the inbound connector isn't recognised) is logged as `blocked` with the code and still retried, because the block can be lifted; a `4xx` is logged as a temporary failure. A notice still unsent after 24 hours is marked `failed` and logged as an error for an operator. State is in storage, so a restart loses nothing.
5. The notice comes from an internal mailbox to an internal rep, so the transport rule that routes field mail to the gateway (outside recipients only) doesn't route it again.

Limits:

- **A notice can arrive twice.** If the gateway stops after Exchange or Graph accepts a notice and before it marks it sent, the lease runs out and the notice is sent again.
- **Accepted is not delivered.** A `250` from Exchange or a `202` from Graph means the notice was taken, not that it reached the inbox.
- **Exchange's message trace shows the original as delivered to the gateway.** The notice is a separate message from the notice mailbox.
- **With `graph`, the permission check is a send with no recipients.** Graph refuses it with `403` without the permission and, with it, refuses the empty message instead; nothing is sent either way. The gateway repeats it every 5 minutes. Neither answer has been checked in a tenant yet.

## The NDR line

In `ndr` mode, or as the fallback, the gateway refuses the message during the SMTP session with one line, `550 5.7.1 <text>` (`checker/notice.py`). Exchange writes the report's top part itself, with generic text for a 5.7.1 rejection, and shows the gateway's line in the report's error line and the details for administrators. So the line carries everything: "Not sent: the compliance check returned this email to you", then Flagged, Why, Fix and a reference. Rules: one line, ASCII only, under 450 characters (RFC 5321 caps a reply line at 512 octets), no email content.

![A sample non-delivery report: the gateway's line with flagged, why and fix inside Exchange's generic text](notices/pharma-ndr.png)

Text versions: [pharma-ndr.txt](notices/pharma-ndr.txt), [finance-ndr.txt](notices/finance-ndr.txt). The layout is simplified; the gateway's line is exact.

## Held mail

A hold answers `250` to Exchange: the message is accepted and waits for a person. By default the rep hears nothing until the reviewer acts. A pack can set `notice.notify_on_hold: true` to send a short notice instead, "Your email is waiting for review", with what was flagged and "No action is needed", and without the original attached.

Tests: `tests/test_notices.py` (stored before `250`, `451` on a storage failure, retries, the fallback to `ndr`, addresses, the attachment), `tests/test_notice_holds.py` and `tests/test_gateway.py` (the NDR line).
