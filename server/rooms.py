"""room and token registries for the trivia server.

a room is created by a host, joined by code, and then handed to the round
engine. this module owns everything that happens before and around the engine:
input validation, six-character room codes, unique usernames, opaque bearer
tokens and the per-room lock that serializes every read and write of a room.

data structures:
- Registry.rooms maps code -> Room. it only grows, so final standings stay
  readable until the server process exits.
- Room.state is the plain dict the engine mutates in place. it starts as
  {code, host_id, players, question_count, max_players, phase, revision} and
  the engine adds its own round fields after start.
- Room.tokens maps token -> player_id for that room only. keeping tokens per
  room means a token minted in one room can never authenticate in another.
"""

from __future__ import annotations

import secrets
import string
import threading
from dataclasses import dataclass, field

# public limits from the spec, kept in one place so validation and tests agree
MIN_QUESTIONS, MAX_QUESTIONS = 1, 20
MIN_PLAYERS, MAX_PLAYERS = 2, 10
MAX_USERNAME_LEN = 20
CODE_LEN = 6
CODE_ALPHABET = string.ascii_uppercase + string.digits


class ApiError(Exception):
    """a domain error that maps straight onto the {error, message} response.

    status is the http status, code is a short machine-readable string and
    message is a human-readable explanation. both strings go over the wire.
    """

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class Room:
    """one game room: the engine-facing state dict plus server-only fields.

    the lock is the single guard for this room. every request that touches the
    room holds it while it authenticates, reads the clock, advances the engine,
    applies the action and serializes the snapshot, so a response always
    describes one consistent revision and only one buzz can ever win.
    """

    code: str
    state: dict
    tokens: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    # counter for readable public player ids (p1, p2, ...) scoped to this room
    next_player: int = 1

    def add_player(self, username: str) -> tuple[str, str]:
        """append a player with score 0 and mint their token.

        caller must hold self.lock. returns (player_id, token).
        """
        player_id = f"p{self.next_player}"
        self.next_player += 1
        # token_urlsafe gives an unguessable opaque string; the player id stays
        # public so other terminals can show who buzzed without seeing secrets
        token = secrets.token_urlsafe(24)
        self.state["players"].append({"id": player_id, "username": username, "score": 0})
        self.tokens[token] = player_id
        return player_id, token

    def authenticate(self, token: str | None) -> str:
        """return the player id for a token issued by this room, or raise 401.

        caller must hold self.lock so a join cannot race the lookup.
        """
        player_id = self.tokens.get(token) if token else None
        if player_id is None:
            raise ApiError(401, "bad_token", "missing or invalid token for this room")
        return player_id


# --- input validation ------------------------------------------------------
# validation raises 422 so every bad body has the same {error, message} shape
# whether fastapi or this module caught it.


def clean_username(raw) -> str:
    """trim a username and enforce 1-20 characters."""
    if not isinstance(raw, str):
        raise ApiError(422, "invalid_input", "username must be a string")
    name = raw.strip()
    if not 1 <= len(name) <= MAX_USERNAME_LEN:
        raise ApiError(422, "invalid_input", f"username must be 1-{MAX_USERNAME_LEN} characters")
    return name


def _check_int(value, low: int, high: int, label: str) -> int:
    # bool is a subclass of int in python, so reject it explicitly; true is not 1 question
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError(422, "invalid_input", f"{label} must be an integer")
    if not low <= value <= high:
        raise ApiError(422, "invalid_input", f"{label} must be between {low} and {high}")
    return value


def check_question_count(value) -> int:
    return _check_int(value, MIN_QUESTIONS, MAX_QUESTIONS, "question_count")


def check_max_players(value) -> int:
    # capacity counts the host, so 2 means host plus one guest
    return _check_int(value, MIN_PLAYERS, MAX_PLAYERS, "max_players")


def normalize_code(raw: str) -> str:
    """trim and uppercase a join code so ' ab12cd ' finds room AB12CD."""
    return raw.strip().upper()


class Registry:
    """process-wide map of room code -> room.

    the registry lock only protects the dict itself (creating codes and looking
    rooms up) and publishing a newly initialized room. existing-room work releases
    it before taking the room lock, so game actions do not serialize all rooms.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.rooms: dict[str, Room] = {}

    def _new_code(self) -> str:
        # caller holds self._lock, so the uniqueness check and insert are atomic
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            if code not in self.rooms:
                return code

    def create(self, username, question_count, max_players) -> tuple[Room, str, str]:
        """validate input, create a lobby room and add the host as first player."""
        name = clean_username(username)
        count = check_question_count(question_count)
        capacity = check_max_players(max_players)
        with self._lock:
            code = self._new_code()
            # this is exactly the starting dict the round engine expects
            state = {
                "code": code,
                "host_id": None,
                "players": [],
                "question_count": count,
                "max_players": capacity,
                "phase": "lobby",
                "revision": 0,
            }
            room = Room(code=code, state=state)
            # the host is the first player; no one else can see the room yet,
            # so taking its lock here is uncontended and keeps add_player's rule
            with room.lock:
                player_id, token = room.add_player(name)
                state["host_id"] = player_id
            self.rooms[code] = room
        return room, player_id, token

    def get(self, raw_code: str) -> Room:
        """look up a room by (trimmed, uppercased) code or raise 404."""
        code = normalize_code(raw_code)
        with self._lock:
            room = self.rooms.get(code)
        if room is None:
            raise ApiError(404, "unknown_room", f"no room with code {code}")
        return room

    def join(self, raw_code: str, username) -> tuple[Room, str, str]:
        """add a player to a lobby room. returns (room, player_id, token).

        the capacity, duplicate-name and phase checks run under the room lock,
        so two simultaneous joins for the last slot cannot both succeed.
        """
        room = self.get(raw_code)
        name = clean_username(username)
        with room.lock:
            state = room.state
            # joins close at start; later players would have no score history
            if state["phase"] != "lobby":
                raise ApiError(409, "game_started", "this game has already started")
            if len(state["players"]) >= state["max_players"]:
                raise ApiError(409, "room_full", "this room is full")
            # usernames are compared case-insensitively so 'Sam' and 'sam'
            # cannot both appear on the shared scoreboard
            taken = {p["username"].casefold() for p in state["players"]}
            if name.casefold() in taken:
                raise ApiError(409, "username_taken", "that username is already in this room")
            player_id, token = room.add_player(name)
            # a join changes the public roster, so pollers must see a new revision
            state["revision"] += 1
        return room, player_id, token
