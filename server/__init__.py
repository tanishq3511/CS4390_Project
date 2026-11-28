"""trivia game server package.

app.py exposes the fastapi app, rooms.py holds the room and token registries,
and the peer modules rounds.py (round engine) and quiz.py (question bank) are
loaded lazily by app.py so this package imports even before they exist.
"""
