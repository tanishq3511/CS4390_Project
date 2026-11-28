"""exercise server-owned time and scoring with a fake clock and tiny deck."""

from copy import deepcopy

import pytest

from server import quiz, rounds


class Clock:
    """move time explicitly so boundary tests need no sleeping or real clock."""

    def __init__(self):
        self.now = 100.0

    def at(self, elapsed):
        self.now = 100.0 + elapsed
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def room():
    return {"code": "ABC123", "host_id": "p1", "players": [
        {"id": "p1", "username": "Sai", "score": 0},
        {"id": "p2", "username": "Irene", "score": 0}],
        "question_count": 2, "max_players": 10, "phase": "lobby", "revision": 2}


@pytest.fixture
def deck():
    return [{"id": str(index), "prompt": "Which choice is correct?",
             "choices": {"A": "yes", "B": "no", "C": "maybe", "D": "never"},
             "correct_choice": "A"} for index in range(2)]


def assert_error(status, code, function, *args):
    """check the transport-facing error contract as well as rejection."""
    with pytest.raises(rounds.RoundError) as caught:
        function(*args)
    assert (caught.value.status, caught.value.code) == (status, code)


def test_lobby_snapshot(room, clock):
    state = rounds.snapshot(room, clock.now)
    assert state == {**room, "round_id": None, "remaining_ms": None,
                     "question": None, "winner_id": None, "result": None}
    state["players"][0]["score"] = 99
    assert room["players"][0]["score"] == 0


def test_start_requires_two_players(room, deck, clock):
    room["players"].pop()
    before = deepcopy(room)
    assert_error(409, "not_enough_players", rounds.start, room, deck, clock.now)
    assert room == before


@pytest.mark.parametrize("count", [0, 21, True, 3])
def test_start_rejects_invalid_count_or_short_deck(room, deck, clock, count):
    room["question_count"] = count
    before = deepcopy(room)
    assert_error(422, "invalid_deck", rounds.start, room, deck, clock.now)
    assert room == before


def test_start_rejects_broken_deck(room, deck, clock):
    deck[0]["correct_choice"] = "Z"
    assert_error(422, "invalid_deck", rounds.start, room, deck, clock.now)
    assert room["phase"] == "lobby"


