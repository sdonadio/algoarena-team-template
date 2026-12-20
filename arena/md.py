"""
arena.md — the binary market-data feed's reference decoder (M15 §15.10).

The same module the venue encodes with (exchange/gateway/md_binary.py), re-exported
for bots. See docs/WIRE.md for the byte layouts.

    from arena import md
    for msg in md.StreamDecoder().feed(chunk):
        if msg["type"] == "T":
            print(msg["instr_id"], md.to_float(msg["price"], exp), msg["qty"])
"""

from exchange.gateway.md_binary import *            # noqa: F401,F403
from exchange.gateway.md_binary import __all__      # noqa: F401
