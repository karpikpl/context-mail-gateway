"""Names and identifiers never reach the model: header names, greetings, signatures,
titles, addresses, phone numbers and IDs. The reviewer's redaction is unchanged."""
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

from checker.check import Checker
from checker.extract import extract
from checker.model import MockDecisionClient
from checker.redact import names_in, redact

SAMPLE = Path(__file__).resolve().parent.parent / "docs" / "samples" / "redaction-check.eml"
PERSONAL = ["Ana", "Moss", "Sam", "Rivera", "Jordan", "Patel", "sam.rivera", "fernhill.example",
            "northside", "617-555-0142", "1234567890"]


def model_input(msg) -> str:
    checker = Checker(client=MockDecisionClient())
    ex = extract(msg)
    text, _mapping, _signals = checker.model_input(ex)
    assert checker._check(ex).review_text == text      # what the check stores is what the model read
    return text


def test_the_sample_email_reaches_the_model_with_no_name_or_identifier():
    # Header names, a greeting, a signature, a colleague named in the body, an address, a phone and an ID.
    text = model_input(message_from_bytes(SAMPLE.read_bytes(), policy=policy.default))
    for value in PERSONAL:
        assert value not in text, value
    assert text.startswith("Thursday visit, [NAME1] Hey [NAME1],")
    assert "[NAME2] and I can come by" in text and "Best regards, [NAME3] Specialty Account Manager" in text
    assert "[EMAIL1]" in text and "[PHONE1]" in text


def test_the_same_email_as_html_with_names_in_the_layout():
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "rep@fernhill.example", "office@clinic.example", "Thursday"
    m.set_content("x")
    m.add_alternative("<div>Hey Tomas,</div><div><br></div><div>Ines Varga and I can come on Thursday. "
                      "Okonkwo confirmed.</div><div><br></div><div>Best regards,<br>Malik Osei<br>Account Manager</div>",
                      subtype="html")
    text = model_input(m)
    for value in ["Tomas", "Ines", "Varga", "Malik", "Osei"]:
        assert value not in text, (value, text)
    assert "Hey [NAME1], [NAME2] and I" in text and "Best regards, [NAME3] Account Manager" in text
    assert "Okonkwo confirmed" in text   # a surname alone, with no cue, is not found: stated in the README


def test_greetings():
    for body, gone in [("Hi Tomas,\nok", ["Tomas"]), ("Hey Dr. Okonkwo,\nok", ["Okonkwo"]),
                       ("Dear Ines and Malik,\nok", ["Ines", "Malik"]), ("Good morning Lucia!\nok", ["Lucia"]),
                       ("Hello Tomas Lindqvist,\nWhen Tomas is back, call.", ["Tomas", "Lindqvist"])]:
        out, _ = redact(" ".join(body.split()), names_in(body))
        assert not any(g in out for g in gone), (body, out)
    for body in ["Hi team,\nok", "Hi All,\nok", "Hello everyone,\nok", "Hi there,\nok"]:
        assert names_in(body) == [], body


def test_signatures():
    for body, gone in [("Thanks, Tomas", ["Tomas"]), ("Best,\n\nInes Varga\nNurse Educator", ["Ines", "Varga"]),
                       ("See you then.\n-- \nMalik", ["Malik"]), ("Kind regards,\nLucia Ferrante, PharmD", ["Lucia", "Ferrante"])]:
        out, _ = redact(" ".join(body.split()), names_in(body))
        assert not any(g in out for g in gone), (body, out)
    assert names_in("Best,\nThe Fernhill team") == []


def test_a_signature_with_no_sign_off():
    body = "Hi Dr. Moss,\nIs 8:30 on Tuesday still OK for the in-service?\nTomas"
    out, _ = redact(" ".join(body.split()), names_in(body))
    assert out == "Hi Dr. [NAME1], Is 8:30 on Tuesday still OK for the in-service? [NAME2]"
    for body in ["Hi,\nSee you Thursday\nThanks", "Hi,\nok\nProduct A", "Hi,\nok\nWill", "Hi,\nok\nSee you then"]:
        assert names_in(body) == [], body


