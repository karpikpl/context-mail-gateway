from gateway.loopguard import AUDIT_HEADER, Submission, routes_to_gateway

GATEWAY = ["192.0.2.10/32"]   # documentation range, not a real gateway


def rep_mail(**kw):
    base = dict(sender_groups={"Field"}, has_external_recipient=True, sender_ip=None, headers={})
    base.update(kw)
    return Submission(**base)


def test_rep_mail_to_outside_is_routed():
    assert routes_to_gateway(rep_mail(), "Field", GATEWAY)


def test_internal_mail_and_other_staff_are_not_routed():
    assert not routes_to_gateway(rep_mail(has_external_recipient=False), "Field", GATEWAY)
    assert not routes_to_gateway(rep_mail(sender_groups={"Finance"}), "Field", GATEWAY)


def test_mail_back_from_the_gateway_ip_is_not_routed_again():
    assert not routes_to_gateway(rep_mail(sender_ip="192.0.2.10"), "Field", GATEWAY)


def test_header_design_lets_a_rep_skip_the_gateway():
    # A rep sets the header through Graph. The header design trusts it.
    spoofed = rep_mail(headers={AUDIT_HEADER: "checked"})
    assert not routes_to_gateway(spoofed, "Field", GATEWAY, design="header")


def test_ip_design_ignores_a_spoofed_header():
    spoofed = rep_mail(headers={AUDIT_HEADER: "checked"})
    assert routes_to_gateway(spoofed, "Field", GATEWAY, design="ip")


def test_a_changing_egress_ip_loops():
    # Without a fixed egress IP the gateway's own mail comes from an address the
    # rule doesn't know, so it is routed back to the gateway.
    assert routes_to_gateway(rep_mail(sender_ip="198.51.100.77"), "Field", GATEWAY)
