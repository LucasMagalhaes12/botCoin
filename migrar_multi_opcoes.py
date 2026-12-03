import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "economy.db"


def main() -> None:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row

    db.executescript("""
        CREATE TABLE IF NOT EXISTS prediction_options (
            prediction_id INTEGER NOT NULL,
            opt_index INTEGER NOT NULL,
            label TEXT NOT NULL,
            PRIMARY KEY (prediction_id, opt_index),
            FOREIGN KEY (prediction_id) REFERENCES predictions(id)
        );
    """)

    pred_cols = {r["name"] for r in db.execute("PRAGMA table_info(predictions)").fetchall()}
    has_legacy_cols = "option_a" in pred_cols and "option_b" in pred_cols

    if has_legacy_cols:
        preds = db.execute("SELECT id, option_a, option_b FROM predictions").fetchall()
        for p in preds:
            existe = db.execute(
                "SELECT 1 FROM prediction_options WHERE prediction_id = ? LIMIT 1",
                (p["id"],),
            ).fetchone()
            if not existe:
                db.execute(
                    "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, 1, ?)",
                    (p["id"], p["option_a"]),
                )
                db.execute(
                    "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, 2, ?)",
                    (p["id"], p["option_b"]),
                )

    # Normaliza escolhas legadas 'A' -> '1' e 'B' -> '2' caso existam
    db.execute("UPDATE bets SET choice = '1' WHERE UPPER(choice) = 'A'")
    db.execute("UPDATE bets SET choice = '2' WHERE UPPER(choice) = 'B'")
    db.execute("UPDATE predictions SET winner = '1' WHERE UPPER(winner) = 'A'")
    db.execute("UPDATE predictions SET winner = '2' WHERE UPPER(winner) = 'B'")

    db.commit()
    db.close()
    print(f"Migração concluída em {DB_PATH}.")


if __name__ == "__main__":
    main()
