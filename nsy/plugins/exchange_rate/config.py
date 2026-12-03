from pathlib import Path
from typing import Literal

from pydantic import BaseModel


class Config(BaseModel):
    exchange_rate_db_path: Path = Path("data/exchange_rate.sqlite3")
    exchange_rate_provider: Literal["CFETS", "ECB"] = "CFETS"
    exchange_rate_reminder_enabled: bool = True
