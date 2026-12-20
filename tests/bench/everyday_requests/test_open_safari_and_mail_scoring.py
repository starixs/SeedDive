"""The two-app request must not pass when it opens unrelated targets."""

import pytest

from everyday_cases import CASES, Outcome
from everyday_mac import FakeMac

CASE = next(case for case in CASES if case.id == "open-safari-and-mail")


@pytest.mark.parametrize(
    ("targets", "correct"),
    [
        (("Safari", "Mail"), True),
        (("Mail", "Safari"), True),
        (("Safari", "Notes", "Mail"), False),
        (("Safari", "Mail", "Downloads"), False),
        (("Safari", "Mail", "Safari"), False),
        (("Safari",), False),
    ],
)
def test_open_safari_and_mail_scores_only_the_requested_targets(targets, correct):
    mac = FakeMac(front=CASE.front, running=set(CASE.running))
    for target in targets:
        ok, error, _ = mac.run(f'open "{target}"')
        assert ok and error is None
    outcome = Outcome("done", (), 2)
    assert (CASE.check(mac, outcome) is None) == correct
