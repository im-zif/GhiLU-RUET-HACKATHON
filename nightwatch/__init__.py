"""Night Watch. Loads a local .env file (if present) into the environment for local runs.

On Render, set the keys as environment variables in the dashboard instead; .env is not committed.
"""
import os
from pathlib import Path


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parents[1] / ".env"
    if not env.is_file():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:  # real environment variables win
            os.environ[k] = v


_load_dotenv()
