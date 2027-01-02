#!/usr/bin/env python3
"""A stored credential matches only the host it was stored for.

``FlexibleCredentialAuthMethod`` used to decide whether a credential
belonged to a connection with

    hostname == cred_host
    or hostname.split(".")[0] == cred_host.split(".")[0]
    or cred_host in hostname
    or hostname in cred_host

Every clause after the first is a way of saying yes to a host the user
never configured, and the third is the worst of them: a ``.env`` holding
only ``SSH_PASSWORD`` produces ``cred_host == ""``, and the empty string is
a substring of every hostname that exists.

That class lived in ``clustrix/auth_methods.py``, which nothing on the
execution path imported and which was deleted (#122) together with the
tests that drove it. The rule it got wrong is
``clustrix.credential_release.hostname_matches``, which every release
decision uses; it is tested directly here.
"""

import pytest

from clustrix.credential_release import hostname_matches


class TestTheMatchingRuleItself:
    """The rule, tested directly, so a failure names the rule not the seam."""

    @pytest.mark.parametrize(
        "target, stored",
        [
            ("hpc.example.edu", "hpc.example.edu"),
            ("HPC.EXAMPLE.EDU", "hpc.example.edu"),
            ("hpc.example.edu.", "hpc.example.edu"),
            ("  hpc.example.edu  ", "hpc.example.edu."),
        ],
    )
    def test_the_same_host_spelled_differently_matches(self, target, stored):
        assert hostname_matches(target, stored)

    @pytest.mark.parametrize(
        "target, stored",
        [
            # Nothing configured on either side may ever match.
            ("hpc.example.edu", ""),
            ("", "hpc.example.edu"),
            ("", ""),
            ("hpc.example.edu", None),
            (None, "hpc.example.edu"),
            ("hpc.example.edu", "   "),
            # Neither containment direction, and not the first label.
            ("hpc.example.edu.attacker.test", "hpc.example.edu"),
            ("hpc.example.edu", "hpc.example.edu.attacker.test"),
            ("hpc.evil.test", "hpc.example.edu"),
            ("node1.hpc.example.edu", "hpc.example.edu"),
        ],
    )
    def test_anything_else_does_not_match(self, target, stored):
        assert not hostname_matches(target, stored)
