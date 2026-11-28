import json

import httpx
import pytest

from client import GameClient


def json_response(request, payload, status=200):
    return httpx.Response(status, json=payload, request=request)


def test_create_and_join_set_the_active_room_credentials():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/games":
            return json_response(
                request, {"code": "ABC123", "player_id": "p1", "token": "host-token"}, 201
            )
        return json_response(
            request, {"code": "ABC123", "player_id": "p2", "token": "guest-token"}, 201
        )

    with GameClient("http://game.test/", transport=httpx.MockTransport(handler)) as client:
        created = client.create_game("host", 5, 4)
        assert created["player_id"] == "p1"
        assert (client.code, client.token) == ("ABC123", "host-token")

        joined = client.join_game("abc123", "guest")
        assert joined["player_id"] == "p2"
        assert (client.code, client.token) == ("ABC123", "guest-token")

    assert seen[0].url == "http://game.test/games"
    assert json.loads(seen[0].content) == {
        "username": "host",
        "question_count": 5,
        "max_players": 4,
    }
    assert seen[1].url == "http://game.test/games/abc123/join"
    assert json.loads(seen[1].content) == {"username": "guest"}
    assert "authorization" not in seen[0].headers
    assert "authorization" not in seen[1].headers


def test_game_actions_use_api_paths_bodies_and_bearer_token():
    seen = []

    def handler(request):
        seen.append(request)
        return json_response(request, {"ok": True})

    client = GameClient("http://game.test", transport=httpx.MockTransport(handler))
    client.code, client.token = "ABC123", "player-token"
    try:
        assert client.start_game() == {"ok": True}
        assert client.buzz(2) == {"ok": True}
        assert client.answer(2, "C") == {"ok": True}
        assert client.get_state() == {"ok": True}
        assert client.get_leaderboard() == {"ok": True}
    finally:
        client.close()

    assert [(request.method, request.url.path) for request in seen] == [
        ("POST", "/games/ABC123/start"),
        ("POST", "/games/ABC123/buzz"),
        ("POST", "/games/ABC123/answer"),
        ("GET", "/games/ABC123/state"),
        ("GET", "/games/ABC123/leaderboard"),
    ]
    assert [request.headers["authorization"] for request in seen] == [
        "Bearer player-token"
    ] * 5
    assert [json.loads(request.content) for request in seen[:3]] == [
        {},
        {"round_id": 2},
        {"round_id": 2, "choice": "C"},
    ]


def test_actions_require_a_created_or_joined_session():
    client = GameClient("http://game.test")
    try:
        with pytest.raises(RuntimeError, match="create or join"):
            client.get_state()
    finally:
        client.close()


def test_http_errors_preserve_the_api_error_response():
    def handler(request):
        return json_response(
            request,
            {"error": "phase_closed", "message": "this round is not open"},
            409,
        )

    client = GameClient("http://game.test", transport=httpx.MockTransport(handler))
    client.code, client.token = "ABC123", "player-token"
    try:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            client.buzz(1)
        assert caught.value.response.status_code == 409
        assert caught.value.response.json() == {
            "error": "phase_closed",
            "message": "this round is not open",
        }
    finally:
        client.close()
