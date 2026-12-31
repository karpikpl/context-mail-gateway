"""The alert queries in infra/modules/alerts.bicep match log lines by their text. If a log line
in the gateway changes, the alert goes quiet; this test fails first."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BICEP = (ROOT / "infra" / "modules" / "alerts.bicep").read_text()
CODE = (ROOT / "gateway" / "server.py").read_text() + (ROOT / "gateway" / "officer.py").read_text()


def test_every_phrase_the_alerts_look_for_is_a_log_line_in_the_code():
    phrases = re.findall(r"Log has '([^']+)'", BICEP)
    assert len(phrases) >= 7
    for p in phrases:
        text = p.removeprefix("ERROR ").removeprefix("WARNING ")
        assert text in CODE, f"the alert looks for {p!r}, which no log line in gateway/ contains"


def test_the_two_check_failures_are_logged_as_the_alert_expects():
    assert 'log.warning("check %s unavailable' in CODE      # WARNING check <id> unavailable
    assert 'log.exception("check %s failed' in CODE         # ERROR check <id> failed
    assert 'log.exception("smtp session error")' in CODE    # ERROR smtp session error
