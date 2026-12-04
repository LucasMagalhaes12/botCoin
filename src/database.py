import sqlite3
from contextlib import contextmanager
from config import DB_PATH

db = sqlite3.connect(DB_PATH, timeout=30.0)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON;")
db.execute("PRAGMA busy_timeout = 30000;")


@contextmanager
def transaction():
    """Garante atomicidade (BEGIN IMMEDIATE + COMMIT/ROLLBACK) em operações financeiras."""
    db.execute("BEGIN IMMEDIATE;")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


def init_db() -> None:
    """Cria tabelas, colunas adicionais e índices caso ainda não existam."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL UNIQUE,
            balance INTEGER NOT NULL,
            last_rescue REAL DEFAULT 0,
            pred_wins INTEGER DEFAULT 0,
            pred_losses INTEGER DEFAULT 0,
            duel_wins INTEGER DEFAULT 0,
            duel_losses INTEGER DEFAULT 0,
            max_profit INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS house_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            balance INTEGER NOT NULL DEFAULT 0
        );

        INSERT OR IGNORE INTO house_state (id, balance) VALUES (1, 0);

        CREATE TABLE IF NOT EXISTS predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER DEFAULT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ABERTA',
            winner TEXT DEFAULT NULL,
            created_by INTEGER NOT NULL,
            lock_at REAL DEFAULT NULL,
            house_seed INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS prediction_options (
            prediction_id INTEGER NOT NULL,
            opt_index INTEGER NOT NULL,
            label TEXT NOT NULL,
            PRIMARY KEY (prediction_id, opt_index),
            FOREIGN KEY (prediction_id) REFERENCES predictions(id)
        );

        CREATE TABLE IF NOT EXISTS bets (
            prediction_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            choice TEXT NOT NULL,
            amount INTEGER NOT NULL,
            PRIMARY KEY (prediction_id, user_id),
            FOREIGN KEY (prediction_id) REFERENCES predictions(id)
        );

        CREATE TABLE IF NOT EXISTS duels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            challenger_id INTEGER NOT NULL,
            opponent_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDENTE'
        );

        CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            entry_amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'AGUARDANDO',
            winner_id INTEGER DEFAULT NULL,
            created_by INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS match_participants (
            match_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            paid INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (match_id, user_id),
            FOREIGN KEY (match_id) REFERENCES matches(id)
        );

        CREATE INDEX IF NOT EXISTS idx_predictions_guild_status
            ON predictions (guild_id, status, lock_at);

        CREATE INDEX IF NOT EXISTS idx_bets_prediction_choice
            ON bets (prediction_id, choice);

        CREATE INDEX IF NOT EXISTS idx_users_balance
            ON users (balance DESC);
    """)

    user_cols = {row["name"] for row in db.execute("PRAGMA table_info(users);").fetchall()}
    if "duel_losses" not in user_cols:
        db.execute("ALTER TABLE users ADD COLUMN duel_losses INTEGER DEFAULT 0;")

    pred_cols = {row["name"] for row in db.execute("PRAGMA table_info(predictions);").fetchall()}
    if "house_seed" not in pred_cols:
        db.execute("ALTER TABLE predictions ADD COLUMN house_seed INTEGER NOT NULL DEFAULT 0;")

    db.commit()
