"""Collision Radar: deterministic, pre-merge worktree risk signals."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("collision-radar")
except PackageNotFoundError:  # a source checkout that was never installed
    __version__ = "0+unknown"

__all__ = ["__version__"]
