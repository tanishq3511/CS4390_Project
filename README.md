# CS4390_Project
Final Project for CS4390 - Jinwen Wang

Team Members:
- Jaden Kuriakose
- Sai Karthik Battula (SXB230099)
- Irene Nguyen
- Daniel Suh
- Tanishq Akasapu (TXA230039)

## Running the game server

Install the Python dependencies and start the FastAPI server with one worker
(game rooms are stored in process memory):

```sh
python -m pip install -r requirements.txt
python -m uvicorn server.app:app --host 0.0.0.0 --port 8000 --workers 1
```

The API supports creating and joining games, starting rounds, buzzing,
answering, polling game state, and retrieving the leaderboard. See the
FastAPI interactive docs at `http://localhost:8000/docs` for request schemas.

## Using the Python HTTP client

`GameClient` in `client/client.py` keeps the room code and bearer token
returned by game creation or joining:

```python
from client import GameClient

with GameClient("http://localhost:8000") as game:
    session = game.create_game("Alice", question_count=5, max_players=4)
    state = game.get_state()
```

Create a separate client for each player. Client methods raise
`httpx.HTTPStatusError` for API failures; inspect `exception.response.json()` for
the server's `{error, message}` details.
