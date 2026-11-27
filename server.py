import os
import uuid
import hmac
from urllib.parse import urlsplit

import psycopg
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from psycopg.rows import dict_row

app = Flask(__name__)

# Serve the game itself and its local assets from the same Render service.
@app.get("/")
def game_home():
    return send_from_directory(app.root_path, "index.html")

@app.get("/<path:filename>")
def game_static_files(filename):
    # API routes below remain handled by their explicit routes.
    return send_from_directory(app.root_path, filename)
def cors_origins():
    """Accept either a bare origin or a full game URL in GAME_ORIGIN."""
    configured = os.environ.get("GAME_ORIGIN", "*").strip()
    if not configured or configured == "*":
        return "*"
    origins = []
    for item in configured.split(","):
        item = item.strip()
        if not item:
            continue
        if item.startswith(("http://", "https://")):
            parsed = urlsplit(item)
            item = f"{parsed.scheme}://{parsed.netloc}"
        origins.append(item)
    return origins or "*"

CORS(app, resources={r"/api/*": {"origins": cors_origins()}},
     methods=["GET", "POST", "OPTIONS"], allow_headers=["Content-Type", "Accept"])

@app.after_request
def disable_api_caching(response):
    if request.path.startswith("/api/") or request.path == "/health":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

MAX_SCORE = 10_000_000
def database_url():
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def get_connection():
    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=8)


