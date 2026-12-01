"""exercise two independent players against a real server and log measured results.

each race uses a fresh room and separate client credentials/connections. a barrier
releases two requests together; acceptance requires one 200 and one 409, not a
specific player winning. compare shared state at the same revision so a normal
transition between polls cannot look like disagreement. exclude remaining_ms
because the server computes that countdown separately for each request.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import platform
from statistics import median
import sys
from threading import Barrier
import time

ROOT = Path(__file__).resolve().parents[2]
# direct script execution puts this directory on sys.path, not the repository root.
sys.path.insert(0, str(ROOT))

from client_api import ApiError, GameAPI


class MeasuredAPI(GameAPI):
    """record the actual response code without replacing the production transport."""

    last_status: int | None = None

    def _request(self, *args, **kwargs):
        self.last_status = None
        try:
            result, self.last_status = super()._request(*args, **kwargs)
        except ApiError as error:
            self.last_status = error.status
            raise
        return result, self.last_status


def require(condition, message):
    """keep acceptance failures active even when python assertions are optimized out."""
    if not condition:
        raise AssertionError(message)


def public_state(state):
    """ignore only elapsed time; winner, result, scores and revision must still match."""
    return {key: value for key, value in state.items() if key != "remaining_ms"}


def wait_state(players, phase, round_id, timeout=45):
    """bound polling and retain the last replies so a stalled phase is diagnosable."""
    deadline = time.monotonic() + timeout
    last = []
    while time.monotonic() < deadline:
        last = [player.state() for player in players]
        if all(s["phase"] == phase and s["round_id"] == round_id for s in last):
            if len({s["revision"] for s in last}) == 1:
                require(all(public_state(s) == public_state(last[0]) for s in last),
                        f"same revision diverged: {last!r}")
                return last[0]
        time.sleep(0.05)
    raise AssertionError(f"waiting for {phase} round {round_id}; last states: {last!r}")


def open_game(url, questions):
    """use a fresh room and identities so earlier trials cannot influence this one."""
    a, b = (MeasuredAPI(url, timeout=2) for _ in range(2))
    a.create("A", questions, 2)
    b.join(a.code, "B")
    require(a.player_id != b.player_id and a.token != b.token,
            "players did not get distinct identities")
    a.start()
    return a, b


def race(players, round_id):
    """release independent connections together to exercise the server's room lock."""
    gate = Barrier(2, timeout=3)

    def send(player):
        gate.wait()
        # time after the barrier: rtt includes transport, server work and client decoding.
        # this measures the observed round trip, not one-way latency or keypress order.
        start = time.perf_counter()
        try:
            reply = player.buzz(round_id)
            code = None
        except ApiError as error:
            reply, code = None, error.code
        return player.last_status, (time.perf_counter() - start) * 1000, reply, code

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(send, player) for player in players]
        results = [p.result(timeout=8) for p in pending]
    statuses = [r[0] for r in results]
    require(statuses in ([200, 409], [409, 200]),
            f"expected one 200 and one 409, got {statuses!r}: {[r[3] for r in results]}")
    index = statuses.index(200)
    # answer as the accepted player; completion order alone does not identify the winner.
    winner = players[index]
    require(results[index][2]["winner_id"] == winner.player_id, "wrong winner in buzz reply")
    require(results[1-index][3] == "phase_closed", "lost buzz did not close the phase")
    return winner, results


def expect_conflict(player, action, code):
    """require the expected rejection instead of treating any server failure as success."""
    try:
        action()
    except ApiError as error:
        require((error.status, error.code) == (409, code),
                f"expected 409 {code}, got {error.status} {error.code}")
        return
    raise AssertionError("conflicting move unexpectedly succeeded")


def scores(state):
    """compare by unique username so roster order cannot hide a score mismatch."""
    return {p["username"]: p["score"] for p in state["players"]}


def check_reveal(state, outcome, delta, expected_scores):
    """check both the announced outcome and its effect on the authoritative roster."""
    require((state["result"]["outcome"], state["result"]["delta"]) == (outcome, delta),
            f"unexpected reveal: {state['result']!r}")
    require(scores(state) == expected_scores, f"unexpected scores: {scores(state)!r}")


def standings(players, expected):
    """require identical final boards and expected ranks, not merely equal wrong scores."""
    boards = [player.leaderboard() for player in players]
    require(boards[0] == boards[1] and boards[0]["final"], f"bad final boards: {boards!r}")
    got = [(row["username"], row["score"], row["rank"]) for row in boards[0]["rows"]]
    require(got == expected, f"expected {expected!r}, got {got!r}")
    return got


