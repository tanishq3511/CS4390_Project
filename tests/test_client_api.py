"""prove the client contract over tcp without substituting a mocked transport."""

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from client_api import ApiError, GameAPI


PROTOCOL = json.loads((Path(__file__).parent / "fixtures/protocol/examples.json").read_text())


@pytest.fixture
def wire():
    """record real requests before replying so a dropped reply exposes retries."""
    seen = []
    replies = []
    gate = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        """capture bytes at the server boundary to verify the client's actual wire format."""

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.handle_request()

        def do_POST(self):
            self.handle_request()

        def handle_request(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append({"method": self.command, "path": self.path,
                         "body": json.loads(raw) if raw else None,
                         "authorization": self.headers.get("Authorization"),
                         "content_type": self.headers.get("Content-Type"),
                         "peer": self.client_address})
            reply = replies.pop(0)
            if reply == "drop":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if reply == "wait":
                gate.wait(2)
                return
            status, payload = reply
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen, replies
    finally:
        gate.set()
        server.shutdown()
        server.server_close()
        worker.join(2)


@pytest.mark.parametrize("example", PROTOCOL["routes"], ids=lambda x: x["method"] + x["path"])
def test_each_route_has_the_exact_wire_contract(wire, example):
    """an actual listener observes paths, json and headers for every public method."""
    url, seen, replies = wire
    replies.append((example["status"], example["response"]))
    api = GameAPI(url + "/")
    api.code, api.player_id, api.token = "ABC123", "a", "fixture-a"
    result = getattr(api, example["call"])(*example["args"])
    assert result == example["response"]
    request = seen[0]
    assert (request["method"], request["path"], request["body"]) == (
        example["method"], example["path"], example["body"])
    assert request["authorization"] == example["authorization"]
    assert request["content_type"] == (
        "application/json" if example["method"] == "POST" else None)
    if example["call"] in {"create", "join"}:
        assert (api.code, api.player_id, api.token) == (
            result["code"], result["player_id"], result["token"])


@pytest.mark.parametrize("snapshot", PROTOCOL["phases"], ids=lambda x: x["phase"])
def test_snapshots_are_returned_without_reinterpreting_shared_state(wire, snapshot):
    """all phases, including null timers and retained final results, survive decoding."""
    url, _, replies = wire
    replies.append((200, snapshot))
    api = GameAPI(url)
    api.code, api.token = "ABC123", "fixture-a"
    assert api.state() == snapshot


def test_two_players_keep_independent_tokens_and_connections(wire):
    """simultaneous calls must carry each instance's token on its own tcp connection."""
    url, seen, replies = wire
    a, b = GameAPI(url), GameAPI(url)
    for api, player in ((a, "a"), (b, "b")):
        replies.append((201, {"code": "ABC123", "player_id": player, "token": f"fixture-{player}"}))
        if api is a:
            api.create("A", 1, 2)
        else:
            api.join("abc123", "B")
    replies.extend([(200, {"ok": True}), (200, {"ok": True})])
    barrier = threading.Barrier(2)

    def poll(api):
        barrier.wait(timeout=2)
        return api.state()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(poll, (a, b)))
    assert results == [{"ok": True}, {"ok": True}]
    assert {r["authorization"] for r in seen[2:]} == {"Bearer fixture-a", "Bearer fixture-b"}
    assert len({r["peer"] for r in seen[2:]}) == 2
    assert (a.player_id, b.player_id) == ("a", "b")


@pytest.mark.parametrize("status", [401, 403, 404, 409, 422, 500])
def test_server_errors_preserve_status_code_and_message(wire, status):
    url, seen, replies = wire
    replies.append((status, {"error": "server_code", "message": "server message"}))
    api = GameAPI(url)
    api.code, api.token = "ABC123", "fixture-a"
    with pytest.raises(ApiError) as caught:
        api.buzz(1)
    assert (caught.value.status, caught.value.code, caught.value.message) == (
        status, "server_code", "server message")
    assert len(seen) == 1


