import re
import sqlite3
import time
import discord
from config import CURRENCY_NAME, DB_OWNER_ID, MAX_OPTIONS, STARTING_BALANCE
from database import db, transaction


def get_or_create_user(user_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        with transaction():
            db.execute(
                "INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, ?)",
                (user_id, STARTING_BALANCE),
            )
        row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row


def get_house_balance() -> int:
    row = db.execute("SELECT balance FROM house_state WHERE id = 1").fetchone()
    return int(row["balance"]) if row else 0


def add_house_balance_in_tx(delta: int) -> int:
    row = db.execute("SELECT balance FROM house_state WHERE id = 1").fetchone()
    current = int(row["balance"]) if row else 0
    new_bal = max(0, current + delta)
    db.execute(
        "INSERT INTO house_state (id, balance) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET balance = excluded.balance",
        (new_bal,),
    )
    return new_bal


def consume_house_balance_in_tx(max_amount: int) -> int:
    """Retira até max_amount da banca da casa e retorna o valor efetivamente retirado."""
    if max_amount <= 0:
        return 0
    current = get_house_balance()
    taken = min(current, max_amount)
    if taken > 0:
        add_house_balance_in_tx(-taken)
    return taken


def is_owner(interaction: discord.Interaction) -> bool:
    user = get_or_create_user(interaction.user.id)
    return int(user["id"]) == DB_OWNER_ID


def update_balance_in_tx(user_id: int, delta: int) -> int:
    """Atualiza saldo dentro de uma transação já aberta."""
    row = db.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (user_id, balance) VALUES (?, ?)",
            (user_id, STARTING_BALANCE),
        )
        current = STARTING_BALANCE
    else:
        current = row["balance"]

    new_balance = max(0, current + delta)
    db.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_balance, user_id))
    return new_balance


def update_balance(user_id: int, delta: int) -> int:
    with transaction():
        return update_balance_in_tx(user_id, delta)


def record_pred_result_in_tx(user_id: int, won: bool, profit: int = 0) -> None:
    row = db.execute("SELECT max_profit FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (user_id, balance) VALUES (?, ?)",
            (user_id, STARTING_BALANCE),
        )
        current_max = 0
    else:
        current_max = row["max_profit"]

    if won:
        novo_max = max(current_max, max(0, profit))
        db.execute(
            "UPDATE users SET pred_wins = pred_wins + 1, max_profit = ? WHERE user_id = ?",
            (novo_max, user_id),
        )
    else:
        db.execute(
            "UPDATE users SET pred_losses = pred_losses + 1 WHERE user_id = ?",
            (user_id,),
        )


def record_duel_result_in_tx(user_id: int, won: bool, profit: int = 0) -> None:
    """Registra vitória ou derrota em desafios 1v1 / partidas."""
    row = db.execute("SELECT max_profit FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (user_id, balance) VALUES (?, ?)",
            (user_id, STARTING_BALANCE),
        )
        current_max = 0
    else:
        current_max = row["max_profit"]

    if won:
        novo_max = max(current_max, max(0, profit))
        db.execute(
            "UPDATE users SET duel_wins = duel_wins + 1, max_profit = ? WHERE user_id = ?",
            (novo_max, user_id),
        )
    else:
        db.execute(
            "UPDATE users SET duel_losses = duel_losses + 1 WHERE user_id = ?",
            (user_id,),
        )


def adjust_manual_wins(user_id: int, categoria: str, quantidade: int, lucro_extra: int = 0) -> sqlite3.Row:
    user = get_or_create_user(user_id)
    novo_max = max(user["max_profit"], max(0, lucro_extra))
    with transaction():
        if categoria == "pred":
            nova_vitoria = max(0, user["pred_wins"] + quantidade)
            db.execute(
                "UPDATE users SET pred_wins = ?, max_profit = ? WHERE user_id = ?",
                (nova_vitoria, novo_max, user_id),
            )
        else:
            nova_vitoria = max(0, user["duel_wins"] + quantidade)
            db.execute(
                "UPDATE users SET duel_wins = ?, max_profit = ? WHERE user_id = ?",
                (nova_vitoria, novo_max, user_id),
            )
    return get_or_create_user(user_id)


