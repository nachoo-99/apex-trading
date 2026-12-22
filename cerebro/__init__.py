"""The passive part of APEX: splits simulated money between stocks, bonds, gold, Bitcoin and cash.

Separate from the trading bot on purpose: it runs once a day, keeps its own
state and has no way to send an order to a broker. See CEREBRO.md.
"""
