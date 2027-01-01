# User guide: what senders and reviewers see

The gateway sits in the mail flow, so most people never see it. This page says what each role sees and does when it acts. The examples use the two invented companies of the included packs, Fernhill Pharma and Quillfield Securities.

Related pages: [operator guide](operator-guide.md), [sample scenarios](scenarios.md), [rejected email](rejected-email.md), [decision model](decision-model.md).

## Senders (the reps)

Nothing changes in how they write. They use Outlook on a laptop, a phone, or a Copilot draft; the check runs on the way out, after they press Send. Each email ends one of three ways:

| Outcome | What the sender sees |
| --- | --- |
| **Send** | Nothing. The email is delivered as written, usually within a second or two of the check |
| **Return** | A short email from the compliance address: "Your email was not sent", what was flagged, why, how to fix it, links to the approved content library and to a case, a reference, and the original attached. Nobody else received it. With `RETURN_MODE=ndr` the same reason arrives inside an Exchange non-delivery report instead |
| **Hold** | By default, nothing until the reviewer decides. A pack can send "Your email is waiting for review" with what was flagged and "No action is needed" |

A return happens only when the check is sure. A close call is held for a person, never returned.

The email still appears in the sender's Sent Items, because Outlook saves it at submit. The notice says it was not delivered.

**What a sender should do with a return:** read Flagged, Why and Fix; change the email as Fix says (for example "Add block PA-ISI-01 from the content library"), then send it again. The reference finds the check record if they want to ask Compliance.

**If the sender thinks the return is wrong:** they can appeal it once, from a screen that calls the [officer API](officer-api.md#post-apiappeals) with their question (for example a CRM's "Ask compliance" button). In notice mode the gateway keeps every returned email in the hold store, already decided, for this. The appeal puts the email in the reviewers' `appeal` queue with the question. A reviewer then releases it as written, or confirms the return, and the sender gets a notice with the reviewer's answer. Only the sender of the email can appeal it, and only a returned one.

What gets an email returned or held, by pack:

| Pack | Examples |
| --- | --- |
| `pharma` | Any statement about a medicine in the rep's own words, an approved block that was edited, a claim without its medicine's safety text or prescribing information link, approved text for two medicines in one email, a comparison, a risk played down, a medical question answered by the rep, a side effect a patient had (in the rep's words or in the quoted thread), a patient identifier. An offer of value is sent and flagged for Compliance |
| `finance` | An implied guarantee, past performance implied to recur, risk played down, cherry-picked performance, moving to a personal phone, a buried customer complaint, a recommendation, a gift |

Some things are always held for a person, without a model call: hidden text, files and images the gateway can't read, encoding tricks, and text addressed to a model.

## Reviewers (compliance officers)

A reviewer sees a held email as **redacted text**: names with a title, email addresses, phone numbers and ten-digit IDs are replaced by tokens. With it come the queue, when it arrived and the reasons (what was flagged, why, and what the rep should change). Who it is from and to depends on where the reviewer reads it: through the [officer API](officer-api.md), which a CRM or review screen calls with the `Holds.Review` role, the reviewer also sees the sender's address and the recipients' names and addresses, because that role can release the email to them; the command line (`list`) gives only how many recipients.

The model never sees an address. It reads the same redacted text, with the email addresses in the subject and body already replaced by tokens, and it is never given the sender's or the recipients' addresses. `python -m checker.show_model_input <file.eml>` prints what it receives.

| Action | What it does |
| --- | --- |
| **Release** | Relays the held message to Exchange, as written. The hold stays pending if delivery fails |
| **Return** | Not delivered; the sender gets a notice with the reviewer's reason and the original attached (officer API) |
| **Confirm return** | For an appeal: the email stays returned, and the sender gets a notice with the reviewer's answer to their question (officer API) |
| **Reject** | Closes the hold. The message is never delivered |
| **Reveal** | Shows the original. Needs a reason; who, when and why are recorded on the hold and in the log. An empty reason is refused |

An appeal arrives in the `appeal` queue with the sender's question, how the email was returned first (by the check, or by a reviewer with their reason) and the check's original reasons. **Release** on an appeal relays the email exactly as it was returned.

In this repo the reviewer's screen is a command (`python gateway/admin.py list | release | reject | reveal`); there is no officer UI. A CRM or case tool can build its screen over the same store. See [exchange-handoff.md](exchange-handoff.md#holds-list-release-reject-reveal).

Redaction is pattern based. Names after a title, email addresses, phone numbers and ten-digit IDs are replaced, for the model and for the reviewer. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Identifiers in other formats get through.

## Recipients

They receive approved mail from the sender's own address, through the organisation's own Exchange outbound path. They never see a notice or a hold. A returned or rejected email never reaches them.

## Exchange administrators

They own the transport rule and the connectors, which `azd` never sets. What to set, why, and the pitfalls: [exchange-setup.md](exchange-setup.md). The values to collect from a deployment and the smoke test: [exchange-handoff.md](exchange-handoff.md).
