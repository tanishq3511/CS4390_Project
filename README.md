# CS4390_Project
Final Project for CS4390 - Jinwen Wang

Team Members:
- Jaden Kuriakose
- Sai Karthik Battula (SXB230099)
- Irene Nguyen
- Daniel Suh
- Tanishq Akasapu (TXA230039)

## Run the game

From the repository root, use Python 3.11. On macOS or Linux:

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn server.app:app --host 0.0.0.0 --port 8000 --workers 1
```

Keep one server worker because rooms live in memory. In two other terminals,
activate the same environment and run this command in each:

```sh
python -m client --server http://127.0.0.1:8000
```

On another machine, replace `127.0.0.1` with the server's LAN address. One
player chooses **c** to create a room; the other chooses **j** and enters the
displayed room code. The host presses Enter to start. During the open phase,
Enter buzzes in. The winner answers with A, B, C, or D. Both terminals display
the final standings.

## Run the tests

```sh
python -m pytest
python tests/e2e/run.py --server http://127.0.0.1:8000
```

Pytest starts its own server for the two-terminal smoke test. The standalone
driver uses the running server. It plays 20 two-player buzz races and a separate
four-round game for scoring, timeout, and reconnect. Start a fresh server for
each recorded run. See [the HTTP protocol](docs/protocol.md) for message formats.

See [the measured loopback run](docs/acceptance-run.txt) for the per-trial log.
