"""Synchronous HTTP client for the multiplayer trivia API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx


class GameClient:
    """Keep one player's room credentials and call the game API.

    HTTP errors are raised as ``httpx.HTTPStatusError``; the response body
    contains the API's ``{"error": ..., "message": ...}`` details.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
        )
        self.code: str | None = None
        self.token: str | None = None

    def create_game(
        self, username: str, question_count: int, max_players: int
    ) -> dict[str, Any]:
        response = self._http.post(
            "/games",
            json={
                "username": username,
                "question_count": question_count,
                "max_players": max_players,
            },
        )
        response.raise_for_status()
        result = response.json()
        self._set_session(result)
        return result

    def join_game(self, code: str, username: str) -> dict[str, Any]:
        response = self._http.post(
            f"/games/{quote(code, safe='')}/join", json={"username": username}
        )
        response.raise_for_status()
        result = response.json()
        self._set_session(result)
        return result

    def start_game(self) -> dict[str, Any]:
        return self._request("POST", "start", json={})

    def buzz(self, round_id: int) -> dict[str, Any]:
        return self._request("POST", "buzz", json={"round_id": round_id})

    def answer(self, round_id: int, choice: str) -> dict[str, Any]:
        return self._request(
            "POST", "answer", json={"round_id": round_id, "choice": choice}
        )

    def get_state(self) -> dict[str, Any]:
        return self._request("GET", "state")

    def get_leaderboard(self) -> dict[str, Any]:
        return self._request("GET", "leaderboard")

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GameClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _set_session(self, result: dict[str, Any]) -> None:
        self.code = result["code"]
        self.token = result["token"]

    def _request(self, method: str, action: str, **kwargs: Any) -> dict[str, Any]:
        if self.code is None or self.token is None:
            raise RuntimeError("create or join a game before calling game actions")
        response = self._http.request(
            method,
            f"/games/{self.code}/{action}",
            headers={"Authorization": f"Bearer {self.token}"},
            **kwargs,
        )
        response.raise_for_status()
        return response.json()
