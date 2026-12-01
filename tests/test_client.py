"""focused tests for the terminal client's player-visible game behavior."""

from __future__ import annotations

import queue
import time

from client.game import run_game
from client.menu import run_cli


class ApiError(Exception):
    """mirror transport error fields so recovery tests need no network failures."""

    def __init__(self, status: int | None, message: str = "request failed") -> None:
        super().__init__(message)
        self.status = status
        self.code = "failed"
        self.message = message


class FakeAPI:
    """script state and failures while recording moves to expose unintended retries."""

    def __init__(self, snapshots: list[dict], player_id: str = "p1") -> None:
        self.snapshots = queue.Queue()
        for snapshot in snapshots:
            self.snapshots.put(snapshot)
        self.player_id = player_id
        self.last_snapshot = snapshots[0]
        self.calls: list[tuple] = []
        self.actions: dict[str, object] = {}

    def state(self) -> dict:
        self.calls.append(("state",))
        try:
            self.last_snapshot = self.snapshots.get_nowait()
            return self.last_snapshot
        except queue.Empty:
            return self.last_snapshot

    def start(self) -> dict:
        self.calls.append(("start",))
        return self._action("start")

    def buzz(self, round_id: int) -> dict:
        self.calls.append(("buzz", round_id))
        return self._action("buzz")

    def answer(self, round_id: int, choice: str) -> dict:
        self.calls.append(("answer", round_id, choice))
        return self._action("answer")

    def leaderboard(self) -> dict:
        self.calls.append(("leaderboard",))
        return {"final": True, "rows": [
            {"rank": 1, "player_id": "p1", "username": "Irene", "score": 2},
            {"rank": 1, "player_id": "p2", "username": "Lee", "score": 2},
            {"rank": 3, "player_id": "p3", "username": "Kim", "score": 0},
        ]}

    def create(self, username: str, question_count: int, max_players: int) -> None:
        self.calls.append(("create", username, question_count, max_players))
        self._action("create")

    def join(self, code: str, username: str) -> None:
        self.calls.append(("join", code, username))

    def _action(self, name: str) -> dict:
        action = self.actions.get(name)
        if isinstance(action, Exception):
            raise action
        return {}


class Keys:
    """release a key only after its prompt is shown, matching a player's visible phase."""

    def __init__(self, output: list[str], *steps: tuple[str, str]) -> None:
        self.output = output
        self.steps = list(steps)
        self.pause_once = False

    def poll(self) -> str | None:
        if self.pause_once:
            self.pause_once = False
            return None
        if self.steps and self.steps[0][0] in self.output[-2:]:
            _, key = self.steps.pop(0)
            self.pause_once = True
            return key
        return None


def snapshot(
    phase: str,
    revision: int,
    *,
    round_id: int | None = None,
    host_id: str = "p1",
    winner_id: str | None = None,
) -> dict:
    return {
        "code": "ABC123",
        "host_id": host_id,
        "players": [
            {"id": "p1", "username": "Irene", "score": 0},
            {"id": "p2", "username": "Lee", "score": 0},
        ],
        "question_count": 1,
        "max_players": 2,
        "phase": phase,
        "revision": revision,
        "round_id": round_id,
        "remaining_ms": None if phase in {"lobby", "finished"} else 3000,
        "question": (
            {"id": "q1", "prompt": "2 + 2?", "choices": {"A": "3", "B": "4", "C": "5", "D": "6"}}
            if phase in {"open", "answering", "reveal"}
            else None
        ),
        "winner_id": winner_id,
        "result": (
            {"outcome": "correct", "correct_choice": "B", "delta": 1}
            if phase in {"reveal", "finished"}
            else None
        ),
    }


class FastClock:
    """advance poll scheduling quickly while yielding time to the real worker thread."""

    def __init__(self) -> None:
        self.value = 0.0

    def now(self) -> float:
        self.value += 0.3
        return self.value

    def sleep(self, duration: float) -> None:
        self.value += duration
        time.sleep(0.001)


def test_create_start_buzz_answer_and_final_tie_ranking() -> None:
    host = FakeAPI(
        [
            snapshot("lobby", 1),
            snapshot("countdown", 2, round_id=1),
            snapshot("open", 3, round_id=1),
            snapshot("answering", 4, round_id=1, winner_id="p1"),
            snapshot("reveal", 5, round_id=1, winner_id="p1"),
            snapshot("finished", 6, round_id=1, winner_id="p1"),
        ]
    )
    prompts = iter(["c", "Irene", "1", "2"])
    outputs: list[str] = []
    run_cli(
        lambda url: host,
        "http://127.0.0.1:8000",
        prompt=lambda _: next(prompts),
        output=outputs.append,
        key_source_factory=lambda: Keys(
            outputs,
            ("Press Enter to start.", "\n"),
            ("Press Enter to buzz.", "\n"),
            ("You won the buzzer. Press A, B, C, or D to answer.", "B"),
        ),
    )
    assert ("create", "Irene", 1, 2) in host.calls
    assert ("start",) in host.calls
    assert ("buzz", 1) in host.calls
    assert ("answer", 1, "B") in host.calls
    assert ("leaderboard",) in host.calls
    assert "  1. Irene — 2" in outputs
    assert "  1. Lee — 2" in outputs
    assert "  3. Kim — 0" in outputs


