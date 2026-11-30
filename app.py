from flask import Flask, jsonify, render_template, request, redirect, url_for, session, Response, g
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash, check_password_hash
import os
import io
import re
import time
import threading
import chess
import uuid
import random
import socket
import qrcode
import qrcode.image.svg

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")
# Correct scheme/host when running behind a proxy or tunnel (Render, Cloudflare, etc.)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

db_url = os.environ.get("DATABASE_URL", "sqlite:///superchess.db")
# Render gives postgres://..., SQLAlchemy needs the driver name
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg://", 1)
elif db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}

db = SQLAlchemy(app)


class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(20), nullable=False)
    username_lower = db.Column(db.String(20), unique=True, nullable=False)
    pw_hash = db.Column(db.String(255), nullable=False)
    wins = db.Column(db.Integer, default=0, nullable=False)
    losses = db.Column(db.Integer, default=0, nullable=False)
    draws = db.Column(db.Integer, default=0, nullable=False)
    bot_wins = db.Column(db.Integer, default=0, nullable=False)
    bot_losses = db.Column(db.Integer, default=0, nullable=False)
    bot_draws = db.Column(db.Integer, default=0, nullable=False)
    created = db.Column(db.DateTime, server_default=db.func.now())


with app.app_context():
    db.create_all()          # creates the table on first start


USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")


def current_user():
    uid = session.get("uid")
    return db.session.get(User, uid) if uid else None


@app.context_processor
def inject_user():
    return {"me": current_user()}


def safe_next():
    n = request.values.get("next", "")
    return n if n.startswith("/") and not n.startswith("//") else url_for("lobby")

games = {}

# ─── Power-up definitions ───────────────────────────────────────────────────
POWERUPS = {
    "freeze": {
        "id": "freeze",
        "name": "Freeze",
        "icon": "❄️",
        "description": "Freeze one enemy piece for 2 turns (it can't move)",
        "color": "#3498db"
    },
    "shield": {
        "id": "shield",
        "name": "Shield",
        "icon": "🛡️",
        "description": "Protect one of your pieces from capture for 2 turns",
        "color": "#27ae60"
    },
    "teleport": {
        "id": "teleport",
        "name": "Teleport",
        "icon": "🌀",
        "description": "Move any of your pieces to any empty square",
        "color": "#9b59b6"
    },
    "bomb": {
        "id": "bomb",
        "name": "Bomb",
        "icon": "💣",
        "description": "Destroy one enemy piece (not the King)",
        "color": "#e74c3c"
    },
    "resurrect": {
        "id": "resurrect",
        "name": "Resurrect",
        "icon": "✨",
        "description": "Bring back your last captured piece as a Pawn",
        "color": "#e91e63"
    }
}

POWERUP_KEYS = list(POWERUPS.keys())

DICE_FACES = {
    1: {"piece_type": chess.PAWN,   "name": "Pawn",   "icon": "♟"},
    2: {"piece_type": chess.KNIGHT, "name": "Knight", "icon": "♞"},
    3: {"piece_type": chess.BISHOP, "name": "Bishop", "icon": "♝"},
    4: {"piece_type": chess.ROOK,   "name": "Rook",   "icon": "♜"},
    5: {"piece_type": chess.QUEEN,  "name": "Queen",  "icon": "♛"},
    6: {"piece_type": chess.KING,   "name": "King",   "icon": "♚"},
}

GAME_MODES = {
    "classic": {
        "name": "Classic Chess",
        "description": "Standard chess rules",
        "uses_dice": False,
        "uses_powerups": False
    },
    "dice": {
        "name": "Dice Chess",
        "description": "Roll dice to determine which pieces can move",
        "uses_dice": True,
        "uses_powerups": False
    },
    "powerup": {
        "name": "Power-Up Chess",
        "description": "Earn and unleash game-changing power-ups every few moves",
        "uses_dice": False,
        "uses_powerups": True
    },
    "super": {
        "name": "SuperChess",
        "description": "Dice + Cards + Power-Ups for maximum chaos",
        "uses_dice": True,
        "uses_powerups": True
    }
}

# ─── Bot ────────────────────────────────────────────────────────────────────
PIECE_VALUES = {chess.PAWN: 100, chess.KNIGHT: 320, chess.BISHOP: 330,
                chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 0}
MATE = 99999
BOT_DEPTH = {"easy": 1, "medium": 2, "hard": 3}

