import re
import time
import discord
from discord import app_commands
from discord.ext import commands
from config import CURRENCY_NAME, MAX_OPTIONS
from database import db, transaction
from economy import (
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


class PrevisoesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="criar_previsao", description="Cria uma previsão com 2 a 10 opções e botões")
    @app_commands.describe(
        titulo="O que está em jogo? (ex: Quem vence a rodada?)",
        opcao_1="Primeira opção",
        opcao_2="Segunda opção",
        opcoes_extras="Opções adicionais separadas por vírgula ou | (ex: Empate, Time C, Time D)",
        duracao_minutos="Minutos até travar automaticamente (0 ou vazio para manual)",
    )
    async def criar_previsao(
        self,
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

        with transaction():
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

        pred = db.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
        view = PredictionBetView(pred_id, disabled=False)
        msg = await interaction.followup.send(embed=build_prediction_embed(pred), view=view)

        with transaction():
            db.execute("UPDATE predictions SET message_id = ? WHERE id = ?", (msg.id, pred_id))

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

        with transaction():
            if novas_opts:
                db.execute("DELETE FROM prediction_options WHERE prediction_id = ?", (id_previsao,))
                for idx, label in enumerate(novas_opts, start=1):
                    db.execute(
                        "INSERT INTO prediction_options (prediction_id, opt_index, label) VALUES (?, ?, ?)",
                        (id_previsao, idx, label),
                    )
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
                    update_balance_in_tx(b["user_id"], b["amount"])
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
        grand_total = sum(totals.values())
        winning_pool = totals.get(vencedor, 0)
        other_pool = grand_total - winning_pool
        winning_label = opts_dict[vencedor]

        if winning_pool == 0:
            with transaction():
                for b in all_bets:
                    update_balance_in_tx(b["user_id"], b["amount"])
                db.execute("UPDATE predictions SET status = 'CANCELADA' WHERE id = ?", (id_previsao,))
            await interaction.followup.send(
                f"🚫 **#{id_previsao} cancelada:** ninguém apostou na opção **{vencedor}. {winning_label}**; apostas reembolsadas."
            )
            return

        sem_adversario = other_pool == 0
        winning_choice_str = str(vencedor)
        payout_lines = []

        with transaction():
            for b in all_bets:
                if str(b["choice"]) == winning_choice_str:
                    if sem_adversario:
                        payout = b["amount"]
                        lucro = 0
                    else:
                        share = b["amount"] / winning_pool
                        payout = int(round(share * grand_total))
                        lucro = payout - b["amount"]
                    update_balance_in_tx(b["user_id"], payout)
                    record_pred_result_in_tx(b["user_id"], won=True, profit=lucro)
                    payout_lines.append(
                        f"<@{b['user_id']}> apostou **{b['amount']}** → recebeu **{payout} {CURRENCY_NAME}** (`+{lucro}`) • **+1V**"
                    )
                else:
                    record_pred_result_in_tx(b["user_id"], won=False, profit=0)

            db.execute(
                "UPDATE predictions SET status = 'ENCERRADA', winner = ? WHERE id = ?",
                (winning_choice_str, id_previsao),
            )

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


async def setup(bot: commands.Bot):
    await bot.add_cog(PrevisoesCog(bot))
