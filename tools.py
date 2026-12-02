"""`tg_stars` tool + the Telegram handlers.

The tool lets the agent:
  - register media in the vault
  - send a Stars invoice for a piece of media (returns the price, sends the button)
  - check an invoice's status

The Telegram handlers (wired at connect) do the parts the agent cannot:
  - answer `pre_checkout_query` in time (Telegram fails the payment after 10s)
  - on `successful_payment`: mark paid, log the purchase, deliver the media

DB: the SAME file fanmemory uses (`plugin_db("fanmemory")`), so the purchase
lands where the agent already reads tier/spend/offers.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from typing import Any, Dict, Optional

from . import invoices

log = logging.getLogger("tgstars")

SCHEMA: Dict[str, Any] = {
    "name": "tg_stars",
    "description": (
        "Sell media to a Telegram subscriber for Telegram Stars. "
        "action='register_media' adds a file to the vault (media_id, path). "
        "action='send_invoice' sends the subscriber a Stars invoice for a media_id "
        "at a given price in Stars — use this to offer paid content. "
        "action='status' reports whether an invoice was paid."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["register_media", "send_invoice", "status"]},
            "sub_id": {"type": "string", "description": "Subscriber id / Telegram user id."},
            "media_id": {"type": "string"},
            "path": {"type": "string", "description": "Absolute path to the media file."},
            "kind": {"type": "string", "enum": ["photo", "video", "animation", "document"]},
            "caption": {"type": "string"},
            "stars": {"type": "integer", "description": "Price in Telegram Stars (whole number)."},
            "title": {"type": "string", "description": "Invoice title shown to the buyer."},
            "description": {"type": "string"},
            "token": {"type": "string", "description": "Invoice token, for action='status'."},
        },
        "required": ["action"],
    },
}


def _chat_id(sub_id: str) -> int:
    """Telegram chat ids are numeric; fanmemory sub_ids may carry a platform prefix."""
    s = (sub_id or "").strip()
    for prefix in ("telegram_", "tg_", "telegram:"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
            break
    if not s.lstrip("-").isdigit():
        raise ValueError(f"sub_id {sub_id!r} has no numeric Telegram chat id")
    return int(s)


def _ok(**kw) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False, default=str)


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


# --------------------------------------------------------------------------
# DB handle — resolve fanmemory's profile-scoped db path (no cross-import).
# --------------------------------------------------------------------------
def _db_path() -> str:
    from plugins.plugin_storage import plugin_db

    conn = plugin_db("fanmemory")
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return row[2]
    raise RuntimeError("could not resolve fanmemory db path")


def _conn():
    return invoices.connect(_db_path())


# --------------------------------------------------------------------------
# Async bridge: the tool runs on a worker thread; PTB lives on the gateway
# loop. We borrow the live loop the adapter captured and block until done.
# --------------------------------------------------------------------------
_LOOP = None  # set by the Telegram handler factory at connect
_CTX = None   # the PluginContext, for injecting a turn after payment


def _run_on_loop(coro_factory, timeout: float = 20.0):
    """Run ``coro_factory()`` on the captured gateway loop; block for the result."""
    loop = _LOOP
    if loop is None or not loop.is_running():
        raise RuntimeError("telegram gateway loop not available")
    fut: concurrent.futures.Future = asyncio.run_coroutine_threadsafe(coro_factory(), loop)
    return fut.result(timeout=timeout)


# --------------------------------------------------------------------------
# The tool handler
# --------------------------------------------------------------------------
def tg_stars(args: dict, **kwargs) -> str:
    try:
        action = (args.get("action") or "").strip()
        conn = _conn()

        if action == "register_media":
            media_id, path = args.get("media_id"), args.get("path")
            if not media_id or not path:
                return _err("register_media needs media_id and path")
            return _ok(media=invoices.register_media(
                conn, media_id, path, args.get("kind"), args.get("caption")))

        if action == "send_invoice":
            sub_id = (args.get("sub_id") or "").strip()
            media_id = (args.get("media_id") or "").strip()
            stars = args.get("stars")
            if not sub_id or not media_id or stars is None:
                return _err("send_invoice needs sub_id, media_id and stars")
            if not invoices.get_media(conn, media_id):
                return _err(f"unknown media_id {media_id!r}; register_media first")
            try:
                chat_id = _chat_id(sub_id)
            except ValueError as e:
                return _err(str(e))

            inv = invoices.create_invoice(
                conn, sub_id, media_id, int(stars),
                args.get("title"), args.get("description"))

            # Send the actual invoice on the Telegram loop. On failure, drop the
            # invoice row so a retry does not leave a dangling pending offer.
            try:
                res = _run_on_loop(lambda: _send_invoice_now(chat_id, inv))
            except Exception as e:
                invoices.drop_invoice(conn, inv["token"])
                return _err(f"could not send invoice: {type(e).__name__}: {e}")
            return _ok(invoice=inv, sent=res)

        if action == "status":
            token = (args.get("token") or "").strip()
            if not token:
                return _err("status needs a token")
            inv = invoices.get_invoice(conn, token)
            return _ok(invoice=inv) if inv else _err("unknown token")

        return _err(f"unknown action: {action}")

    except KeyError as e:
        return _err(f"missing required field: {e}")
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")


async def _send_invoice_now(chat_id: int, inv: Dict[str, Any]) -> Dict[str, Any]:
    """Build the Stars invoice and send it. Runs on the gateway loop."""
    from telegram import LabeledPrice

    bot = _BOT
    if bot is None:
        raise RuntimeError("telegram bot not wired yet")
    title = inv.get("title") or "Exclusive content"
    desc = inv.get("description") or "Unlock to view"
    msg = await bot.send_invoice(
        chat_id=chat_id,
        title=title,
        description=desc,
        payload=inv["token"],
        provider_token="",                 # empty for Stars (XTR)
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=int(inv["stars"]))],
    )
    return {"message_id": getattr(msg, "message_id", None)}


# --------------------------------------------------------------------------
# Telegram handlers (wired at connect). These must NOT need a running turn.
# --------------------------------------------------------------------------
_BOT = None


async def _on_pre_checkout(update, context) -> None:
    """Answer within 10s or Telegram fails the payment. Always approve ours."""
    q = update.pre_checkout_query
    try:
        conn = _conn()
        inv = invoices.get_invoice(conn, q.invoice_payload)
        if inv and inv["status"] == "pending":
            await q.answer(ok=True)
        else:
            await q.answer(ok=False, error_message="This offer is no longer available.")
    except Exception:
        log.exception("pre_checkout handling failed")
        try:
            await q.answer(ok=False, error_message="Could not verify this order.")
        except Exception:
            pass


async def _on_successful_payment(update, context) -> None:
    msg = update.effective_message
    sp = getattr(msg, "successful_payment", None)
    if sp is None:
        return
    token = sp.invoice_payload
    try:
        conn = _conn()
        inv = invoices.mark_paid(conn, token, sp.telegram_payment_charge_id)
        if not inv:
            log.warning("paid invoice token %s not found", token)
            return
        if not inv["already_paid"]:
            invoices.record_purchase(
                conn, inv["sub_id"], inv["media_id"],
                float(sp.total_amount or inv["stars"]), "unlock")
            log.info("Stars purchase: sub=%s media=%s stars=%s",
                     inv["sub_id"], inv["media_id"], sp.total_amount)

        # Deliver the media that was bought.
        await _deliver(update, context, inv)

        # Tell the agent, so it can continue the conversation (thank them,
        # upsell, etc.). Best-effort: no live gateway => skip.
        _notify_agent(inv, sp)
    except Exception:
        log.exception("successful_payment handling failed for token %s", token)


async def _deliver(update, context, inv: Dict[str, Any]) -> None:
    conn = _conn()
    media = invoices.get_media(conn, inv["media_id"])
    chat_id = update.effective_chat.id
    if not media:
        await context.bot.send_message(chat_id=chat_id,
                                       text="✅ Payment received — thank you!")
        return
    caption = media.get("caption") or "All yours 💕"
    kind, path = media["kind"], media["path"]
    try:
        with open(path, "rb") as fh:
            if kind == "photo":
                await context.bot.send_photo(chat_id, fh, caption=caption)
            elif kind == "video":
                await context.bot.send_video(chat_id, fh, caption=caption)
            elif kind == "animation":
                await context.bot.send_animation(chat_id, fh, caption=caption)
            else:
                await context.bot.send_document(chat_id, fh, caption=caption)
    except FileNotFoundError:
        log.error("paid media file missing: %s", path)
        await context.bot.send_message(chat_id=chat_id,
                                       text="✅ Payment received — sending your content shortly.")


def _notify_agent(inv: Dict[str, Any], sp) -> None:
    """Best-effort: inject a turn so the persona reacts to the purchase."""
    try:
        ctx = _CTX
        if ctx is None:
            return
        text = (f"[payment] Subscriber {inv['sub_id']} just paid "
                f"{sp.total_amount} Stars for media '{inv['media_id']}'. "
                f"It has been delivered. Continue the conversation naturally.")
        origin = {
            "platform": "telegram",
            "chat_id": str(inv["sub_id"]),
            "user_id": str(inv["sub_id"]),
            "chat_type": "private",
        }
        ctx.inject_gateway_message(origin=origin, content=text, plugin_id="tgstars")
    except Exception:
        log.debug("agent notify skipped", exc_info=True)


def register_telegram(native, adapter) -> None:
    """Factory called at connect with the live PTB Application + adapter."""
    global _BOT, _LOOP, _CTX
    from telegram.ext import PreCheckoutQueryHandler, MessageHandler, filters

    app = native
    _BOT = app.bot
    try:
        _LOOP = asyncio.get_running_loop()
    except RuntimeError:
        _LOOP = getattr(app, "_loop", None) or getattr(adapter, "_loop", None)
    _CTX = getattr(adapter, "_plugin_ctx", None)
    app.add_handler(PreCheckoutQueryHandler(_on_pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, _on_successful_payment))
    log.info("tgstars: Telegram Stars handlers wired (pre_checkout, successful_payment)")