def get_lan_ip():
    """Best-guess LAN IP so the other device can connect."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def get_player_id():
    if "pid" not in session:
        session["pid"] = uuid.uuid4().hex
    return session["pid"]


def claim_seat(game):
    """Assign this browser a seat (called when the game page loads)."""
    if not game["online"]:
        return "both"
    pid = get_player_id()
    p = game["players"]
    if p["white"] == pid:
        seat = "white"
    elif p["black"] == pid:
        seat = "black"
    elif p["white"] is None:
        p["white"] = pid
        seat = "white"
    elif p["black"] is None:
        p["black"] = pid
        seat = "black"
    else:
        return "spectator"
    game.setdefault("users", {"white": None, "black": None})[seat] = session.get("uid")
    return seat


def my_color(game):
    """Look up this browser's seat without claiming one."""
    if game.get("bot"):                       # vs bot: you are the other colour
        return "white" if game["bot"] == "black" else "black"
    if not game.get("online"):
        return "both"
    pid = session.get("pid")
    if pid and game["players"]["white"] == pid:
        return "white"
    if pid and game["players"]["black"] == pid:
        return "black"
    return "spectator"


def check_turn(game):
    if game.get("bot"):
        if game["turn"] == game["bot"]:
            return jsonify({"error": "Wait for the bot to move"}), 403
        return None
    if not game.get("online"):
        return None
    if game["players"]["black"] is None:
        return jsonify({"error": "Waiting for opponent to join"}), 403
    if my_color(game) != game["turn"]:
        return jsonify({"error": "It's not your turn"}), 403
    return None


def create_game(mode="classic", online=False, public=False, bot=None, bot_level="medium"):
    game_id = str(uuid.uuid4())[:8]
    board = chess.Board()
    games[game_id] = {
        "online": online,
        "public": public,
        "bot": bot,                  # "white" / "black" / None
        "bot_level": bot_level,
        "created": time.time(),
        "last_active": time.time(),
        "board_obj": board,
        "board": board.fen(),
        "turn": "white",
        "mode": mode,
        "status": "active",
        "dice_roll": None,
        "dice_used": False,
        "hands": {"white": [], "black": []},
        "deck": [],
        "effects": {"white": {}, "black": {}},
        "players": {"white": None, "black": None},
        # Power-up state
        "powerup_hands": {"white": [], "black": []},
        "move_count": {"white": 0, "black": 0},
        "frozen_squares": {},      # square -> turns_remaining
        "shielded_squares": {},    # square -> turns_remaining
        "captured_pieces": {"white": [], "black": []},  # pieces captured FROM each side
        "pending_powerup": None,   # {"type": ..., "player": ..., "stage": ...}
        "last_event": None,        # for frontend notifications
        "users": {"white": None, "black": None},   # seat -> user id
        "recorded": False,
        "lock": threading.RLock(),
        "version": 0,                          # result saved yet?
    }
    roll_dice(games[game_id])   # <-- new: white's first roll
    return game_id


def award_powerup(game, player):
    """Give a random power-up (max 3 in hand). The bot never gets Teleport."""
    hand = game["powerup_hands"][player]
    if len(hand) < 3:
        pool = [k for k in POWERUP_KEYS
                if not (game.get("bot") == player and k == "teleport")]
        pu = random.choice(pool)
        hand.append(pu)
        return pu
    return None


def tick_effects(game):
    """Decrement freeze/shield counters after each full round."""
    to_remove_frozen = [sq for sq, turns in game["frozen_squares"].items() if turns <= 1]
    for sq in to_remove_frozen:
        del game["frozen_squares"][sq]
    for sq in game["frozen_squares"]:
        game["frozen_squares"][sq] -= 1

    to_remove_shielded = [sq for sq, turns in game["shielded_squares"].items() if turns <= 1]
    for sq in to_remove_shielded:
        del game["shielded_squares"][sq]
    for sq in game["shielded_squares"]:
        game["shielded_squares"][sq] -= 1

def uses_dice(game):
    return GAME_MODES[game["mode"]].get("uses_dice", False)


def playable_moves(game):
    """Legal moves, minus frozen pieces and captures of shielded pieces."""
    board = game["board_obj"]
    moves = []
    for m in board.legal_moves:
        if chess.SQUARE_NAMES[m.from_square] in game["frozen_squares"]:
            continue
        if chess.SQUARE_NAMES[m.to_square] in game["shielded_squares"]:
            continue
        moves.append(m)
    return moves


def roll_dice(game):
    """Roll for the current player. Re-rolls until the piece type can actually move."""
    if not uses_dice(game):
        return
    board = game["board_obj"]
    available = {board.piece_type_at(m.from_square) for m in playable_moves(game)}
    if not available:
        game["dice_roll"] = None
        return

    rerolls = 0
    while True:
        value = random.randint(1, 6)
        if DICE_FACES[value]["piece_type"] in available:
            break
        rerolls += 1

    face = DICE_FACES[value]
    game["dice_roll"] = {
        "value": value,
        "piece": face["name"],
        "icon": face["icon"],
        "rerolls": rerolls,
    }


