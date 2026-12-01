"""play a full game through two real terminal processes and a live http server."""

import errno
import os
from pathlib import Path
import pty
import re
import select
import socket
import subprocess
import sys
import time

from client_api import ApiError, GameAPI

ROOT = Path(__file__).resolve().parents[2]


class Terminal:
    """send actual terminal keystrokes and wait for freshly rendered output."""

    def __init__(self, url):
        # a pseudo-terminal exercises real cbreak input, unlike a pipe or fake key source.
        self.master, slave = pty.openpty()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "client", "--server", url],
                cwd=ROOT, stdin=slave, stdout=slave, stderr=slave,
            )
        finally:
            os.close(slave)
        self.buffer = b""
        self.cursor = 0

    def send(self, value):
        os.write(self.master, value.encode())

    def expect(self, pattern, timeout=15):
        """consume only fresh output so an earlier phase cannot satisfy a later check."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            match = re.search(pattern, self.buffer[self.cursor:])
            if match:
                self.cursor += match.end()
                return match
            ready, _, _ = select.select([self.master], [], [], max(0, deadline-time.monotonic()))
            if ready:
                try:
                    chunk = os.read(self.master, 8192)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                self.buffer += chunk
        raise AssertionError(f"missing {pattern!r}; terminal output: {self.buffer[-4000:]!r}")

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        os.close(self.master)


def test_two_terminals_finish_one_round():
    """prove rendered winner/result/standings survive the real cli-to-server path."""
    # inherit a bound socket to avoid guessing or racing for a free port.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server.app:app",
             "--fd", str(listener.fileno()), "--workers", "1"],
            cwd=ROOT, pass_fds=(listener.fileno(),),
        )
    terminals = []
    try:
        url = f"http://127.0.0.1:{port}"
        health = GameAPI(url, timeout=0.3)
        deadline = time.monotonic() + 8
        while True:
            try:
                health._request("GET", "/openapi.json", None)
                break
            except ApiError:
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        a = Terminal(url)
        terminals.append(a)
        b = Terminal(url)
        terminals.append(b)

        a.expect(rb"Create or join")
        a.send("c\n")
        a.expect(rb"Username:")
        a.send("Alice\n")
        a.expect(rb"Questions")
        a.send("1\n")
        a.expect(rb"Player slots")
        a.send("2\n")
        code = a.expect(rb"Room ([A-Z0-9]+)").group(1).decode()
        b.expect(rb"Create or join")
        b.send("j\n")
        b.expect(rb"Username:")
        b.send("Bob\n")
        b.expect(rb"Room code:")
        b.send(code + "\n")
        a.expect(rb"Bob")
        b.expect(rb"Room " + code.encode())
        a.send("\r")
        a.expect(rb"Question 1 .* open")
        b.expect(rb"Question 1 .* open")
        a.send("\r")
        a.expect(rb"Question 1 .* answering")
        b.expect(rb"Question 1 .* answering")
        a.send("A")
        result = a.expect(rb"Result: (correct|wrong)").group(1)
        b.expect(rb"Result: " + result)
        scores = []
        for player in (a, b):
            player.expect(rb"Final standings")
            line = rb"[12]\. (?:Alice|Bob) \xe2\x80\x94 -?\d+"
            scores.append(player.expect(b"(" + line + rb"\r?\n +" + line + rb")[\r\n]").group(1))
            assert player.proc.wait(timeout=5) == 0
        assert scores[0] == scores[1]
        expected = "1. Alice — 1\n2. Bob — 0" if result == b"correct" else "1. Bob — 0\n2. Alice — -1"
        assert "\n".join(line.strip() for line in scores[0].decode().splitlines()) == expected
    finally:
        for term in terminals:
            term.close()
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
