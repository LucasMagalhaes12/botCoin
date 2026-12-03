import os
import re
import sqlite3
import time
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# Carrega variáveis de ambiente do arquivo .env local
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
TOKEN = os.getenv("DISCORD_TOKEN")
DB_OWNER_ID_RAW = os.getenv("DB_OWNER_ID", "1").strip()

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN não encontrado no arquivo .env.")

DB_OWNER_ID = int(DB_OWNER_ID_RAW) if DB_OWNER_ID_RAW.isdigit() else 1
CURRENCY_NAME = "Moedas"
STARTING_BALANCE = 500
RESCUE_AMOUNT = 50
RESCUE_COOLDOWN_SECONDS = 86400
MAX_OPTIONS = 10

# ==========================================
# CONFIGURAÇÃO DO BANCO DE DADOS (SQLite)
# ==========================================
db = sqlite3.connect(BASE_DIR / "economy.db")
db.row_factory = sqlite3.Row

db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL UNIQUE,
        balance INTEGER NOT NULL,
        last_rescue REAL DEFAULT 0,
        pred_wins INTEGER DEFAULT 0,
        pred_losses INTEGER DEFAULT 0,
        duel_wins INTEGER DEFAULT 0,
        max_profit INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS predictions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        message_id INTEGER DEFAULT NULL,
        title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ABERTA', -- ABERTA, TRAVADA, ENCERRADA, CANCELADA
        winner TEXT DEFAULT NULL,              -- índice da opção vencedora ('1', '2', ...)
        created_by INTEGER NOT NULL,
        lock_at REAL DEFAULT NULL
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
        choice TEXT NOT NULL,                  -- índice da opção ('1', '2', ...)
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
        status TEXT NOT NULL DEFAULT 'PENDENTE' -- PENDENTE, ACEITO, CONCLUIDO, CANCELADO
    );

    CREATE TABLE IF NOT EXISTS matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        entry_amount INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'AGUARDANDO', -- AGUARDANDO, EM_ANDAMENTO, CONCLUIDA, CANCELADA
        winner_id INTEGER DEFAULT NULL,
        created_by INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS match_participants (
        match_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        paid INTEGER NOT NULL DEFAULT 0, -- 0 = pendente, 1 = pagou entrada
        PRIMARY KEY (match_id, user_id),
        FOREIGN KEY (match_id) REFERENCES matches(id)
    );
