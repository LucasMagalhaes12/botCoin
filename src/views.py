import sqlite3
import time
import discord
from config import CURRENCY_NAME, MAX_OPTIONS
from database import db, transaction
from economy import (
    get_option_totals,
    get_or_create_user,
    get_prediction_options,
    is_owner,
    place_bet_logic,
    record_duel_result_in_tx,
    update_balance_in_tx,
)


def build_prediction_embed(pred: sqlite3.Row) -> discord.Embed:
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


async def refresh_prediction_message(
    bot: discord.Client, pred_id: int, view: discord.ui.View | None = None
) -> None:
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


async def lock_prediction_by_id(bot: discord.Client, pred_id: int, announce_channel: bool = True) -> str | None:
    pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    if not pred or pred["status"] != "ABERTA":
        return None

    with transaction():
        db.execute("UPDATE predictions SET status = 'TRAVADA' WHERE id = ?", (pred_id,))

    pred_lock = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
    await refresh_prediction_message(bot, pred_id, view=PredictionBetView(pred_id, disabled=True))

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


def build_match_embed(match_id: int) -> discord.Embed:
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


class BetAmountModal(discord.ui.Modal):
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
        ok, msg, chosen_label = place_bet_logic(
            self.pred_id, interaction.guild_id, interaction.user.id, self.choice_idx, amount
        )
        if not ok:
            await interaction.followup.send(msg, ephemeral=True)
            return

        await refresh_prediction_message(interaction.client, self.pred_id, view=PredictionBetView(self.pred_id))
        await interaction.followup.send(
            f"✅ {interaction.user.mention} apostou **{amount} {CURRENCY_NAME}** em **{self.choice_idx}. {chosen_label}** (#{self.pred_id})!"
        )


class PredictionBetView(discord.ui.View):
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
            btn = discord.ui.Button(
                label=f"{idx}. {label}"[:80],
                style=estilos[pos % len(estilos)],
                custom_id=f"pred_bet_opt:{pred_id}:{idx}",
                disabled=disabled,
                row=pos // 5,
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
            with transaction():
                db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))
            await interaction.edit_original_response(
                content=f"❌ Desafio #{self.duel_id} cancelado: um dos jogadores não tem saldo suficiente.",
                view=None,
            )
            return

        with transaction():
            update_balance_in_tx(self.challenger_id, -self.amount)
            update_balance_in_tx(self.opponent_id, -self.amount)
            db.execute("UPDATE duels SET status = 'ACEITO' WHERE id = ?", (self.duel_id,))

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
        with transaction():
            db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))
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
        with transaction():
            update_balance_in_tx(winner_id, premio)
            record_duel_result_in_tx(winner_id, won=True, profit=self.amount)
            record_duel_result_in_tx(loser_id, won=False, profit=0)
            db.execute("UPDATE duels SET status = 'CONCLUIDO' WHERE id = ?", (self.duel_id,))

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

        with transaction():
            update_balance_in_tx(self.challenger_id, self.amount)
            update_balance_in_tx(self.opponent_id, self.amount)
            db.execute("UPDATE duels SET status = 'CANCELADO' WHERE id = ?", (self.duel_id,))

        await interaction.edit_original_response(
            content=f"↩️ Desafio #{self.duel_id} cancelado. **{self.amount} {CURRENCY_NAME}** devolvidos para cada jogador.",
            view=None,
        )


class MatchWinnerSelect(discord.ui.Select):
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

        lucro_liquido = max(0, total_premio - partida["entry_amount"])
        with transaction():
            update_balance_in_tx(winner_id, total_premio)
            record_duel_result_in_tx(winner_id, won=True, profit=lucro_liquido)
            for p in parts:
                if p["paid"] and p["user_id"] != winner_id:
                    record_duel_result_in_tx(p["user_id"], won=False, profit=0)
            db.execute(
                "UPDATE matches SET status = 'CONCLUIDA', winner_id = ? WHERE id = ?",
                (winner_id, self.match_id),
            )

        await interaction.edit_original_response(embed=build_match_embed(self.match_id), view=None)
        await interaction.followup.send(
            f"🏆 **#{self.match_id} {partida['title']} Encerrada!**\n"
            f"<@{winner_id}> venceu e levou todo o acumulado de **{total_premio} {CURRENCY_NAME}**!"
        )


class MatchView(discord.ui.View):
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

        with transaction():
            update_balance_in_tx(interaction.user.id, -valor)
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
        with transaction():
            for p in parts:
                if p["paid"]:
                    update_balance_in_tx(p["user_id"], partida["entry_amount"])
            db.execute("UPDATE matches SET status = 'CANCELADA' WHERE id = ?", (self.match_id,))

        await interaction.edit_original_response(
            content=f"🚫 **#{self.match_id} {partida['title']} cancelada.** Entradas pagas foram reembolsadas.",
            embed=None,
            view=None,
        )
