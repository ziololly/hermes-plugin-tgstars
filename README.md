# tgstars — Telegram Stars payments for Hermes

A Hermes Agent plugin that lets a Telegram bot **sell media for Telegram
Stars**: it sends the invoice, answers the checkout, and delivers the paid file.

## Why a plugin

Hermes' Telegram adapter has no payment support, and Telegram **fails a Stars
payment if `pre_checkout_query` is not answered within 10 seconds**. Only a
native handler can meet that deadline, so this plugin registers one. The agent
never blocks on it.

## Install

```bash
hermes plugins install ziololly/hermes-plugin-tgstars --ref <40-char-sha>
hermes plugins enable tgstars
```

**Requires `plugins.isolation: in_process`** (the Hermes default): the Telegram
handler factory receives the native PTB `Application`, which cannot cross a
process boundary. `hermes plugins validate` flags this as *in-process only*.

## Setup

1. In **@BotFather**, enable payments for your bot (`/mybots` → bot → Payments).
   Stars for digital goods needs no external provider token.
2. Run the Hermes Telegram gateway.

## The `tg_stars` tool

| action | purpose |
|---|---|
| `register_media` | Add a file to the vault: `media_id`, `path`, `kind`, `caption` |
| `send_invoice` | Send a Stars invoice for a `media_id` at a price in Stars |
| `status` | Report whether an invoice was paid |

Currency is `XTR` with an empty `provider_token` — that is what makes it Stars
rather than a card charge.

## Flow

```
agent: tg_stars(action="send_invoice", sub_id="telegram_7654321", media_id="vid_0207", stars=40)
  → invoice button appears in the chat
  → fan taps Pay
  → pre_checkout_query  → plugin answers OK   (must be <10s)
  → successful_payment  → plugin marks paid, logs the purchase, delivers the file,
                          and hands a turn back to the agent to continue chatting
```

## Data

Shares `fanmemory`'s database file (`plugin_db("fanmemory")`) and adds:

- `media` — the vault: `media_id`, `path`, `kind`, `caption`
- `stars_invoice` — token, subscriber, media, price, status, charge id

A paid invoice is idempotent: a repeated payment event never double-records.

## Limits

- **Telegram only.** Depends on Hermes' Telegram gateway.
- Media paths must exist at delivery time; a missing file degrades to a message.

## Licence

MIT.
