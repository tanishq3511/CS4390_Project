"""fastapi http front end for the trivia game.

this module turns http requests into calls on the room registry (rooms.py),
the round engine (server.rounds) and the question bank (server.quiz). it owns
no game rules: it authenticates, holds the room lock, and routes.

http contract (all bodies are json):
  POST /games                 {username, question_count, max_players} -> 201 {code, player_id, token}
  POST /games/{code}/join     {username}                              -> 201 {code, player_id, token}
  POST /games/{code}/start    {}                    (host only)       -> 200 snapshot
  POST /games/{code}/buzz     {round_id}                              -> 200 snapshot
  POST /games/{code}/answer   {round_id, choice}    (winner only)     -> 200 snapshot
  GET  /games/{code}/state                                            -> 200 snapshot
  GET  /games/{code}/leaderboard                                      -> 200 {final, rows}
every route after create/join needs 'authorization: bearer <token>'.
errors are always {error, message}: 401 bad token, 403 wrong player,
404 unknown room, 409 conflict or stale action, 422 invalid input.

why polling http instead of a persistent push channel: terminals need the state a
few times a second, http is easy to test, and because the server checks its
own monotonic clock on every request, a late or slow client can never stretch
a round. the revision number in each snapshot lets clients ignore stale data.

run with: python -m uvicorn server.app:app --host 0.0.0.0 --port 8000 --workers 1
one worker is required because rooms live in this process's memory.
"""

from __future__ import annotations

import importlib
import logging
import random
import time
from typing import Any, Callable

from fastapi import Body, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from server.rooms import ApiError, Registry, Room

# buzz decisions are logged with public ids only; tokens never reach a log line
buzz_log = logging.getLogger("server.buzz")
if not buzz_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    buzz_log.addHandler(_handler)
    buzz_log.setLevel(logging.INFO)


class _Peers:
    """resolves the engine and quiz modules on first use, not at import time.

    this lets the server branch import and test the app with injected fakes
    before server/rounds.py and server/quiz.py are merged.
    """

    def __init__(self, engine, quiz):
        self._engine = engine
        self._quiz = quiz

    @property
    def engine(self):
        if self._engine is None:
            self._engine = importlib.import_module("server.rounds")
        return self._engine

    @property
    def quiz(self):
        if self._quiz is None:
            self._quiz = importlib.import_module("server.quiz")
        return self._quiz


def _error(status: int, code: str, message: str) -> JSONResponse:
    # one helper so every failure has the exact same wire shape
    return JSONResponse(status_code=status, content={"error": code, "message": message})


