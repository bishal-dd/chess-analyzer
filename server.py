"""Local game review for chess.com games, powered by your own Stockfish.

Setup:  pip install chess
Usage:  python server.py bishal12344
Then open http://127.0.0.1:8000 (it opens by itself). Keep review.html beside this file.
"""
import argparse
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import chess
import chess.engine
import chess.pgn
import chess.svg

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".review_cache"
GAMES = {}  # id -> {"info": ..., "pgn": ...}, filled when a game list is loaded
ENGINE_LOCK = threading.Lock()  # one analysis at a time

# Drop in winning chances (percentage points) at which each grade starts
GRADES = [(30, "blunder"), (20, "mistake"), (10, "inaccuracy"), (3, "good"), (0, "excellent")]


# ---------- chess.com ----------

def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "personal-game-review/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def list_games(user, count):
    base = f"https://api.chess.com/pub/player/{user.lower()}/games/archives"
    found = []
    for month in reversed(get_json(base)["archives"]):
        for g in reversed(get_json(month)["games"]):
            if g.get("rules") != "chess" or not g.get("pgn"):
                continue
            gid = hashlib.sha1((g.get("url") or g["pgn"]).encode()).hexdigest()[:16]
            white, black = g["white"], g["black"]
            is_white = white["username"].lower() == user.lower()
            mine, theirs = (white, black) if is_white else (black, white)
            outcome = ("won" if mine["result"] == "win" else
                       "lost" if theirs["result"] == "win" else "drew")
            info = {
                "id": gid, "url": g.get("url", ""), "time_class": g.get("time_class", ""),
                "end_time": g.get("end_time", 0), "outcome": outcome,
                "me": "white" if is_white else "black",
                "white": {"name": white["username"], "rating": white.get("rating")},
                "black": {"name": black["username"], "rating": black.get("rating")},
            }
            GAMES[gid] = {"info": info, "pgn": g["pgn"]}
            found.append(info)
            if len(found) == count:
                return found
    return found


# ---------- analysis ----------

def win_percent(cp):
    return 100 / (1 + math.exp(-0.00368208 * cp))


def describe(score):
    """Engine score from White's side, as plain data."""
    if score.is_mate():
        n = score.mate()
        white_wins = score > chess.engine.Cp(0)
        return {"win": 100.0 if white_wins else 0.0,
                "text": f"M{abs(n)}" if n else "#"}
    cp = score.score()
    return {"win": win_percent(cp), "text": f"{cp / 100:+.1f}"}


def evaluate(board, engine, limit):
    """Evaluation and best line for one position."""
    if board.is_checkmate():
        return {"win": 0.0 if board.turn == chess.WHITE else 100.0, "text": "#", "line": []}
    if board.is_game_over():
        return {"win": 50.0, "text": "0.0", "line": []}
    result = engine.analyse(board, limit)
    out = describe(result["score"].white())
    line, b = [], board.copy(stack=False)
    for move in result.get("pv", [])[:8]:
        san = b.san(move)
        b.push(move)
        line.append({"san": san, "uci": move.uci(), "fen": b.board_fen()})
    out["line"] = line
    return out


def side(ev, white):
    """Winning chances from one player's point of view."""
    return ev["win"] if white else 100 - ev["win"]


def grade(evals, ply, moves):
    """Grade the move that led to position `ply`."""
    before, after, move = evals[ply - 1], evals[ply], moves[ply - 1]
    white = move["white"]
    had, has = side(before, white), side(after, white)
    drop = max(0.0, had - has)
    if before["line"] and before["line"][0]["uci"] == move["uci"]:
        return {"label": "best", "drop": 0.0}

    # Miss: a chance you let go without ending up worse than before you got it
    missed_mate = before["text"].startswith("M") and had == 100 and 50 <= has < 100
    gift = max(0.0, had - side(evals[ply - 2], white)) if ply > 1 else 0.0
    missed_gift = gift >= 10 and drop >= 10 and had > 50 and drop <= gift + 10
    if missed_mate or missed_gift:
        label = "miss"
    else:
        label = next(name for limit, name in GRADES if drop >= limit)
    return {"label": label, "drop": round(drop, 1)}


