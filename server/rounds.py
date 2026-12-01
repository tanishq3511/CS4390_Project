"""run in-memory rounds under the caller's room lock using its monotonic clock.

the room dict holds shared state and private deck/deadline fields. only snapshot
builds network messages; its allowlist keeps private state out of public json.
host authorization and membership changes belong to the http server.

round_id is a one-based index into the private deck. _deadline is an absolute
monotonic time, not a client timer; _deck retains answer keys on the server.
phase, winner_id and result describe one revision of the shared game. the
players list is the small authoritative roster, so scores need no second map.
"""

from copy import deepcopy
from math import ceil

from . import quiz


COUNTDOWN_SECONDS = 3
BUZZ_SECONDS = 10
ANSWER_SECONDS = 10
REVEAL_SECONDS = 3


class RoundError(Exception):
    """carry a stable error code and http status for the server to serialize."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def _transition(room: dict, phase: str, deadline: float | None) -> None:
    """increment once per phase change so polls can detect every transition."""
    room["phase"] = phase
    room["_deadline"] = deadline
    room["revision"] += 1


def _question(room: dict) -> dict:
    """reuse the fixed deck order so every player sees the same question per round."""
    return room["_deck"][room["round_id"] - 1]


def _reveal(room: dict, outcome: str, delta: int, at: float) -> None:
    """score only on entering reveal; repeat polls cannot score the same round."""
    if room["winner_id"] is not None:
        player = next(p for p in room["players"] if p["id"] == room["winner_id"])
        player["score"] += delta
    # the reveal message explains the awarded delta and discloses the key only now.
    room["result"] = {"outcome": outcome,
                      "correct_choice": _question(room)["correct_choice"], "delta": delta}
    _transition(room, "reveal", at + REVEAL_SECONDS)


def start(room: dict, deck: list[dict], now: float) -> None:
    """start a lobby once, retaining an isolated deck for all later rounds."""
    advance(room, now)
    if room["phase"] != "lobby":
        raise RoundError(409, "phase_closed")
    if len(room["players"]) < 2:
        raise RoundError(409, "not_enough_players")
    count = room["question_count"]
    if type(count) is not int or not 1 <= count <= 20 or len(deck) < count:
        raise RoundError(422, "invalid_deck")
    selected = deepcopy(deck[:count])
    try:
        quiz._validate_bank(selected)
    except ValueError as error:
        raise RoundError(422, "invalid_deck") from error
    room.update(_deck=selected, round_id=1, winner_id=None, result=None)
    _transition(room, "countdown", now + COUNTDOWN_SECONDS)


def advance(room: dict, now: float) -> None:
    """catch up from scheduled deadlines so slow polling never lengthens play."""
    while room["phase"] not in {"lobby", "finished"} and now >= room["_deadline"]:
        # anchor each next phase to its scheduled boundary, even across a long gap.
        at = room["_deadline"]
        phase = room["phase"]
        if phase == "countdown":
            _transition(room, "open", at + BUZZ_SECONDS)
        elif phase == "open":
            _reveal(room, "no_buzz", 0, at)
        elif phase == "answering":
            _reveal(room, "timeout", -1, at)
        elif phase == "reveal":
            if room["round_id"] == room["question_count"]:
                # final polls retain the last winner and result for disconnected clients.
                _transition(room, "finished", None)
            else:
                room.update(round_id=room["round_id"] + 1, winner_id=None, result=None)
                _transition(room, "countdown", at + COUNTDOWN_SECONDS)


def _check_round(room: dict, round_id: int, phase: str) -> None:
    """reject old rounds before acting, including requests delayed across a reveal."""
    if type(round_id) is not int or round_id != room.get("round_id"):
        raise RoundError(409, "stale_round")
    if room["phase"] != phase:
        raise RoundError(409, "phase_closed")


def buzz(room: dict, player_id: str, round_id: int, now: float) -> None:
    """the first valid claim under the room lock gets a fresh answer window."""
    advance(room, now)
    _check_round(room, round_id, "open")
    if not any(player["id"] == player_id for player in room["players"]):
        raise RoundError(403, "unknown_player")
    # the caller still holds the lock when open becomes answering; a second claim loses.
    room["winner_id"] = player_id
    _transition(room, "answering", now + ANSWER_SECONDS)


def answer(room: dict, player_id: str, round_id: int, choice: str, now: float) -> None:
    """accept one winner answer; leaving answering makes repeats harmless."""
    # expire the turn first so a late answer cannot score.
    advance(room, now)
    _check_round(room, round_id, "answering")
    if player_id != room["winner_id"]:
        raise RoundError(403, "not_winner")
    try:
        correct = quiz.grade(_question(room), choice)
    except ValueError as error:
        raise RoundError(422, "invalid_choice") from error
    _reveal(room, "correct" if correct else "wrong", 1 if correct else -1, now)


def snapshot(room: dict, now: float) -> dict:
    """return detached public json after advancing time under the caller's lock.

    question is {id, prompt, choices}; choices maps uppercase a-d to text.
    result is {outcome, correct_choice, delta} only in reveal or finished.
    lobby has no round; lobby and finished have no timer. the revision tracks
    shared transitions, while remaining_ms can decrease within one revision.
    """
    advance(room, now)
    phase = room["phase"]
    timed = phase not in {"lobby", "finished"}
    # ceiling avoids displaying zero while a positive fraction of a millisecond remains.
    remaining = max(0, ceil((room["_deadline"] - now) * 1000)) if timed else None
    return {
        "code": room["code"], "host_id": room["host_id"],
        "players": [{key: player[key] for key in ("id", "username", "score")}
                    for player in room["players"]],
        "question_count": room["question_count"], "max_players": room["max_players"],
        "phase": phase, "revision": room["revision"], "round_id": room.get("round_id"),
        "remaining_ms": remaining,
        "question": quiz.public_question(_question(room))
        if phase in {"open", "answering", "reveal"} else None,
        "winner_id": room.get("winner_id"),
        "result": deepcopy(room.get("result")) if phase in {"reveal", "finished"} else None,
    }