def _bearer(authorization: str | None) -> str | None:
    """pull the token out of 'bearer <token>'; anything else counts as missing."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _require_int(payload: dict, key: str) -> int:
    value = payload.get(key)
    # bool is an int subclass in python; json true must not become round 1
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError(422, "invalid_input", f"{key} must be an integer")
    return value


def _require_str(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ApiError(422, "invalid_input", f"{key} must be a string")
    return value


def create_app(engine=None, quiz=None, clock: Callable[[], float] = time.monotonic,
               rng: random.Random | None = None) -> FastAPI:
    """build an app with its own registry.

    engine and quiz default to server.rounds and server.quiz, resolved lazily.
    clock must be monotonic seconds so wall-clock jumps cannot end a round early.
    rng seeds deck draws; tests pass a seeded one for repeatable decks.
    """
    app = FastAPI(title="multiplayer trivia")
    registry = Registry()
    peers = _Peers(engine, quiz)
    deck_rng = rng or random.Random()
    # exposed for tests and debugging; nothing in the routes reads these back
    app.state.registry = registry
    app.state.peers = peers

    # --- error mapping -------------------------------------------------------

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return _error(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError):
        # fastapi's default 422 body is a list of details; flatten it into our shape
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()))
        msg = first.get("msg", "invalid request")
        return _error(422, "invalid_input", f"{where}: {msg}" if where else msg)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException):
        # unknown paths and wrong methods also answer with {error, message}
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(exc.status_code, code, str(exc.detail))

    # --- helpers that run under the room lock ----------------------------------

    def _round_error(exc: Exception) -> ApiError | None:
        """translate the engine's RoundError(status, code) into an ApiError."""
        round_error = getattr(peers.engine, "RoundError", None)
        if round_error is None or not isinstance(exc, round_error):
            return None
        status = getattr(exc, "status", exc.args[0] if exc.args else 500)
        code = getattr(exc, "code", exc.args[1] if len(exc.args) > 1 else "round_error")
        message = getattr(exc, "message", None) or str(code)
        return ApiError(int(status), str(code), str(message))

    def _with_room(code: str, authorization: str | None,
                   action: Callable[[Room, str, float], Any]) -> Any:
        """the one request pipeline every authenticated route goes through.

        order matters and is fixed by the contract: unknown room (404) before
        bad token (401), then the engine's own phase/round (409) and winner
        (403) checks. everything from authenticate to serialize happens under
        one room lock so validation and mutation see the same state.
        """
        room = registry.get(code)
        token = _bearer(authorization)
        with room.lock:
            player_id = room.authenticate(token)
            now = clock()
            # bring the room up to the server's clock before acting, so a buzz
            # that arrives after the window closed is judged against the closed
            # phase. lobby has no deadlines, so there is nothing to advance.
            if room.state["phase"] != "lobby":
                peers.engine.advance(room.state, now)
            try:
                return action(room, player_id, now)
            except ApiError:
                raise
            except Exception as exc:
                mapped = _round_error(exc)
                if mapped is None:
                    raise
                raise mapped from exc

    # --- routes ------------------------------------------------------------------

    @app.post("/games", status_code=201)
    def create_game(payload: dict = Body(...)):
        """return private credentials to the creator, never in public state messages."""
        room, player_id, token = registry.create(
            payload.get("username"), payload.get("question_count"), payload.get("max_players"))
        return {"code": room.code, "player_id": player_id, "token": token}

    @app.post("/games/{code}/join", status_code=201)
    def join_game(code: str, payload: dict = Body(...)):
        """return a distinct player session after the registry atomically admits a guest."""
        room, player_id, token = registry.join(code, payload.get("username"))
        return {"code": room.code, "player_id": player_id, "token": token}

    @app.post("/games/{code}/start")
    def start_game(code: str, payload: dict | None = Body(default=None),
                   authorization: str | None = Header(default=None)):
        """let only the host freeze the roster and select a deck for this room."""
        def action(room: Room, player_id: str, now: float):
            state = room.state
            # check host, phase and roster before drawing, so a rejected start
            # never consumes questions or touches the engine
            if player_id != state["host_id"]:
                raise ApiError(403, "not_host", "only the host can start the game")
            if state["phase"] != "lobby":
                raise ApiError(409, "already_started", "this game has already started")
            if len(state["players"]) < 2:
                raise ApiError(409, "not_enough_players", "at least two players are needed to start")
            deck = peers.quiz.draw(state["question_count"], deck_rng)
            peers.engine.start(state, deck, now)
            return peers.engine.snapshot(state, now)

        return _with_room(code, authorization, action)

    @app.post("/games/{code}/buzz")
    def buzz(code: str, payload: dict = Body(...),
             authorization: str | None = Header(default=None)):
        """use round_id to reject delayed claims and log the server's decision time."""
        round_id = _require_int(payload, "round_id")

        def action(room: Room, player_id: str, now: float):
            # hold the room lock so only one buzz can win: the engine sees
            # buzzes one at a time and the first valid one closes the window
            try:
                peers.engine.buzz(room.state, player_id, round_id, now)
            except Exception as exc:
                mapped = exc if isinstance(exc, ApiError) else _round_error(exc)
                status = mapped.status if mapped is not None else 500
                buzz_log.info("buzz room=%s round=%s player=%s status=%s t=%.6f",
                              room.code, round_id, player_id, status, now)
                raise
            buzz_log.info("buzz room=%s round=%s player=%s status=200 t=%.6f",
                          room.code, round_id, player_id, now)
            return peers.engine.snapshot(room.state, now)

        return _with_room(code, authorization, action)

    @app.post("/games/{code}/answer")
    def answer(code: str, payload: dict = Body(...),
               authorization: str | None = Header(default=None)):
        """route {round_id, choice} to the engine so only its winner can change scores."""
        round_id = _require_int(payload, "round_id")
        # only the type is checked here; the engine rejects anything but a-d
        # with 422 after its own 409/403 checks, keeping the contract's order
        choice = _require_str(payload, "choice")

        def action(room: Room, player_id: str, now: float):
            peers.engine.answer(room.state, player_id, round_id, choice, now)
            return peers.engine.snapshot(room.state, now)

        return _with_room(code, authorization, action)

    @app.get("/games/{code}/state")
    def state(code: str, authorization: str | None = Header(default=None)):
        """return one locked snapshot with public player ids, never bearer tokens."""
        return _with_room(code, authorization,
                          lambda room, _pid, now: peers.engine.snapshot(room.state, now))

    @app.get("/games/{code}/leaderboard")
    def leaderboard(code: str, authorization: str | None = Header(default=None)):
        """return {final, rows}; each row has rank, player_id, username and score."""
        def action(room: Room, _pid: str, now: float):
            # _with_room already advanced under the lock, so a late poll after
            # the last reveal sees finished standings, not a stale phase.
            # every player is listed in every phase, including the lobby.
            return {
                "final": room.state["phase"] == "finished",
                "rows": peers.quiz.standings(room.state["players"]),
            }

        return _with_room(code, authorization, action)

    return app


# module-level app for uvicorn; peers resolve on the first request that needs them
app = create_app()
