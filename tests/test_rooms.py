"""tests for the http server and room registry, isolated from the real engine.

a small fake engine and fake quiz are injected through create_app so these
tests prove the server's own guarantees (validation, auth, routing, locking,
error shape) without depending on server/rounds.py or server/quiz.py.
"""

from __future__ import annotations

import logging
import random
import threading

import pytest
from fastapi.testclient import TestClient

from server.app import create_app


# --- fakes ---------------------------------------------------------------------


class FakeRoundError(Exception):
    """mirrors the engine contract: RoundError(status, code)."""

    def __init__(self, status, code):
        super().__init__(status, code)
        self.status = status
        self.code = code


class FakeEngine:
    """just enough of server.rounds to route requests.

    start opens round 1 immediately, the first buzz wins, the winner's answer
    moves to reveal. calls are recorded so tests can check what was routed.
    """

    RoundError = FakeRoundError

    def __init__(self):
        self.calls = []

    def start(self, room, deck, now):
        self.calls.append(("start", len(deck), now))
        room.update(phase="open", round_id=1, deck=deck, winner_id=None, result=None)
        room["revision"] += 1

    def advance(self, room, now):
        self.calls.append(("advance", now))

    def buzz(self, room, player_id, round_id, now):
        self.calls.append(("buzz", player_id, round_id, now))
        if room["phase"] != "open" or round_id != room["round_id"]:
            raise FakeRoundError(409, "stale_round")
        room.update(phase="answering", winner_id=player_id)
        room["revision"] += 1

    def answer(self, room, player_id, round_id, choice, now):
        self.calls.append(("answer", player_id, round_id, choice, now))
        if room["phase"] != "answering" or round_id != room["round_id"]:
            raise FakeRoundError(409, "stale_round")
        if player_id != room["winner_id"]:
            raise FakeRoundError(403, "not_winner")
        if choice not in ("A", "B", "C", "D"):
            raise FakeRoundError(422, "invalid_choice")
        correct = room["deck"][0]["correct_choice"]
        delta = 1 if choice == correct else -1
        for p in room["players"]:
            if p["id"] == player_id:
                p["score"] += delta
        room.update(phase="finished", result={"outcome": "correct" if delta > 0 else "wrong",
                                              "correct_choice": correct, "delta": delta})
        room["revision"] += 1

    def snapshot(self, room, now):
        keys = ("code", "host_id", "question_count", "max_players", "phase", "revision")
        snap = {k: room[k] for k in keys}
        snap["players"] = [dict(p) for p in room["players"]]
        snap["round_id"] = room.get("round_id")
        snap["remaining_ms"] = None
        snap["question"] = None
        snap["winner_id"] = room.get("winner_id")
        snap["result"] = room.get("result")
        return snap


class FakeQuiz:
    def __init__(self):
        self.draws = []

    def draw(self, count, rng):
        self.draws.append(count)
        return [{"id": f"q{i}", "prompt": "?", "choices": dict(zip("ABCD", "wxyz")),
                 "correct_choice": "B"} for i in range(count)]

    def standings(self, players):
        ordered = sorted(players, key=lambda p: (-p["score"], p["username"].casefold()))
        rows, rank = [], 0
        for i, p in enumerate(ordered):
            # ties share rank: 1, 1, 3
            if i == 0 or p["score"] != ordered[i - 1]["score"]:
                rank = i + 1
            rows.append({"rank": rank, "player_id": p["id"], "username": p["username"],
                         "score": p["score"]})
        return rows


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    engine, quiz, clock = FakeEngine(), FakeQuiz(), FakeClock()
    app = create_app(engine=engine, quiz=quiz, clock=clock, rng=random.Random(1))
    return TestClient(app), engine, quiz, clock


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def create(client, username="alice", question_count=1, max_players=2):
    return client.post("/games", json={"username": username, "question_count": question_count,
                                       "max_players": max_players})


def assert_error(resp, status, code=None):
    # every failure must use the shared {error, message} string shape
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error", "message"}
    assert isinstance(body["error"], str) and isinstance(body["message"], str)
    if code:
        assert body["error"] == code


# --- create and join -------------------------------------------------------------


