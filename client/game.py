"""player-facing game loop for a single authenticated client.

the main thread reads keys and renders snapshots; one worker serializes network
calls through job/result queues. this keeps a slow response from blocking input
and keeps the session's requests in order. revisions order shared state, while
round/phase tags prevent a queued key from becoming a move in a later question.
"""

from __future__ import annotations

import queue
import select
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass
from typing import Callable, TextIO


_PLAY_PHASES = {"countdown", "open", "answering", "reveal"}
_CHOICES = {"A", "B", "C", "D"}
_STOP = object()


@dataclass(frozen=True)
class _KeyEvent:
    """bind a key to the visible round so late input cannot move the next one."""

    key: str
    phase: str
    round_id: int | None
    reconciliation_pending: bool


@dataclass(frozen=True)
class _NetworkResult:
    """carry one labeled request result back without hiding its failure."""

    operation: str
    value: object = None
    error: Exception | None = None


class TerminalKeys:
    """read terminal keys without pausing state polling or network updates."""

    def __init__(self, stream: TextIO = sys.stdin) -> None:
        self._stream = stream
        self._terminal_state = None
        if self._stream.isatty():
            # cbreak delivers answer letters immediately rather than waiting for enter.
            self._terminal_state = termios.tcgetattr(self._stream.fileno())
            tty.setcbreak(self._stream.fileno())

    def poll(self) -> str | None:
        """return one available key so a player never waits for a network call."""
        try:
            ready, _, _ = select.select([self._stream], [], [], 0)
        except (OSError, ValueError):
            return None
        if not ready:
            return None
        key = self._stream.read(1)
        return key or "q"

    def close(self) -> None:
        """restore normal terminal input after leaving the game."""
        if self._terminal_state is not None:
            termios.tcsetattr(self._stream.fileno(), termios.TCSADRAIN, self._terminal_state)
            self._terminal_state = None


class _NetworkWorker:
    """serialize synchronous api calls while the main loop keeps reading keys."""

    def __init__(self, api: object) -> None:
        self._api = api
        self.jobs: queue.Queue[tuple[str, Callable[[], object]] | object] = queue.Queue()
        self.results: queue.Queue[_NetworkResult] = queue.Queue()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, operation: str, call: Callable[[], object]) -> None:
        """label each queued call so replies stay ordered and can be handled by kind."""
        self.jobs.put((operation, call))

    def call_sync(self, operation: str, call: Callable[[], object]) -> object:
        """wait for setup requests on this worker before entering the game loop."""
        self.submit(operation, call)
        result = self.results.get()
        if result.error is not None:
            raise result.error
        return result.value

    def close(self) -> None:
        """queue a sentinel so the worker exits after already submitted requests."""
        self.jobs.put(_STOP)

    def _run(self) -> None:
        """return failures as labeled results so the main thread can reconcile state."""
        while True:
            job = self.jobs.get()
            if job is _STOP:
                return
            operation, call = job
            try:
                self.results.put(_NetworkResult(operation, value=call()))
            except Exception as error:
                self.results.put(_NetworkResult(operation, error=error))


def _error_text(error: Exception) -> str:
    """show the server or network failure instead of implying a move succeeded."""
    message = getattr(error, "message", None) or str(error)
    status = getattr(error, "status", None)
    code = getattr(error, "code", None)
    details = " ".join(str(part) for part in (status, code) if part is not None)
    return f"{details}: {message}" if details else message


