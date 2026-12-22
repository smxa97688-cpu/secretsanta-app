from flask import Flask, request, jsonify, send_from_directory
from pathlib import Path
import sqlite3, secrets, string, random, time

ROOT = Path(__file__).resolve().parent
DB = ROOT / "secret_santa.db"
app = Flask(__name__, static_folder="static")

def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS lobbies (
            code TEXT PRIMARY KEY,
            host_token TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            started INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lobby_code TEXT NOT NULL,
            name TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE,
            assignment TEXT,
            joined_at INTEGER NOT NULL,
            UNIQUE(lobby_code, name),
            FOREIGN KEY(lobby_code) REFERENCES lobbies(code)
        );
        """)

def fail(message, status=400):
    return jsonify({"ok": False, "error": message}), status

def make_code():
    alphabet = string.ascii_uppercase + string.digits
    with db() as con:
        while True:
            code = ''.join(secrets.choice(alphabet) for _ in range(6))
            if not con.execute("SELECT 1 FROM lobbies WHERE code=?", (code,)).fetchone():
                return code

def get_player(con, code, token):
    return con.execute(
        "SELECT * FROM players WHERE lobby_code=? AND token=?", (code, token)
    ).fetchone()

@app.get("/")
def home():
    return send_from_directory(ROOT, "index.html")

@app.get("/api/health")
def health():
    return jsonify({"ok": True, "service": "Secret Santa server"})

@app.post("/api/lobbies")
def create_lobby():
    data = request.get_json(silent=True) or {}
    names = data.get("names", [])
    if not isinstance(names, list):
        return fail("Please provide a list of player names.")
    clean = [str(n).strip() for n in names if str(n).strip()]
    if len(clean) < 2:
        return fail("Add at least 2 names to create a lobby.")
    if len(clean) > 100:
        return fail("A lobby can contain up to 100 players.")
    if len({n.casefold() for n in clean}) != len(clean):
        return fail("Every player name must be unique.")
    code = make_code()
    host_token = secrets.token_urlsafe(32)
    now = int(time.time())
    with db() as con:
        con.execute("INSERT INTO lobbies(code,host_token,created_at) VALUES(?,?,?)",
                    (code, host_token, now))
        for name in clean:
            con.execute(
                "INSERT INTO players(lobby_code,name,token,joined_at) VALUES(?,?,?,?)",
                (code, name, secrets.token_urlsafe(32), 0)
            )
    return jsonify({"ok": True, "code": code, "player_count": 0,
                    "player_limit": len(clean), "host_token": host_token})

@app.post("/api/lobbies/<code>/join")
def join_lobby(code):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return fail("Enter your name.")
    code = code.upper().strip()
    with db() as con:
        lobby = con.execute("SELECT * FROM lobbies WHERE code=?", (code,)).fetchone()
        if not lobby:
            return fail("Lobby code not found.", 404)
        player = con.execute(
            "SELECT * FROM players WHERE lobby_code=? AND name=? COLLATE NOCASE",
            (code, name)
        ).fetchone()
        if not player:
            return fail("That name is not on this lobby's guest list.")
        if player["token"]:
            # The name is a one-time seat. Return a fresh token only if not already claimed.
            if player["joined_at"] > lobby["created_at"]:
                return fail("That name has already joined. Ask the host to check the guest list.")
        token = secrets.token_urlsafe(32)
        con.execute("UPDATE players SET token=?, joined_at=? WHERE id=?",
                    (token, int(time.time()), player["id"]))
        count = con.execute(
            "SELECT COUNT(*) AS n FROM players WHERE lobby_code=? AND joined_at>?",
            (code, 0)
        ).fetchone()["n"]
        limit = con.execute(
            "SELECT COUNT(*) AS n FROM players WHERE lobby_code=?", (code,)
        ).fetchone()["n"]
        return jsonify({"ok": True, "token": token, "name": player["name"],
                        "player_count": count, "player_limit": limit})

@app.get("/api/lobbies/<code>/status")
def lobby_status(code):
    token = request.headers.get("X-Player-Token", "")
    code = code.upper().strip()
    with db() as con:
        lobby = con.execute("SELECT * FROM lobbies WHERE code=?", (code,)).fetchone()
        if not lobby:
            return fail("Lobby not found.", 404)
        me = get_player(con, code, token) if token else None
        count = con.execute(
            "SELECT COUNT(*) AS n FROM players WHERE lobby_code=? AND joined_at>?",
            (code, 0)
        ).fetchone()["n"]
        limit = con.execute(
            "SELECT COUNT(*) AS n FROM players WHERE lobby_code=?", (code,)
        ).fetchone()["n"]
        names = [r["name"] for r in con.execute(
            "SELECT name FROM players WHERE lobby_code=? AND joined_at>?",
            (code, 0)
        ).fetchall()]
        return jsonify({"ok": True, "player_count": count, "player_limit": limit,
                        "joined_names": names, "all_joined": count == limit,
                        "started": bool(lobby["started"]), "my_name": me["name"] if me else None})

@app.post("/api/lobbies/<code>/start")
def start_lobby(code):
    data = request.get_json(silent=True) or {}
    host_token = data.get("host_token", "")
    code = code.upper().strip()
    with db() as con:
        lobby = con.execute("SELECT * FROM lobbies WHERE code=?", (code,)).fetchone()
        if not lobby or not secrets.compare_digest(lobby["host_token"], host_token):
            return fail("Only the host can start this draw.", 403)
        rows = con.execute(
            "SELECT id, name FROM players WHERE lobby_code=? AND joined_at>?",
            (code, 0)
        ).fetchall()
        limit = con.execute(
            "SELECT COUNT(*) AS n FROM players WHERE lobby_code=?", (code,)
        ).fetchone()["n"]
        if len(rows) != limit:
            return fail(f"Waiting for everyone: {len(rows)} of {limit} joined.")
        if len(rows) < 2:
            return fail("At least 2 players are required.")
        # Generate a derangement: nobody is assigned themselves.
        giver = list(rows)
        recipients = list(rows)
        for _ in range(1000):
            random.shuffle(recipients)
            if all(g["id"] != r["id"] for g, r in zip(giver, recipients)):
                break
        else:
            return fail("Could not create a valid draw. Please try again.")
        for g, r in zip(giver, recipients):
            con.execute("UPDATE players SET assignment=? WHERE id=?", (r["name"], g["id"]))
        con.execute("UPDATE lobbies SET started=1 WHERE code=?", (code,))
    return jsonify({"ok": True, "message": "Secret Santa draw is ready!"})

@app.get("/api/lobbies/<code>/my-gift")
def my_gift(code):
    token = request.headers.get("X-Player-Token", "")
    with db() as con:
        lobby = con.execute("SELECT * FROM lobbies WHERE code=?", (code.upper(),)).fetchone()
        if not lobby:
            return fail("Lobby not found.", 404)
        player = get_player(con, code.upper(), token)
        if not player:
            return fail("Your player session was not found. Join again.", 403)
        if not lobby["started"] or not player["assignment"]:
            return fail("The host has not started the Secret Santa draw yet.")
        return jsonify({"ok": True, "your_gift_recipient": player["assignment"]})

if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5000, debug=True)
