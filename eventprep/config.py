import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path):
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")

RUNTIME = Path(os.environ.get("PREP_RUNTIME", ROOT / "runtime"))
APP_DB = RUNTIME / "app.db"                 # sandbox calendar + mail, plans, jobs, audit
CHECKPOINT_DB = RUNTIME / "checkpoints.db"  # LangGraph's saved workflow state
MODEL_CACHE = Path(os.environ.get("MODEL_CACHE", RUNTIME / "models"))

MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
MODE = os.environ.get("PARSER_MODE", "auto")  # auto = Claude if ANTHROPIC_API_KEY is set, else rules

# Planning rules (code, not AI)
SLOT_MINUTES = 15                # times are placed on a 15-minute grid
PREP_BLOCK_MAX = 120             # longest single prep block
PREP_BLOCK_MIN = 45              # shortest prep block worth scheduling
DEFAULT_PREP_MINUTES = 120
DEFAULT_REHEARSAL_MINUTES = 45
DEFAULT_REMINDER_LEAD_HOURS = 24