def test_start_is_once_and_copies_deck(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert rounds.snapshot(room, clock.now)["remaining_ms"] == 3000
    assert room["revision"] == 3
    assert room["round_id"] == 1
    deck[0]["choices"]["A"] = "changed"
    assert_error(409, "phase_closed", rounds.start, room, deck, clock.now)
    assert rounds.snapshot(room, clock.at(3))["question"]["choices"]["A"] == "yes"


def test_countdown_boundary_opens_and_accepts_buzz(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert_error(409, "phase_closed", rounds.buzz, room, "p1", 1, clock.at(2.999))
    rounds.buzz(room, "p1", 1, clock.at(3))
    assert room["phase"] == "answering"
    assert room["winner_id"] == "p1"
    assert room["revision"] == 5


def test_buzz_at_deadline_is_too_late(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert_error(409, "phase_closed", rounds.buzz, room, "p1", 1, clock.at(13))
    state = rounds.snapshot(room, clock.now)
    assert state["phase"] == "reveal"
    assert state["result"] == {"outcome": "no_buzz", "correct_choice": "A", "delta": 0}
    assert state["winner_id"] is None
    assert [p["score"] for p in state["players"]] == [0, 0]


@pytest.mark.parametrize("second_player", ["p1", "p2"])
def test_two_successive_buzzes_have_only_one_winner(room, deck, clock, second_player):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(5))
    before = deepcopy(room)
    assert_error(409, "phase_closed", rounds.buzz, room, second_player, 1, clock.now)
    assert room == before
    assert rounds.snapshot(room, clock.now)["remaining_ms"] == 10000


def test_late_valid_buzz_gets_fresh_answer_window(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p2", 1, clock.at(12.5))
    state = rounds.snapshot(room, clock.at(20))
    assert state["phase"] == "answering"
    assert state["remaining_ms"] == 2500
    rounds.answer(room, "p2", 1, "A", clock.at(22.499))
    assert room["players"][1]["score"] == 1


@pytest.mark.parametrize("choice,delta,outcome", [("A", 1, "correct"), ("B", -1, "wrong")])
def test_answer_scores_once(room, deck, clock, choice, delta, outcome):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    rounds.answer(room, "p1", 1, choice, clock.at(4))
    assert room["players"][0]["score"] == delta
    assert room["result"] == {"outcome": outcome, "correct_choice": "A", "delta": delta}
    before = deepcopy(room)
    assert_error(409, "phase_closed", rounds.answer, room, "p1", 1, "A", clock.now)
    rounds.advance(room, clock.now)
    assert room == before


def test_only_winner_can_answer(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    before = deepcopy(room)
    assert_error(403, "not_winner", rounds.answer, room, "p2", 1, "A", clock.now)
    assert room == before


@pytest.mark.parametrize("choice", ["a", "E", "", "AB", None, [], 1])
def test_invalid_choice_can_be_corrected_before_deadline(room, deck, clock, choice):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    before = deepcopy(room)
    assert_error(422, "invalid_choice", rounds.answer, room, "p1", 1, choice, clock.now)
    assert room == before
    rounds.answer(room, "p1", 1, "A", clock.now)
    assert room["players"][0]["score"] == 1


def test_unknown_player_cannot_claim(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert_error(403, "unknown_player", rounds.buzz, room, "stranger", 1, clock.at(3))
    assert room["winner_id"] is None


@pytest.mark.parametrize("round_id", [0, 2, "1", True])
def test_stale_buzz_is_rejected(room, deck, clock, round_id):
    rounds.start(room, deck, clock.now)
    assert_error(409, "stale_round", rounds.buzz, room, "p1", round_id, clock.at(3))


def test_stale_answer_is_rejected(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    assert_error(409, "stale_round", rounds.answer, room, "p1", 2, "A", clock.now)
    assert room["phase"] == "answering"


def test_answer_at_deadline_times_out_before_validation(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(4))
    assert_error(409, "phase_closed", rounds.answer, room, "p1", 1, "invalid", clock.at(14))
    assert room["players"][0]["score"] == -1
    assert room["result"]["outcome"] == "timeout"
    rounds.advance(room, clock.now)
    assert room["players"][0]["score"] == -1


def test_next_round_resets_claim_and_result(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    rounds.answer(room, "p1", 1, "B", clock.at(4))
    state = rounds.snapshot(room, clock.at(7))
    assert (state["phase"], state["round_id"]) == ("countdown", 2)
    assert state["winner_id"] is state["result"] is state["question"] is None
    assert state["players"][0]["score"] == -1
    assert_error(409, "stale_round", rounds.buzz, room, "p1", 1, clock.at(10))
    rounds.buzz(room, "p1", 2, clock.now)
    rounds.answer(room, "p1", 2, "B", clock.now)
    assert room["players"][0]["score"] == -2


def test_long_gap_advances_all_rounds_through_finish(room, deck, clock):
    rounds.start(room, deck, clock.now)
    state = rounds.snapshot(room, clock.at(1000))
    assert state["phase"] == "finished"
    assert state["round_id"] == 2
    assert state["revision"] == 9
    assert state["remaining_ms"] is state["question"] is state["winner_id"] is None
    assert state["result"]["outcome"] == "no_buzz"
    assert rounds.snapshot(room, clock.at(2000)) == state


def test_long_gap_after_claim_scores_timeout_once(room, deck, clock):
    rounds.start(room, deck, clock.now)
    rounds.buzz(room, "p1", 1, clock.at(3))
    state = rounds.snapshot(room, clock.at(1000))
    assert state["phase"] == "finished"
    assert state["players"][0]["score"] == -1
    assert state["result"]["outcome"] == "no_buzz"


@pytest.mark.parametrize("resolution", ["correct", "wrong", "timeout", "no_buzz"])
def test_finished_preserves_last_result_and_winner(room, deck, clock, resolution):
    room["question_count"] = 1
    rounds.start(room, deck, clock.now)
    if resolution == "no_buzz":
        at = 13
    else:
        rounds.buzz(room, "p2", 1, clock.at(3))
        at = 13 if resolution == "timeout" else 4
        if resolution != "timeout":
            rounds.answer(room, "p2", 1, "A" if resolution == "correct" else "B", clock.at(at))
    reveal = rounds.snapshot(room, clock.at(at))
    finished = rounds.snapshot(room, clock.at(at + 3))
    assert finished["phase"] == "finished"
    assert finished["result"] == reveal["result"]
    assert finished["result"]["outcome"] == resolution
    assert finished["winner_id"] == reveal["winner_id"]
    assert finished["round_id"] == 1
    assert finished["remaining_ms"] is finished["question"] is None


def test_snapshot_messages_are_detached_and_hide_keys(room, deck, clock):
    room["players"][0]["token"] = "secret"
    rounds.start(room, deck, clock.now)
    assert rounds.snapshot(room, clock.now)["question"] is None
    for at in (3, 4, 13):
        if at == 4:
            rounds.buzz(room, "p1", 1, clock.at(at))
        state = rounds.snapshot(room, clock.at(at))
        assert set(state) == {"code", "host_id", "players", "question_count", "max_players",
                              "phase", "revision", "round_id", "remaining_ms", "question",
                              "winner_id", "result"}
        assert set(state["question"]) == {"id", "prompt", "choices"}
        assert set(state["players"][0]) == {"id", "username", "score"}
        state["question"]["choices"]["A"] = "changed"
        assert rounds.snapshot(room, clock.now)["question"]["choices"]["A"] == "yes"
    state = rounds.snapshot(room, clock.at(14))
    state["result"]["delta"] = 99
    assert room["result"]["delta"] == -1


def test_remaining_time_rounds_up(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert rounds.snapshot(room, clock.at(2.9999))["remaining_ms"] == 1


def test_start_request_also_expires_active_round(room, deck, clock):
    rounds.start(room, deck, clock.now)
    assert_error(409, "phase_closed", rounds.start, room, deck, clock.at(1000))
    assert room["phase"] == "finished"


def test_report_trace_and_worked_scoring_example(room, deck, clock):
    """reproduce a timed four-round game with every outcome and shared ranks."""
    room["players"].append({"id": "p3", "username": "Daniel", "score": 0})
    room["question_count"] = 4
    deck = [{**deepcopy(deck[0]), "id": str(index)} for index in range(4)]
    rounds.start(room, deck, clock.now)
    trace = []

    def record(at, expected_phase, expected_round, scores):
        state = rounds.snapshot(room, clock.at(at))
        trace.append((at, state["phase"], state["round_id"]))
        assert (state["phase"], state["round_id"]) == (expected_phase, expected_round)
        assert [player["score"] for player in state["players"]] == scores

    record(0, "countdown", 1, [0, 0, 0])
    record(3, "open", 1, [0, 0, 0])
    rounds.buzz(room, "p1", 1, clock.now)
    rounds.answer(room, "p1", 1, "A", clock.at(4))
    record(4, "reveal", 1, [1, 0, 0])
    record(7, "countdown", 2, [1, 0, 0])
    rounds.buzz(room, "p1", 2, clock.at(10))
    rounds.answer(room, "p1", 2, "B", clock.at(11))
    record(11, "reveal", 2, [0, 0, 0])
    record(14, "countdown", 3, [0, 0, 0])
    rounds.buzz(room, "p2", 3, clock.at(17))
    record(27, "reveal", 3, [0, -1, 0])
    record(30, "countdown", 4, [0, -1, 0])
    record(33, "open", 4, [0, -1, 0])
    record(43, "reveal", 4, [0, -1, 0])
    record(46, "finished", 4, [0, -1, 0])
    assert [(row["username"], row["score"], row["rank"])
            for row in quiz.standings(room["players"])] == [
                ("Daniel", 0, 1), ("Sai", 0, 1), ("Irene", -1, 3)]
    assert len(trace) == 11