def _render(snapshot: dict, player_id: str | None, output: Callable[[str], None]) -> None:
    """show the shared room state and only offer moves this player may make."""
    phase = snapshot.get("phase")
    round_id = snapshot.get("round_id")
    remaining = snapshot.get("remaining_ms")

    if phase == "lobby":
        output(f"Room {snapshot.get('code')} · lobby")
        for player in snapshot.get("players", []):
            host = " (host)" if player.get("id") == snapshot.get("host_id") else ""
            output(f"  {player.get('username')} — {player.get('score', 0)}{host}")
        if snapshot.get("host_id") == player_id and len(snapshot.get("players", [])) >= 2:
            output("Press Enter to start.")
        elif snapshot.get("host_id") == player_id:
            output("Waiting for at least one more player.")
        else:
            output("Waiting for the host to start.")
        return

    if phase == "finished":
        output("Game finished.")
        result = snapshot.get("result")
        if result:
            output(
                f"Last result: {result.get('outcome')} · correct answer "
                f"{result.get('correct_choice')} · {result.get('delta', 0):+} point(s)"
            )
    elif phase == "countdown":
        output(f"Question {round_id} starts in {max(0, remaining or 0) / 1000:.1f}s.")
    elif phase in _PLAY_PHASES:
        output(f"Question {round_id} · {phase} · {max(0, remaining or 0) / 1000:.1f}s")
        question = snapshot.get("question")
        if question:
            output(question.get("prompt", ""))
            for choice, text in question.get("choices", {}).items():
                output(f"  {choice}. {text}")
        if phase == "open":
            output("Press Enter to buzz.")
        elif phase == "answering":
            if snapshot.get("winner_id") == player_id:
                output("You won the buzzer. Press A, B, C, or D to answer.")
            else:
                winner = next(
                    (
                        player.get("username")
                        for player in snapshot.get("players", [])
                        if player.get("id") == snapshot.get("winner_id")
                    ),
                    "another player",
                )
                output(f"Waiting for {winner} to answer.")
        elif phase == "reveal":
            result = snapshot.get("result") or {}
            output(
                f"Result: {result.get('outcome')} · correct answer "
                f"{result.get('correct_choice')} · {result.get('delta', 0):+} point(s)"
            )


def _standings(value: object) -> list[dict]:
    """preserve server ranking; fall back to ranking legacy response envelopes."""
    if isinstance(value, list):
        players = value
    elif isinstance(value, dict):
        if isinstance(value.get("rows"), list):
            return value["rows"]
        players = value.get("leaderboard", value.get("standings", value.get("players", [])))
    else:
        players = []
    ordered = [dict(player) for player in sorted(
        players, key=lambda player: player.get("score", 0), reverse=True
    )]
    prior_score: int | None = None
    rank = 0
    # competition ranks skip places after ties, producing 1, 1, 3.
    for index, player in enumerate(ordered, start=1):
        score = player.get("score", 0)
        if score != prior_score:
            rank = index
            prior_score = score
        player["rank"] = rank
    return ordered


def _render_standings(value: object, output: Callable[[str], None]) -> None:
    """show competition ranks so tied players share a place."""
    output("Final standings:")
    for player in _standings(value):
        output(f"  {player['rank']}. {player.get('username')} — {player.get('score', 0)}")