def ensure_dice_valid(game):
    """After a power-up changes the board, re-roll if the current roll became unplayable."""
    if not uses_dice(game):
        return
    roll = game["dice_roll"]
    if roll is None:
        roll_dice(game)
        return
    pt = DICE_FACES[roll["value"]]["piece_type"]
    board = game["board_obj"]
    if not any(board.piece_type_at(m.from_square) == pt for m in playable_moves(game)):
        roll_dice(game)

def evaluate(board):
    """Score from the point of view of the side to move."""
    score = 0
    for sq, p in board.piece_map().items():
        v = PIECE_VALUES[p.piece_type]
        f, r = chess.square_file(sq), chess.square_rank(sq)
        if p.piece_type in (chess.PAWN, chess.KNIGHT, chess.BISHOP):
            v += int(8 * (3.5 - max(abs(f - 3.5), abs(r - 3.5))))   # centre bonus
        if p.piece_type == chess.PAWN:
            v += 4 * (r if p.color == chess.WHITE else 7 - r)        # advance bonus
        score += v if p.color == board.turn else -v
    return score


def move_order(board, m):
    score = 0
    if board.is_capture(m):
        victim = board.piece_type_at(m.to_square) or chess.PAWN      # en passant
        attacker = board.piece_type_at(m.from_square)
        score += 10 * PIECE_VALUES[victim] - PIECE_VALUES[attacker]
    if m.promotion:
        score += 800
    return score


def quiesce(board, alpha, beta, qdepth=4):
    """Keep searching captures so the bot doesn't stop mid-exchange."""
    if board.is_check() and not any(board.legal_moves):
        return -MATE
    stand = evaluate(board)
    if qdepth == 0 or stand >= beta:
        return stand
    alpha = max(alpha, stand)
    caps = [m for m in board.legal_moves if board.is_capture(m)]
    caps.sort(key=lambda m: move_order(board, m), reverse=True)
    for m in caps:
        board.push(m)
        score = -quiesce(board, -beta, -alpha, qdepth - 1)
        board.pop()
        if score >= beta:
            return score
        alpha = max(alpha, score)
    return alpha


def negamax(board, depth, alpha, beta):
    if depth == 0:
        return quiesce(board, alpha, beta)
    moves = list(board.legal_moves)
    if not moves:
        return (-MATE - depth) if board.is_check() else 0
    moves.sort(key=lambda m: move_order(board, m), reverse=True)
    best = -10**9
    for m in moves:
        board.push(m)
        score = -negamax(board, depth - 1, -beta, -alpha)
        board.pop()
        best = max(best, score)
        alpha = max(alpha, score)
        if alpha >= beta:
            break
    return best


def bot_candidate_moves(game):
    """Moves the bot is allowed to play: respects dice, freeze and shield."""
    board = game["board_obj"]
    moves = playable_moves(game)
    if uses_dice(game) and game["dice_roll"]:
        pt = DICE_FACES[game["dice_roll"]["value"]]["piece_type"]
        moves = [m for m in moves if board.piece_type_at(m.from_square) == pt]
    moves = [m for m in moves if m.promotion in (None, chess.QUEEN)]
    return moves or list(board.legal_moves)


def bot_choose_move(game, moves, level):
    depth = BOT_DEPTH.get(level, 2)
    board = game["board_obj"].copy(stack=False)
    best, best_score = [], -10**9
    for m in moves:
        board.push(m)
        if board.is_checkmate():
            return m                                   # take a mate in one
        score = -negamax(board, depth - 1, -10**9, 10**9)
        board.pop()
        if level == "easy":
            score += random.randint(-150, 150)         # makes it blunder sometimes
        if score > best_score:
            best, best_score = [m], score
        elif score == best_score:
            best.append(m)
    return random.choice(best)


