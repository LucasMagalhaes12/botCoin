import logging
import re
import time
import discord
from discord import app_commands
from discord.ext import commands
from config import CURRENCY_NAME, MAX_OPTIONS
from database import db, transaction
from economy import (
    add_house_balance_in_tx,
    consume_house_balance_in_tx,
    get_house_balance,
    get_option_totals,
    get_prediction_options,
    is_owner,
    parse_options_list,
    place_bet_logic,
    record_pred_result_in_tx,
    update_balance_in_tx,
)
from views import (
    PredictionBetView,
    build_prediction_embed,
    lock_prediction_by_id,
    refresh_prediction_message,
)

log = logging.getLogger("bot_coin.previsoes")


class PrevisoesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="banca_casa", description="Mostra o saldo acumulado na banca da casa para próximas apostas")
    async def banca_casa(self, interaction: discord.Interaction):
        await interaction.response.defer()
        banca = get_house_balance()
        await interaction.followup.send(
            f"🏦 **Banca da Casa:** **{banca} {CURRENCY_NAME}** disponíveis para uso em próximas previsões."
        )

    @app_commands.command(name="criar_previsao", description="Cria uma previsão com 2 a 10 opções e botões")
    @app_commands.describe(
        titulo="O que está em jogo? (ex: Quem vence a rodada?)",
        opcao_1="Primeira opção",
        opcao_2="Segunda opção",
        opcoes_extras="Opções adicionais separadas por vírgula ou | (ex: Empate, Time C, Time D)",
        duracao_minutos="Minutos até travar automaticamente (0 ou vazio para manual)",
        injetar_banca="Quantidade da banca da casa para somar ao acumulado da previsão (opcional)",
    )
    async def criar_previsao(
        self,
        interaction: discord.Interaction,
        titulo: str,
        opcao_1: str,
        opcao_2: str,
        opcoes_extras: str | None = None,
        duracao_minutos: int | None = None,
        injetar_banca: int | None = None,
    ):
        if not interaction.guild_id:
            await interaction.response.send_message("Este comando só pode ser usado dentro de um servidor.", ephemeral=True)
            return

        opts = parse_options_list(opcao_1, opcao_2, opcoes_extras)
        if len(opts) < 2:
            await interaction.response.send_message("Informe pelo menos 2 opções válidas.", ephemeral=True)
            return

        await interaction.response.defer()

        try:
            lock_at = time.time() + (duracao_minutos * 60) if duracao_minutos and duracao_minutos > 0 else None
            seed_request = max(0, injetar_banca or 0)
            pred_cols = {row["name"] for row in db.execute("PRAGMA table_info(predictions);").fetchall()}
            has_legacy_ab = "option_a" in pred_cols and "option_b" in pred_cols

            with transaction():
                taken_seed = consume_house_balance_in_tx(seed_request) if seed_request > 0 else 0
                if has_legacy_ab:
                    cur = db.execute(
                        """
                        INSERT INTO predictions (
                            guild_id, channel_id, title, option_a, option_b, status, created_by, lock_at, house_seed
                        )
                        VALUES (?, ?, ?, ?, ?, 'ABERTA', ?, ?, ?)
                        """,
                        (
                            interaction.guild_id,
                            interaction.channel_id or 0,
                            titulo.strip(),
                            opts[0],
                            opts[1],
                            interaction.user.id,
                            lock_at,
                            taken_seed,
                        ),
                    )
                else:
                    cur = db.execute(
                        """
                        INSERT INTO predictions (guild_id, channel_id, title, status, created_by, lock_at, house_seed)
                        VALUES (?, ?, ?, 'ABERTA', ?, ?, ?)
                        """,
                        (
                            interaction.guild_id,
                            interaction.channel_id or 0,
                            titulo.strip(),
                            interaction.user.id,
                            lock_at,
                            taken_seed,
                        ),
                    )
                pred_id = cur.lastrowid
                for idx, label in enumerate(opts, start=1):
                    db.execute(
                        "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, ?, ?)",
                        (pred_id, idx, label),
                    )

            pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
            view = PredictionBetView(pred_id, disabled=False)
            msg = await interaction.followup.send(embed=build_prediction_embed(pred), view=view)

            with transaction():
                db.execute("UPDATE predictions SET message_id = ? WHERE id = ?", (msg.id, pred_id))

        except Exception as exc:
            log.exception("Erro ao criar previsão '%s': %s", titulo, exc)
            await interaction.followup.send(
                "❌ Não foi possível criar a previsão agora. Confira os logs do bot no terminal.",
                ephemeral=True,
            )

    @app_commands.command(name="editar_previsao", description="[Dono/Criador] Edita título, opções ou tempo de uma previsão ativa")
    @app_commands.describe(
        id_previsao="ID da previsão que deseja editar",
        titulo="Novo título (opcional)",
        opcoes="Substitui todas as opções (ex: Opção 1, Opção 2, Opção 3 — só antes de haver apostas)",
        duracao_minutos="Novos minutos a partir de agora para travar (0 = remove tempo/manual)",
    )
    async def editar_previsao(
        self,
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
        novas_opts: list[str] | None = None

        if opcoes and opcoes.strip():
            tem_aposta = db.execute("SELECT 1 FROM bets WHERE prediction_id = ? LIMIT 1", (id_previsao,)).fetchone()
            if tem_aposta:
                await interaction.followup.send("Não é possível alterar as opções após já existirem apostas registradas.", ephemeral=True)
                return
            novas_opts = [o.strip() for o in re.split(r"[,|]+", opcoes) if o.strip()][:MAX_OPTIONS]
            if len(novas_opts) < 2:
                await interaction.followup.send("Informe pelo menos 2 opções separadas por vírgula ou |.", ephemeral=True)
                return

        novo_lock_at = pred["lock_at"]
        novo_status = pred["status"]
        if duracao_minutos is not None:
            if duracao_minutos <= 0:
                novo_lock_at = None
            else:
                novo_lock_at = time.time() + (duracao_minutos * 60)
                if novo_status == "TRAVADA":
                    novo_status = "ABERTA"

        pred_cols = {row["name"] for row in db.execute("PRAGMA table_info(predictions);").fetchall()}
        has_legacy_ab = "option_a" in pred_cols and "option_b" in pred_cols

        with transaction():
            if novas_opts:
                db.execute("DELETE FROM prediction_options WHERE prediction_id = ?", (id_previsao,))
                for idx, label in enumerate(novas_opts, start=1):
                    db.execute(
                        "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, ?, ?)",
                        (id_previsao, idx, label),
                    )
                if has_legacy_ab:
                    db.execute(
                        "UPDATE predictions SET title = ?, option_a = ?, option_b = ?, lock_at = ?, status = ? WHERE id = ?",
                        (novo_titulo, novas_opts[0], novas_opts[1], novo_lock_at, novo_status, id_previsao),
                    )
                else:
                    db.execute(
                        "UPDATE predictions SET title = ?, lock_at = ?, status = ? WHERE id = ?",
                        (novo_titulo, novo_lock_at, novo_status, id_previsao),
                    )
            else:
                db.execute(
                    "UPDATE predictions SET title = ?, lock_at = ?, status = ? WHERE id = ?",
                    (novo_titulo, novo_lock_at, novo_status, id_previsao),
                )

        view = PredictionBetView(id_previsao, disabled=(novo_status != "ABERTA"))
        await refresh_prediction_message(self.bot, id_previsao, view=view)

        opts_resumo = " | ".join(f"{idx}. {lbl}" for idx, lbl in get_prediction_options(id_previsao))
        await interaction.followup.send(
            f"✏️ **#{id_previsao} {novo_titulo} atualizada!**\n"
            f"Opções: {opts_resumo} • Status: `{novo_status}`"
        )

    @app_commands.command(name="previsoes_abertas", description="Lista as previsões abertas e travadas no servidor")
    async def previsoes_abertas(self, interaction: discord.Interaction):
        await interaction.response.defer()
        rows = db.execute(
            "SELECT * FROM predictions WHERE guild_id = ? AND status IN ('ABERTA', 'TRAVADA') ORDER BY id DESC",
            (interaction.guild_id,),
        ).fetchall()

        if not rows:
            await interaction.followup.send("Não há previsões abertas ou travadas no momento.", ephemeral=True)
            return

        linhas = []
        for p in rows[:15]:
            totals = get_option_totals(p["id"])
            opts = get_prediction_options(p["id"])
            resumo_opts = " vs ".join(f"`{idx}. {lbl}` ({totals.get(idx, 0)})" for idx, lbl in opts)
            linhas.append(f"**#{p['id']} {p['title']}:** (`{p['status']}`) • {resumo_opts}")

        embed = discord.Embed(
            title="📋 Previsões Ativas",
            description="\n".join(linhas),
            color=discord.Color.blue(),
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="apostar", description="Faz uma aposta em uma opção de uma previsão aberta")
    @app_commands.describe(
        id_previsao="O número de ID da previsão",
        opcao="Número da opção (ex: 1, 2, 3...)",
        valor="Quantidade de moedas para apostar",
    )
    async def apostar(self, interaction: discord.Interaction, id_previsao: int, opcao: int, valor: int):
        await interaction.response.defer()
        ok, msg, chosen_label = place_bet_logic(
            id_previsao, interaction.guild_id, interaction.user.id, opcao, valor
        )
        if not ok:
            await interaction.followup.send(msg, ephemeral=True)
            return

        await refresh_prediction_message(self.bot, id_previsao, view=PredictionBetView(id_previsao))
        await interaction.followup.send(
            f"✅ {interaction.user.mention} apostou **{valor} {CURRENCY_NAME}** em **{opcao}. {chosen_label}** (#{id_previsao})!"
        )

    @app_commands.command(name="travar_previsao", description="Trava novas apostas antes da partida/evento começar")
    @app_commands.describe(id_previsao="O número de ID da previsão")
    async def travar_previsao(self, interaction: discord.Interaction, id_previsao: int):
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

        msg = await lock_prediction_by_id(self.bot, id_previsao, announce_channel=False)
        await interaction.followup.send(msg or "Não foi possível travar.")

    @app_commands.command(name="encerrar_previsao", description="Encerra a previsão e distribui o acumulado proporcionalmente")
    @app_commands.describe(
        id_previsao="O número de ID da previsão",
        vencedor="Número da opção vencedora (ex: 1, 2, 3...) ou 0 para cancelar e reembolsar",
    )
    async def encerrar_previsao(self, interaction: discord.Interaction, id_previsao: int, vencedor: int):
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
        await refresh_prediction_message(self.bot, id_previsao, view=None)

        if vencedor == 0:
            with transaction():
                for b in all_bets:
                    if b["user_id"] > 0:
                        update_balance_in_tx(b["user_id"], b["amount"])
                if pred["house_seed"] > 0:
                    add_house_balance_in_tx(pred["house_seed"])
                db.execute("UPDATE predictions SET status = 'CANCELADA' WHERE id = ?", (id_previsao,))
            await interaction.followup.send(
                f"🚫 **#{id_previsao} {pred['title']} foi cancelada.** Todas as apostas foram reembolsadas."
            )
            return

        opts_dict = dict(get_prediction_options(id_previsao))
        if vencedor not in opts_dict:
            await interaction.followup.send(f"Opção vencedora **{vencedor}** não existe nesta previsão.", ephemeral=True)
            return

        totals = get_option_totals(id_previsao)
        seed_extra = int(pred["house_seed"] or 0)
        grand_total = sum(totals.values()) + seed_extra
        winning_pool = totals.get(vencedor, 0)
        other_pool = grand_total - winning_pool
        winning_label = opts_dict[vencedor]
        winning_choice_str = str(vencedor)

        if winning_pool == 0:
            with transaction():
                for b in all_bets:
                    if b["user_id"] > 0:
                        record_pred_result_in_tx(b["user_id"], won=False, profit=0)
                nova_banca = add_house_balance_in_tx(grand_total)
                db.execute(
                    "UPDATE predictions SET status = 'ENCERRADA', winner = ? WHERE id = ?",
                    (winning_choice_str, id_previsao),
                )
            await interaction.followup.send(
                f"🏦 **#{id_previsao} {pred['title']} encerrada sem vencedores na opção {vencedor}. {winning_label}!**\n"
                f"**{grand_total} {CURRENCY_NAME}** foram para a **Banca da Casa** (total na banca: **{nova_banca}**)."
            )
            return

        sem_adversario = other_pool == 0
        payout_lines = []
        distribuido = 0

        with transaction():
            for b in all_bets:
                uid = b["user_id"]
                if str(b["choice"]) == winning_choice_str:
                    if sem_adversario:
                        payout = b["amount"] + seed_extra
                        lucro = payout - b["amount"]
                    else:
                        share = b["amount"] / winning_pool
                        payout = int(round(share * grand_total))
                        lucro = payout - b["amount"]
                    distribuido += payout
                    if uid > 0:
                        update_balance_in_tx(uid, payout)
                        record_pred_result_in_tx(uid, won=True, profit=lucro)
                        payout_lines.append(
                            f"<@{uid}> apostou **{b['amount']}** → recebeu **{payout} {CURRENCY_NAME}** (`+{lucro}`) • **+1V**"
                        )
                else:
                    if uid > 0:
                        record_pred_result_in_tx(uid, won=False, profit=0)

            sobra_casa = max(0, grand_total - distribuido)
            nova_banca = add_house_balance_in_tx(sobra_casa) if sobra_casa > 0 else get_house_balance()

            db.execute(
                "UPDATE predictions SET status = 'ENCERRADA', winner = ? WHERE id = ?",
                (winning_choice_str, id_previsao),
            )

        multiplier = (grand_total / winning_pool) if not sem_adversario else 1.0
        extra_info = []
        if sem_adversario:
            extra_info.append("*(Sem apostas nas outras opções: apostas devolvidas e +1 vitória contabilizada)*")
        if sobra_casa > 0:
            extra_info.append(f"*(+{sobra_casa} {CURRENCY_NAME} enviados para a Banca da Casa • Total na banca: {nova_banca})*")

        embed = discord.Embed(
            title=f"🏆 #{id_previsao} {pred['title']}: Encerrada!",
            description=(
                f"Resultado Vencedor: **{vencedor}. {winning_label}** (`{multiplier:.2f}x`)\n"
                f"Acumulado Total: **{grand_total} {CURRENCY_NAME}**\n" + "\n".join(extra_info)
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="Pagamento dos Vencedores",
            value="\n".join(payout_lines[:20]) or "Sem vencedores",
            inline=False,
        )
        await interaction.followup.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(PrevisoesCog(bot))
