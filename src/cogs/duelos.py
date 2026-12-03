import discord
from discord import app_commands
from discord.ext import commands
from config import CURRENCY_NAME
from database import db, transaction
from economy import (
    get_or_create_user,
    is_owner,
    parse_user_ids,
    update_balance_in_tx,
)
from views import DuelView, MatchView, build_match_embed


class DuelosCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="desafiar", description="Desafia outro membro para um duelo 1v1 valendo moedas")
    @app_commands.describe(oponente="Membro que você quer desafiar", valor="Quantidade de moedas de cada lado")
    async def desafiar(self, interaction: discord.Interaction, oponente: discord.Member, valor: int):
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

        with transaction():
            cur = db.execute(
                "INSERT INTO duels (guild_id, challenger_id, opponent_id, amount, status) VALUES (?, ?, ?, ?, 'PENDENTE')",
                (interaction.guild_id, interaction.user.id, oponente.id, valor),
            )
            duel_id = cur.lastrowid

        view = DuelView(duel_id, interaction.user.id, oponente.id, valor, accepted=False)
        await interaction.followup.send(
            f"⚔️ {oponente.mention}, você foi desafiado por {interaction.user.mention} no **Desafio #{duel_id}** valendo **{valor} {CURRENCY_NAME}** cada!",
            view=view,
        )

    @app_commands.command(name="partida", description="[Dono] Cria uma disputa manual para 2 ou mais pessoas onde 1 leva tudo")
    @app_commands.describe(
        participantes="Mencione ou informe os participantes (ex: @Fulano @Ciclano @Beltrano)",
        valor="Quantidade de moedas de entrada por participante",
        titulo="Nome da disputa (opcional, ex: Todos contra todos)",
    )
    async def partida(
        self,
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

        for uid in user_ids:
            get_or_create_user(uid)

        with transaction():
            cur = db.execute(
                """
                INSERT INTO matches (guild_id, title, entry_amount, status, created_by)
                VALUES (?, ?, ?, 'AGUARDANDO', ?)
                """,
                (interaction.guild_id, nome_partida, valor, interaction.user.id),
            )
            match_id = cur.lastrowid
            for uid in user_ids:
                db.execute(
                    "INSERT INTO match_participants (match_id, user_id, paid) VALUES (?, ?, 0)",
                    (match_id, uid),
                )

        mencoes = " ".join(f"<@{uid}>" for uid in user_ids)
        view = MatchView(match_id, user_ids, interaction.guild)
        await interaction.followup.send(
            content=f"📣 {mencoes} — cliquem em **Confirmar Entrada** para entrar na partida!",
            embed=build_match_embed(match_id),
            view=view,
        )

    @app_commands.command(name="editar_partida", description="[Dono] Edita título ou valor de entrada de uma partida (/partida)")
    @app_commands.describe(
        id_partida="ID da partida que deseja editar",
        titulo="Novo título da partida (opcional)",
        valor="Novo valor de entrada por participante (opcional)",
    )
    async def editar_partida(
        self,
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

        with transaction():
            if novo_valor != valor_antigo:
                diferenca = novo_valor - valor_antigo
                for p in parts:
                    if p["paid"]:
                        if diferenca > 0:
                            user = db.execute("SELECT balance FROM users WHERE user_id = ?", (p["user_id"],)).fetchone()
                            if not user or user["balance"] < diferenca:
                                update_balance_in_tx(p["user_id"], valor_antigo)
                                db.execute(
                                    "UPDATE match_participants SET paid = 0 WHERE match_id = ? AND user_id = ?",
                                    (id_partida, p["user_id"]),
                                )
                            else:
                                update_balance_in_tx(p["user_id"], -diferenca)
                        else:
                            update_balance_in_tx(p["user_id"], abs(diferenca))

            restantes = db.execute(
                "SELECT COUNT(*) AS qtd FROM match_participants WHERE match_id = ? AND paid = 0",
                (id_partida,),
            ).fetchone()["qtd"]
            novo_status = "EM_ANDAMENTO" if restantes == 0 else "AGUARDANDO"

            db.execute(
                "UPDATE matches SET title = ?, entry_amount = ?, status = ? WHERE id = ?",
                (novo_titulo, novo_valor, novo_status, id_partida),
            )

        p_ids = [p["user_id"] for p in parts]
        view = MatchView(id_partida, p_ids, interaction.guild)
        await interaction.followup.send(
            content=f"✏️ **#{id_partida} {novo_titulo} atualizada!**",
            embed=build_match_embed(id_partida),
            view=view,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(DuelosCog(bot))
