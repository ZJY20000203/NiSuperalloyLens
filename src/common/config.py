"""Settings read once from the environment and the project .env (existing variables win)."""

import os

from dotenv import load_dotenv

load_dotenv()


def _env(*names: str, default: str = "") -> str:
    """Return the first nonempty variable; later names are legacy aliases."""
    return next((value.strip() for name in names if (value := os.getenv(name, "")).strip()), default)


ELSEVIER_API_KEY = _env("ELSEVIER_API_KEY")
SPRINGER_META_API_KEY = _env("SPRINGER_META_API_KEY", "SPRINGER_API_KEY")
SPRINGER_OA_API_KEY = _env("SPRINGER_OA_API_KEY", "SPRINGER_OPENACCESS_API_KEY", "SPRINGER_API_KEY")
WILEY_TDM_CLIENT_TOKEN = _env("WILEY_TDM_CLIENT_TOKEN")

MINERU_API_KEY = _env("MINERU_API_KEY")
MINERU_MODEL_VERSION = _env("MINERU_MODEL_VERSION", default="vlm")

# OpenAI-compatible LLM shared by screening and extraction.
DF_API_KEY = _env("DF_API_KEY")
DF_MODEL_ID = _env("DF_MODEL_ID")
DF_BASE_URL = _env("DF_BASE_URL")

# Screening prompt version (see src/screening/classify/prompts.py).
SCREEN_PROMPT_VERSION = _env("SCREEN_PROMPT_VERSION")