def accuracy(drops):
    if not drops:
        return None
    each = [min(100, max(0, 103.1668 * math.exp(-0.04354 * d) - 3.1669)) for d in drops]
    return round(sum(each) / len(each), 1)


def centipawns(win):
    win = min(97.5, max(2.5, win))  # about +/-10 pawns, so mates don't swamp the average
    return math.log(win / (100 - win)) / 0.00368208


def played_like(evals, moves, white, rating):
    """Very rough rating for one game: average centipawn loss, pulled toward the
    player's real rating because a single game says little (more so if short)."""
    losses = [max(0.0, centipawns(side(evals[i], white)) - centipawns(side(evals[i + 1], white)))
              for i, m in enumerate(moves) if m["white"] == white]
    if len(losses) < 6:
        return None
    quality = 3100 * math.exp(-0.01 * sum(losses) / len(losses))
    if rating:
        weight = len(losses) / (len(losses) + 20)
        quality = weight * quality + (1 - weight) * rating
    return max(100, round(quality / 50) * 50)


def summarize(evals, moves, info):
    out = {"type": "done", "accuracy": {}, "rating": {}}
    for name, white in (("white", True), ("black", False)):
        out["accuracy"][name] = accuracy([evals[i + 1]["grade"]["drop"] for i, m in enumerate(moves)
                                          if m["white"] == white])
        out["rating"][name] = played_like(evals, moves, white, info[name]["rating"])
    return out


def review(gid, engine, seconds):
    """Yield the game first, then one evaluation per position, then a summary."""
    entry = GAMES[gid]
    cache = CACHE / f"{gid}-{seconds}.json"
    me_white = entry["info"]["me"] == "white"
    game = chess.pgn.read_game(io.StringIO(entry["pgn"]))
    board = game.board()
    boards = [board.copy(stack=False)]
    moves = []
    for node in game.mainline():
        b = node.parent.board()
        moves.append({"san": b.san(node.move), "uci": node.move.uci(), "white": b.turn,
                      "number": b.fullmove_number, "clock": node.clock(),
                      "fen": node.board().board_fen(), "check": node.board().is_check()})
        boards.append(node.board())  # keeps history so repetitions are recognised

    if cache.exists():  # reuse the engine work, but grade and explain again in case the rules changed
        events = json.loads(cache.read_text(encoding="utf-8"))
        evals = [e for e in events if e["type"] == "eval"]
        for ply in range(1, len(evals)):
            evals[ply]["grade"] = grade(evals, ply, moves)
            evals[ply]["why"] = explain(evals, ply, moves, boards[ply - 1], me_white)
        yield events[0]
        yield from evals
        yield summarize(evals, moves, entry["info"])
        return

    opening = game.headers.get("ECOUrl", "").rsplit("/", 1)[-1].replace("-", " ")
    start = {"type": "game", "info": entry["info"], "moves": moves,
             "start": board.board_fen(), "opening": opening,
             "result": game.headers.get("Result", "*"),
             "termination": game.headers.get("Termination", "")}
    yield start

    evals = []
    limit = chess.engine.Limit(time=seconds)
    for ply, b in enumerate(boards):
        with ENGINE_LOCK:
            evals.append({"type": "eval", "ply": ply, **evaluate(b, engine, limit)})
        if ply:
            evals[ply]["grade"] = grade(evals, ply, moves)
            evals[ply]["why"] = explain(evals, ply, moves, boards[ply - 1], me_white)
        yield evals[ply]

    done = summarize(evals, moves, entry["info"])
    CACHE.mkdir(exist_ok=True)
    cache.write_text(json.dumps([start, *evals, done]), encoding="utf-8")
    yield done


# ---------- explanations in plain words ----------
# Every sentence below states something checked on the board or in Stockfish's line.

VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 100}
name = chess.piece_name


class Side:
    """Wording for one player: you/your or they/their."""
    def __init__(self, me):
        self.they, self.them, self.their = ("you", "you", "your") if me else ("they", "them", "their")

    def __call__(self, piece_type):
        return f"{self.their} {name(piece_type)}"


def cap(text):
    return text[0].upper() + text[1:]


