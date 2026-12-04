"""Backward-compatible entry point; implementation lives in my_small_tools.img."""

from __future__ import annotations

from my_small_tools.img import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
