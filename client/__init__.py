"""terminal gameplay loop and testable client entry points."""

from .game import run_game
from .menu import run_cli

__all__ = ["run_cli", "run_game"]