def bot_use_powerup(game):
    """The bot may play ONE power-up before its move (like a human can)."""
    if not GAME_MODES[game["mode"]].get("uses_powerups"):
        return
    bot = game["bot"]
    hand = game["powerup_hands"][bot]
    if not hand or random.random() > 0.7:
        return

    board = game["board_obj"]
    me = chess.WHITE if bot == "white" else chess.BLACK
    foe = not me
    pieces = board.piece_map().items()
    mine = [(sq, p) for sq, p in pieces if p.color == me and p.piece_type != chess.KING]
    theirs = [(sq, p) for sq, p in pieces if p.color == foe and p.piece_type != chess.KING]
    value = lambda item: PIECE_VALUES[item[1].piece_type]

    def finish(pu, name):
        hand.remove(pu)
        game["board"] = board.fen()
        game["last_event"] = {"type": "powerup_used", "powerup": pu,
                              "player": bot, "square": name}
        ensure_dice_valid(game)
        _update_status(game, board)

    # Bomb: destroy their best piece (not if it would leave their king in check)
    if "bomb" in hand and theirs:
        sq, p = max(theirs, key=value)
        if PIECE_VALUES[p.piece_type] >= 320:
            board.remove_piece_at(sq)
            ksq = board.king(foe)
            if ksq is not None and board.is_attacked_by(me, ksq):
                board.set_piece_at(sq, p)              # undo, illegal position
            else:
                name = chess.SQUARE_NAMES[sq]
                game["shielded_squares"].pop(name, None)
                game["frozen_squares"].pop(name, None)
                return finish("bomb", name)

    # Shield: protect my most valuable attacked piece
    if "shield" in hand:
        hit = [(sq, p) for sq, p in mine
               if board.is_attacked_by(foe, sq)
               and chess.SQUARE_NAMES[sq] not in game["shielded_squares"]]
        if hit:
            sq, _ = max(hit, key=value)
            name = chess.SQUARE_NAMES[sq]
            game["shielded_squares"][name] = 2
            return finish("shield", name)

    # Freeze: lock their strongest piece
    if "freeze" in hand:
        free = [(sq, p) for sq, p in theirs
                if chess.SQUARE_NAMES[sq] not in game["frozen_squares"]]
        if free:
            sq, _ = max(free, key=value)
            name = chess.SQUARE_NAMES[sq]
            game["frozen_squares"][name] = 2
            return finish("freeze", name)

    # Resurrect: same rule as the player version
    if "resurrect" in hand and game["captured_pieces"][bot]:
        back = 0 if bot == "white" else 7
        for f in range(8):
            sq = chess.square(f, back)
            if board.piece_at(sq) is None:
                board.set_piece_at(sq, chess.Piece(chess.PAWN, me))
                return finish("resurrect", chess.SQUARE_NAMES[sq])


def bot_play(game):
    game["last_event"] = None
    bot_use_powerup(game)
    if game_over(game):
        return
    moves = bot_candidate_moves(game)
    if not moves:
        return
    move = bot_choose_move(game, moves, game.get("bot_level", "medium"))
    apply_move(game, move)

def apply_move(game, move):
    """Apply an already-validated move and advance the game (player or bot)."""
    board = game["board_obj"]

    captured = board.piece_at(move.to_square)
    if captured:
        cap_owner = "white" if captured.color == chess.WHITE else "black"
        game["captured_pieces"][cap_owner].append(captured.symbol())

    dest_name = chess.SQUARE_NAMES[move.to_square]
    src_name = chess.SQUARE_NAMES[move.from_square]
    if dest_name in game["shielded_squares"]:
        del game["shielded_squares"][dest_name]
    if src_name in game["shielded_squares"]:
        game["shielded_squares"][dest_name] = game["shielded_squares"].pop(src_name)
    if src_name in game["frozen_squares"]:
        del game["frozen_squares"][src_name]

    board.push(move)

    current_player = game["turn"]
    game["move_count"][current_player] = game["move_count"].get(current_player, 0) + 1
    game["board"] = board.fen()
    game["turn"] = "black" if current_player == "white" else "white"
    tick_effects(game)

    if GAME_MODES[game["mode"]].get("uses_powerups") and game["move_count"][current_player] % 3 == 0:
        awarded = award_powerup(game, current_player)
        if awarded:
            game["last_event"] = {"type": "powerup_awarded", "player": current_player, "powerup": awarded}

    _update_status(game, board)
    roll_dice(game)

# ─── Routes ─────────────────────────────────────────────────────────────────

games_lock = threading.RLock()        # only used by the cleanup thread
changed = threading.Condition()       # wakes players who are waiting for an update


def notify_change(game):
    with changed:
        game["version"] += 1
        changed.notify_all()


@app.before_request
def _before():
    gid = (request.view_args or {}).get('game_id')
    gm = games.get(gid)
    if gm is None:
        return
    gm["last_active"] = time.time()
    # Per-game lock. The long-poll route must NOT hold it while waiting.
    if request.path.startswith('/api/') and request.endpoint != 'wait_state':
        gm["lock"].acquire()
        g.lock = gm["lock"]
        if request.method == 'POST':
            gm["version"] += 1        # state is about to change
            g.bumped = True


@app.after_request
def _after_request(resp):
    if g.pop('bumped', False):
        with changed:
            changed.notify_all()      # wake waiting players
    return resp


@app.teardown_request
def _after(exc):
    lock = g.pop('lock', None)
    if lock:
        lock.release()

LOBBY_TIMEOUT = 60          # seconds a waiting online game may sit unused
IDLE_TIMEOUT = 2 * 3600     # any other game: 2 hours

