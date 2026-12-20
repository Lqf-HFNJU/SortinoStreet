"""Registries and factories for configured benchmark components.

Resolve configured names to classes registered by decorators. Loaders also
declare supported markets; validate these declarations when routing data."""
from __future__ import annotations

from typing import Callable, Generic, TypeVar

T = TypeVar("T")


class ConfigError(ValueError):
    """Raised for unknown registry names or invalid market/loader combinations."""


class Registry(Generic[T]):
    def __init__(self, kind: str) -> None:
        self._kind = kind
        self._items: dict[str, type[T]] = {}

    def register(self, name: str) -> Callable[[type[T]], type[T]]:
        def deco(cls: type[T]) -> type[T]:
            if name in self._items:
                raise ConfigError(f"duplicate {self._kind} registration: {name!r}")
            self._items[name] = cls
            return cls
        return deco

    def get(self, name: str) -> type[T]:
        if name not in self._items:
            raise ConfigError(
                f"unknown {self._kind}: {name!r}; registered: {sorted(self._items)}"
            )
        return self._items[name]

    def create(self, name: str, **kwargs) -> T:
        return self.get(name)(**kwargs)

    def names(self) -> list[str]:
        return sorted(self._items)

    def __contains__(self, name: str) -> bool:
        return name in self._items


# The framework's switchable component registries. Concrete classes register
# themselves on import (brokers/*, data/loaders/*, markets/cost/*).
LOADER_REGISTRY: Registry = Registry("loader")
BROKER_REGISTRY: Registry = Registry("broker")
COST_REGISTRY: Registry = Registry("cost_model")
OPTION_REGISTRY: Registry = Registry("option_data")
SEARCH_REGISTRY: Registry = Registry("search_backend")
# Harnesses register themselves too, so adding one never edits the composition root.
HARNESS_REGISTRY: Registry = Registry("harness")


def validate_loader_markets(loader_name: str, market: str) -> None:
    """Fail fast if a loader doesn't support the market it's routed to.
    Loaders declare a class attr `markets: set[str]`."""
    cls = LOADER_REGISTRY.get(loader_name)
    supported = getattr(cls, "markets", None)
    if supported is not None and market not in supported:
        raise ConfigError(
            f"loader {loader_name!r} does not support market {market!r} "
            f"(supports: {sorted(supported)})"
        )