def ensure_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ru_players (
            player_id UUID PRIMARY KEY,
            display_name TEXT NOT NULL,
            best_score INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # Preserve existing all-time scores while removing legacy account/payment tables.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_migrations (
            name TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # A previous version attempted to migrate and DROP legacy tables on first request.
    # Do not delete any legacy tables here: an absent legacy table must not break every API
    # request, and existing score/payment data must remain untouched.
    migration_done = conn.execute("""
        SELECT 1 FROM app_migrations WHERE name = 'copy_legacy_players_v2'
    """).fetchone()
    if not migration_done:
        legacy_exists = conn.execute("""
            SELECT to_regclass('public.players') IS NOT NULL AS present
        """).fetchone()["present"]
        if legacy_exists:
            conn.execute("""
                INSERT INTO ru_players (player_id, display_name, best_score)
                SELECT md5('legacy-player:' || telegram_id::text)::uuid,
                       COALESCE(NULLIF(display_name, ''), 'Игрок'), best_score
                FROM players
                WHERE best_score > 0
                ON CONFLICT (player_id) DO UPDATE SET
                    best_score = GREATEST(ru_players.best_score, EXCLUDED.best_score)
            """)
        conn.execute("""
            INSERT INTO app_migrations (name)
            VALUES ('copy_legacy_players_v2') ON CONFLICT DO NOTHING
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS online_sessions (
            session_id UUID PRIMARY KEY,
            last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


@app.post("/api/presence")
def update_presence():
    payload = request.get_json(silent=True) or {}
    try:
        session_id = str(uuid.UUID(str(payload.get("sessionId", ""))))
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "invalid_session_id"}), 400
    try:
        with get_connection() as conn:
            ensure_schema(conn)
            conn.execute("""
                INSERT INTO online_sessions (session_id, last_seen)
                VALUES (%s, NOW())
                ON CONFLICT (session_id) DO UPDATE SET last_seen = NOW()
            """, (session_id,))
            # Remove abandoned sessions periodically; online count uses a shorter 90-second window.
            conn.execute("DELETE FROM online_sessions WHERE last_seen < NOW() - INTERVAL '10 minutes'")
            row = conn.execute("""
                SELECT COUNT(*) AS online
                FROM online_sessions
                WHERE last_seen > NOW() - INTERVAL '90 seconds'
            """).fetchone()
        return jsonify({"ok": True, "online": int(row["online"]) if row else 0})
    except Exception:
        app.logger.exception("Could not update online presence")
        return jsonify({"error": "presence_unavailable"}), 503


@app.get("/api/online")
def online_count():
    try:
        with get_connection() as conn:
            ensure_schema(conn)
            row = conn.execute("""
                SELECT COUNT(*) AS online
                FROM online_sessions
                WHERE last_seen > NOW() - INTERVAL '90 seconds'
            """).fetchone()
        return jsonify({"online": int(row["online"]) if row else 0})
    except Exception:
        app.logger.exception("Could not load online count")
        return jsonify({"error": "online_count_unavailable"}), 503


@app.get("/health")
def health():
    try:
        with get_connection() as conn:
            ensure_schema(conn)
        return jsonify({"status": "ok", "database": "connected"})
    except Exception:
        app.logger.exception("Health check failed")
        return jsonify({"status": "error", "database": "unavailable"}), 503


@app.get("/api/leaderboard")
def leaderboard():
    """Return a stable page of the global ranking, plus total count for pagination."""
    try:
        limit = request.args.get("limit", default=250, type=int)
        offset = request.args.get("offset", default=0, type=int)
        limit = max(1, min(limit or 250, 500))
        offset = max(0, min(offset or 0, 1_000_000))
        with get_connection() as conn:
            ensure_schema(conn)
            total_row = conn.execute("""
                SELECT COUNT(*) AS total FROM ru_players WHERE best_score > 0
            """).fetchone()
            rows = conn.execute("""
                SELECT player_id, display_name, best_score
                FROM ru_players WHERE best_score > 0
                ORDER BY best_score DESC, created_at ASC, player_id ASC
                LIMIT %s OFFSET %s
            """, (limit, offset)).fetchall()
        total = int(total_row["total"]) if total_row else 0
        return jsonify({
            "players": rows,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(rows) < total
        })
    except Exception:
        app.logger.exception("Could not load leaderboard")
        return jsonify({"error": "leaderboard_unavailable"}), 503


@app.post("/api/score")
def submit_score():
    payload = request.get_json(silent=True) or {}
    score = payload.get("score")
    if isinstance(score, bool) or not isinstance(score, int):
        return jsonify({"error": "score_must_be_integer"}), 400
    if score < 0 or score > MAX_SCORE:
        return jsonify({"error": "score_out_of_range"}), 400

    # The standalone app uses a persistent installation UUID; no external account is required.
    try:
        player_id = str(uuid.UUID(str(payload.get("playerId", ""))))
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "invalid_player_id"}), 400
    display_name = str(payload.get("displayName") or "Игрок").strip()
    display_name = "".join(ch for ch in display_name if ch.isprintable())[:24] or "Игрок"

    try:
        with get_connection() as conn:
            ensure_schema(conn)
            row = conn.execute("""
                INSERT INTO ru_players (player_id, display_name, best_score)
                VALUES (%s, %s, %s)
                ON CONFLICT (player_id) DO UPDATE SET
                    display_name = EXCLUDED.display_name,
                    best_score = GREATEST(ru_players.best_score, EXCLUDED.best_score),
                    updated_at = CASE WHEN EXCLUDED.best_score > ru_players.best_score
                                      THEN NOW() ELSE ru_players.updated_at END
                RETURNING player_id, display_name, best_score
            """, (player_id, display_name, score)).fetchone()
        return jsonify({"ok": True, "player": row})
    except Exception:
        app.logger.exception("Could not save score")
        return jsonify({"error": "score_save_failed"}), 503



@app.post("/api/admin/reset-leaderboard")
def reset_leaderboard():
    # One-time administrative action. Configure LEADERBOARD_RESET_TOKEN in Render.
    expected_token = os.environ.get("LEADERBOARD_RESET_TOKEN", "")
    supplied_token = request.headers.get("Authorization", "")
    if not expected_token:
        return jsonify({"error": "reset_not_configured"}), 503
    if not hmac.compare_digest(supplied_token, "Bearer " + expected_token):
        return jsonify({"error": "unauthorized"}), 401

    try:
        with get_connection() as conn:
            ensure_schema(conn)
            result = conn.execute("DELETE FROM ru_players")
            deleted = result.rowcount
        return jsonify({"ok": True, "deleted_players": deleted})
    except Exception:
        app.logger.exception("Could not reset leaderboard")
        return jsonify({"error": "leaderboard_reset_failed"}), 503




if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
