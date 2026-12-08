"""Feature flag evaluation is deterministic and off unless a live flag is on (#225)."""

from __future__ import annotations

import pytest

from scf_deploy.flags import FlagState, evaluate_flag

SUBJECTS = [f"user-{n}" for n in range(10_000)]


def test_the_same_state_and_subject_always_give_the_same_answer() -> None:
    flag = FlagState(key="new-checkout", enabled=True, rollout_percent=37)

    first = [evaluate_flag(flag, s) for s in SUBJECTS]

    assert first == [evaluate_flag(flag, s) for s in SUBJECTS]
    # The answer is fixed by the inputs alone, not by the process (no seeded hash).
    assert evaluate_flag(flag, "user-1") is first[1]


@pytest.mark.parametrize("percent", [0, 1, 10, 25, 50, 75, 99, 100])
def test_an_n_percent_rule_turns_on_within_two_points_of_n(percent: int) -> None:
    flag = FlagState(key="new-checkout", enabled=True, rollout_percent=percent)

    share = 100 * sum(evaluate_flag(flag, s) for s in SUBJECTS) / len(SUBJECTS)

    assert abs(share - percent) <= 2


def test_different_flags_bucket_a_subject_independently() -> None:
    a = FlagState(key="a", enabled=True, rollout_percent=50)
    b = FlagState(key="b", enabled=True, rollout_percent=50)

    assert [evaluate_flag(a, s) for s in SUBJECTS] != [evaluate_flag(b, s) for s in SUBJECTS]


@pytest.mark.parametrize(
    "flag",
    [
        None,
        FlagState(key="gone", enabled=True, rollout_percent=100, archived=True),
        FlagState(key="off", enabled=False, rollout_percent=100),
    ],
    ids=["unknown", "archived", "disabled"],
)
def test_an_unknown_archived_or_disabled_flag_is_off(flag: FlagState | None) -> None:
    assert not any(evaluate_flag(flag, s) for s in SUBJECTS[:1000])
