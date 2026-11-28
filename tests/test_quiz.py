"""check the complete offline bank, private keys, and competition rankings."""

from copy import deepcopy
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys

import pytest

from server import quiz


def test_full_bank_schema():
    items = json.loads(quiz.BANK_PATH.read_text(encoding="utf-8"))
    assert len(items) == 100
    assert len({item["id"] for item in items}) == 100
    for item in items:
        assert set(item) == {"id", "prompt", "choices", "correct_choice"}
        assert isinstance(item["id"], str) and item["id"].strip()
        assert isinstance(item["prompt"], str) and item["prompt"].strip()
        assert set(item["choices"]) == set("ABCD")
        assert all(isinstance(value, str) and value.strip() for value in item["choices"].values())
        assert len({value.strip().casefold() for value in item["choices"].values()}) == 4
        assert item["correct_choice"] in "ABCD"
    quiz._validate_bank(items)


def test_seeded_draw_uses_supplied_rng_without_replacement():
    items = quiz.draw(100, Random(4390))
    assert items == quiz.draw(100, Random(4390))
    assert items == Random(4390).sample(quiz._BANK, 100)
    assert items != quiz.draw(100, Random(4391))
    assert len({item["id"] for item in items}) == 100
    assert quiz.draw(0, Random(0)) == []


@pytest.mark.parametrize("count", [-1, 101, 1.5, True, "2", None])
def test_invalid_draw_count(count):
    with pytest.raises(ValueError):
        quiz.draw(count, Random(0))


def test_draw_and_public_question_return_new_objects():
    item = quiz.draw(1, Random(1))[0]
    original = deepcopy(item)
    public = quiz.public_question(item)
    assert public == {key: item[key] for key in ("id", "prompt", "choices")}
    assert "correct_choice" not in public
    public["choices"]["A"] = "changed public"
    assert item == original
    item["choices"]["A"] = "changed draw"
    assert quiz.draw(1, Random(1))[0] == original


def test_grade_all_correct_and_wrong_choices():
    for item in quiz.draw(100, Random(0)):
        original = deepcopy(item)
        for choice in "ABCD":
            assert quiz.grade(item, choice) is (choice == item["correct_choice"])
        assert item == original


@pytest.mark.parametrize("choice", ["a", "Z", "", "AB", None, [], 1])
def test_grade_requires_valid_choice(choice):
    with pytest.raises(ValueError):
        quiz.grade(quiz._BANK[0], choice)


@pytest.mark.parametrize("fault", ["not_array", "empty", "not_object", "missing_field",
                                  "duplicate_id", "numeric_id", "empty_id", "empty_prompt",
                                  "numeric_prompt", "missing_choice", "extra_choice",
                                  "empty_choice", "numeric_choice", "duplicate_choice",
                                  "invalid_key", "extra_field"])
def test_loader_rejects_bad_bank(tmp_path, monkeypatch, fault):
    items = deepcopy(quiz._BANK[:2])
    if fault == "not_array":
        items = {}
    elif fault == "empty":
        items = []
    elif fault == "not_object":
        items[0] = None
    elif fault == "missing_field":
        del items[0]["correct_choice"]
    elif fault == "duplicate_id":
        items[1]["id"] = items[0]["id"]
    elif fault == "numeric_id":
        items[0]["id"] = 1
    elif fault == "empty_id":
        items[0]["id"] = " "
    elif fault == "empty_prompt":
        items[0]["prompt"] = " "
    elif fault == "numeric_prompt":
        items[0]["prompt"] = 1
    elif fault == "missing_choice":
        del items[0]["choices"]["A"]
    elif fault == "extra_choice":
        items[0]["choices"]["E"] = "extra"
    elif fault == "empty_choice":
        items[0]["choices"]["A"] = " "
    elif fault == "numeric_choice":
        items[0]["choices"]["A"] = 1
    elif fault == "duplicate_choice":
        items[0]["choices"]["A"] = items[0]["choices"]["B"].upper() + " "
    elif fault == "invalid_key":
        items[0]["correct_choice"] = "Z"
    elif fault == "extra_field":
        items[0]["private"] = "unexpected"
    path = tmp_path / "questions.json"
    path.write_text(json.dumps(items), encoding="utf-8")
    monkeypatch.setattr(quiz, "BANK_PATH", path)
    with pytest.raises(ValueError):
        quiz._load_bank()


def test_import_loads_from_other_working_directory(tmp_path):
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": str(root)}
    completed = subprocess.run(
        [sys.executable, "-c", "from server.quiz import draw; from random import Random; "
         "assert len(draw(100, Random(0))) == 100"],
        cwd=tmp_path, env=environment, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_shared_ranks_sort_by_score_then_casefolded_username():
    players = [{"id": "c", "username": "Charlie", "score": -2},
               {"id": "b", "username": "bob", "score": -1},
               {"id": "a", "username": "Alice", "score": -1}]
    original = deepcopy(players)
    assert quiz.standings(players) == [
        {"rank": 1, "player_id": "a", "username": "Alice", "score": -1},
        {"rank": 1, "player_id": "b", "username": "bob", "score": -1},
        {"rank": 3, "player_id": "c", "username": "Charlie", "score": -2}]
    rows = quiz.standings(players)
    rows[0]["score"] = 100
    assert players == original
    assert quiz.standings([]) == []


def test_all_zero_scores_share_first_rank():
    players = [{"id": str(i), "username": str(i), "score": 0} for i in range(3)]
    assert [row["rank"] for row in quiz.standings(players)] == [1, 1, 1]
