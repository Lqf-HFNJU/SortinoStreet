"""Runtime environment assembly: RealClock (paper) / SimClock (backtest) + LiveEnvironment.

These are concrete implementations of the core Clock / TradingEnvironment ABCs —
they live here, not in core/, which stays pure contract. LiveEnvironment serves
both modes; only the injected clock/broker/market-data differ.
"""
