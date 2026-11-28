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
