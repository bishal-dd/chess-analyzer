"""Analyze your finished chess.com games with a local Stockfish.

Setup:  pip install chess
Usage:  python analyze_chesscom.py YOUR_USERNAME --last 5
        python analyze_chesscom.py YOUR_USERNAME --pgn game.pgn
        python analyze_chesscom.py YOUR_USERNAME --engine "C:/stockfish/stockfish.exe"

Prints your mistakes and writes an annotated PGN you can open in any chess GUI.
"""
import argparse
import io
import json
import math
import os
import shutil
import sys
import urllib.error
import urllib.request

import chess
import chess.engine
import chess.pgn

# Drop in winning chances (percentage points) needed for each label
LEVELS = [(30, "Blunder", chess.pgn.NAG_BLUNDER),
          (20, "Mistake", chess.pgn.NAG_MISTAKE),
          (10, "Inaccuracy", chess.pgn.NAG_DUBIOUS_MOVE)]


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "personal-game-analyzer/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_games(username, count):
    """Return the newest `count` standard games, newest first."""
    base = f"https://api.chess.com/pub/player/{username.lower()}/games/archives"
    games = []
    for month in reversed(get_json(base)["archives"]):
        for g in reversed(get_json(month)["games"]):
            if g.get("rules") == "chess" and g.get("pgn"):
                games.append(chess.pgn.read_game(io.StringIO(g["pgn"])))
                if len(games) == count:
                    return games
    return games


def read_pgn(path):
    games = []
    with open(path, encoding="utf-8") as f:
        while (g := chess.pgn.read_game(f)) is not None:
            games.append(g)
    return games


def win_percent(score):
    """Convert an engine score to winning chances, 0-100."""
    if score.is_mate():
        return 100.0 if score > chess.engine.Cp(0) else 0.0
    return 100 / (1 + math.exp(-0.00368208 * score.score()))


def show(score):
    if score.is_mate():
        return f"mate {score.mate():+d}"
    return f"{score.score() / 100:+.2f}"


def analyze(game, username, engine, limit):
    h = game.headers
    if h.get("White", "").lower() == username.lower():
        me = chess.WHITE
    elif h.get("Black", "").lower() == username.lower():
        me = chess.BLACK
    else:
        print(f"\nSkipped {h.get('White')} vs {h.get('Black')}: {username} is not a player")
        return False

    print(f"\n{h.get('White')} vs {h.get('Black')}  {h.get('Result')}  "
          f"{h.get('Date')}  {h.get('Link', '')}")
    counts = {name: 0 for _, name, _ in LEVELS}
    moves = losses = 0

    # list() first, because variations are added while looping
    for node in list(game.mainline()):
        board = node.parent.board()
        if board.turn != me:
            continue
        before = engine.analyse(board, limit)
        best_line = before.get("pv", [])
        best_score = before["score"].pov(me)
        after_board = node.board()
        if best_line and best_line[0] == node.move:
            score = best_score
        elif after_board.is_checkmate():
            score = chess.engine.MateGiven
        elif after_board.is_game_over():
            score = chess.engine.Cp(0)
        else:
            score = engine.analyse(after_board, limit)["score"].pov(me)

        drop = max(0.0, win_percent(best_score) - win_percent(score))
        moves += 1
        losses += drop
        for threshold, name, nag in LEVELS:
            if drop >= threshold and best_line:
                counts[name] += 1
                node.nags.add(nag)
                best = board.san(best_line[0])
                dots = "." if me == chess.WHITE else "..."
                print(f"  {board.fullmove_number}{dots}{board.san(node.move)}  {name}: "
                      f"{show(best_score)} -> {show(score)}, better was {best}")
                note = f"{name}. {show(best_score)} -> {show(score)}. Best: {best}"
                if hasattr(node, "comments"):  # newer versions of the chess library
                    node.comments = [*node.comments, note]
                else:
                    node.comment = f"{node.comment} {note}".strip()
                node.parent.add_line(best_line[:6])
                break

    summary = ", ".join(f"{name}: {n}" for name, n in counts.items())
    print(f"  {summary}, average loss per move: {losses / max(moves, 1):.1f}%")
    return True


def main():
    p = argparse.ArgumentParser(description="Analyze your chess.com games with Stockfish")
    p.add_argument("username")
    p.add_argument("--last", type=int, default=3, help="number of recent games (default 3)")
    p.add_argument("--time", type=float, default=0.3, help="seconds per position (default 0.3)")
    p.add_argument("--engine", default="stockfish", help="path to the Stockfish executable")
    p.add_argument("--pgn", help="analyze a local PGN file instead of downloading")
    p.add_argument("--out", default="analyzed.pgn", help="annotated output file")
    args = p.parse_args()

    path = shutil.which(args.engine)
    if not path:
        sys.exit("Stockfish not found. Pass its full path with --engine")
    try:
        games = read_pgn(args.pgn) if args.pgn else fetch_games(args.username, args.last)
    except urllib.error.HTTPError as e:
        sys.exit(f"chess.com returned {e.code}. Check the username.")
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach chess.com: {e.reason}")
    if not games:
        sys.exit("No games found.")

    with chess.engine.SimpleEngine.popen_uci(path) as engine:
        engine.configure({"Threads": max(1, (os.cpu_count() or 2) - 2), "Hash": 256})
        with open(args.out, "w", encoding="utf-8") as f:
            for game in games:
                if analyze(game, args.username, engine, chess.engine.Limit(time=args.time)):
                    print(game, file=f, end="\n\n")
    print(f"\nAnnotated games saved to {args.out}")


if __name__ == "__main__":
    main()