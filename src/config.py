import os
from pathlib import Path
from dotenv import load_dotenv

SRC_DIR = Path(__file__).resolve().parent
ROOT_DIR = SRC_DIR.parent
load_dotenv(ROOT_DIR / ".env")

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN não encontrado no arquivo .env.")

_owner_raw = os.getenv("DB_OWNER_ID", "1").strip()
DB_OWNER_ID = int(_owner_raw) if _owner_raw.isdigit() else 1

DB_PATH = ROOT_DIR / "economy.db"

CURRENCY_NAME = "Moedas"
STARTING_BALANCE = 500
RESCUE_AMOUNT = 50
RESCUE_COOLDOWN_SECONDS = 86400
MAX_OPTIONS = 10