""")
db.commit()


# ==========================================
# FUNÇÕES AUXILIARES DE ECONOMIA E ESTATÍSTICAS
# ==========================================

def get_or_create_user(user_id: int) -> sqlite3.Row:
    """Busca o registro do usuário pelo ID do Discord ou inicializa com o saldo inicial."""
    row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (user_id, balance) VALUES (?, ?)",
            (user_id, STARTING_BALANCE),
        )
        db.commit()
        row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row


def get_user_db_id(user_id: int) -> int:
    """Retorna o ID sequencial simples (1, 2, 3...) do usuário na tabela users."""
    user = get_or_create_user(user_id)
    return int(user["id"])


def is_owner(interaction: discord.Interaction) -> bool:
    """Verifica se quem executou o comando corresponde ao ID interno do dono no banco."""
    return get_user_db_id(interaction.user.id) == DB_OWNER_ID


def update_balance(user_id: int, delta: int) -> int:
    """Adiciona ou subtrai moedas do saldo do usuário com segurança."""
    user = get_or_create_user(user_id)
    new_balance = max(0, user["balance"] + delta)
    db.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_balance, user_id))
    db.commit()
    return new_balance


def record_pred_result(user_id: int, won: bool, profit: int = 0) -> None:
    """Atualiza estatísticas de vitórias/derrotas e maior lucro em previsões."""
    user = get_or_create_user(user_id)
    if won:
        novo_max = max(user["max_profit"], max(0, profit))
        db.execute(
            "UPDATE users SET pred_wins = pred_wins + 1, max_profit = ? WHERE user_id = ?",
            (novo_max, user_id),
        )
    else:
        db.execute(
            "UPDATE users SET pred_losses = pred_losses + 1 WHERE user_id = ?",
            (user_id,),
        )
    db.commit()


def record_duel_win(user_id: int, profit: int) -> None:
    """Atualiza vitórias em desafios 1v1 / partidas e maior lucro."""
    user = get_or_create_user(user_id)
    novo_max = max(user["max_profit"], max(0, profit))
    db.execute(
        "UPDATE users SET duel_wins = duel_wins + 1, max_profit = ? WHERE user_id = ?",
        (novo_max, user_id),
    )
    db.commit()


def adjust_manual_wins(user_id: int, categoria: str, quantidade: int, lucro_extra: int = 0) -> sqlite3.Row:
    """Adiciona (ou subtrai, sem baixar de 0) vitórias de previsão ou 1v1/partida."""
    user = get_or_create_user(user_id)
    novo_max = max(user["max_profit"], max(0, lucro_extra))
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
    db.commit()
    return get_or_create_user(user_id)


def parse_options_list(
    opcao_1: str,
    opcao_2: str,
    opcoes_extras: str | None = None,
) -> list[str]:
    """Monta a lista de opções (mínimo 2, máximo MAX_OPTIONS)."""
    opts = [opcao_1.strip(), opcao_2.strip()]
    if opcoes_extras:
        for item in re.split(r"[,|]+", opcoes_extras):
            limpo = item.strip()
            if limpo:
                opts.append(limpo)
    return [o for o in opts if o][:MAX_OPTIONS]


def get_prediction_options(prediction_id: int) -> list[tuple[int, str]]:
    """Retorna [(opt_index, label), ...] ordenados."""
    rows = db.execute(
        "SELECT opt_index, label FROM prediction_options WHERE prediction_id = ? ORDER BY opt_index ASC",
        (prediction_id,),
    ).fetchall()
    return [(r["opt_index"], r["label"]) for r in rows]


def get_option_totals(prediction_id: int) -> dict[int, int]:
    """Retorna {opt_index: total_apostado} para todas as opções da previsão."""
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


def build_prediction_embed(pred: sqlite3.Row) -> discord.Embed:
    """Monta o card visual atualizado da previsão com múltiplas opções."""
    opts = get_prediction_options(pred["id"])
    totals = get_option_totals(pred["id"])
    grand_total = sum(totals.values())

    status_txt = pred["status"]
    if status_txt == "ABERTA" and pred["lock_at"]:
        restante = max(0, int(pred["lock_at"] - time.time()))
        mins = restante // 60
        segs = restante % 60
        status_txt = f"ABERTA (trava em {mins}m {segs:02d}s)"

    embed = discord.Embed(
        title=f"📊 #{pred['id']} {pred['title']}:",
        description=(
            f"Clique nos botões abaixo ou use `/apostar`! Acumulado total: **{grand_total} {CURRENCY_NAME}**."
        ),
        color=discord.Color.blurple() if pred["status"] == "ABERTA" else discord.Color.orange(),
    )

    for idx, label in opts:
        total_opt = totals.get(idx, 0)
        mult = f"{(grand_total / total_opt):.2f}x" if total_opt > 0 else "1.00x"
        embed.add_field(
            name=f"{idx}. {label}",
            value=f"Acumulado: **{total_opt}** ({mult})",
            inline=True,
        )

    embed.set_footer(text=f"ID: {pred['id']} • Status: {status_txt}")
    return embed


async def refresh_prediction_message(pred_id: int, view: discord.ui.View | None = None) -> None:
    """Atualiza o card original da previsão no canal, se existir message_id."""
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    if not pred or not pred["channel_id"] or not pred["message_id"]:
        return

    canal = bot.get_channel(pred["channel_id"])
    if not canal or not hasattr(canal, "fetch_message"):
        return

    try:
        msg = await canal.fetch_message(pred["message_id"])
        await msg.edit(embed=build_prediction_embed(pred), view=view)
    except discord.NotFound:
        pass


def place_bet_logic(
    prediction_id: int, guild_id: int | None, user_id: int, choice_idx: int, amount: int
) -> tuple[bool, str, sqlite3.Row | None, str]:
    """Valida e registra uma aposta proporcional. Retorna (sucesso, mensagem, pred_row, label_opcao)."""
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (prediction_id,)).fetchone()
    if not pred or pred["guild_id"] != guild_id:
        return False, "Previsão não encontrada.", None, ""

    if pred["status"] != "ABERTA":
        return False, f"As apostas estão fechadas para #{prediction_id} (Status: {pred['status']}).", None, ""

    if pred["lock_at"] and time.time() >= pred["lock_at"]:
        return False, f"O tempo de apostas de #{prediction_id} já encerrou.", None, ""

    opts_dict = dict(get_prediction_options(prediction_id))
    if choice_idx not in opts_dict:
        return False, f"Opção **{choice_idx}** inválida para esta previsão.", None, ""

    if amount <= 0:
        return False, "O valor da aposta deve ser maior que zero.", None, ""

    user = get_or_create_user(user_id)
    if user["balance"] < amount:
        return False, f"Saldo insuficiente. Você tem **{user['balance']} {CURRENCY_NAME}**.", None, ""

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
            None,
            "",
        )

    update_balance(user_id, -amount)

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
    db.commit()

    pred_atual = db.execute("SELECT * FROM predictions WHERE id = ?", (prediction_id,)).fetchone()
    return True, "Aposta registrada com sucesso.", pred_atual, opts_dict[choice_idx]


async def lock_prediction_by_id(pred_id: int, announce_channel: bool = True) -> str | None:
    """Trava uma previsão aberta, atualiza o card e opcionalmente envia aviso no canal."""
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    if not pred or pred["status"] != "ABERTA":
        return None

    db.execute("UPDATE predictions SET status = 'TRAVADA' WHERE id = ?", (pred_id,))
    db.commit()

    pred_lock = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    await refresh_prediction_message(pred_id, view=PredictionBetView(pred_id, disabled=True))

    opts = get_prediction_options(pred_id)
    totals = get_option_totals(pred_id)
    grand_total = sum(totals.values())
    cotacoes = " | ".join(
        f"**{idx}. {label}**: `{(grand_total / totals[idx]):.2f}x` ({totals[idx]})"
        if totals.get(idx, 0) > 0
        else f"**{idx}. {label}**: `1.00x` (0)"
        for idx, label in opts
    )
    msg = f"🔒 **#{pred_id} {pred_lock['title']} foi TRAVADA!**\nCotações Finais — {cotacoes}"

    if announce_channel and pred_lock["channel_id"]:
        canal = bot.get_channel(pred_lock["channel_id"])
        if canal and hasattr(canal, "send"):
            await canal.send(msg)

    return msg


def parse_user_ids(raw_mentions: str, guild: discord.Guild | None) -> list[int]:
    """Extrai IDs únicos de usuários a partir de menções (@user), IDs ou nomes."""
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


def build_match_embed(match_id: int) -> discord.Embed:
    """Monta o card da partida múltipla com status de pagamento de cada participante."""
    partida = db.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    parts = db.execute(
        "SELECT user_id, paid FROM match_participants WHERE match_id = ? ORDER BY rowid ASC",
        (match_id,),
    ).fetchall()

    total_pagos = sum(1 for p in parts if p["paid"])
    acumulado = total_pagos * partida["entry_amount"]
    acumulado_potencial = len(parts) * partida["entry_amount"]

    linhas = [f"{'✅' if p['paid'] else '⏳'} <@{p['user_id']}>" for p in parts]

    embed = discord.Embed(
        title=f"🎯 #{match_id} {partida['title']}:",
        description=(
            f"Entrada por jogador: **{partida['entry_amount']} {CURRENCY_NAME}**\n"
            f"Acumulado atual: **{acumulado} {CURRENCY_NAME}** (Potencial: **{acumulado_potencial}**)\n"
            f"Quem ganhar leva **tudo**!"
        ),
        color=discord.Color.purple() if partida["status"] != "CONCLUIDA" else discord.Color.gold(),
    )
    embed.add_field(
        name=f"Participantes ({total_pagos}/{len(parts)} confirmados)",
        value="\n".join(linhas) or "Nenhum",
        inline=False,
    )
    embed.set_footer(text=f"ID: {match_id} • Status: {partida['status']}")
    return embed


# ==========================================
# COMPONENTES INTERATIVOS (BOTÕES, SELECTS E MODAIS)
# ==========================================

class BetAmountModal(discord.ui.Modal):
    """Modal rápido ao clicar em uma opção da previsão."""
    def __init__(self, pred_id: int, choice_idx: int, option_label: str):
        super().__init__(title=f"Apostar: {option_label[:35]}")
        self.pred_id = pred_id
        self.choice_idx = choice_idx

        self.valor_input = discord.ui.TextInput(
            label=f"Quantidade de {CURRENCY_NAME}",
            placeholder="Ex: 100",
            required=True,
            max_length=10,
        )
        self.add_item(self.valor_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)

        raw = self.valor_input.value.strip()
        if not raw.isdigit():
            await interaction.followup.send("Digite um número inteiro válido.", ephemeral=True)
            return

        amount = int(raw)
        ok, msg, _, chosen_label = place_bet_logic(
            self.pred_id, interaction.guild_id, interaction.user.id, self.choice_idx, amount
        )
        if not ok:
            await interaction.followup.send(msg, ephemeral=True)
            return

        await refresh_prediction_message(self.pred_id, view=PredictionBetView(self.pred_id))
        await interaction.followup.send(
            f"✅ {interaction.user.mention} apostou **{amount} {CURRENCY_NAME}** em **{self.choice_idx}. {chosen_label}** (#{self.pred_id})!"
        )


class PredictionBetView(discord.ui.View):
    """Botões acoplados ao card da previsão (até 10 opções, 5 por linha)."""
    def __init__(self, pred_id: int, disabled: bool = False):
        super().__init__(timeout=None)
        self.pred_id = pred_id

        estilos = [
            discord.ButtonStyle.primary,
            discord.ButtonStyle.danger,
            discord.ButtonStyle.success,
            discord.ButtonStyle.secondary,
        ]
        opts = get_prediction_options(pred_id)
        for pos, (idx, label) in enumerate(opts[:MAX_OPTIONS]):
            row = pos // 5
            btn_label = f"{idx}. {label}"[:80]
            btn = discord.ui.Button(
                label=btn_label,
                style=estilos[pos % len(estilos)],
                custom_id=f"pred_bet_opt:{pred_id}:{idx}",
                disabled=disabled,
                row=row,
            )
            btn.callback = self._make_callback(idx)
            self.add_item(btn)

    def _make_callback(self, choice_idx: int):
        async def callback(interaction: discord.Interaction):
            pred = db.execute("SELECT * FROM predictions WHERE id = ?", (self.pred_id,)).fetchone()
            if not pred or pred["status"] != "ABERTA":
                await interaction.response.send_message("Esta previsão não aceita mais apostas.", ephemeral=True)
                return
            opts_dict = dict(get_prediction_options(self.pred_id))
            label = f"{choice_idx}. {opts_dict.get(choice_idx, 'Opção')}"
            await interaction.response.send_modal(BetAmountModal(self.pred_id, choice_idx, label))

        return callback


class DuelView(discord.ui.View):
    """Controle interativo para aceitar, recusar e definir o vencedor de um desafio 1v1."""
    def __init__(self, duel_id: int, challenger_id: int, opponent_id: int, amount: int, accepted: bool = False):
        super().__init__(timeout=None)
        self.duel_id = duel_id
        self.challenger_id = challenger_id
        self.opponent_id = opponent_id
        self.amount = amount

        if not accepted:
            btn_accept = discord.ui.Button(
                label="Aceitar Desafio",
                style=discord.ButtonStyle.success,
                custom_id=f"duel_accept:{duel_id}",
            )
            btn_decline = discord.ui.Button(
                label="Recusar",
                style=discord.ButtonStyle.secondary,
                custom_id=f"duel_decline:{duel_id}",
            )
            btn_accept.callback = self._on_accept
            btn_decline.callback = self._on_decline
            self.add_item(btn_accept)
            self.add_item(btn_decline)
        else:
            btn_win_a = discord.ui.Button(
                label="Venceu: Desafiante",
                style=discord.ButtonStyle.primary,
                custom_id=f"duel_win_a:{duel_id}",
            )
            btn_win_b = discord.ui.Button(
                label="Venceu: Oponente",
                style=discord.ButtonStyle.danger,
                custom_id=f"duel_win_b:{duel_id}",
            )
            btn_cancel = discord.ui.Button(
                label="Cancelar / Reembolsar",
                style=discord.ButtonStyle.secondary,
                custom_id=f"duel_cancel:{duel_id}",
            )
            btn_win_a.callback = lambda inter: self._finish_duel(inter, self.challenger_id, self.opponent_id)
            btn_win_b.callback = lambda inter: self._finish_duel(inter, self.opponent_id, self.challenger_id)
            btn_cancel.callback = self._on_cancel
            self.add_item(btn_win_a)
            self.add_item(btn_win_b)
            self.add_item(btn_cancel)

    async def _on_accept(self, interaction: discord.Interaction):
        if interaction.user.id != self.opponent_id:
            await interaction.response.send_message("Apenas o jogador desafiado pode aceitar.", ephemeral=True)
            return

        await interaction.response.defer()

        duel = db.execute("SELECT * FROM duels WHERE id = ?", (self.duel_id,)).fetchone()
        if not duel or duel["status"] != "PENDENTE":
            await interaction.followup.send("Este desafio não está mais pendente.", ephemeral=True)
            return

        bal_a = get_or_create_user(self.challenger_id)["balance"]
        bal_b = get_or_create_user(self.opponent_id)["balance"]
        if bal_a < self.amount or bal_b < self.amount:
            db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))
            db.commit()
            await interaction.edit_original_response(
                content=f"❌ Desafio #{self.duel_id} cancelado: um dos jogadores não tem saldo suficiente.",
                view=None,
            )
            return

        update_balance(self.challenger_id, -self.amount)
        update_balance(self.opponent_id, -self.amount)
        db.execute("UPDATE duels SET status = 'ACEITO' WHERE id = ?", (self.duel_id,))
        db.commit()

        acumulado = self.amount * 2
        nova_view = DuelView(self.duel_id, self.challenger_id, self.opponent_id, self.amount, accepted=True)
        await interaction.edit_original_response(
            content=(
                f"⚔️ **Desafio #{self.duel_id} Aceito!**\n"
                f"<@{self.challenger_id}> vs <@{self.opponent_id}> — Acumulado total: **{acumulado} {CURRENCY_NAME}**\n"
                f"Quando terminar, defina o resultado abaixo:"
            ),
            view=nova_view,
        )

    async def _on_decline(self, interaction: discord.Interaction):
        if interaction.user.id not in (self.opponent_id, self.challenger_id) and not is_owner(interaction):
            await interaction.response.send_message("Você não participa deste desafio.", ephemeral=True)
            return

        await interaction.response.defer()
        db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))
        db.commit()
        await interaction.edit_original_response(
            content=f"🚫 Desafio #{self.duel_id} recusado/cancelado.",
            view=None,
        )

    async def _finish_duel(self, interaction: discord.Interaction, winner_id: int, loser_id: int):
        if interaction.user.id not in (self.challenger_id, self.opponent_id) and not is_owner(interaction):
            await interaction.response.send_message(
                "Apenas os participantes ou o dono do bot podem encerrar o desafio.", ephemeral=True
            )
            return

        await interaction.response.defer()
        duel = db.execute("SELECT * FROM duels WHERE id = ?", (self.duel_id,)).fetchone()
        if not duel or duel["status"] != "ACEITO":
            await interaction.followup.send("Este desafio já foi finalizado.", ephemeral=True)
            return

        premio = self.amount * 2
        update_balance(winner_id, premio)
        record_duel_win(winner_id, profit=self.amount)
        db.execute("UPDATE duels SET status = 'CONCLUIDO' WHERE id = ?", (self.duel_id,))
        db.commit()

        await interaction.edit_original_response(
            content=(
                f"🏆 **Desafio #{self.duel_id} Encerrado!**\n"
                f"<@{winner_id}> venceu <@{loser_id}> e levou **{premio} {CURRENCY_NAME}**!"
            ),
            view=None,
        )

    async def _on_cancel(self, interaction: discord.Interaction):
        if interaction.user.id not in (self.challenger_id, self.opponent_id) and not is_owner(interaction):
            await interaction.response.send_message(
                "Apenas os participantes ou o dono do bot podem cancelar.", ephemeral=True
            )
            return

        await interaction.response.defer()
        duel = db.execute("SELECT * FROM duels WHERE id = ?", (self.duel_id,)).fetchone()
        if not duel or duel["status"] != "ACEITO":
            await interaction.followup.send("Este desafio não pode ser reembolsado neste estado.", ephemeral=True)
            return

        update_balance(self.challenger_id, self.amount)
        update_balance(self.opponent_id, self.amount)
        db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))
        db.commit()

        await interaction.edit_original_response(
            content=f"↩️ Desafio #{self.duel_id} cancelado. **{self.amount} {CURRENCY_NAME}** devolvidos para cada jogador.",
            view=None,
        )


class MatchWinnerSelect(discord.ui.Select):
    """Seletor exclusivo do dono para definir o vencedor único da partida múltipla."""
    def __init__(self, match_id: int, participant_ids: list[int], guild: discord.Guild | None):
        self.match_id = match_id
        options: list[discord.SelectOption] = []
        for uid in participant_ids[:25]:
            nome = "Participante"
            if guild:
                m = guild.get_member(uid)
                if m:
                    nome = m.display_name[:80]
            options.append(discord.SelectOption(label=f"Vencedor: {nome}", value=str(uid)))

        super().__init__(
            placeholder="Dono: escolha quem venceu tudo...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"match_winner_sel:{match_id}",
        )

    async def callback(self, interaction: discord.Interaction):
        if not is_owner(interaction):
            await interaction.response.send_message("Apenas o dono do bot pode escolher o vencedor.", ephemeral=True)
            return

        await interaction.response.defer()
        partida = db.execute("SELECT * FROM matches WHERE id = ?", (self.match_id,)).fetchone()
        if not partida or partida["status"] in ("CONCLUIDA", "CANCELADA"):
            await interaction.followup.send("Esta partida já foi encerrada ou cancelada.", ephemeral=True)
            return

        winner_id = int(self.values[0])
        parts = db.execute(
            "SELECT user_id, paid FROM match_participants WHERE match_id = ?",
            (self.match_id,),
        ).fetchall()

        total_premio = sum(partida["entry_amount"] for p in parts if p["paid"])
        if total_premio <= 0:
            await interaction.followup.send("Ninguém confirmou a entrada ainda. Use Cancelar para encerrar.", ephemeral=True)
            return

        if not any(p["user_id"] == winner_id for p in parts):
            await interaction.followup.send("Participante inválido.", ephemeral=True)
            return

        update_balance(winner_id, total_premio)
        lucro_liquido = max(0, total_premio - partida["entry_amount"])
        record_duel_win(winner_id, profit=lucro_liquido)

        db.execute(
            "UPDATE matches SET status = 'CONCLUIDA', winner_id = ? WHERE id = ?",
            (winner_id, self.match_id),
        )
        db.commit()

        await interaction.edit_original_response(
            embed=build_match_embed(self.match_id),
            view=None,
        )
        await interaction.followup.send(
            f"🏆 **#{self.match_id} {partida['title']} Encerrada!**\n"
            f"<@{winner_id}> venceu e levou todo o acumulado de **{total_premio} {CURRENCY_NAME}**!"
        )


class MatchView(discord.ui.View):
    """Botões para participantes confirmarem entrada e dono resolver ou cancelar."""
    def __init__(self, match_id: int, participant_ids: list[int], guild: discord.Guild | None):
        super().__init__(timeout=None)
        self.match_id = match_id

        btn_pay = discord.ui.Button(
            label="Confirmar Entrada",
            style=discord.ButtonStyle.success,
            custom_id=f"match_pay:{match_id}",
        )
        btn_cancel = discord.ui.Button(
            label="Cancelar e Reembolsar",
            style=discord.ButtonStyle.secondary,
            custom_id=f"match_cancel:{match_id}",
        )
        btn_pay.callback = self._on_pay
        btn_cancel.callback = self._on_cancel
        self.add_item(btn_pay)
        self.add_item(btn_cancel)

        if participant_ids:
            self.add_item(MatchWinnerSelect(match_id, participant_ids, guild))

    async def _on_pay(self, interaction: discord.Interaction):
        partida = db.execute("SELECT * FROM matches WHERE id = ?", (self.match_id,)).fetchone()
        if not partida or partida["status"] in ("CONCLUIDA", "CANCELADA"):
            await interaction.response.send_message("Esta partida já foi finalizada.", ephemeral=True)
            return

        part = db.execute(
            "SELECT * FROM match_participants WHERE match_id = ? AND user_id = ?",
            (self.match_id, interaction.user.id),
        ).fetchone()
        if not part:
            await interaction.response.send_message("Você não está na lista de participantes desta partida.", ephemeral=True)
            return

        if part["paid"]:
            await interaction.response.send_message("Você já confirmou a entrada desta partida.", ephemeral=True)
            return

        await interaction.response.defer()
        user = get_or_create_user(interaction.user.id)
        valor = partida["entry_amount"]
        if user["balance"] < valor:
            await interaction.followup.send(
                f"Saldo insuficiente para entrar ({user['balance']} {CURRENCY_NAME}).",
                ephemeral=True,
            )
            return

        update_balance(interaction.user.id, -valor)
        db.execute(
            "UPDATE match_participants SET paid = 1 WHERE match_id = ? AND user_id = ?",
            (self.match_id, interaction.user.id),
        )

        restantes = db.execute(
            "SELECT COUNT(*) AS qtd FROM match_participants WHERE match_id = ? AND paid = 0",
            (self.match_id,),
        ).fetchone()["qtd"]

        novo_status = "EM_ANDAMENTO" if restantes == 0 else "AGUARDANDO"
        db.execute("UPDATE matches SET status = ? WHERE id = ?", (novo_status, self.match_id))
        db.commit()

        parts_ids = [
            r["user_id"]
            for r in db.execute(
                "SELECT user_id FROM match_participants WHERE match_id = ? ORDER BY rowid ASC",
                (self.match_id,),
            ).fetchall()
        ]
        nova_view = MatchView(self.match_id, parts_ids, interaction.guild)
        await interaction.edit_original_response(embed=build_match_embed(self.match_id), view=nova_view)

    async def _on_cancel(self, interaction: discord.Interaction):
        if not is_owner(interaction):
            await interaction.response.send_message("Apenas o dono do bot pode cancelar a partida.", ephemeral=True)
            return

        await interaction.response.defer()
        partida = db.execute("SELECT * FROM matches WHERE id = ?", (self.match_id,)).fetchone()
        if not partida or partida["status"] in ("CONCLUIDA", "CANCELADA"):
            await interaction.followup.send("Esta partida já foi encerrada.", ephemeral=True)
            return

        parts = db.execute(
            "SELECT user_id, paid FROM match_participants WHERE match_id = ?",
            (self.match_id,),
        ).fetchall()
        for p in parts:
            if p["paid"]:
                update_balance(p["user_id"], partida["entry_amount"])

        db.execute("UPDATE matches SET status = 'CANCELADA' WHERE id = ?", (self.match_id,))
        db.commit()

        await interaction.edit_original_response(
            content=f"🚫 **#{self.match_id} {partida['title']} cancelada.** Entradas pagas foram reembolsadas.",
            embed=None,
            view=None,
        )


# ==========================================
# INICIALIZAÇÃO DO BOT DISCORD
# ==========================================

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


@tasks.loop(seconds=15)
async def auto_lock_predictions():
    """Verifica periodicamente se alguma previsão aberta atingiu o tempo de travamento."""
    agora = time.time()
    vencidas = db.execute(
        "SELECT id FROM predictions WHERE status = 'ABERTA' AND lock_at IS NOT NULL AND lock_at <= ?",
        (agora,),
    ).fetchall()
    for row in vencidas:
        await lock_prediction_by_id(row["id"], announce_channel=True)


@auto_lock_predictions.before_loop
async def before_auto_lock():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    abertas = db.execute("SELECT id FROM predictions WHERE status = 'ABERTA'").fetchall()
    for r in abertas:
        bot.add_view(PredictionBetView(r["id"], disabled=False))

    duelos_pendentes = db.execute("SELECT * FROM duels WHERE status = 'PENDENTE'").fetchall()
    for d in duelos_pendentes:
        bot.add_view(DuelView(d["id"], d["challenger_id"], d["opponent_id"], d["amount"], accepted=False))

    duelos_aceitos = db.execute("SELECT * FROM duels WHERE status = 'ACEITO'").fetchall()
    for d in duelos_aceitos:
        bot.add_view(DuelView(d["id"], d["challenger_id"], d["opponent_id"], d["amount"], accepted=True))

    partidas_ativas = db.execute(
        "SELECT id, guild_id FROM matches WHERE status IN ('AGUARDANDO', 'EM_ANDAMENTO')"
    ).fetchall()
    for pt in partidas_ativas:
        p_ids = [
            r["user_id"]
            for r in db.execute(
                "SELECT user_id FROM match_participants WHERE match_id = ? ORDER BY rowid ASC",
                (pt["id"],),
            ).fetchall()
        ]
        bot.add_view(MatchView(pt["id"], p_ids, bot.get_guild(pt["guild_id"])))

    await bot.tree.sync()
    if not auto_lock_predictions.is_running():
        auto_lock_predictions.start()
    print(f"Conectado como {bot.user} (ID dono no banco: {DB_OWNER_ID})", flush=True)


# ==========================================
# COMANDOS DE ECONOMIA, RANKING E PERFIL
# ==========================================

@bot.tree.command(name="perfil", description="Mostra o saldo e as estatísticas suas ou de outro membro")
@app_commands.describe(membro="Membro que você deseja consultar (opcional)")
async def perfil(interaction: discord.Interaction, membro: discord.Member | None = None):
    await interaction.response.defer()
    target = membro or interaction.user
    user = get_or_create_user(target.id)

    total_preds = user["pred_wins"] + user["pred_losses"]
    aproveitamento = f"{(user['pred_wins'] / total_preds * 100):.1f}%" if total_preds > 0 else "0.0%"

    embed = discord.Embed(
        title=f"👤 Perfil — {target.display_name}",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Saldo", value=f"**{user['balance']} {CURRENCY_NAME}**", inline=True)
    embed.add_field(name="Maior lucro", value=f"**+{user['max_profit']} {CURRENCY_NAME}**", inline=True)
    embed.add_field(
        name="Previsões",
        value=f"**{user['pred_wins']}V / {user['pred_losses']}P** ({aproveitamento})",
        inline=False,
    )
    embed.add_field(
        name="1v1 / Partidas",
        value=f"**{user['duel_wins']}V**",
        inline=False,
    )
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="ranking", description="Mostra todos os membros, saldos e estatísticas em ordem")
async def ranking(interaction: discord.Interaction):
    await interaction.response.defer()
    rows = db.execute("SELECT * FROM users ORDER BY balance DESC").fetchall()
    if not rows:
        await interaction.followup.send("Nenhum usuário registrado ainda.")
        return

    lines = []
    for idx, row in enumerate(rows, start=1):
        lines.append(
            f"**#{idx}** <@{row['user_id']}> — **{row['balance']} {CURRENCY_NAME}**\n"
            f"└ Previsões: `{row['pred_wins']}V / {row['pred_losses']}P` • "
            f"1v1/Partidas: `{row['duel_wins']}V` • Maior lucro: `+{row['max_profit']}`"
        )

    descricao = "\n".join(lines)
    if len(descricao) > 4000:
        descricao = descricao[:3990] + "\n..."

    embed = discord.Embed(
        title=f"🏆 Ranking e Estatísticas — {CURRENCY_NAME}",
        description=descricao,
        color=discord.Color.gold(),
    )
    embed.set_footer(text=f"Total de participantes: {len(rows)}")
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="transferir", description="Transfere moedas para outro membro")
@app_commands.describe(membro="Quem vai receber as moedas", valor="Quantidade a transferir")
async def transferir(interaction: discord.Interaction, membro: discord.Member, valor: int):
    await interaction.response.defer()
    if membro.bot or membro.id == interaction.user.id:
        await interaction.followup.send("Escolha outro membro válido.", ephemeral=True)
        return
    if valor <= 0:
        await interaction.followup.send("O valor deve ser maior que zero.", ephemeral=True)
        return

    remetente = get_or_create_user(interaction.user.id)
    if remetente["balance"] < valor:
        await interaction.followup.send(
            f"Saldo insuficiente. Você tem **{remetente['balance']} {CURRENCY_NAME}**.",
            ephemeral=True,
        )
        return

    update_balance(interaction.user.id, -valor)
    novo_dest = update_balance(membro.id, valor)
    await interaction.followup.send(
        f"💸 {interaction.user.mention} transferiu **{valor} {CURRENCY_NAME}** para {membro.mention} "
        f"(saldo atual do destinatário: **{novo_dest}**)."
    )


@bot.tree.command(name="resgatar", description="Resgate de emergência caso seu saldo esteja zerado")
async def resgatar(interaction: discord.Interaction):
    await interaction.response.defer()
    user = get_or_create_user(interaction.user.id)
    if user["balance"] > 0:
        await interaction.followup.send(
            f"O resgate de emergência só está disponível quando seu saldo é **0 {CURRENCY_NAME}**.",
            ephemeral=True,
        )
        return

    agora = time.time()
    restante = RESCUE_COOLDOWN_SECONDS - (agora - user["last_rescue"])
    if restante > 0:
        horas = int(restante // 3600)
        minutos = int((restante % 3600) // 60)
        await interaction.followup.send(
            f"Você já usou o resgate recentemente. Tente novamente em **{horas}h {minutos}m**.",
            ephemeral=True,
        )
        return

    novo_saldo = update_balance(interaction.user.id, RESCUE_AMOUNT)
    db.execute("UPDATE users SET last_rescue = ? WHERE user_id = ?", (agora, interaction.user.id))
    db.commit()

    await interaction.followup.send(
        f"🛟 Resgate de emergência ativado! Você recebeu **+{RESCUE_AMOUNT} {CURRENCY_NAME}** "
        f"(saldo atual: **{novo_saldo}**)."
    )


@bot.tree.command(name="ajustar_saldo", description="[Dono] Adiciona ou remove moedas de um membro")
@app_commands.describe(
    membro="Membro que terá o saldo alterado",
    quantidade="Valor positivo para dar moedas ou negativo para tirar",
)
async def ajustar_saldo(interaction: discord.Interaction, membro: discord.Member, quantidade: int):
    if not is_owner(interaction):
        await interaction.response.send_message("Apenas o dono do bot pode usar este comando.", ephemeral=True)
        return

    await interaction.response.defer()
    if quantidade == 0:
        await interaction.followup.send("Informe uma quantidade diferente de zero.", ephemeral=True)
        return

    novo_saldo = update_balance(membro.id, quantidade)
    acao = "adicionadas a" if quantidade > 0 else "removidas de"
    await interaction.followup.send(
        f"**{abs(quantidade)} {CURRENCY_NAME}** foram {acao} {membro.mention}. Saldo atual: **{novo_saldo} {CURRENCY_NAME}**."
    )


@bot.tree.command(name="adicionar_vitoria", description="[Dono] Adiciona ou ajusta vitórias de um membro")
@app_commands.describe(
    membro="Membro que receberá ou terá vitórias ajustadas",
    tipo="Categoria de vitória (Previsões ou 1v1/Partidas)",
    quantidade="Quantidade de vitórias a adicionar (padrão: 1; pode ser negativo para remover)",
    lucro="Maior lucro opcional para registrar no histórico",
)
@app_commands.choices(
    tipo=[
        app_commands.Choice(name="Previsões", value="pred"),
        app_commands.Choice(name="1v1 / Partidas", value="duel"),
    ]
)
async def adicionar_vitoria(
    interaction: discord.Interaction,
    membro: discord.Member,
    tipo: app_commands.Choice[str],
    quantidade: int = 1,
    lucro: int = 0,
):
    if not is_owner(interaction):
        await interaction.response.send_message("Apenas o dono do bot pode usar este comando.", ephemeral=True)
        return

    await interaction.response.defer()
    if quantidade == 0 and lucro == 0:
        await interaction.followup.send("Informe uma quantidade diferente de zero.", ephemeral=True)
        return

    atualizado = adjust_manual_wins(membro.id, tipo.value, quantidade, lucro_extra=lucro)
    await interaction.followup.send(
        f"🏅 Vitórias atualizadas para {membro.mention} (**{tipo.name}**): "
        f"Previsões `{atualizado['pred_wins']}V` • 1v1/Partidas `{atualizado['duel_wins']}V` • Maior lucro `+{atualizado['max_profit']}`."
    )


# ==========================================
# COMANDOS DE PREVISÃO / APOSTAS (MÚLTIPLAS OPÇÕES)
# ==========================================

@bot.tree.command(name="criar_previsao", description="Cria uma previsão com 2 a 10 opções e botões")
@app_commands.describe(
    titulo="O que está em jogo? (ex: Quem vence a rodada?)",
    opcao_1="Primeira opção",
    opcao_2="Segunda opção",
    opcoes_extras="Opções adicionais separadas por vírgula ou | (ex: Empate, Time C, Time D)",
    duracao_minutos="Minutos até travar automaticamente (0 ou vazio para manual)",
)
async def criar_previsao(
    interaction: discord.Interaction,
    titulo: str,
    opcao_1: str,
    opcao_2: str,
    opcoes_extras: str | None = None,
    duracao_minutos: int | None = None,
):
    if not interaction.guild_id:
        await interaction.response.send_message("Este comando só pode ser usado dentro de um servidor.", ephemeral=True)
        return

    opts = parse_options_list(opcao_1, opcao_2, opcoes_extras)
    if len(opts) < 2:
        await interaction.response.send_message("Informe pelo menos 2 opções válidas.", ephemeral=True)
        return

    await interaction.response.defer()
    lock_at = time.time() + (duracao_minutos * 60) if duracao_minutos and duracao_minutos > 0 else None

    cur = db.execute(
        """
        INSERT INTO predictions (guild_id, channel_id, title, status, created_by, lock_at)
        VALUES (?, ?, ?, 'ABERTA', ?, ?)
        """,
        (interaction.guild_id, interaction.channel_id or 0, titulo.strip(), interaction.user.id, lock_at),
    )
    pred_id = cur.lastrowid

    for idx, label in enumerate(opts, start=1):
        db.execute(
            "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, ?, ?)",
            (pred_id, idx, label),
        )
    db.commit()

    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    view = PredictionBetView(pred_id, disabled=False)
    msg = await interaction.followup.send(embed=build_prediction_embed(pred), view=view)
    db.execute("UPDATE predictions SET message_id = ? WHERE id = ?", (msg.id, pred_id))
    db.commit()


@bot.tree.command(name="editar_previsao", description="[Dono/Criador] Edita título, opções ou tempo de uma previsão ativa")
@app_commands.describe(
    id_previsao="ID da previsão que deseja editar",
    titulo="Novo título (opcional)",
    opcoes="Substitui todas as opções (ex: Opção 1, Opção 2, Opção 3 — só antes de haver apostas)",
    duracao_minutos="Novos minutos a partir de agora para travar (0 = remove tempo/manual)",
)
async def editar_previsao(
    interaction: discord.Interaction,
    id_previsao: int,
    titulo: str | None = None,
    opcoes: str | None = None,
    duracao_minutos: int | None = None,
):
    await interaction.response.defer()
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (id_previsao,)).fetchone()
    if not pred or pred["guild_id"] != interaction.guild_id:
        await interaction.followup.send("Previsão não encontrada.", ephemeral=True)
        return

    if not is_owner(interaction) and interaction.user.id != pred["created_by"]:
        await interaction.followup.send("Apenas o dono do bot ou o criador pode editar esta previsão.", ephemeral=True)
        return

    if pred["status"] in ("ENCERRADA", "CANCELADA"):
        await interaction.followup.send("Não é possível editar uma previsão já encerrada ou cancelada.", ephemeral=True)
        return

    novo_titulo = titulo.strip() if titulo and titulo.strip() else pred["title"]

    if opcoes and opcoes.strip():
        tem_aposta = db.execute("SELECT 1 FROM bets WHERE prediction_id = ? LIMIT 1", (id_previsao,)).fetchone()
        if tem_aposta:
            await interaction.followup.send("Não é possível alterar as opções após já existirem apostas registradas.", ephemeral=True)
            return
        novas_opts = [o.strip() for o in re.split(r"[,|]+", opcoes) if o.strip()][:MAX_OPTIONS]
        if len(novas_opts) < 2:
            await interaction.followup.send("Informe pelo menos 2 opções separadas por vírgula ou |.", ephemeral=True)
            return
        db.execute("DELETE FROM prediction_options WHERE prediction_id = ?", (id_previsao,))
        for idx, label in enumerate(novas_opts, start=1):
            db.execute(
                "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, ?, ?)",
                (id_previsao, idx, label),
            )

    novo_lock_at = pred["lock_at"]
    novo_status = pred["status"]
    if duracao_minutos is not None:
        if duracao_minutos <= 0:
            novo_lock_at = None
        else:
            novo_lock_at = time.time() + (duracao_minutos * 60)
            if novo_status == "TRAVADA":
                novo_status = "ABERTA"

    db.execute(
        "UPDATE predictions SET title = ?, lock_at = ?, status = ? WHERE id = ?",
        (novo_titulo, novo_lock_at, novo_status, id_previsao),
    )
    db.commit()

    view = PredictionBetView(id_previsao, disabled=(novo_status != "ABERTA"))
    await refresh_prediction_message(id_previsao, view=view)

    opts_resumo = " | ".join(f"{idx}. {lbl}" for idx, lbl in get_prediction_options(id_previsao))
    await interaction.followup.send(
        f"✏️ **#{id_previsao} {novo_titulo} atualizada!**\n"
        f"Opções: {opts_resumo} • Status: `{novo_status}`"
    )


@bot.tree.command(name="previsoes_abertas", description="Lista as previsões abertas e travadas no servidor")
async def previsoes_abertas(interaction: discord.Interaction):
    await interaction.response.defer()
    rows = db.execute(
        "SELECT * FROM predictions WHERE guild_id = ? AND status IN ('ABERTA', 'TRAVADA') ORDER BY id DESC",
        (interaction.guild_id,),
    ).fetchall()

    if not rows:
        await interaction.followup.send("Não há previsões abertas ou travadas no momento.", ephemeral=True)
        return

    linhas = []
    for p in rows:
        totals = get_option_totals(p["id"])
        opts = get_prediction_options(p["id"])
        resumo_opts = " vs ".join(f"`{idx}. {lbl}` ({totals.get(idx, 0)})" for idx, lbl in opts)
        linhas.append(f"**#{p['id']} {p['title']}:** (`{p['status']}`) • {resumo_opts}")

    embed = discord.Embed(
        title="📋 Previsões Ativas",
        description="\n".join(linhas[:15]),
        color=discord.Color.blue(),
    )
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="apostar", description="Faz uma aposta em uma opção de uma previsão aberta")
@app_commands.describe(
    id_previsao="O número de ID da previsão",
    opcao="Número da opção (ex: 1, 2, 3...)",
    valor="Quantidade de moedas para apostar",
)
async def apostar(
    interaction: discord.Interaction,
    id_previsao: int,
    opcao: int,
    valor: int,
):
    await interaction.response.defer()

    ok, msg, _, chosen_label = place_bet_logic(
        id_previsao, interaction.guild_id, interaction.user.id, opcao, valor
    )
    if not ok:
        await interaction.followup.send(msg, ephemeral=True)
        return

    await refresh_prediction_message(id_previsao, view=PredictionBetView(id_previsao))
    await interaction.followup.send(
        f"✅ {interaction.user.mention} apostou **{valor} {CURRENCY_NAME}** em **{opcao}. {chosen_label}** (#{id_previsao})!"
    )


@bot.tree.command(name="travar_previsao", description="Trava novas apostas antes da partida/evento começar")
@app_commands.describe(id_previsao="O número de ID da previsão")
async def travar_previsao(interaction: discord.Interaction, id_previsao: int):
    await interaction.response.defer()
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (id_previsao,)).fetchone()
    if not pred or pred["guild_id"] != interaction.guild_id:
        await interaction.followup.send("Previsão não encontrada.", ephemeral=True)
        return

    if not is_owner(interaction) and interaction.user.id != pred["created_by"]:
        await interaction.followup.send("Apenas o dono do bot ou o criador da previsão pode travá-la.", ephemeral=True)
        return

    if pred["status"] != "ABERTA":
        await interaction.followup.send("Esta previsão não está aberta no momento.", ephemeral=True)
        return

    msg = await lock_prediction_by_id(id_previsao, announce_channel=False)
    await interaction.followup.send(msg or "Não foi possível travar.")


@bot.tree.command(name="encerrar_previsao", description="Encerra a previsão e distribui o acumulado proporcionalmente")
@app_commands.describe(
    id_previsao="O número de ID da previsão",
    vencedor="Número da opção vencedora (ex: 1, 2, 3...) ou 0 para cancelar e reembolsar",
)
async def encerrar_previsao(
    interaction: discord.Interaction,
    id_previsao: int,
    vencedor: int,
):
    await interaction.response.defer()
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (id_previsao,)).fetchone()
    if not pred or pred["guild_id"] != interaction.guild_id:
        await interaction.followup.send("Previsão não encontrada.", ephemeral=True)
        return

    if not is_owner(interaction) and interaction.user.id != pred["created_by"]:
        await interaction.followup.send("Apenas o dono do bot ou o criador da previsão pode encerrá-la.", ephemeral=True)
        return

    if pred["status"] in ("ENCERRADA", "CANCELADA"):
        await interaction.followup.send("Esta previsão já foi finalizada.", ephemeral=True)
        return

    all_bets = db.execute("SELECT * FROM bets WHERE prediction_id = ?", (id_previsao,)).fetchall()
    await refresh_prediction_message(id_previsao, view=None)

    if vencedor == 0:
        for b in all_bets:
            update_balance(b["user_id"], b["amount"])
        db.execute("UPDATE predictions SET status = 'CANCELADA' WHERE id = ?", (id_previsao,))
        db.commit()
        await interaction.followup.send(
            f"🚫 **#{id_previsao} {pred['title']} foi cancelada.** Todas as apostas foram reembolsadas."
        )
        return

    opts_dict = dict(get_prediction_options(id_previsao))
    if vencedor not in opts_dict:
        await interaction.followup.send(f"Opção vencedora **{vencedor}** não existe nesta previsão.", ephemeral=True)
        return

    totals = get_option_totals(id_previsao)
    grand_total = sum(totals.values())
    winning_pool = totals.get(vencedor, 0)
    other_pool = grand_total - winning_pool
    winning_label = opts_dict[vencedor]

    if winning_pool == 0:
        for b in all_bets:
            update_balance(b["user_id"], b["amount"])
        db.execute("UPDATE predictions SET status = 'CANCELADA' WHERE id = ?", (id_previsao,))
        db.commit()
        await interaction.followup.send(
            f"🚫 **#{id_previsao} cancelada:** ninguém apostou na opção **{vencedor}. {winning_label}**; apostas reembolsadas."
        )
        return

    sem_adversario = other_pool == 0
    winning_choice_str = str(vencedor)
    payout_lines = []
    for b in all_bets:
        if str(b["choice"]) == winning_choice_str:
            if sem_adversario:
                payout = b["amount"]
                lucro = 0
            else:
                share = b["amount"] / winning_pool
                payout = int(round(share * grand_total))
                lucro = payout - b["amount"]
            update_balance(b["user_id"], payout)
            record_pred_result(b["user_id"], won=True, profit=lucro)
            payout_lines.append(
                f"<@{b['user_id']}> apostou **{b['amount']}** → recebeu **{payout} {CURRENCY_NAME}** (`+{lucro}`) • **+1V**"
            )
        else:
            record_pred_result(b["user_id"], won=False, profit=0)

    db.execute(
        "UPDATE predictions SET status = 'ENCERRADA', winner = ? WHERE id = ?",
        (winning_choice_str, id_previsao),
    )
    db.commit()

    multiplier = (grand_total / winning_pool) if not sem_adversario else 1.0
    nota_lado_vazio = "\n*(Sem apostas nas outras opções: apostas devolvidas e +1 vitória contabilizada)*" if sem_adversario else ""
    embed = discord.Embed(
        title=f"🏆 #{id_previsao} {pred['title']}: Encerrada!",
        description=(
            f"Resultado Vencedor: **{vencedor}. {winning_label}** (`{multiplier:.2f}x`)\n"
            f"Acumulado Total Distribuído: **{grand_total} {CURRENCY_NAME}**{nota_lado_vazio}"
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="Pagamento dos Vencedores",
        value="\n".join(payout_lines[:20]) or "Sem vencedores",
        inline=False,
    )

    await interaction.followup.send(embed=embed)


# ==========================================
# COMANDOS DE DESAFIO 1V1 E PARTIDA MÚLTIPLA
# ==========================================

@bot.tree.command(name="desafiar", description="Desafia outro membro para um duelo 1v1 valendo moedas")
@app_commands.describe(oponente="Membro que você quer desafiar", valor="Quantidade de moedas de cada lado")
async def desafiar(interaction: discord.Interaction, oponente: discord.Member, valor: int):
    if not interaction.guild_id:
        await interaction.response.send_message("Este comando só pode ser usado dentro de um servidor.", ephemeral=True)
        return

    await interaction.response.defer()
    if oponente.bot or oponente.id == interaction.user.id:
        await interaction.followup.send("Escolha outro membro válido.", ephemeral=True)
        return
    if valor <= 0:
        await interaction.followup.send("O valor do desafio deve ser maior que zero.", ephemeral=True)
        return

    bal_a = get_or_create_user(interaction.user.id)["balance"]
    bal_b = get_or_create_user(oponente.id)["balance"]
    if bal_a < valor:
        await interaction.followup.send(f"Você não tem saldo suficiente ({bal_a} {CURRENCY_NAME}).", ephemeral=True)
        return
    if bal_b < valor:
        await interaction.followup.send(f"{oponente.display_name} não tem saldo suficiente para esse valor.", ephemeral=True)
        return

    cur = db.execute(
        "INSERT INTO duels (guild_id, challenger_id, opponent_id, amount, status) VALUES (?, ?, ?, ?, 'PENDENTE')",
        (interaction.guild_id, interaction.user.id, oponente.id, valor),
    )
    db.commit()
    duel_id = cur.lastrowid

    view = DuelView(duel_id, interaction.user.id, oponente.id, valor, accepted=False)
    await interaction.followup.send(
        f"⚔️ {oponente.mention}, você foi desafiado por {interaction.user.mention} no **Desafio #{duel_id}** valendo **{valor} {CURRENCY_NAME}** cada!",
        view=view,
    )


@bot.tree.command(name="partida", description="[Dono] Cria uma disputa manual para 2 ou mais pessoas onde 1 leva tudo")
@app_commands.describe(
    participantes="Mencione ou informe os participantes (ex: @Fulano @Ciclano @Beltrano)",
    valor="Quantidade de moedas de entrada por participante",
    titulo="Nome da disputa (opcional, ex: Todos contra todos)",
)
async def partida(
    interaction: discord.Interaction,
    participantes: str,
    valor: int,
    titulo: str | None = None,
):
    if not interaction.guild_id:
        await interaction.response.send_message("Use este comando dentro de um servidor.", ephemeral=True)
        return

    if not is_owner(interaction):
        await interaction.response.send_message("Apenas o dono do bot pode criar partidas manuais.", ephemeral=True)
        return

    if valor <= 0:
        await interaction.response.send_message("O valor da entrada deve ser maior que zero.", ephemeral=True)
        return

    user_ids = parse_user_ids(participantes, interaction.guild)
    if len(user_ids) < 2:
        await interaction.response.send_message(
            "Informe pelo menos **2 participantes** (ex.: `@Fulano @Ciclano`).",
            ephemeral=True,
        )
        return

    await interaction.response.defer()
    nome_partida = (titulo or "Disputa Livre").strip()

    cur = db.execute(
        """
        INSERT INTO matches (guild_id, title, entry_amount, status, created_by)
        VALUES (?, ?, ?, 'AGUARDANDO', ?)
        """,
        (interaction.guild_id, nome_partida, valor, interaction.user.id),
    )
    match_id = cur.lastrowid

    for uid in user_ids:
        get_or_create_user(uid)
        db.execute(
            "INSERT INTO match_participants (match_id, user_id, paid) VALUES (?, ?, 0)",
            (match_id, uid),
        )
    db.commit()

    mencoes = " ".join(f"<@{uid}>" for uid in user_ids)
    view = MatchView(match_id, user_ids, interaction.guild)
    await interaction.followup.send(
        content=f"📣 {mencoes} — cliquem em **Confirmar Entrada** para entrar na partida!",
        embed=build_match_embed(match_id),
        view=view,
    )


@bot.tree.command(name="editar_partida", description="[Dono] Edita título ou valor de entrada de uma partida (/partida)")
@app_commands.describe(
    id_partida="ID da partida que deseja editar",
    titulo="Novo título da partida (opcional)",
    valor="Novo valor de entrada por participante (opcional)",
)
async def editar_partida(
    interaction: discord.Interaction,
    id_partida: int,
    titulo: str | None = None,
    valor: int | None = None,
):
    if not is_owner(interaction):
        await interaction.response.send_message("Apenas o dono do bot pode editar partidas.", ephemeral=True)
        return

    await interaction.response.defer()
    partida_row = db.execute("SELECT * FROM matches WHERE id = ?", (id_partida,)).fetchone()
    if not partida_row or partida_row["guild_id"] != interaction.guild_id:
        await interaction.followup.send("Partida não encontrada.", ephemeral=True)
        return

    if partida_row["status"] in ("CONCLUIDA", "CANCELADA"):
        await interaction.followup.send("Não é possível editar uma partida já finalizada.", ephemeral=True)
        return

    novo_titulo = titulo.strip() if titulo and titulo.strip() else partida_row["title"]
    valor_antigo = partida_row["entry_amount"]
    novo_valor = valor if valor is not None else valor_antigo

    if novo_valor <= 0:
        await interaction.followup.send("O valor da entrada deve ser maior que zero.", ephemeral=True)
        return

    parts = db.execute(
        "SELECT user_id, paid FROM match_participants WHERE match_id = ? ORDER BY rowid ASC",
        (id_partida,),
    ).fetchall()

    if novo_valor != valor_antigo:
        diferenca = novo_valor - valor_antigo
        for p in parts:
            if p["paid"]:
                if diferenca > 0:
                    user = get_or_create_user(p["user_id"])
                    if user["balance"] < diferenca:
                        update_balance(p["user_id"], valor_antigo)
                        db.execute(
                            "UPDATE match_participants SET paid = 0 WHERE match_id = ? AND user_id = ?",
                            (id_partida, p["user_id"]),
                        )
                    else:
                        update_balance(p["user_id"], -diferenca)
                else:
                    update_balance(p["user_id"], abs(diferenca))

    restantes = db.execute(
        "SELECT COUNT(*) AS qtd FROM match_participants WHERE match_id = ? AND paid = 0",
        (id_partida,),
    ).fetchone()["qtd"]
    novo_status = "EM_ANDAMENTO" if restantes == 0 else "AGUARDANDO"

    db.execute(
        "UPDATE matches SET title = ?, entry_amount = ?, status = ? WHERE id = ?",
        (novo_titulo, novo_valor, novo_status, id_partida),
    )
    db.commit()

    p_ids = [p["user_id"] for p in parts]
    view = MatchView(id_partida, p_ids, interaction.guild)
    await interaction.followup.send(
        content=f"✏️ **#{id_partida} {novo_titulo} atualizada!**",
        embed=build_match_embed(id_partida),
        view=view,
    )


if __name__ == "__main__":
    bot.run(TOKEN)
