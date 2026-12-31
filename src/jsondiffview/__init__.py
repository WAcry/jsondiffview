"""Compare strict JSON documents for people and programs."""

from typing import TYPE_CHECKING

from .api import Comparison, compare
from .model import InputError

__all__ = ["Comparison", "InputError", "__version__", "compare"]


if TYPE_CHECKING:
    __version__: str
else:

    def __getattr__(name: str) -> str:
        # Only look up distribution metadata when the version is requested.
        if name == "__version__":
            from importlib.metadata import version

            return version("jsondiffview")
        raise AttributeError(name)