@pytest.mark.parametrize("operation,args", [("create", ("A", 1, 2)), ("buzz", (1,))])
def test_lost_post_reply_is_not_retried_or_allowed_to_erase_credentials(wire, operation, args):
    """the listener receives the move before disconnecting, making a retry unsafe."""
    url, seen, replies = wire
    replies.append("drop")
    api = GameAPI(url)
    api.code, api.player_id, api.token = "ABC123", "a", "fixture-a"
    with pytest.raises(ApiError) as caught:
        getattr(api, operation)(*args)
    assert (caught.value.status, caught.value.code) == (None, "network_error")
    assert caught.value.message
    assert len(seen) == 1
    assert (api.code, api.player_id, api.token) == ("ABC123", "a", "fixture-a")
    replies.append((200, {"revision": 3}))
    assert api.state() == {"revision": 3}
    assert seen[-1]["authorization"] == "Bearer fixture-a"


def test_request_timeout_is_bounded(wire):
    url, seen, replies = wire
    replies.append("wait")
    api = GameAPI(url, timeout=0.05)
    started = time.monotonic()
    with pytest.raises(ApiError) as caught:
        api.create("A", 1, 2)
    assert caught.value.status is None
    assert caught.value.code == "network_error"
    assert time.monotonic() - started < 1
    assert len(seen) == 1


def test_join_code_is_normalized_and_encoded_as_one_path_segment(wire):
    url, seen, replies = wire
    replies.append((404, {"error": "unknown_room", "message": "unknown room"}))
    with pytest.raises(ApiError):
        GameAPI(url).join(" ab/c?d# ", "A")
    assert seen[0]["path"] == "/games/AB%2FC%3FD%23/join"
    assert seen[0]["authorization"] is None


@pytest.mark.parametrize("payload", [b"not json", [], {"code": "ABC123", "token": "incomplete"}])
def test_bad_session_response_leaves_existing_credentials_intact(wire, payload):
    url, _, replies = wire
    replies.append((201, payload))
    api = GameAPI(url)
    api.code, api.player_id, api.token = "OLD123", "old", "old-token"
    with pytest.raises(ApiError) as caught:
        api.join("ABC123", "A")
    assert (caught.value.status, caught.value.code) == (201, "invalid_response")
    assert (api.code, api.player_id, api.token) == ("OLD123", "old", "old-token")


@pytest.mark.parametrize("call,args", [("start", ()), ("state", ()), ("buzz", (1,)),
                                      ("answer", (1, "A")), ("leaderboard", ())])
def test_authenticated_actions_require_session_credentials(call, args):
    with pytest.raises(RuntimeError, match="create or join"):
        getattr(GameAPI("http://127.0.0.1:1"), call)(*args)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_timeout_cannot_disable_the_request_bound(timeout):
    with pytest.raises(ValueError):
        GameAPI("http://localhost", timeout=timeout)


def test_http_client_works_with_merged_server_engine_and_terminal_import():
    """real tcp requests and a fake clock cover the wiring without a timed acceptance run."""
    import random
    import uvicorn
    from client.__main__ import main
    from server import quiz
    from server.app import create_app

    assert callable(main)
    now = [100.0]
    app = create_app(clock=lambda: now[0], rng=random.Random(4390))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started:
            if not worker.is_alive() or time.monotonic() >= deadline:
                pytest.fail("local test server failed to start")
            time.sleep(0.01)
        a, b = GameAPI(url), GameAPI(url)
        a.create("A", 1, 2)
        b.join(a.code, "B")
        assert a.start()["phase"] == "countdown"
        now[0] += 3
        opened = b.state()
        assert opened["phase"] == "open"
        assert set(opened["question"]) == {"id", "prompt", "choices"}
        answering = b.buzz(1)
        assert answering["winner_id"] == b.player_id
        with pytest.raises(ApiError) as lost:
            a.buzz(1)
        assert lost.value.status == 409
        bank = {q["id"]: q for q in quiz.draw(100, random.Random(0))}
        choice = bank[opened["question"]["id"]]["correct_choice"]
        reveal = b.answer(1, choice)
        assert reveal["result"]["delta"] == 1
        with pytest.raises(ApiError) as repeated:
            b.answer(1, choice)
        assert repeated.value.status == 409
        now[0] += 3
        assert a.state()["phase"] == "finished"
        board = a.leaderboard()
        assert board == b.leaderboard()
        assert board["final"] is True
        assert {r["player_id"]: r["score"] for r in board["rows"]} == {
            a.player_id: 0, b.player_id: 1}
    finally:
        server.should_exit = True
        worker.join(5)
        listener.close()
        assert not worker.is_alive()
