"""Importing this package registers all built-in loaders into LOADER_REGISTRY.

Add a new source = drop a module here and import it below; its @register runs on
import and it becomes routable by name from config. No core change.
"""
from sortinostreet.data.loaders import (  # noqa: F401  (import = register)
    alpaca, alpha_vantage, finnhub, polygon, twelvedata, yfinance,
)