def test_create_returns_code_player_and_token(env):
    client, *_ = env
    resp = create(client)
    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"code", "player_id", "token"}
    # six uppercase alphanumeric characters so players can read it aloud
    assert len(body["code"]) == 6 and body["code"].isalnum() and body["code"].isupper()
    assert all(isinstance(v, str) for v in body.values())


def test_host_is_first_player_and_lobby_snapshot(env):
    client, *_ = env
    host = create(client, username="  alice  ").json()
    snap = client.get(f"/games/{host['code']}/state", headers=auth(host["token"])).json()
    assert snap["host_id"] == host["player_id"]
    assert snap["players"] == [{"id": host["player_id"], "username": "alice", "score": 0}]
    assert snap["phase"] == "lobby" and snap["revision"] == 0


def test_join_trims_and_uppercases_code_and_bumps_revision(env):
    client, *_ = env
    host = create(client).json()
    resp = client.post(f"/games/  {host['code'].lower()} /join", json={"username": "bob"})
    assert resp.status_code == 201
    assert resp.json()["code"] == host["code"]
    snap = client.get(f"/games/{host['code']}/state", headers=auth(host["token"])).json()
    assert [p["username"] for p in snap["players"]] == ["alice", "bob"]
    assert snap["revision"] == 1


def test_join_rejects_case_insensitive_duplicate(env):
    client, *_ = env
    host = create(client, max_players=3).json()
    assert_error(client.post(f"/games/{host['code']}/join", json={"username": " ALICE "}),
                 409, "username_taken")


def test_join_unknown_room_and_full_room(env):
    client, *_ = env
    assert_error(client.post("/games/ZZZZZZ/join", json={"username": "bob"}), 404, "unknown_room")
    host = create(client, max_players=2).json()
    assert client.post(f"/games/{host['code']}/join", json={"username": "bob"}).status_code == 201
    assert_error(client.post(f"/games/{host['code']}/join", json={"username": "cy"}),
                 409, "room_full")


def test_simultaneous_last_slot_joins_admit_exactly_one(env):
    client, *_ = env
    host = create(client, max_players=2).json()
    barrier = threading.Barrier(8)
    statuses = []

    def join(i):
        # release all joiners together so they really contend for the last slot
        barrier.wait()
        statuses.append(client.post(f"/games/{host['code']}/join",
                                    json={"username": f"guest{i}"}).status_code)

    threads = [threading.Thread(target=join, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [201] + [409] * 7
    snap = client.get(f"/games/{host['code']}/state", headers=auth(host["token"])).json()
    assert len(snap["players"]) == 2


# --- validation shape --------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"username": "a", "question_count": 0, "max_players": 2},
    {"username": "a", "question_count": 21, "max_players": 2},
    {"username": "a", "question_count": 1, "max_players": 1},
    {"username": "a", "question_count": 1, "max_players": 11},
    {"username": "a", "question_count": True, "max_players": 2},
    {"username": "a", "question_count": "5", "max_players": 2},
    {"username": "   ", "question_count": 1, "max_players": 2},
    {"username": "x" * 21, "question_count": 1, "max_players": 2},
    {"question_count": 1, "max_players": 2},
])
def test_create_validation_returns_422_shape(env, body):
    client, *_ = env
    assert_error(client.post("/games", json=body), 422, "invalid_input")


def test_fastapi_validation_errors_use_same_shape(env):
    client, *_ = env
    # malformed json and a non-object body are caught by fastapi, not our code
    assert_error(client.post("/games", content=b"{not json",
                             headers={"Content-Type": "application/json"}), 422, "invalid_input")
    assert_error(client.post("/games", json=[1, 2]), 422, "invalid_input")
    host = create(client).json()
    assert_error(client.post(f"/games/{host['code']}/buzz", json={"round_id": "1"},
                             headers=auth(host["token"])), 422, "invalid_input")
    assert_error(client.get("/nope"), 404, "not_found")


def test_username_boundary_lengths(env):
    client, *_ = env
    assert create(client, username="x").status_code == 201
    assert create(client, username="x" * 20).status_code == 201


