# HTTP client protocol

`client_api.GameAPI(base_url, timeout=10.0)` represents one player. It uses
Python 3.11 standard-library HTTP and JSON; each synchronous call opens and closes
its own TCP connection. HTTPS uses the standard certificate verification defaults.
Create a separate instance for every player. Successful `create` and `join` calls
store `code`, `player_id` and `token` together. These credentials remain in memory.
An existing session can poll again after a disconnect using its original token.

```python
from client_api import ApiError, GameAPI

player = GameAPI("http://127.0.0.1:8000")
session = player.create("Alice", question_count=4, max_players=2)
state = player.state()
```

## Routes and credentials

Requests and responses use JSON objects. POSTs send `Content-Type: application/json`;
GETs have no JSON body. Only authenticated actions send
`Authorization: Bearer <token>`. Join codes are trimmed, uppercased and URL-encoded
as a single path segment. Answer letters are sent uppercase. The server validates
membership, host/winner privileges, round IDs, choices and deadlines.

| Python method | HTTP route | JSON request | Success response |
| --- | --- | --- | --- |
| `create("A", 1, 2)` | `POST /games` | `{"username":"A","question_count":1,"max_players":2}` | 201 `{code,player_id,token}` |
| `join("abc123", "B")` | `POST /games/ABC123/join` | `{"username":"B"}` | 201 `{code,player_id,token}` |
| `start()` | `POST /games/ABC123/start` | `{}` | 200 snapshot |
| `state()` | `GET /games/ABC123/state` | none | 200 snapshot |
| `buzz(1)` | `POST /games/ABC123/buzz` | `{"round_id":1}` | 200 snapshot |
| `answer(1, "B")` | `POST /games/ABC123/answer` | `{"round_id":1,"choice":"B"}` | 200 snapshot |
| `leaderboard()` | `GET /games/ABC123/leaderboard` | none | 200 `{final,rows}` |

`tests/fixtures/protocol/examples.json` contains complete synthetic request/response
examples for all seven routes and snapshots for all six phases. Tests send those
requests to an in-process HTTP server over real TCP and compare methods, paths,
bodies, credentials and decoded responses. Fixture credentials are invented.

## Shared snapshots

Every snapshot includes `code`, `host_id`, `players`, `question_count`, `max_players`,
`phase`, `revision`, `round_id`, `remaining_ms`, `question`, `winner_id` and `result`.
Players have `id`, `username` and `score`. Question choices map A-D to text.

| Phase | Round | Timer | Question | Winner and result |
| --- | --- | --- | --- | --- |
| lobby | null | null | null | both null |
| countdown | current integer | milliseconds | null | both null |
| open | current integer | milliseconds | `{id,prompt,choices}` | both null |
| answering | current integer | milliseconds | `{id,prompt,choices}` | winner ID; result null |
| reveal | current integer | milliseconds | `{id,prompt,choices}` | winner ID or null; result object |
| finished | last integer | null | null | retained last winner and result |

Results contain `outcome`, `correct_choice` and `delta`. Outcomes are `correct`,
`wrong`, `timeout` and `no_buzz`. Leaderboard rows contain `rank`, `player_id`,
`username` and `score`; `final` is true only after the game finishes. The client
returns decoded dictionaries without changing revisions, winners or scores.

## Errors and uncertain replies

`ApiError.status` preserves an HTTP error status; `.code` and `.message` preserve
the server's `{error,message}` strings. Expected domain statuses include 401 for
bad credentials, 403 for insufficient privileges, 404 for an unknown room, 409
for a stale or closed action, and 422 for invalid input. Invalid JSON/object or
incomplete session responses raise `invalid_response` with the received status.
Authenticated actions without a local session raise `RuntimeError` before sending.

Connection failures and timeouts raise `ApiError(None, "network_error", message)`.
The timeout must be finite and positive. There are no automatic POST retries or
redirects: the server may have accepted a move even when its response was lost.
After a lost authenticated reply or a 409, poll `state()` with the existing token.
After a lost create/join reply, show the failure; credentials may never have arrived.
A failed request leaves previously stored credentials intact.

## Redacted example trace

This is a synthetic illustration, not a measured acceptance run. Actual tokens
must be removed before including traces in a report.

```text
A -> POST /games {"username":"A","question_count":1,"max_players":2}
  <- 201 {"code":"ABC123","player_id":"a","token":"<redacted>"}
B -> POST /games/ABC123/join {"username":"B"}
  <- 201 {"code":"ABC123","player_id":"b","token":"<redacted>"}
A -> POST /games/ABC123/start {} [authorization redacted]
  <- 200 snapshot: phase=countdown, revision=2
A -> GET /games/ABC123/state [authorization redacted]
  <- 200 snapshot: phase=open, round_id=1, revision=3
A -> POST /games/ABC123/buzz {"round_id":1} [authorization redacted]
  <- 200 snapshot: phase=answering, winner_id=a, revision=4
B -> POST /games/ABC123/buzz {"round_id":1} [authorization redacted]
  <- 409 {"error":"phase_closed","message":"phase_closed"}
A -> POST /games/ABC123/answer {"round_id":1,"choice":"B"} [authorization redacted]
  <- 200 snapshot: phase=reveal, revision=5, result={outcome:correct,correct_choice:B,delta:1}
B -> GET /games/ABC123/state [authorization redacted]
  <- 200 snapshot: phase=finished, revision=6, players=[{id:a,username:A,score:1},{id:b,username:B,score:0}]
A -> GET /games/ABC123/leaderboard [authorization redacted]
  <- 200 {"final":true,"rows":[{"rank":1,"player_id":"a","username":"A","score":1},{"rank":2,"player_id":"b","username":"B","score":0}]}
```

## Validation

From the repository root with Python 3.11 and installed requirements:

```sh
python -m pytest tests/test_client_api.py
python -m pytest
python -m client --help
```

The HTTP tests cover separate player connections/tokens, server errors including
409, lost replies without retries, bounded timeouts, and all route/phase examples.
A local server wiring test uses the merged FastAPI server and real engine with a
fake clock; it does not replace the final live acceptance driver or device demo.
