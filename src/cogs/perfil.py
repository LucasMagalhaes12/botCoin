import time
import discord
from discord import app_commands
from discord.ext import commands
from config import CURRENCY_NAME, RESCUE_AMOUNT, RESCUE_COOLDOWN_SECONDS
from database import db, transaction
from economy import (
    adjust_manual_wins,
    get_house_balance,
    get_or_create_user,
    is_owner,
    update_balance,
    update_balance_in_tx,
)


class PerfilCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="perfil", description="Mostra o saldo e as estatísticas suas ou de outro membro")
    @app_commands.describe(membro="Membro que você deseja consultar (opcional)")
    async def perfil(self, interaction: discord.Interaction, membro: discord.Member | None = None):
        await interaction.response.defer()
        target = membro or interaction.user
        user = get_or_create_user(target.id)

        total_preds = user["pred_wins"] + user["pred_losses"]
        aproveitamento_pred = f"{(user['pred_wins'] / total_preds * 100):.1f}%" if total_preds > 0 else "0.0%"

        duel_losses = user["duel_losses"] or 0
        total_duels = user["duel_wins"] + duel_losses
        aproveitamento_duel = f"{(user['duel_wins'] / total_duels * 100):.1f}%" if total_duels > 0 else "0.0%"

        embed = discord.Embed(
            title=f"👤 Perfil — {target.display_name}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Saldo", value=f"**{user['balance']} {CURRENCY_NAME}**", inline=True)
        embed.add_field(name="Maior lucro", value=f"**+{user['max_profit']} {CURRENCY_NAME}**", inline=True)
        embed.add_field(
            name="Previsões",
            value=f"**{user['pred_wins']}V / {user['pred_losses']}P** ({aproveitamento_pred})",
            inline=False,
        )
        embed.add_field(
            name="1v1 / Partidas",
            value=f"**{user['duel_wins']}V / {duel_losses}P** ({aproveitamento_duel})",
            inline=False,
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="ranking", description="Mostra todos os membros, saldos e estatísticas em ordem")
    async def ranking(self, interaction: discord.Interaction):
        await interaction.response.defer()
        rows = db.execute("SELECT * FROM users ORDER BY balance DESC").fetchall()
        banca = get_house_balance()

        if not rows:
            await interaction.followup.send(
                f"Nenhum usuário registrado ainda. 🏦 Banca da Casa: **{banca} {CURRENCY_NAME}**."
            )
            return

        lines: list[str] = [f"🏦 **Banca da Casa:** **{banca} {CURRENCY_NAME}**\n"]
        total_chars = len(lines[0])
        for idx, row in enumerate(rows, start=1):
            duel_losses = row["duel_losses"] or 0
            entry = (
                f"**#{idx}** <@{row['user_id']}> — **{row['balance']} {CURRENCY_NAME}**\n"
                f"└ Previsões: `{row['pred_wins']}V / {row['pred_losses']}P` • "
                f"1v1/Partidas: `{row['duel_wins']}V / {duel_losses}P` • Maior lucro: `+{row['max_profit']}`"
            )
            if total_chars + len(entry) + 1 > 3950:
                lines.append("...")
                break
            lines.append(entry)
            total_chars += len(entry) + 1

        embed = discord.Embed(
            title=f"🏆 Ranking e Estatísticas — {CURRENCY_NAME}",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"Total de participantes: {len(rows)} • Banca da Casa: {banca} {CURRENCY_NAME}")
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="transferir", description="Transfere moedas para outro membro")
    @app_commands.describe(membro="Quem vai receber as moedas", valor="Quantidade a transferir")
    async def transferir(self, interaction: discord.Interaction, membro: discord.Member, valor: int):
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

        with transaction():
            update_balance_in_tx(interaction.user.id, -valor)
            novo_dest = update_balance_in_tx(membro.id, valor)

        await interaction.followup.send(
            f"💸 {interaction.user.mention} transferiu **{valor} {CURRENCY_NAME}** para {membro.mention} "
            f"(saldo atual do destinatário: **{novo_dest}**)."
        )

    @app_commands.command(name="resgatar", description="Resgate de emergência caso seu saldo esteja zerado")
    async def resgatar(self, interaction: discord.Interaction):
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

        with transaction():
            novo_saldo = update_balance_in_tx(interaction.user.id, RESCUE_AMOUNT)
            db.execute("UPDATE users SET last_rescue = ? WHERE user_id = ?", (agora, interaction.user.id))

        await interaction.followup.send(
            f"🛟 Resgate de emergência ativado! Você recebeu **+{RESCUE_AMOUNT} {CURRENCY_NAME}** "
            f"(saldo atual: **{novo_saldo}**)."
        )

    @app_commands.command(name="ajustar_saldo", description="[Dono] Adiciona ou remove moedas de um membro")
    @app_commands.describe(
        membro="Membro que terá o saldo alterado",
        quantidade="Valor positivo para dar moedas ou negativo para tirar",
    )
    async def ajustar_saldo(self, interaction: discord.Interaction, membro: discord.Member, quantidade: int):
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

    @app_commands.command(name="adicionar_vitoria", description="[Dono] Adiciona ou ajusta vitórias de um membro")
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
        self,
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
        duel_losses = atualizado["duel_losses"] or 0
        await interaction.followup.send(
            f"🏅 Vitórias atualizadas para {membro.mention} (**{tipo.name}**): "
            f"Previsões `{atualizado['pred_wins']}V / {atualizado['pred_losses']}P` • "
            f"1v1/Partidas `{atualizado['duel_wins']}V / {duel_losses}P` • Maior lucro `+{atualizado['max_profit']}`."
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(PerfilCog(bot))