def test_a_name_that_is_also_a_word_is_redacted_only_where_it_is_a_name():
    body = "Will you send the leaflets? I may come in May.\n\nThanks,\nWill"
    out, _ = redact(" ".join(body.split()), names_in(body))
    assert out == "Will you send the leaflets? I may come in May. Thanks, [NAME1]"


def test_header_names_are_found_in_the_subject_and_body():
    m = EmailMessage()
    m["From"] = "Sam Rivera <sam.rivera@fernhill.example>"
    m["To"] = "Ferrante, Lucia <l.ferrante@clinic.example>"
    m["Cc"] = '"Dr. Tomas Lindqvist" <t.lindqvist@clinic.example>'
    m["Subject"] = "Lucia, about Thursday"
    m.set_content("Lucia asked whether Lindqvist can join. Sam will bring the leaflets.")
    text = model_input(m)
    for value in ["Lucia", "Ferrante", "Tomas", "Lindqvist", "Sam", "Rivera"]:
        assert value not in text, (value, text)


def test_the_reviewers_redaction_is_unchanged():
    # Reviewers keep reading names that have no title; what they see is a separate decision.
    out, mapping = redact("Hey Ana, call Dr. Moss on 617-555-0142 or ana@clinic.example.")
    assert out == "Hey Ana, call Dr. [NAME1] on [PHONE1] or [EMAIL1]."
    assert mapping == {"[EMAIL1]": "ana@clinic.example", "[PHONE1]": "617-555-0142", "[NAME1]": "Moss"}


def test_show_model_input_prints_the_model_text_and_the_tokens(capsys):
    from checker.show_model_input import main
    assert main([str(SAMPLE)]) == 0
    out = capsys.readouterr().out
    model_part = out.split("-" * 72)[1]
    for value in PERSONAL:
        assert value not in model_part, value
    assert "[NAME1]   Ana Moss" in out and "[NAME3]   Sam Rivera" in out
    assert main([str(SAMPLE), "--request", "decision"]) == 0
    assert "Ana" not in capsys.readouterr().out


def test_the_readme_shows_what_the_command_prints(capsys):
    import re
    from checker.show_model_input import main
    readme = (SAMPLE.parent.parent.parent / "README.md").read_text()
    shown = re.search(r"For the sample .*?\n```\n(.*?)```", readme, re.S).group(1)
    main([str(SAMPLE)])
    assert capsys.readouterr().out == shown


def test_a_common_first_name_anywhere_in_the_text():
    for text, expected in [
        ("Who handles vendor sign-in now that Maria has left?", "Who handles vendor sign-in now that [NAME1] has left?"),
        ("My colleague Sam at the branch can help.", "My colleague [NAME1] at the branch can help."),
        ("Maria Lopez will call.", "[NAME1] will call."),                        # the surname goes with it
        ("Maria Hospital opened.", "[NAME1] Hospital opened."),                  # a common word after it stays
    ]:
        assert redact(text, names_in(text))[0] == expected, text


def test_a_first_name_that_is_also_a_word_stays_unless_it_is_greeted_or_signs():
    text = "Will you and Mark come in May? Rose said there is hope.\n\nThanks,\nMark"
    out, _ = redact(" ".join(text.split()), names_in(text))
    assert out == "Will you and Mark come in May? Rose said there is hope. Thanks, [NAME1]"


def test_the_lists_are_there_and_the_reviewers_redaction_does_not_use_them():
    from checker.redact import _lists
    names, common = _lists()
    assert len(names) > 5000 and "maria" in names and "mark" in names and "mark" in common and "maria" not in common
    assert redact("Now that Maria has left")[0] == "Now that Maria has left"