def run(url, trials):
    """separate race trials from controlled scoring, timeout and reconnect checks."""
    bank = json.loads((ROOT / "data/questions.json").read_text())
    answers = {q["id"]: q["correct_choice"] for q in bank}
    # the checkout's private bank provides an oracle without leaking keys through the api.
    print(f"Python {platform.python_version()} | real HTTP against {url} | {trials} trials",
          flush=True)
    rtts = []
    for i in range(1, trials + 1):
        players = open_game(url, 1)
        opened = wait_state(players, "open", 1)
        winner, results = race(players, 1)
        claimed = wait_state(players, "answering", 1)
        require(claimed["winner_id"] == winner.player_id, "clients did not see the winner")
        winner.answer(1, answers[opened["question"]["id"]])
        revealed = wait_state(players, "reveal", 1)
        winner_name = "A" if winner is players[0] else "B"
        other_name = "B" if winner_name == "A" else "A"
        check_reveal(revealed, "correct", 1, {winner_name: 1, other_name: 0})
        wait_state(players, "finished", 1)
        standings(players, [(winner_name, 1, 1), (other_name, 0, 2)])
        rtts.extend(r[1] for r in results)
        print(f"race {i:02}: A {results[0][0]} {results[0][1]:.2f} ms | "
              f"B {results[1][0]} {results[1][1]:.2f} ms | winner {winner_name} | boards match",
              flush=True)

    # correct a, wrong b, timed-out a and no buzz isolate the four scoring outcomes.
    a, b = players = open_game(url, 4)
    opened = wait_state(players, "open", 1)
    a.buzz(1)
    correct = answers[opened["question"]["id"]]
    a.answer(1, correct)
    before = wait_state(players, "reveal", 1)
    check_reveal(before, "correct", 1, {"A": 1, "B": 0})
    expect_conflict(a, lambda: a.answer(1, correct), "phase_closed")
    require(public_state(wait_state(players, "reveal", 1)) == public_state(before),
            "duplicate answer changed state")

    opened = wait_state(players, "open", 2)
    expect_conflict(a, lambda: a.buzz(1), "stale_round")
    require(public_state(wait_state(players, "open", 2)) == public_state(opened),
            "stale buzz changed state")
    b.buzz(2)
    wrong = next(ch for ch in "ABCD" if ch != answers[opened["question"]["id"]])
    b.answer(2, wrong)
    check_reveal(wait_state(players, "reveal", 2), "wrong", -1, {"A": 1, "B": -1})

    wait_state(players, "open", 3)
    a.buzz(3)
    wait_start = time.monotonic()
    # the client closes tcp after each request; player a now sends nothing until finish.
    timed_out = wait_state([b], "reveal", 3)
    require(timed_out["winner_id"] == a.player_id, "timeout did not retain A as winner")
    check_reveal(timed_out, "timeout", -1, {"A": 0, "B": -1})
    print(f"winner stopped sending requests: B observed timeout after "
          f"{time.monotonic()-wait_start:.2f} s, A score 1 -> 0", flush=True)
    wait_state([b], "open", 4)
    check_reveal(wait_state([b], "reveal", 4), "no_buzz", 0, {"A": 0, "B": -1})
    wait_state([b], "finished", 4)

    # reconnect using a new client and the original in-memory session, not a fresh join.
    resumed = MeasuredAPI(url, timeout=2)
    resumed.code, resumed.player_id, resumed.token = a.code, a.player_id, a.token
    wait_state([resumed, b], "finished", 4)
    rows = standings([resumed, b], [("A", 0, 1), ("B", -1, 2)])
    # nearest-rank p95 selects an observed sample; the median limits outlier influence.
    p95 = sorted(rtts)[max(0, (95 * len(rtts) + 99) // 100 - 1)]
    print(f"single winner: {trials}/{trials} | HTTP 200: {trials} | HTTP 409: {trials}")
    print(f"buzz RTT ms ({len(rtts)} requests): min {min(rtts):.2f}, "
          f"median {median(rtts):.2f}, p95 {p95:.2f}, max {max(rtts):.2f}")
    print(f"both final boards match after original-token reconnect: {rows!r}")
    print("duplicate answer and stale buzz: 409; no score or revision change")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--trials", type=int, default=20)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    run(args.server, args.trials)