# --- auth -------------------------------------------------------------------------


def test_missing_and_bad_tokens_get_401(env):
    client, *_ = env
    host = create(client).json()
    url = f"/games/{host['code']}/state"
    assert_error(client.get(url), 401, "bad_token")
    assert_error(client.get(url, headers=auth("nope")), 401, "bad_token")
    assert_error(client.get(url, headers={"Authorization": host["token"]}), 401, "bad_token")


def test_unknown_room_checked_before_token(env):
    client, *_ = env
    assert_error(client.get("/games/ZZZZZZ/state", headers=auth("whatever")), 404, "unknown_room")


def test_tokens_are_scoped_to_their_room(env):
    client, *_ = env
    a = create(client, username="alice").json()
    b = create(client, username="bob").json()
    # a valid token from room a must not authenticate in room b
    assert_error(client.get(f"/games/{b['code']}/state", headers=auth(a["token"])), 401)
    assert client.get(f"/games/{a['code']}/state", headers=auth(a["token"])).status_code == 200


# --- start ------------------------------------------------------------------------


def test_only_host_can_start(env):
    client, engine, quiz, _ = env
    host = create(client, question_count=3).json()
    guest = client.post(f"/games/{host['code']}/join", json={"username": "bob"}).json()
    assert_error(client.post(f"/games/{host['code']}/start", json={},
                             headers=auth(guest["token"])), 403, "not_host")
    assert quiz.draws == []  # rejected start never draws a deck
    resp = client.post(f"/games/{host['code']}/start", json={}, headers=auth(host["token"]))
    assert resp.status_code == 200
    assert resp.json()["phase"] == "open"
    assert quiz.draws == [3]
    assert ("start", 3, 100.0) in engine.calls


def test_start_needs_two_players_and_closes_joins(env):
    client, _, quiz, _ = env
    host = create(client, max_players=3).json()
    start = lambda: client.post(f"/games/{host['code']}/start", json={},
                                headers=auth(host["token"]))
    assert_error(start(), 409, "not_enough_players")
    client.post(f"/games/{host['code']}/join", json={"username": "bob"})
    assert start().status_code == 200
    assert_error(start(), 409, "already_started")
    assert_error(client.post(f"/games/{host['code']}/join", json={"username": "cy"}),
                 409, "game_started")
    assert quiz.draws == [1]


def test_start_accepts_empty_body(env):
    client, *_ = env
    host = create(client).json()
    client.post(f"/games/{host['code']}/join", json={"username": "bob"})
    resp = client.post(f"/games/{host['code']}/start", headers=auth(host["token"]))
    assert resp.status_code == 200


# --- routing to the engine ------------------------------------------------------------


def started(client):
    host = create(client).json()
    guest = client.post(f"/games/{host['code']}/join", json={"username": "bob"}).json()
    client.post(f"/games/{host['code']}/start", json={}, headers=auth(host["token"]))
    return host, guest


def test_buzz_and_answer_route_with_server_clock(env):
    client, engine, _, clock = env
    host, guest = started(client)
    code = host["code"]
    clock.t = 105.5
    snap = client.post(f"/games/{code}/buzz", json={"round_id": 1},
                       headers=auth(guest["token"])).json()
    assert snap["winner_id"] == guest["player_id"]
    assert ("buzz", guest["player_id"], 1, 105.5) in engine.calls
    # engine is advanced to the server's clock before every action
    assert ("advance", 105.5) in engine.calls
    # the loser's buzz maps RoundError(409, code) onto the error shape
    assert_error(client.post(f"/games/{code}/buzz", json={"round_id": 1},
                             headers=auth(host["token"])), 409, "stale_round")
    # only the winner may answer
    assert_error(client.post(f"/games/{code}/answer", json={"round_id": 1, "choice": "B"},
                             headers=auth(host["token"])), 403, "not_winner")
    assert_error(client.post(f"/games/{code}/answer", json={"round_id": 1, "choice": "e"},
                             headers=auth(guest["token"])), 422, "invalid_choice")
    snap = client.post(f"/games/{code}/answer", json={"round_id": 1, "choice": "B"},
                       headers=auth(guest["token"])).json()
    assert snap["result"]["outcome"] == "correct"


