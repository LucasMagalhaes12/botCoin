import logging
import sys
import time
from pathlib import Path
import discord
from discord.ext import commands, tasks

BASE_DIR = Path(__file__).resolve().parent
SRC_DIR = BASE_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from config import DB_OWNER_ID, TOKEN  # noqa: E402
from database import db, init_db  # noqa: E402
from views import DuelView, MatchView, PredictionBetView, lock_prediction_by_id  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("bot_coin")

EXTENSIONS = (
    "src.cogs.perfil",
    "src.cogs.previsoes",
    "src.cogs.duelos",
)


class BotCoin(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        init_db()

        for ext in EXTENSIONS:
            await self.load_extension(ext)

        # Restaura Views persistentes após reinício
        abertas = db.execute("SELECT id FROM predictions WHERE status = 'ABERTA'").fetchall()
        for r in abertas:
            self.add_view(PredictionBetView(r["id"], disabled=False))

        duelos_pendentes = db.execute("SELECT * FROM duels WHERE status = 'PENDENTE'").fetchall()
        for d in duelos_pendentes:
            self.add_view(DuelView(d["id"], d["challenger_id"], d["opponent_id"], d["amount"], accepted=False))

        duelos_aceitos = db.execute("SELECT * FROM duels WHERE status = 'ACEITO'").fetchall()
        for d in duelos_aceitos:
            self.add_view(DuelView(d["id"], d["challenger_id"], d["opponent_id"], d["amount"], accepted=True))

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
            self.add_view(MatchView(pt["id"], p_ids, self.get_guild(pt["guild_id"])))

        await self.tree.sync()
        if not auto_lock_predictions.is_running():
            auto_lock_predictions.start()

    async def on_ready(self) -> None:
        log.info("Conectado como %s (ID dono no banco: %s)", self.user, DB_OWNER_ID)


bot = BotCoin()


@tasks.loop(seconds=15)
async def auto_lock_predictions():
    agora = time.time()
    vencidas = db.execute(
        "SELECT id FROM predictions WHERE status = 'ABERTA' AND lock_at IS NOT NULL AND lock_at <= ?",
        (agora,),
    ).fetchall()
    for row in vencidas:
        await lock_prediction_by_id(bot, row["id"], announce_channel=True)


@auto_lock_predictions.before_loop
async def before_auto_lock():
    await bot.wait_until_ready()


if __name__ == "__main__":
    bot.run(TOKEN)
