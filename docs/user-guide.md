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

What gets an email returned or held, by pack:

| Pack | Examples |
| --- | --- |
| `pharma` | A claim in the rep's own words, an unapproved use or patient group, an approved block that was edited, a claim without its safety text, a comparison, an offer of value, access and pricing, a medical question answered by the rep, a patient identifier |
| `finance` | An implied guarantee, past performance implied to recur, risk played down, cherry-picked performance, moving to a personal phone, a buried customer complaint, a recommendation, a gift |

Some things are always held for a person, without a model call: hidden text, files and images the gateway can't read, encoding tricks, and text addressed to a model.

## Reviewers (compliance officers)

A reviewer sees a held email as **redacted text**: names with a title, email addresses, phone numbers and ten-digit IDs are replaced by tokens. With it come the queue, when it arrived and the reasons (what was flagged, why, and what the rep should change). Who it is from and to depends on where the reviewer reads it: through the [officer API](officer-api.md), which a CRM or review screen calls with the `Holds.Review` role, the reviewer also sees the sender's address and the recipients' names and addresses, because that role can release the email to them; the command line (`list`) gives only how many recipients.

The model never sees an address, and it sees fewer names than the reviewer: its text also has the names from the headers, after a greeting and in a signature replaced, wherever they appear, and common first names anywhere, and it is never given the sender's or the recipients' addresses. `python -m checker.show_model_input <file.eml>` prints what it receives.

| Action | What it does |
| --- | --- |
| **Release** | Relays the held message to Exchange, as written. The hold stays pending if delivery fails |
| **Reject** | Closes the hold. The message is never delivered |
| **Reveal** | Shows the original. Needs a reason; who, when and why are recorded on the hold and in the log. An empty reason is refused |

In this repo the reviewer's screen is a command (`python gateway/admin.py list | release | reject | reveal`); there is no officer UI. A CRM or case tool can build its screen over the same store. See [exchange-handoff.md](exchange-handoff.md#holds-list-release-reject-reveal).

Redaction is rule based. For the model, a first name that is also a common word ("Mark") used on its own, a name that is not a common US first name with none of those cues, and identifiers in other formats get through. Reviewers see names without a title.

## Recipients

They receive approved mail from the sender's own address, through the organisation's own Exchange outbound path. They never see a notice or a hold. A returned or rejected email never reaches them.

## Exchange administrators

They own the transport rule and the connectors, which `azd` never sets. What to set, why, and the pitfalls: [exchange-setup.md](exchange-setup.md). The values to collect from a deployment and the smoke test: [exchange-handoff.md](exchange-handoff.md).