def cleanup_loop():
    while True:
        time.sleep(10)
        now = time.time()
        for gid, gm in list(games.items()):
            idle = now - gm["last_active"]
            waiting = gm.get("online") and gm["players"]["black"] is None
            if idle > IDLE_TIMEOUT or (waiting and idle > LOBBY_TIMEOUT):
                games.pop(gid, None)

threading.Thread(target=cleanup_loop, daemon=True).start()        
def cleanup_loop():
    while True:
        time.sleep(10)
        now = time.time()
        with games_lock:
            for gid, gm in list(games.items()):
                idle = now - gm["last_active"]
                waiting = gm.get("online") and gm["players"]["black"] is None
                if idle > IDLE_TIMEOUT or (waiting and idle > LOBBY_TIMEOUT):
                    games.pop(gid, None)

threading.Thread(target=cleanup_loop, daemon=True).start()

@app.route('/')
def lobby():
    return render_template('lobby.html', game_modes=GAME_MODES)


@app.route('/create-game', methods=['POST'])
def create_game_route():
    mode = request.form.get('mode', 'classic')
    if mode not in GAME_MODES:
        mode = 'classic'

    bot, level = None, "medium"
    if request.form.get('vs_bot') == '1':
        level = request.form.get('bot_level', 'medium')
        if level not in BOT_DEPTH:
            level = 'medium'
        side = request.form.get('play_as', 'white')
        if side not in ('white', 'black'):
            side = random.choice(['white', 'black'])
        bot = 'black' if side == 'white' else 'white'
        online = public = False
    else:
        online = request.form.get('online') == '1'
        public = online

    game_id = create_game(mode, online, public, bot, level)
    if bot:
        human = "white" if bot == "black" else "black"
        games[game_id]["users"][human] = session.get("uid")
    return redirect(url_for('game', game_id=game_id))

def build_join_url(game_id):
    public = os.environ.get("PUBLIC_URL")        # optional manual override
    if public:
        return f"{public.rstrip('/')}/game/{game_id}"
    host = request.host
    name, _, port = host.partition(':')
    if name in ("localhost", "127.0.0.1"):       # other devices can't use these
        host = get_lan_ip() + (f":{port}" if port else "")
    return f"{request.scheme}://{host}/game/{game_id}"

@app.route('/api/wait/<game_id>')
def wait_state(game_id):
    gm = games.get(game_id)
    if gm is None:
        return jsonify({"error": "Game not found"}), 404
    try:
        since = int(request.args.get('v', -1))
    except ValueError:
        since = -1

    deadline = time.time() + 25
    with changed:
        while gm["version"] == since and game_id in games:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            changed.wait(remaining)

    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    gm["last_active"] = time.time()
    with gm["lock"]:                  # wait for any move still being processed
        return jsonify(_full_state(gm))

@app.route('/game/<game_id>')
def game(game_id):
    if game_id not in games:
        return redirect(url_for('lobby'))
    gm = games[game_id]
    with gm["lock"]:
        before = (gm["players"]["white"], gm["players"]["black"])
        claim_seat(gm)
        if (gm["players"]["white"], gm["players"]["black"]) != before:
            notify_change(gm)
    return render_template('index.html', game_id=game_id, join_url=build_join_url(game_id))

@app.route('/qr/<game_id>.svg')
def qr_code(game_id):
    if game_id not in games:
        return "Game not found", 404
    img = qrcode.make(
        build_join_url(game_id),
        image_factory=qrcode.image.svg.SvgPathImage,
        box_size=10,
        border=2,
    )
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml")


@app.route('/api/modes')
def get_modes():
    return jsonify(GAME_MODES)


