"""send synchronous json moves for one player without retrying uncertain posts.

each call owns a connection; credentials stay on this instance so two players
never share a token and a disconnected player can resume with the same session.

post bodies are json objects; get requests carry no body. authenticated actions
send a bearer token, while create/join return {code, player_id, token}. state
responses remain decoded dictionaries so this transport never decides game rules.
"""

from __future__ import annotations

import http.client
import json
import math
from urllib.parse import quote, urlsplit


class ApiError(Exception):
    """retain the server's status and error fields for the terminal to reconcile.

    code and message come from {error, message}; status is none on network failure
    because a missing reply cannot establish whether the server accepted a move.
    """

    def __init__(self, status: int | None, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class GameAPI:
    """keep one player's room identity while the server owns all game decisions."""

    def __init__(self, base_url: str, *, timeout: float = 10.0) -> None:
        url = urlsplit(base_url)
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username is not None or url.password is not None
                or url.query or url.fragment):
            raise ValueError("base_url must be an http(s) server URL without credentials")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self._scheme = url.scheme
        self._host = url.hostname
        self._port = url.port
        self._prefix = url.path.rstrip("/")
        self._timeout = timeout
        self.code: str | None = None
        self.player_id: str | None = None
        self.token: str | None = None

    def create(self, username: str, question_count: int, max_players: int) -> dict:
        """save credentials only after a complete creation response arrives."""
        return self._session("/games", {
            "username": username, "question_count": question_count,
            "max_players": max_players,
        })

    def join(self, code: str, username: str) -> dict:
        """normalize a human-entered room code before encoding it as one segment."""
        code = quote(code.strip().upper(), safe="")
        return self._session(f"/games/{code}/join", {"username": username})

    def start(self) -> dict:
        """ask the server to authorize the host and start; do not advance locally."""
        return self._action("POST", "start", {})

    def state(self) -> dict:
        """poll authoritative state, including after an uncertain action response."""
        return self._action("GET", "state")

    def buzz(self, round_id: int) -> dict:
        """identify the displayed round so a delayed claim cannot win a later one."""
        return self._action("POST", "buzz", {"round_id": round_id})

    def answer(self, round_id: int, choice: str) -> dict:
        """send a choice, leaving winner authorization and scoring to the server."""
        return self._action("POST", "answer", {
            "round_id": round_id, "choice": choice.upper(),
        })

    def leaderboard(self) -> dict:
        """retrieve server-assigned ranks so clients do not disagree about ties."""
        return self._action("GET", "leaderboard")

    def _session(self, path: str, body: dict) -> dict:
        result, status = self._request("POST", path, body)
        fields = ("code", "player_id", "token")
        if not all(isinstance(result.get(key), str) and result[key] for key in fields):
            raise ApiError(status, "invalid_response", "session response lacks credentials")
        # replace all three together; a failed join must not corrupt an existing session.
        self.code, self.player_id, self.token = (result[key] for key in fields)
        return result

    def _action(self, method: str, action: str, body: dict | None = None) -> dict:
        if self.code is None or self.token is None:
            raise RuntimeError("create or join a game before calling game actions")
        path = f"/games/{quote(self.code, safe='')}/{action}"
        return self._request(method, path, body, authenticated=True)[0]

    def _request(self, method: str, path: str, body: dict | None,
                 authenticated: bool = False) -> tuple[dict, int]:
        """one attempt preserves ambiguity when a move arrives but its reply is lost."""
        connection_type = (http.client.HTTPSConnection if self._scheme == "https"
                           else http.client.HTTPConnection)
        connection = connection_type(self._host, self._port, timeout=self._timeout)
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if authenticated:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            connection.request(method, self._prefix + path, body=payload, headers=headers)
            response = connection.getresponse()
            status = response.status
            raw = response.read()
        except (OSError, http.client.HTTPException) as error:
            # a lost reply can still mean the server accepted the move.
            raise ApiError(None, "network_error", str(error)) from error
        finally:
            connection.close()
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise ApiError(status, "invalid_response", "server response is not valid json") from error
        if not isinstance(result, dict):
            raise ApiError(status, "invalid_response", "server response is not a json object")
        if not 200 <= status < 300:
            code = result.get("error")
            message = result.get("message")
            raise ApiError(status, code if isinstance(code, str) else "http_error",
                           message if isinstance(message, str) else f"http status {status}")
        return result, status