def parse_options_list(opcao_1: str, opcao_2: str, opcoes_extras: str | None = None) -> list[str]:
    opts = [opcao_1.strip(), opcao_2.strip()]
    if opcoes_extras:
        for item in re.split(r"[,|]+", opcoes_extras):
            limpo = item.strip()
            if limpo:
                opts.append(limpo)
    return [o for o in opts if o][:MAX_OPTIONS]


def get_prediction_options(prediction_id: int) -> list[tuple[int, str]]:
    rows = db.execute(
        "SELECT opt_index, label FROM prediction_options WHERE prediction_id = ? ORDER BY opt_index ASC",
        (prediction_id,),
    ).fetchall()
    return [(r["opt_index"], r["label"]) for r in rows]


def get_option_totals(prediction_id: int) -> dict[int, int]:
    opts = get_prediction_options(prediction_id)
    totals = {idx: 0 for idx, _ in opts}
    rows = db.execute(
        "SELECT choice, COALESCE(SUM(amount), 0) AS total FROM bets WHERE prediction_id = ? GROUP BY choice",
        (prediction_id,),
    ).fetchall()
    for r in rows:
        if str(r["choice"]).isdigit():
            c_idx = int(r["choice"])
            if c_idx in totals:
                totals[c_idx] = r["total"]
    return totals


def place_bet_logic(
    prediction_id: int, guild_id: int | None, user_id: int, choice_idx: int, amount: int
) -> tuple[bool, str, str]:
    """Registra aposta de forma atômica. Retorna (sucesso, mensagem, label_opcao)."""
    if amount <= 0:
        return False, "O valor da aposta deve ser maior que zero.", ""

    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (prediction_id,)).fetchone()
    if not pred or pred["guild_id"] != guild_id:
        return False, "Previsão não encontrada.", ""

    if pred["status"] != "ABERTA":
        return False, f"As apostas estão fechadas para #{prediction_id} (Status: {pred['status']}).", ""

    if pred["lock_at"] and time.time() >= pred["lock_at"]:
        return False, f"O tempo de apostas de #{prediction_id} já encerrou.", ""

    opts_dict = dict(get_prediction_options(prediction_id))
    if choice_idx not in opts_dict:
        return False, f"Opção **{choice_idx}** inválida para esta previsão.", ""

    user = get_or_create_user(user_id)
    if user["balance"] < amount:
        return False, f"Saldo insuficiente. Você tem **{user['balance']} {CURRENCY_NAME}**.", ""

    choice_str = str(choice_idx)
    existing_bet = db.execute(
        "SELECT * FROM bets WHERE prediction_id = ? AND user_id = ?",
        (prediction_id, user_id),
    ).fetchone()

    if existing_bet and str(existing_bet["choice"]) != choice_str:
        old_label = (
            opts_dict.get(int(existing_bet["choice"]), existing_bet["choice"])
            if str(existing_bet["choice"]).isdigit()
            else existing_bet["choice"]
        )
        return (
            False,
            f"Você já apostou na opção **{existing_bet['choice']} ({old_label})**. Não é possível trocar de lado.",
            "",
        )

    with transaction():
        update_balance_in_tx(user_id, -amount)
        if existing_bet:
            db.execute(
                "UPDATE bets SET amount = amount + ? WHERE prediction_id = ? AND user_id = ?",
                (amount, prediction_id, user_id),
            )
        else:
            db.execute(
                "INSERT INTO bets (prediction_id, user_id, choice, amount) VALUES (?, ?, ?, ?)",
                (prediction_id, user_id, choice_str, amount),
            )

    return True, "Aposta registrada com sucesso.", opts_dict[choice_idx]


def parse_user_ids(raw_mentions: str, guild: discord.Guild | None) -> list[int]:
    ids: list[int] = []
    for match in re.findall(r"\d{15,22}", raw_mentions):
        uid = int(match)
        if uid not in ids:
            ids.append(uid)

    if guild:
        for token in re.split(r"[,\s]+", raw_mentions.strip()):
            limpo = token.lstrip("@").strip().lower()
            if not limpo:
                continue
            membro = discord.utils.find(
                lambda m: m.name.lower() == limpo or m.display_name.lower() == limpo,
                guild.members,
            )
            if membro and membro.id not in ids:
                ids.append(membro.id)

    return ids
