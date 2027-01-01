"""What the model receives: names after a title, email addresses, phone numbers
and ten-digit IDs become tokens; other names stay. The reviewer reads the same
redaction. `python -m checker.show_model_input` prints it for any email."""
import re
from email import message_from_bytes, policy
from pathlib import Path

from checker.check import Checker
from checker.extract import extract
from checker.model import MockDecisionClient
from checker.redact import redact

SAMPLE = Path(__file__).resolve().parent.parent / "docs" / "samples" / "redaction-check.eml"
# The pharma pack as shipped, by folder (the name "pharma" means the frozen 0.4 pack in these tests).
PHARMA = str(SAMPLE.parent.parent.parent / "packs" / "pharma")


def model_input(msg) -> str:
    checker = Checker(client=MockDecisionClient())
    ex = extract(msg)
    text, _mapping, _signals = checker.model_input(ex)
    assert checker._check(ex).review_text == text      # what the check stores is what the model read
    return text


def test_the_sample_email_reaches_the_model_without_its_address_phone_or_id():
    text = model_input(message_from_bytes(SAMPLE.read_bytes(), policy=policy.default))
    for value in ["sam.rivera@fernhill.example", "617-555-0142", "1234567890"]:
        assert value not in text, value
    assert "write to me at [EMAIL1] or call [PHONE1]" in text and "NPI as [ID1]" in text
    assert "Hey Ana," in text and "Best regards, Sam Rivera" in text   # other names stay, as the README says


def test_a_name_after_a_title_is_replaced_and_other_names_stay():
    out, mapping = redact("Hey Ana, Dr. Moss asked whether Jordan can call 617-555-0142 or ana@clinic.example.")
    assert out == "Hey Ana, Dr. [NAME1] asked whether Jordan can call [PHONE1] or [EMAIL1]."
    assert mapping == {"[EMAIL1]": "ana@clinic.example", "[PHONE1]": "617-555-0142", "[NAME1]": "Moss"}


def test_a_ten_digit_id_has_its_own_token_and_a_formatted_phone_stays_a_phone():
    out, mapping = redact("NPI 1234567890, office 617-555-0142, cell (617) 555-0199, ref 123456789.")
    assert out == "NPI [ID1], office [PHONE1], cell [PHONE2], ref 123456789."
    assert mapping["[ID1]"] == "1234567890"


def test_show_model_input_prints_the_model_text_and_the_tokens(capsys):
    from checker.show_model_input import main
    assert main([str(SAMPLE), "--pack", PHARMA]) == 0
    out = capsys.readouterr().out
    assert "[EMAIL1]  sam.rivera@fernhill.example" in out and "617-555-0142" not in out.split("-" * 72)[1]
    assert main([str(SAMPLE), "--pack", PHARMA, "--request", "decision"]) == 0
    assert "sam.rivera@fernhill.example" not in capsys.readouterr().out


def test_the_readme_shows_what_the_command_prints(capsys):
    from checker.show_model_input import main
    readme = (SAMPLE.parent.parent.parent / "README.md").read_text()
    shown = re.search(r"For the sample .*?\n```\n(.*?)```", readme, re.S).group(1)
    main([str(SAMPLE), "--pack", PHARMA])
    assert capsys.readouterr().out == shown


def test_a_doctors_name_in_a_quoted_signature_is_replaced():
    # A doctor's question quoted with her signature, "Nora Quillan, MD".
    text, mapping = redact("Hi Dr. Quillan, see below.\nFrom: x@example.com\nHi Sam, what's the latest "
                           "on Product A for teenagers?\nNora Quillan, MD")
    assert "Quillan" not in text and "Nora" not in text
    assert "[NAME1], MD" in text or "[NAME2], MD" in text
    assert "Product A" in text and "Sam" in text       # medicines and the rep's own first name stay
    text2, _ = redact("Thanks,\nAna M. Reyes MD, FACR\nDr. Ana M. Reyes will call.")
    assert "Reyes" not in text2.split("Dr.")[0]


def test_a_credential_name_and_the_same_name_elsewhere_share_one_token():
    text, mapping = redact("Nora Quillan, MD wrote that Nora Quillan will be away.")
    assert text.count("[NAME1]") == 2 and "Quillan" not in text