def test_joining_and_waiting_player_cannot_start_or_answer() -> None:
    waiting = FakeAPI(
        [
            snapshot("lobby", 1, host_id="p2"),
            snapshot("answering", 2, round_id=1, host_id="p2", winner_id="p2"),
            snapshot("finished", 3, round_id=1, host_id="p2", winner_id="p2"),
        ]
    )
    prompts = iter(["j", "Irene", "ABC123"])
    outputs: list[str] = []
    run_cli(
        lambda url: waiting,
        "http://example.test",
        prompt=lambda _: next(prompts),
        output=outputs.append,
        key_source_factory=lambda: Keys(
            outputs,
            ("Waiting for the host to start.", "\n"),
            ("Waiting for Lee to answer.", "A"),
        ),
    )
    assert ("join", "ABC123", "Irene") in waiting.calls
    assert ("start",) not in waiting.calls
    assert not any(call[0] == "answer" for call in waiting.calls)


def test_first_buzz_claims_and_loser_is_not_allowed_to_answer() -> None:
    api = FakeAPI(
        [
            snapshot("open", 1, round_id=1),
            snapshot("answering", 2, round_id=1, winner_id="p2"),
            snapshot("finished", 3, round_id=1, winner_id="p2"),
        ]
    )
    output: list[str] = []
    clock = FastClock()
    run_game(
        api,
        key_source=Keys(output, ("Press Enter to buzz.", "\n"), ("Waiting for Lee to answer.", "B")),
        output=output.append,
        clock=clock.now,
        sleep=clock.sleep,
    )
    assert ("buzz", 1) in api.calls
    assert not any(call[0] == "answer" for call in api.calls)


def test_phase_change_discards_key_captured_for_old_round() -> None:
    api = FakeAPI(
        [
            snapshot("open", 1, round_id=1),
            snapshot("open", 2, round_id=2),
            snapshot("finished", 3, round_id=2),
        ]
    )

    class TransitionKeys:
        """release old-screen input after a newer snapshot arrives to expose stale moves."""

        def __init__(self) -> None:
            self.output: list[str] = []
            self.sent = False
            self.pause_once = False

        def poll(self) -> str | None:
            if self.pause_once:
                self.pause_once = False
                return None
            if (
                not self.sent
                and "Question 1 · open · 3.0s" in self.output
                and api.last_snapshot.get("round_id") == 2
            ):
                self.sent = True
                self.pause_once = True
                return "\n"
            return None

    keys = TransitionKeys()
    output: list[str] = []
    keys.output = output
    clock = FastClock()
    run_game(api, key_source=keys, output=output.append, clock=clock.now, sleep=clock.sleep)
    assert not any(call[0] == "buzz" for call in api.calls)


def test_lost_authenticated_post_refreshes_state_without_retrying() -> None:
    api = FakeAPI(
        [
            snapshot("open", 1, round_id=1),
            snapshot("finished", 2, round_id=1),
        ]
    )
    api.actions["buzz"] = ApiError(None, "connection dropped")
    output: list[str] = []
    clock = FastClock()
    run_game(
        api,
        key_source=Keys(output, ("Press Enter to buzz.", "\n")),
        output=output.append,
        clock=clock.now,
        sleep=clock.sleep,
    )
    assert api.calls.count(("buzz", 1)) == 1
    assert api.calls.count(("state",)) >= 2
    assert any("connection dropped" in line for line in output)


def test_conflict_refreshes_state_and_same_revision_refreshes_timer() -> None:
    refreshed = snapshot("open", 1, round_id=1)
    refreshed["remaining_ms"] = 2750
    api = FakeAPI(
        [
            snapshot("open", 1, round_id=1),
            refreshed,
            snapshot("finished", 2, round_id=1),
        ]
    )
    api.actions["buzz"] = ApiError(409)
    output: list[str] = []
    clock = FastClock()
    run_game(
        api,
        key_source=Keys(output, ("Press Enter to buzz.", "\n")),
        output=output.append,
        clock=clock.now,
        sleep=clock.sleep,
    )
    assert api.calls.count(("buzz", 1)) == 1
    assert api.calls.count(("state",)) >= 3
    assert "Time remaining: 2.8s" in output


def test_lost_create_response_returns_to_menu_without_retrying() -> None:
    api = FakeAPI([snapshot("lobby", 1)])
    api.actions["create"] = ApiError(None, "connection dropped")
    prompts = iter(["c", "Irene", "1", "2", "q"])
    outputs: list[str] = []
    run_cli(lambda url: api, "http://example.test", prompt=lambda _: next(prompts), output=outputs.append)
    assert api.calls.count(("create", "Irene", 1, 2)) == 1
    assert any("connection dropped" in line for line in outputs)