def run_game(
    api: object,
    *,
    key_source: object | None = None,
    output: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    _network_worker: _NetworkWorker | None = None,
) -> None:
    """poll snapshots and submit only keys that still match the displayed phase.

    one poll and one action may be pending; flags avoid filling the worker queue.
    used_moves records (round_id, action) pairs to suppress repeated keypresses.
    after a conflict or lost reply, reconciliation blocks uncertain input until a
    state poll establishes what the server accepted. it does not replay the move.
    """
    keys = key_source or TerminalKeys()
    worker = _network_worker or _NetworkWorker(api)
    owns_worker = _network_worker is None
    snapshot: dict | None = None
    highest_revision = -1
    displayed_signature: tuple | None = None
    displayed_remaining: int | None = None
    poll_in_flight = False
    action_in_flight = False
    leaderboard_requested = False
    reconciliation_pending = False
    start_retry_available = False
    next_poll = clock()
    used_moves: set[tuple[int, str]] = set()
    queued_keys: list[_KeyEvent] = []
    player_id = getattr(api, "player_id", None)
    started = False
    worker.submit("state", api.state)
    poll_in_flight = True
    next_poll = clock() + 1.0

    try:
        while True:
            # tag keys before applying new responses: a late key belongs to what was shown.
            if snapshot is not None:
                while True:
                    key = keys.poll()
                    if key is None:
                        break
                    queued_keys.append(
                        _KeyEvent(
                            key,
                            snapshot.get("phase"),
                            snapshot.get("round_id"),
                            reconciliation_pending,
                        )
                    )

            while True:
                try:
                    result = worker.results.get_nowait()
                except queue.Empty:
                    break

                if result.operation == "state":
                    poll_in_flight = False
                    if result.error is None:
                        fresh = result.value
                        revision = fresh.get("revision", -1)
                        if revision >= highest_revision:
                            # equal revisions refresh timers; older ones cannot roll back the screen.
                            snapshot = fresh
                            highest_revision = revision
                            if reconciliation_pending:
                                reconciliation_pending = False
                                start_retry_available = started and snapshot.get("phase") == "lobby"
                    else:
                        output(f"Could not refresh game state: {_error_text(result.error)}")
                elif result.operation == "leaderboard":
                    if result.error is not None:
                        output(f"Could not load final standings: {_error_text(result.error)}")
                    else:
                        _render_standings(result.value, output)
                    return
                else:
                    action_in_flight = False
                    if result.error is not None:
                        output(f"Move failed: {_error_text(result.error)}")
                        status = getattr(result.error, "status", object())
                        if status == 409 or status is None:
                            reconciliation_pending = True
                            start_retry_available = False
                            next_poll = clock()
                    else:
                        next_poll = clock()

            if snapshot is not None:
                signature = (
                    snapshot.get("revision"),
                    snapshot.get("phase"),
                    snapshot.get("round_id"),
                    snapshot.get("winner_id"),
                    snapshot.get("result"),
                )
                if signature != displayed_signature:
                    _render(snapshot, player_id, output)
                    displayed_signature = signature
                    displayed_remaining = snapshot.get("remaining_ms")
                elif (
                    snapshot.get("phase") in _PLAY_PHASES
                    and snapshot.get("remaining_ms") != displayed_remaining
                ):
                    remaining = max(0, snapshot.get("remaining_ms") or 0) / 1000
                    output(f"Time remaining: {remaining:.1f}s")
                    displayed_remaining = snapshot.get("remaining_ms")

                phase = snapshot.get("phase")
                if phase == "finished":
                    if not leaderboard_requested:
                        # fetch ranks once instead of inferring them from a partial display.
                        leaderboard_requested = True
                        worker.submit("leaderboard", api.leaderboard)

            if snapshot is None or snapshot.get("phase") != "finished":
                phase = snapshot.get("phase") if snapshot else "lobby"
                interval = 1.0 if phase == "lobby" else 0.25
                if not poll_in_flight and clock() >= next_poll:
                    worker.submit("state", api.state)
                    poll_in_flight = True
                    next_poll = clock() + interval

            while queued_keys:
                event = queued_keys.pop(0)
                if event.key.lower() == "q":
                    return
                if event.reconciliation_pending or snapshot is None or (
                    event.phase != snapshot.get("phase")
                    or event.round_id != snapshot.get("round_id")
                ):
                    # discard input captured before recovery or for an expired screen.
                    continue
                phase = snapshot.get("phase")
                round_id = snapshot.get("round_id")
                if phase == "lobby" and event.key in ("\r", "\n"):
                    if (
                        snapshot.get("host_id") == player_id
                        and len(snapshot.get("players", [])) >= 2
                        and (not started or start_retry_available)
                        and not reconciliation_pending
                        and not action_in_flight
                    ):
                        started = True
                        start_retry_available = False
                        action_in_flight = True
                        worker.submit("start", api.start)
                elif phase == "open" and event.key in ("\r", "\n"):
                    move = (round_id, "buzz")
                    if round_id is not None and move not in used_moves and not action_in_flight:
                        # remember this round so repeated enter presses cannot buzz twice.
                        used_moves.add(move)
                        action_in_flight = True
                        worker.submit("buzz", lambda round_id=round_id: api.buzz(round_id))
                elif phase == "answering" and event.key.upper() in _CHOICES:
                    move = (round_id, "answer")
                    if (
                        snapshot.get("winner_id") == player_id
                        and round_id is not None
                        and move not in used_moves
                        and not action_in_flight
                    ):
                        # the winner gets one answer attempt for this round.
                        used_moves.add(move)
                        action_in_flight = True
                        choice = event.key.upper()
                        worker.submit(
                            "answer",
                            lambda round_id=round_id, choice=choice: api.answer(round_id, choice),
                        )

            sleep(0.01)
    finally:
        if owns_worker:
            worker.close()
        close_keys = getattr(keys, "close", None)
        if close_keys:
            close_keys()