@app.route('/api/state/<game_id>')
def get_state(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    return jsonify(_full_state(games[game_id]))
    
    game = games[game_id]
    # make_move, activate_powerup, resolve_powerup, cancel_powerup:
    err = check_turn(game)
    if err:
        return err
    return jsonify({
        "board": game["board"],
        "turn": game["turn"],
        "mode": game["mode"],
        "status": game["status"],
        "dice_roll": game["dice_roll"],
        "dice_used": game["dice_used"],
        "hands": game["hands"],
        "effects": game["effects"],
        "mode_info": GAME_MODES[game["mode"]],
        "powerup_hands": game["powerup_hands"],
        "frozen_squares": game["frozen_squares"],
        "shielded_squares": game["shielded_squares"],
        "pending_powerup": game["pending_powerup"],
        "last_event": game["last_event"],
        "powerup_defs": POWERUPS,
    })


@app.route('/api/legal-moves/<game_id>')
def get_legal_moves(game_id):
    if game_id not in games:
        return jsonify([])
    game = games[game_id]

    if game.get("online") and (game["players"]["black"] is None or my_color(game) != game["turn"]):
        return jsonify([])
    if game.get("bot") and game["turn"] == game["bot"]:
        return jsonify([])

    board = game["board_obj"]
    square_name = request.args.get('square')
    if not square_name:
        return jsonify([])

    try:
        from_square = chess.SQUARE_NAMES.index(square_name)
    except ValueError:
        return jsonify([])

    piece = board.piece_at(from_square)
    current_turn_color = chess.WHITE if game["turn"] == "white" else chess.BLACK
    if not piece or piece.color != current_turn_color:
        return jsonify([])

    # Dice: only the rolled piece type may move
    if uses_dice(game):
        roll = game["dice_roll"]
        if roll is None or piece.piece_type != DICE_FACES[roll["value"]]["piece_type"]:
            return jsonify([])

    moves = [chess.SQUARE_NAMES[m.to_square]
             for m in playable_moves(game)
             if m.from_square == from_square]
    return jsonify(moves)


@app.route('/api/move/<game_id>', methods=['POST'])
def make_move(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    game = games[game_id]           # 1. define game first
    err = check_turn(game)          # 2. then check the turn
    if err:
        return err
    if game_over(game):
        return jsonify({"error": "The game is over"}), 400
    board = game["board_obj"]
    data = request.json
    move_uci = f"{data.get('from')}{data.get('to')}"
    game["last_event"] = None

    try:
        move = chess.Move.from_uci(move_uci)
    except ValueError:
        return jsonify({"error": "Invalid move format"}), 400

    piece = board.piece_at(move.from_square)
    # Auto-promote
    if piece and piece.piece_type == chess.PAWN:
        if (board.turn == chess.WHITE and chess.square_rank(move.to_square) == 7) or \
                (board.turn == chess.BLACK and chess.square_rank(move.to_square) == 0):
            move = chess.Move(move.from_square, move.to_square, promotion=chess.QUEEN)

    if move not in board.legal_moves:
        return jsonify({"error": "Illegal move"}), 400
    if uses_dice(game):
        roll = game["dice_roll"]
        if roll is None or piece.piece_type != DICE_FACES[roll["value"]]["piece_type"]:
            need = roll["piece"] if roll else "?"
            return jsonify({"error": f"You rolled a {need}. Move a {need}."}), 400
    
    if chess.SQUARE_NAMES[move.from_square] in game["frozen_squares"]:
        return jsonify({"error": "This piece is frozen and cannot move"}), 400

    apply_move(game, move)
    return jsonify(_full_state(game))



# ─── Power-up activation ────────────────────────────────────────────────────

@app.route('/api/powerup/activate/<game_id>', methods=['POST'])
def activate_powerup(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    game = games[game_id]
    err = check_turn(game)
    if err:
        return err
    data = request.json
    player = game["turn"]
    pu_id = data.get("powerup_id")
    game["last_event"] = None

    hand = game["powerup_hands"][player]
    if pu_id not in hand:
        return jsonify({"error": "Power-up not in hand"}), 400

    uses_powerups = GAME_MODES[game["mode"]].get("uses_powerups", False)
    if not uses_powerups:
        return jsonify({"error": "Power-ups not enabled in this mode"}), 400

    # Instant power-ups

    if pu_id == "resurrect":
        caps = game["captured_pieces"][player]
        if not caps:
            return jsonify({"error": "No captured pieces to resurrect"}), 400
        hand.remove(pu_id)
        # Find an empty back-rank square to place a pawn
        board = game["board_obj"]
        back_rank = 0 if player == "white" else 7
        placed = False
        for file in range(8):
            sq = chess.square(file, back_rank)
            if board.piece_at(sq) is None:
                color = chess.WHITE if player == "white" else chess.BLACK
                board.set_piece_at(sq, chess.Piece(chess.PAWN, color))
                game["board"] = board.fen()
                placed = True
                game["last_event"] = {"type": "powerup_used", "powerup": pu_id, "player": player,
                                       "square": chess.SQUARE_NAMES[sq]}
                break
        if not placed:
            return jsonify({"error": "No empty square on back rank"}), 400
        return jsonify(_full_state(game))

    # Target-requiring power-ups → set pending state, frontend will pick target
    if pu_id in ("freeze", "shield", "teleport", "bomb"):
        game["pending_powerup"] = {"type": pu_id, "player": player, "stage": "select_target"}
        game["last_event"] = {"type": "powerup_pending", "powerup": pu_id}
        return jsonify(_full_state(game))

    return jsonify({"error": "Unknown power-up"}), 400


@app.route('/api/powerup/resolve/<game_id>', methods=['POST'])
def resolve_powerup(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    game = games[game_id]
    err = check_turn(game)
    if err:
        return err
    data = request.json
    pending = game["pending_powerup"]
    if not pending:
        return jsonify({"error": "No pending power-up"}), 400

    player = pending["player"]
    pu_id = pending["type"]
    target_square = data.get("square")
    board = game["board_obj"]
    game["last_event"] = None

    if pu_id == "freeze":
        # Freeze enemy piece on target_square
        piece = board.piece_at(chess.SQUARE_NAMES.index(target_square))
        enemy_color = chess.BLACK if player == "white" else chess.WHITE
        if not piece or piece.color != enemy_color:
            return jsonify({"error": "Must target an enemy piece"}), 400
        game["frozen_squares"][target_square] = 2
        game["powerup_hands"][player].remove(pu_id)
        game["pending_powerup"] = None
        game["last_event"] = {"type": "powerup_used", "powerup": pu_id, "player": player, "square": target_square}

    elif pu_id == "shield":
        # Shield own piece
        piece = board.piece_at(chess.SQUARE_NAMES.index(target_square))
        own_color = chess.WHITE if player == "white" else chess.BLACK
        if not piece or piece.color != own_color:
            return jsonify({"error": "Must target your own piece"}), 400
        game["shielded_squares"][target_square] = 2
        game["powerup_hands"][player].remove(pu_id)
        game["pending_powerup"] = None
        game["last_event"] = {"type": "powerup_used", "powerup": pu_id, "player": player, "square": target_square}

    elif pu_id == "bomb":
        # Destroy enemy piece (not King)
        sq_idx = chess.SQUARE_NAMES.index(target_square)
        piece = board.piece_at(sq_idx)
        enemy_color = chess.BLACK if player == "white" else chess.WHITE
        if not piece or piece.color != enemy_color or piece.piece_type == chess.KING:
            return jsonify({"error": "Must target an enemy non-King piece"}), 400
        board.remove_piece_at(sq_idx)
        game["board"] = board.fen()
        # Remove any shields/freeze on that square
        game["shielded_squares"].pop(target_square, None)
        game["frozen_squares"].pop(target_square, None)
        game["powerup_hands"][player].remove(pu_id)
        game["pending_powerup"] = None
        game["last_event"] = {"type": "powerup_used", "powerup": pu_id, "player": player, "square": target_square}

    elif pu_id == "teleport":
        if pending["stage"] == "select_target":
            # First click: select which of your pieces to teleport
            sq_idx = chess.SQUARE_NAMES.index(target_square)
            piece = board.piece_at(sq_idx)
            own_color = chess.WHITE if player == "white" else chess.BLACK
            if not piece or piece.color != own_color or piece.piece_type == chess.KING:
                return jsonify({"error": "Must target your own non-King piece"}), 400
            pending["stage"] = "select_destination"
            pending["piece_square"] = target_square
            pending["piece_type"] = piece.piece_type
            return jsonify(_full_state(game))
        elif pending["stage"] == "select_destination":
            # Second click: pick empty destination
            sq_idx = chess.SQUARE_NAMES.index(target_square)
            if board.piece_at(sq_idx) is not None:
                return jsonify({"error": "Destination must be empty"}), 400
            src_idx = chess.SQUARE_NAMES.index(pending["piece_square"])
            piece = board.piece_at(src_idx)
            board.remove_piece_at(src_idx)
            board.set_piece_at(sq_idx, piece)
            game["board"] = board.fen()
            # Move shield if applicable
            if pending["piece_square"] in game["shielded_squares"]:
                game["shielded_squares"][target_square] = game["shielded_squares"].pop(pending["piece_square"])
            game["powerup_hands"][player].remove(pu_id)
            game["pending_powerup"] = None
            game["last_event"] = {"type": "powerup_used", "powerup": pu_id, "player": player,
                                   "from": pending["piece_square"], "square": target_square}

    _update_status(game, board)
    return jsonify(_full_state(game))


@app.route('/api/powerup/cancel/<game_id>', methods=['POST'])
def cancel_powerup(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    game = games[game_id]
    err = check_turn(game)
    if err:
        return err
    game["pending_powerup"] = None
    game["last_event"] = None
    return jsonify(_full_state(game))


# ─── Helpers ────────────────────────────────────────────────────────────────

def _update_status(game, board):
    if board.is_checkmate():
        winner = "black" if board.turn == chess.WHITE else "white"
        game["status"] = f"checkmate - {winner} wins"
    elif board.is_stalemate() or board.is_insufficient_material() or board.can_claim_draw():
        game["status"] = "draw"
    elif board.is_check():
        game["status"] = "check"
    else:
        game["status"] = "active"
    if game_over(game):
        record_result(game)

def record_result(game):
    """Update win/loss counters once per finished game."""
    if game.get("recorded"):
        return
    game["recorded"] = True

    users = game.get("users") or {}
    w, b = users.get("white"), users.get("black")
    if w is not None and w == b:          # same account on both sides: don't count
        return

    status = game["status"]
    if status == "draw":
        outcome = {"white": "draws", "black": "draws"}
    elif "white wins" in status:
        outcome = {"white": "wins", "black": "losses"}
    else:
        outcome = {"white": "losses", "black": "wins"}

    prefix = "bot_" if game.get("bot") else ""
    try:
        for color in ("white", "black"):
            uid = users.get(color)
            if uid is None:
                continue
            col = prefix + outcome[color]
            User.query.filter_by(id=uid).update({col: getattr(User, col) + 1})
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print("record_result failed:", e)

def game_over(game):
    return game["status"].startswith("checkmate") or game["status"] == "draw"


def _full_state(game):
    return {
        "board": game["board"],
        "turn": game["turn"],
        "mode": game["mode"],
        "status": game["status"],
        "dice_roll": game["dice_roll"],
        "dice_used": game["dice_used"],
        "hands": game["hands"],
        "effects": game["effects"],
        "mode_info": GAME_MODES[game["mode"]],
        "powerup_hands": game["powerup_hands"],
        "frozen_squares": game["frozen_squares"],
        "shielded_squares": game["shielded_squares"],
        "pending_powerup": game["pending_powerup"],
        "last_event": game["last_event"],
        "powerup_defs": POWERUPS,
        "captured_pieces": game["captured_pieces"],
        "online": game["online"],
        "my_color": my_color(game),
        "opponent_joined": (not game["online"]) or game["players"]["black"] is not None,
        "vs_bot": bool(game.get("bot")),
        "bot_color": game.get("bot"),
        "bot_level": game.get("bot_level"),
        "version": game.get("version", 0),
    }

@app.route('/join')
def join_by_code():
    code = request.args.get('code', '').strip().lower()
    if code in games:
        return redirect(url_for('game', game_id=code))
    return redirect(url_for('lobby'))


@app.route('/api/open-games')
def open_games():
    out = []
    now = time.time()
    for gid, gm in list(games.items()):
        if (gm["online"] and gm.get("public")
                and gm["players"]["white"] is not None
                and gm["players"]["black"] is None
                and now - gm["last_active"] <= LOBBY_TIMEOUT):
            out.append({
                "id": gid,
                "mode": GAME_MODES[gm["mode"]]["name"],
                "age": int(now - gm["created"]),
            })
    return jsonify(out)

@app.route('/api/bot-move/<game_id>', methods=['POST'])
def bot_move(game_id):
    if game_id not in games:
        return jsonify({"error": "Game not found"}), 404
    game = games[game_id]
    # Safe to call twice: does nothing unless it really is the bot's turn
    if game.get("bot") and game["turn"] == game["bot"] and not game_over(game):
        bot_play(game)
    return jsonify(_full_state(game))

@app.route('/register', methods=['GET', 'POST'])
def register():
    error = None
    if request.method == 'POST':
        name = request.form.get('username', '').strip()
        pw = request.form.get('password', '')
        if not USERNAME_RE.match(name):
            error = "Username: 3-20 letters, numbers or underscore."
        elif len(pw) < 6:
            error = "Password must be at least 6 characters."
        elif User.query.filter_by(username_lower=name.lower()).first():
            error = "That name is taken."
        else:
            u = User(username=name, username_lower=name.lower(),
                     pw_hash=generate_password_hash(pw))
            db.session.add(u)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                error = "That name is taken."
            else:
                session["uid"] = u.id
                return redirect(safe_next())
    return render_template('auth.html', mode='register', error=error)


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        name = request.form.get('username', '').strip().lower()
        pw = request.form.get('password', '')
        u = User.query.filter_by(username_lower=name).first()
        if u and check_password_hash(u.pw_hash, pw):
            session["uid"] = u.id
            return redirect(safe_next())
        error = "Wrong name or password."
    return render_template('auth.html', mode='login', error=error)


@app.route('/logout', methods=['POST'])
def logout():
    session.pop("uid", None)
    return redirect(url_for('lobby'))


@app.route('/leaderboard')
def leaderboard():
    rows = (User.query
            .order_by(User.wins.desc(), User.losses.asc(), User.username_lower.asc())
            .limit(50).all())
    return render_template('leaderboard.html', rows=rows)

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5001))
    cert, key = "192.168.1.23+2.pem", "192.168.1.23+2-key.pem"
    ssl_ctx = (cert, key) if os.path.exists(cert) and os.path.exists(key) else None
    scheme = "https" if ssl_ctx else "http"
    print(f"\n  Other devices on your network: {scheme}://{get_lan_ip()}:{port}\n")
    app.run(host="0.0.0.0", port=port, debug=False, use_debugger=False, ssl_context=ssl_ctx)