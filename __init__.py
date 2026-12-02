"""tgstars — Telegram Stars payments for paywalled media.

Hermes' Telegram adapter has no payment support, and Telegram fails a Stars
payment if ``pre_checkout_query`` is not answered within 10 seconds, so this
plugin supplies the whole path: the ``tg_stars`` tool (send invoices) plus the
native Telegram handlers (pre-checkout answer, deliver-on-payment).
"""

from __future__ import annotations

import logging

from . import tools

logger = logging.getLogger("tgstars")

TOOLSET = "tgstars"


def register(ctx):
    ctx.register_tool(
        name="tg_stars",
        toolset=TOOLSET,
        schema=tools.SCHEMA,
        handler=tools.tg_stars,
    )
    # Native Telegram handlers: pre_checkout + successful_payment. Only active
    # when a Telegram gateway connects (no-op on other surfaces).
    try:
        ctx.register_telegram_handler(tools.register_telegram)
    except Exception:
        logger.warning("tgstars: could not register Telegram handler", exc_info=True)
    logger.debug("tgstars: registered tg_stars tool + Telegram handlers")
