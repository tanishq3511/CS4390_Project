"""load the offline bank, hide answer keys, and rank players without changing them.

the json array stores {id, prompt, choices, correct_choice} for each question.
choices maps uppercase a-d to text; correct_choice names one of those keys.
the validated bank stays private, while draws and public messages return copies.
"""

from copy import deepcopy
import json
from pathlib import Path
from random import Random


BANK_PATH = Path(__file__).resolve().parent.parent / "data" / "questions.json"
CHOICES = frozenset("ABCD")


def _validate_bank(items: list[dict]) -> None:
    """reject broken questions at load time so a round never has an unusable key."""
    if not isinstance(items, list) or not items:
        raise ValueError("question bank must be a nonempty array")
    seen = set()
    # a set detects duplicate ids without comparing every pair of questions.
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            "id", "prompt", "choices", "correct_choice"
        }:
            raise ValueError("invalid question fields")
        if not isinstance(item["id"], str) or not item["id"].strip():
            raise ValueError("question id must be a nonempty string")
        if item["id"] in seen:
            raise ValueError("duplicate question id")
        seen.add(item["id"])
        if not isinstance(item["prompt"], str) or not item["prompt"].strip():
            raise ValueError("question prompt must be nonempty")
        choices = item["choices"]
        if not isinstance(choices, dict) or set(choices) != CHOICES:
            raise ValueError("question must have choices A through D")
        values = list(choices.values())
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("choices must be nonempty strings")
        if len({value.strip().casefold() for value in values}) != 4:
            raise ValueError("choices must be distinct")
        _validate_choice(item["correct_choice"])


def _validate_choice(choice: str) -> None:
    """accept exactly one uppercase choice so malformed input cannot be graded."""
    if not isinstance(choice, str) or choice not in CHOICES:
        raise ValueError("choice must be A, B, C, or D")


def _load_bank() -> list[dict]:
    """resolve from this module so the server may start in any working directory."""
    with BANK_PATH.open(encoding="utf-8") as source:
        items = json.load(source)
    _validate_bank(items)
    return items


_BANK = _load_bank()


def draw(count: int, rng: Random) -> list[dict]:
    """sample without replacement; copies keep callers from changing the bank."""
    if type(count) is not int or not 0 <= count <= len(_BANK):
        raise ValueError("count must be between zero and the bank size")
    return deepcopy(rng.sample(_BANK, count))


def public_question(item: dict) -> dict:
    """omit the key from question messages so polling cannot disclose the answer."""
    return {"id": item["id"], "prompt": item["prompt"], "choices": dict(item["choices"])}


def grade(item: dict, choice: str) -> bool:
    """compare a validated choice with the key without changing the question."""
    _validate_choice(choice)
    return choice == item["correct_choice"]


def standings(players: list[dict]) -> list[dict]:
    """share competition ranks by score, even when all scores are negative."""
    rows = []
    previous_score = None
    rank = 0
    # alphabetical order makes ties display consistently without breaking shared rank.
    for position, player in enumerate(
        sorted(players, key=lambda player: (-player["score"], player["username"].casefold())),
        start=1,
    ):
        # a tie keeps its first position; the next score skips the tied places.
        if position == 1 or player["score"] != previous_score:
            rank = position
        rows.append({"rank": rank, "player_id": player["id"],
                     "username": player["username"], "score": player["score"]})
        previous_score = player["score"]
    return rows