def test_concurrent_buzzes_have_one_winner(env):
    client, *_ = env
    host, guest = started(client)
    barrier = threading.Barrier(2)
    statuses = {}

    def buzz(name, token):
        barrier.wait()
        statuses[name] = client.post(f"/games/{host['code']}/buzz", json={"round_id": 1},
                                     headers=auth(token)).status_code

    threads = [threading.Thread(target=buzz, args=(n, t["token"]))
               for n, t in (("host", host), ("guest", guest))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses.values()) == [200, 409]


def test_leaderboard_lists_everyone_and_flags_final(env):
    client, *_ = env
    host, guest = started(client)
    code = host["code"]
    board = client.get(f"/games/{code}/leaderboard", headers=auth(host["token"])).json()
    assert board["final"] is False
    assert {r["player_id"] for r in board["rows"]} == {host["player_id"], guest["player_id"]}
    client.post(f"/games/{code}/buzz", json={"round_id": 1}, headers=auth(guest["token"]))
    client.post(f"/games/{code}/answer", json={"round_id": 1, "choice": "A"},
                headers=auth(guest["token"]))
    board = client.get(f"/games/{code}/leaderboard", headers=auth(host["token"])).json()
    assert board["final"] is True
    assert board["rows"][0] == {"rank": 1, "player_id": host["player_id"],
                                "username": "alice", "score": 0}
    assert board["rows"][1]["score"] == -1


def test_buzz_log_has_decision_but_no_token(env, caplog):
    client, *_ = env
    host, guest = started(client)
    with caplog.at_level(logging.INFO, logger="server.buzz"):
        client.post(f"/games/{host['code']}/buzz", json={"round_id": 1},
                    headers=auth(guest["token"]))
        client.post(f"/games/{host['code']}/buzz", json={"round_id": 1},
                    headers=auth(host["token"]))
    lines = [r.getMessage() for r in caplog.records if r.name == "server.buzz"]
    assert len(lines) == 2
    assert f"player={guest['player_id']} status=200" in lines[0]
    assert f"player={host['player_id']} status=409" in lines[1]
    assert all(host["code"] in line for line in lines)
    for line in lines:
        assert host["token"] not in line and guest["token"] not in line


def test_default_app_imports_without_peer_modules():
    # the module-level app must import even before rounds.py and quiz.py exist
    from server import app as app_module
    assert app_module.app is not None


def test_routes_integrate_with_real_quiz_and_round_engine():
    clock = FakeClock()
    client = TestClient(create_app(clock=clock, rng=random.Random(4390)))
    host = create(client, question_count=1, max_players=2).json()
    guest = client.post(f"/games/{host['code']}/join", json={"username": "guest"}).json()
    headers = auth(host["token"])
    code = host["code"]

    started = client.post(f"/games/{code}/start", headers=headers).json()
    assert started["phase"] == "countdown"
    assert started["question"] is None

    clock.t += 3
    opened = client.get(f"/games/{code}/state", headers=headers).json()
    assert opened["phase"] == "open"
    assert set(opened["question"]) == {"id", "prompt", "choices"}

    answering = client.post(f"/games/{code}/buzz", json={"round_id": 1},
                            headers=auth(guest["token"])).json()
    assert answering["phase"] == "answering"
    assert answering["winner_id"] == guest["player_id"]

    reveal = client.post(f"/games/{code}/answer",
                         json={"round_id": 1, "choice": "A"},
                         headers=auth(guest["token"])).json()
    assert reveal["phase"] == "reveal"
    delta = 1 if reveal["result"]["correct_choice"] == "A" else -1
    assert reveal["result"]["delta"] == delta

    clock.t += 3
    finished = client.get(f"/games/{code}/state", headers=headers).json()
    assert finished["phase"] == "finished"
    assert finished["result"] == reveal["result"]
    board = client.get(f"/games/{code}/leaderboard", headers=headers).json()
    assert board["final"] is True
    scores = {row["player_id"]: row["score"] for row in board["rows"]}
    assert scores == {host["player_id"]: 0, guest["player_id"]: delta}
