"""Compatibility entry point for python -m richup.llm."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from richup.llm import LLMAgent, main  # noqa: E402,F401

if __name__ == "__main__":
    asyncio.run(main())
