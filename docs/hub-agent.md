# Treejar Hub adapter

Noor can answer customers through Treejar Hub (hub.starec.ai) instead of Wazzup.
Hub owns the WhatsApp number, decides whose day it is (Noor answers on odd
days of the month, Dubai time), checks prices and sales rules, and sends the
message. Noor only writes the reply.

## Flow

1. Hub calls `POST /api/v1/hub/agent` with `Authorization: Bearer <HUB_AGENT_TOKEN>`.
   Events: `ping`, `suggest`; other events are acknowledged and ignored.
2. `suggest` is queued (`process_hub_suggest`, one job per customer message) and
   answered with `202 {"accepted": true}`.
3. The worker copies the Hub transcript into Noor's history (each message once,
   under `hub:<id>`; conversation tagged `inbound_channel_id = "hub"`), runs the
   normal reply pipeline and posts the reply to
   `POST <HUB_API_URL>/api/agent-api/suggestions` with `Authorization: Bearer <HUB_API_KEY>`.

## What a Hub turn never does

- sends nothing to WhatsApp (`NoopMessaging`; the outbound gate also refuses a
  conversation whose inbound channel is `hub`);
- writes nothing to Zoho Inventory or Zoho CRM (`ReadOnlyZoho`, no CRM client);
- sends no Telegram manager alert and does not pause the bot: an escalation or a
  quotation request becomes `handoff` on the reply, and Hub notifies the
  salesperson on duty and assigns the dialogue;
- gets no automatic follow-ups from Noor.

Hub rules (`conversation.rules`), discount limits (`conversation.discounts`) and
the customer record (`conversation.customerMemory`) are added to the prompt as
`[TREEJAR HUB RULES]`.

## Settings

| Variable | Meaning |
|---|---|
| `HUB_AGENT_ENABLED` | `true` to accept Hub requests (default off) |
| `HUB_AGENT_TOKEN` | key Hub sends to Noor |
| `HUB_API_KEY` | key Noor sends to Hub (`hubag_…`, shown once in Hub) |
| `HUB_API_URL` | Hub address, default `https://hub.starec.ai` |

The Hub job is not registered in test-channel restore mode (`TEST_CHANNEL_RESTORE_MODE`),
which keeps its own fixed job list.

The Wazzup path is independent: `bot_enabled` stays off while Noor works through
Hub, otherwise a customer could get two answers.

Code: `src/services/hub_agent.py`, `src/api/v1/hub_agent.py`; tests `tests/test_hub_agent.py`.
