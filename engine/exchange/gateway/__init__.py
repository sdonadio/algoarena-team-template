"""
Wire protocols gateway (M15, docs/MULTI_ASSET_IMPLEMENTATION.md §15).

Asyncio tasks inside the exchange process, started from `exchange.server.main`
only when the process switch WIRE_GATEWAY=true (exchange/config.py). With it
unset this package is never imported: nothing binds, nothing is encoded.

Layout (§15.7):

    fix_codec.py     FIX 4.4 framing, BodyLength/CheckSum, decode/encode
    fix_session.py   FIX session state machine, seq/resend/gap fill,
                     D/F → PlaceOrder/CancelOrder, models → 8/9/3
    md_binary.py     binary market data layouts + reference decoder   (MD half)
    md_publisher.py  multicast / TCP stream publisher + recovery port (MD half)

`start_gateway(server)` builds the TLS context, installs the FIX session
registry on the server (`server.fix`) and returns the listener coroutines for
main()'s `asyncio.gather`, then the binary market-data publisher
(`server.md`) and its listeners (`_md_tasks`).
"""

from __future__ import annotations

import logging
import ssl
from typing import Any, Awaitable

import exchange.config as config

logger = logging.getLogger(__name__)


def tls_context() -> ssl.SSLContext | None:
    """Server-side TLS for the gateway listeners (FIX_TLS_CERT/_KEY), or None
    for plaintext. Raises RuntimeError when plaintext is not allowed: with
    AUTH_REQUIRED=true team tokens (554, the MD login) must travel over TLS
    unless FIX_ALLOW_PLAINTEXT=true (classroom LAN with throwaway tokens),
    §15.16."""
    if config.FIX_TLS_CERT:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(config.FIX_TLS_CERT, config.FIX_TLS_KEY or None)
        return ctx
    if config.AUTH_REQUIRED and not config.FIX_ALLOW_PLAINTEXT:
        raise RuntimeError(
            "WIRE_GATEWAY with AUTH_REQUIRED=true needs FIX_TLS_CERT/FIX_TLS_KEY "
            "(or FIX_ALLOW_PLAINTEXT=true on a classroom LAN)")
    return None


def _fix_tasks(server: Any, ssl_ctx: ssl.SSLContext | None) -> list[Awaitable]:
    from exchange.gateway.fix_session import FixRegistry, serve_fix
    server.fix = FixRegistry(server)
    return [serve_fix(server, config.FIX_BIND, config.FIX_PORT, ssl_ctx)]


def _md_tasks(server: Any, ssl_ctx: ssl.SSLContext | None) -> list[Awaitable]:
    """Binary market data (§15.8–§15.10): `server.md = MdPublisher(...)`, its
    timer loop (multicast, heartbeats, directory) and the MD-TCP stream and
    recovery listeners, on the TLS context vetted above."""
    from exchange.gateway.md_publisher import start_md
    return start_md(server, ssl_ctx)


def start_gateway(server: Any) -> list[Awaitable]:
    """Install the gateway on `server`; the coroutines main() must gather.

    Returns [] (and logs why) when the TLS rule of §15.16 refuses to start a
    listener — the WebSocket venue keeps running either way."""
    try:
        ssl_ctx = tls_context()
    except (RuntimeError, OSError, ssl.SSLError) as exc:
        logger.error("Wire gateway NOT started: %s", exc)
        return []
    return _fix_tasks(server, ssl_ctx) + _md_tasks(server, ssl_ctx)
