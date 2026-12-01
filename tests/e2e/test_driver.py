"""verify that the acceptance checks reject bad server behavior."""

import pytest

from run import ApiError, race, wait_state


class Buzz:
    """script one buzz decision so the checker can be tested against two accepted claims."""

    def __init__(self, player_id, status):
        self.player_id = player_id
        self.status = status

    def buzz(self, round_id):
        assert round_id == 1
        self.last_status = self.status
        if self.status == 409:
            raise ApiError(409, "phase_closed", "phase closed")
        return {"winner_id": self.player_id}


def test_race_accepts_one_winner():
    winner = Buzz("A", 200)
    assert race((winner, Buzz("B", 409)), 1)[0] is winner


def test_race_rejects_two_winners():
    with pytest.raises(AssertionError, match="expected one 200 and one 409"):
        race((Buzz("A", 200), Buzz("B", 200)), 1)


class State:
    """vary winner and timer independently to distinguish divergence from elapsed time."""

    def __init__(self, winner, remaining):
        self.winner = winner
        self.remaining = remaining

    def state(self):
        return {"phase": "answering", "round_id": 1, "revision": 4,
                "winner_id": self.winner, "remaining_ms": self.remaining}


def test_wait_ignores_clock_drift_only():
    assert wait_state((State("A", 150), State("A", 140)), "answering", 1)["winner_id"] == "A"
    with pytest.raises(AssertionError, match="same revision diverged"):
        wait_state((State("A", 150), State("B", 140)), "answering", 1)
