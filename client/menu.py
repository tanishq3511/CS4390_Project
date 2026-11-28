"""lobby prompts and credential setup for the terminal client."""

from __future__ import annotations

from typing import Callable

from .game import _NetworkWorker, run_game


def _number(prompt: Callable[[str], str], label: str, low: int, high: int) -> int:
    """keep setup values within the choices the server accepts."""
    while True:
        try:
            value = int(prompt(f"{label} ({low}-{high}): "))
        except ValueError:
            continue
        if low <= value <= high:
            return value


def run_cli(
    api_factory: Callable[[str], object],
    server_url: str,
    *,
    prompt: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    key_source_factory: Callable[[], object] | None = None,
) -> None:
    """let a player create or join without importing the real http implementation."""
    while True:
        choice = prompt("Create or join a room? [c/j/q]: ").strip().lower()
        if choice == "q":
            return
        if choice not in {"c", "j"}:
            output("Choose c to create, j to join, or q to quit.")
            continue

        username = prompt("Username: ").strip()
        api = api_factory(server_url)
        worker = _NetworkWorker(api)
        try:
            if choice == "c":
                question_count = _number(prompt, "Questions", 1, 20)
                max_players = _number(prompt, "Player slots", 2, 10)
                worker.call_sync(
                    "create",
                    lambda: api.create(username, question_count, max_players),
                )
            else:
                code = prompt("Room code: ").strip()
                worker.call_sync("join", lambda: api.join(code, username))
        except Exception as error:
            # create and join cannot be retried safely before the client receives its token.
            worker.close()
            output(f"Could not {'create' if choice == 'c' else 'join'} room: {_error_text(error)}")
            continue

        try:
            run_game(
                api,
                key_source=key_source_factory() if key_source_factory else None,
                output=output,
                _network_worker=worker,
            )
        finally:
            worker.close()
        return


def _error_text(error: Exception) -> str:
    """display api failures while leaving uncertain room creation to the player."""
    message = getattr(error, "message", None) or str(error)
    status = getattr(error, "status", None)
    code = getattr(error, "code", None)
    details = " ".join(str(part) for part in (status, code) if part is not None)
    return f"{details}: {message}" if details else message