def join(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def captured(board, move):
    if board.is_en_passant(move):
        return chess.PAWN
    return board.piece_type_at(move.to_square) if board.is_capture(move) else None


def can_retake(board, square):
    """Can the side to move capture on this square?"""
    return any(m.to_square == square for m in board.legal_moves)


def in_danger(board, color):
    """Pieces of `color` that could be captured at a loss right now: {square: attacker type}."""
    b = board.copy(stack=False)
    if b.turn == color:
        if b.is_check():
            return {}
        b.turn, b.ep_square = not color, None
    found = {}
    for m in b.legal_moves:
        target = b.piece_type_at(m.to_square)
        if not target or m.to_square in found:
            continue
        attacker = b.piece_type_at(m.from_square)
        after = b.copy(stack=False)
        after.push(m)
        if VALUE[attacker] < VALUE[target] or not can_retake(after, m.to_square):
            found[m.to_square] = attacker
    return found


def material_swing(board, moves, color):
    """Material `color` gains (+) or loses (-) along a line, counted only once captures settle."""
    b, total, settled = board.copy(stack=False), 0, 0
    for i, m in enumerate(moves):
        took = captured(b, m)
        gain = (VALUE[took] if took else 0) + (VALUE[m.promotion] - 1 if m.promotion else 0)
        total += gain if b.turn == color else -gain
        b.push(m)
        if i + 1 < len(moves):
            quiet = not captured(b, moves[i + 1]) and not b.is_check()
        elif took and can_retake(b, m.to_square):  # line stops mid-exchange: assume it is taken back
            back = VALUE[b.piece_type_at(m.to_square)]
            total += back if b.turn == color else -back
            quiet = True
        else:
            quiet = not b.is_check()
        if quiet:
            settled = total
    return settled


def worth(points):
    if points >= 9:
        return "a queen or more"
    return {1: "a pawn", 2: "about two pawns", 3: "a knight or bishop", 4: "a piece and a pawn",
            5: "a rook"}.get(points, "more than a rook")


def threatens_mate(board):
    """Would the side that just moved have checkmate next if the other side did nothing?"""
    if board.is_check() or board.is_game_over():
        return False
    b = board.copy(stack=False)
    b.push(chess.Move.null())
    for m in b.legal_moves:
        b.push(m)
        mate = b.is_checkmate()
        b.pop()
        if mate:
            return True
    return False


def effects(board, move, me, foe):
    """What a move does to the other side: threats, forks, pins. `me` is the side moving."""
    out, color = [], board.turn
    after = board.copy(stack=False)
    after.push(move)
    piece = after.piece_type_at(move.to_square)
    if threatens_mate(after):
        out.append(f"it threatens checkmate on {me.their} next move")
    if piece != chess.KING:
        danger = in_danger(after, not color) if not after.is_check() else {}
        hit = []
        for sq in after.attacks(move.to_square):
            target = after.piece_at(sq)
            if not target or target.color == color:
                continue
            if target.piece_type == chess.KING or VALUE[target.piece_type] > VALUE[piece] or (
                    target.piece_type != chess.PAWN and not after.attackers(not color, sq)):
                hit.append((sq, target.piece_type))
        safe = move.to_square not in in_danger(after, color)
        if len(hit) >= 2 and safe:
            hit.sort(key=lambda t: -VALUE[t[1]])
            out.append(f"{me(piece)} attacks {join([foe(t) for _, t in hit[:3]])} at the same time, "
                       f"and {foe.they} can't easily save everything")
        elif hit and hit[0][0] in danger and safe:
            out.append(f"{me(piece)} attacks {foe(hit[0][1])}, so {foe.they} "
                       "have to deal with that")
    for sq in chess.SquareSet(after.occupied_co[not color]):
        kind = after.piece_type_at(sq)
        if kind not in (chess.KING, chess.PAWN) and after.is_pinned(not color, sq) \
                and not board.is_pinned(not color, sq) and move.to_square in after.pin(not color, sq):
            out.append(f"{me(piece)} pins {foe(kind)} in front of {foe.their} king, "
                       f"so it isn't free to move")
    return out


def why_wrong(board, move, line, after_ev, me, foe):
    """Why `move` was a mistake. `line` is Stockfish's best continuation after it."""
    out, color = [], board.turn
    after = board.copy(stack=False)
    after.push(move)
    moved = after.piece_type_at(move.to_square)
    lost_to_mate = after_ev["text"].startswith("M") and after_ev["win"] == (0 if color else 100)
    if lost_to_mate:
        n = int(after_ev["text"][1:])
        how = f" with {foe.their} {name(after.piece_type_at(line[0].from_square))}" if line else ""
        out.append(f"It lets {foe.them} checkmate {me.them} on the very next move{how}." if n == 1 else
                   f"It lets {foe.them} force checkmate in {n} moves, starting{how}.")

    swing = material_swing(board, [move] + line, color)
    reply = line[0] if line else None
    took = captured(after, reply) if reply else None
    explained_loss = False
    if took and swing <= -1:
        explained_loss = True
        sq, attacker = reply.to_square, after.piece_type_at(reply.from_square)
        then = after.copy(stack=False)
        then.push(reply)
        free = not can_retake(then, sq)
        price = ("and nothing protects it" if free else
                 f"which is a bad trade because {me.their} {name(took)} is worth more"
                 if VALUE[took] > VALUE[attacker] else "and the exchange that follows goes badly")
        if sq == move.to_square:
            out.append(f"{cap(me(moved))} landed where {foe(attacker)} can take it, {price}.")
        else:
            text = f"{cap(foe(attacker))} can now take {me(took)}, {price}."
            guarded = move.from_square in board.attackers(color, sq)
            guards = move.to_square in after.attackers(color, sq)
            was_hit = reply.from_square in board.attackers(not color, sq)
            if free and guarded and not guards:
                text += f" {cap(me(moved))} was protecting it before it moved away."
            elif not was_hit and reply.from_square in after.attackers(not color, sq):
                text += f" Moving {me(moved)} opened the way for that."
            elif was_hit:
                text += f" It was already under attack, and this move didn't fix that."
            out.append(text)
    elif reply and not lost_to_mate:
        for e in effects(after, reply, foe, me)[:2]:
            verb = f"{cap(foe.they)} can answer with a strong {name(after.piece_type_at(reply.from_square))} move: {e}."
            out.append(verb if not out else cap(e) + ".")
    if swing <= -1 and not explained_loss and not lost_to_mate:
        out.append(f"If both sides play well from here, {me.they} end up losing {worth(-swing)} "
                   "within a few moves.")

    home = chess.BB_RANK_1 if color else chess.BB_RANK_8
    asleep = len(board.pieces(chess.KNIGHT, color) & home) + len(board.pieces(chess.BISHOP, color) & home)
    if len(out) < 3:
        if moved == chess.QUEEN and board.fullmove_number <= 8 and asleep >= 3:
            out.append(f"It brings {me.their} queen out early while most of {me.their} other pieces are "
                       "still at home, which makes the queen an easy target.")
        elif moved == chess.KING and not board.is_castling(move) and board.has_castling_rights(color):
            out.append(f"Moving the king means {me.they} can no longer castle to safety.")
        elif moved == chess.PAWN and board.fullmove_number <= 25:
            king = board.king(color)
            back = chess.square_rank(king) == (0 if color else 7)
            if back and chess.square_distance(king, move.from_square) == 1 and \
                    chess.square_file(move.from_square) in (0, 1, 5, 6, 7) and \
                    len(board.pieces(chess.QUEEN, not color)):
                out.append(f"That pawn was part of the shield in front of {me.their} king, so the king is "
                           "easier to attack now.")
        elif moved in (chess.KNIGHT, chess.BISHOP) and board.fullmove_number <= 10 and asleep >= 2 \
                and not (chess.BB_SQUARES[move.from_square] & home) and not captured(board, move):
            out.append(f"It moves the same {name(moved)} again while other pieces are still waiting at home.")
    return out[:3]


def why_right(board, line, ev, me, foe, allowed_mate=False):
    """Why the first move of `line` is the one to play."""
    move, color, out = line[0], board.turn, []
    piece = board.piece_type_at(move.from_square)
    after = board.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        return [f"It is checkmate. {cap(foe.their)} king is under attack and has no way out, so the game is over."]
    if ev["text"].startswith("M") and ev["win"] == (100 if color else 0):
        out.append(f"It forces checkmate in {ev['text'][1:]} moves, whatever {foe.they} do.")
    elif allowed_mate:
        out.append(f"It avoids the checkmate that {me.their} move allowed.")

    swing, took = material_swing(board, line, color), captured(board, move)
    if took:
        if not can_retake(after, move.to_square):
            out.append(f"{cap(foe(took))} can be taken for free: {foe.they} can't take back.")
        elif VALUE[took] > VALUE[piece]:
            out.append(f"{cap(foe(took))} is worth more than {me(piece)}, so this wins material even if "
                       f"{foe.they} take back.")
        elif VALUE[took] == VALUE[piece] or {took, piece} == {chess.KNIGHT, chess.BISHOP}:
            out.append(f"It trades {me(piece)} for {foe(took)}, which is an even swap." if swing < 1 else
                       f"It starts a trade that ends well for {me.them}: {me.they} come out ahead by {worth(swing)}.")
        elif swing >= 1:
            out.append(f"{cap(me.they)} give up {me(piece)} for a moment, but win more back: "
                       f"{me.they} come out ahead by {worth(swing)}.")
        elif swing <= -1:
            out.append(f"{cap(me.they)} give up material on purpose here, because the attack that follows "
                       "is worth more.")

    before_danger, now_danger = in_danger(board, color), in_danger(after, color)
    if not took and move.from_square in before_danger and move.to_square not in now_danger:
        out.append(f"{cap(me(piece))} was under attack from {foe(before_danger[move.from_square])}. "
                   "This moves it to safety.")
    saved = [sq for sq in before_danger if sq != move.from_square and sq not in now_danger
             and after.color_at(sq) == color]
    if saved:
        sq = max(saved, key=lambda q: VALUE[after.piece_type_at(q)])
        out.append(f"It keeps {me(after.piece_type_at(sq))} safe, which {foe(before_danger[sq])} was "
                   "ready to take.")
    out += [cap(e) + "." for e in effects(board, move, me, foe)]
    if after.is_check():
        out.append(f"It gives check, so {foe.they} must respond to that before doing anything else.")
    if swing >= 1 and not took:
        out.append(f"If both sides play well from here, {me.they} win {worth(swing)} within a few moves.")

    home = chess.BB_RANK_1 if color else chess.BB_RANK_8
    if len(out) < 3:
        if board.is_castling(move):
            out.append(f"Castling tucks {me.their} king away safely and brings a rook into the game.")
        elif piece in (chess.KNIGHT, chess.BISHOP) and chess.BB_SQUARES[move.from_square] & home \
                and board.fullmove_number <= 15:
            out.append(f"It brings {me.their} {name(piece)} off its starting square and into the game.")
        elif piece == chess.PAWN and move.to_square in (chess.E4, chess.D4, chess.E5, chess.D5) \
                and board.fullmove_number <= 12:
            out.append(f"It takes control of the centre of the board, which gives {me.their} pieces more room.")
    return out[:3]


def explain(evals, ply, moves, board, me_white):
    """Reasons for a weak move: {"wrong": [...], "right": [...]}; empty for fine moves.
    `board` is the position before the move. "right" always describes the green arrow."""
    before, after, g = evals[ply - 1], evals[ply], evals[ply]["grade"]
    if g["label"] == "best" or g["drop"] < 3 and g["label"] != "miss" or not before["line"]:
        return None
    white = moves[ply - 1]["white"]
    mine = white == me_white
    move = chess.Move.from_uci(moves[ply - 1]["uci"])
    replies = [chess.Move.from_uci(x["uci"]) for x in after["line"]]
    best = [chess.Move.from_uci(x["uci"]) for x in before["line"]]
    you, they = Side(True), Side(False)
    mover, other = (you, they) if mine else (they, you)
    wrong = why_wrong(board, move, replies, after, mover, other)
    if mine:
        had_mate = before["text"].startswith("M") and before["win"] == (100 if white else 0)
        prize = captured(board, best[0])
        if prize:  # only call it winning a piece if it isn't just a swap
            then = board.copy(stack=False)
            then.push(best[0])
            if can_retake(then, best[0].to_square) and \
                    VALUE[prize] <= VALUE[board.piece_type_at(best[0].from_square)]:
                prize = None
        if had_mate and after["win"] != before["win"]:
            wrong.insert(0, "You had a forced checkmate here, and this move let it slip.")
        elif prize and prize != captured(board, move) and material_swing(board, best, white) >= 1:
            wrong.insert(0 if len(wrong) > 2 else len(wrong),
                         f"It passes up a chance to win their {name(prize)}.")
        wrong = wrong[:3]
    else:  # the green arrow already explains your reply, so don't say it twice
        wrong = [w for w in wrong if not w.startswith(("You can answer", "If both sides", "Your"))
                 or " can now take " in w]
    if mine:
        mated = after["text"].startswith("M") and after["win"] == (0 if white else 100)
        right = why_right(board, best, before, you, they, mated)
    elif replies:
        then = board.copy(stack=False)
        then.push(move)
        right = why_right(then, replies, after, you, they)
    else:
        right = []
    if not wrong:
        wrong = ["It doesn't lose a piece right away, but Stockfish rates your position lower after it. "
                 "The damage only shows several moves later." if mine else "It gives you a chance, shown by the green arrow."]
    if not right:
        right = ["It doesn't win anything right away. Stockfish rates your position higher after "
                 "it, for reasons that only show several moves later."]
    return {"wrong": wrong, "right": right}


# ---------- web server ----------

class Handler(BaseHTTPRequestHandler):
    engine = None
    seconds = 0.3
    username = ""

    def log_message(self, *args):
        pass

    def send_body(self, body, kind="application/json", status=200):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                if not (HERE / "review.html").exists():
                    return self.send_body(b"review.html is missing. Put it in the same folder as server.py.",
                                          "text/plain", 404)
                self.send_body((HERE / "review.html").read_bytes(), "text/html")
            elif url.path == "/api/setup":
                self.send_body({"username": self.username, "pieces": {
                    s: chess.svg.piece(chess.Piece.from_symbol(s)) for s in "PNBRQKpnbrqk"}})
            elif url.path == "/api/games":
                self.games(q)
            elif url.path == "/api/review":
                self.review(q)
            else:
                self.send_body({"error": "Not found"}, status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page moved on to another game

    def games(self, q):
        user = q.get("user", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", user):
            return self.send_body({"error": "Enter a valid chess.com username."}, status=400)
        try:
            count = min(200, max(1, int(q.get("count", 20))))
            self.send_body({"games": list_games(user, count)})
        except urllib.error.HTTPError as e:
            msg = (f"chess.com has no player called {user}." if e.code == 404
                   else f"chess.com returned error {e.code}. Try again in a minute.")
            self.send_body({"error": msg}, status=502)
        except (urllib.error.URLError, TimeoutError):
            self.send_body({"error": "Could not reach chess.com. Check your connection."}, status=502)

    def review(self, q):
        gid = q.get("id", "")
        if gid not in GAMES:
            return self.send_body({"error": "Reload the game list, then open the game again."}, status=404)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        for event in review(gid, self.engine, self.seconds):
            self.wfile.write(json.dumps(event).encode() + b"\n")
            self.wfile.flush()


def main():
    p = argparse.ArgumentParser(description="Review your chess.com games in the browser")
    p.add_argument("username", nargs="?", default="")
    p.add_argument("--time", type=float, default=0.3, help="seconds per position (default 0.3)")
    p.add_argument("--engine", help="path to the Stockfish executable")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()

    path = shutil.which(args.engine or "stockfish") or (
        None if args.engine else shutil.which("/usr/games/stockfish"))
    if not path:
        sys.exit("Stockfish not found. Pass its full path with --engine")

    with chess.engine.SimpleEngine.popen_uci(path) as engine:
        engine.configure({"Threads": max(1, (os.cpu_count() or 2) - 2), "Hash": 256})
        Handler.engine, Handler.seconds, Handler.username = engine, args.time, args.username
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
        server.daemon_threads = True
        address = f"http://127.0.0.1:{args.port}"
        print(f"Game review running at {address}  (Ctrl+C to stop)")
        if not args.no_browser:
            webbrowser.open(address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()