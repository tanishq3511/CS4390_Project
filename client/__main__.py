"""command-line entry point for connecting to a reachable trivia server."""

import argparse

from client.menu import run_cli


def main() -> None:
    """load the project http client only when a player starts the terminal app."""
    parser = argparse.ArgumentParser(description="play multiplayer trivia in your terminal")
    parser.add_argument("--server", required=True, help="reachable server base URL")
    args = parser.parse_args()
    from client_api import GameAPI

    run_cli(GameAPI, args.server)


if __name__ == "__main__":
    main()
