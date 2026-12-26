"""Hub (hub.starec.ai) agent adapter: Noor answers through Hub, not Wazzup.

Hub owns the WhatsApp number. It sends the conversation to Noor
(`POST /api/v1/hub/agent`, event `suggest`), Noor runs its normal reply
pipeline and returns the text to Hub (`POST <hub>/api/agent-api/suggestions`).
Hub decides whose day it is, checks prices and rules, and sends the message.

A Hub turn must not act outside Noor: no WhatsApp sends, no Zoho writes, no
Telegram manager alerts. Those are switched off here, in one place:

* messaging goes to `NoopMessaging` (and the outbound gate would block a
  conversation whose `inbound_channel_id` is "hub" anyway);
* `create_quotation` and manager escalations are turned into a `handoff`
  flag on the reply, which Hub routes to the salesperson on duty;
* Zoho Inventory is wrapped read-only, Zoho CRM is not passed at all.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.models.conversation import Conversation
from src.models.message import Message

logger = logging.getLogger(__name__)

HUB_CHANNEL = "hub"
HUB_TURN_TIMEOUT = 150
HUB_JOB = "process_hub_suggest"
MAX_MIRRORED_MESSAGES = 60
MAX_RULES = 80
_STAFF_PREFIX = re.compile(r"^\[Message sent to the customer by[^\]]*\]:\s*", re.I)


class HubWriteBlocked(RuntimeError):
    """A Hub turn tried to write to an outside system."""


@dataclass
class HubTurn:
    """What one Hub turn is allowed to know and what it wants to hand over."""

    directives: tuple[str, ...] = ()
    handoffs: list[str] = field(default_factory=list)


_hub_turn: ContextVar[HubTurn | None] = ContextVar("hub_turn", default=None)


def current_hub_turn() -> HubTurn | None:
    return _hub_turn.get()


def record_hub_handoff(reason: str) -> bool:
    """Inside a Hub turn: remember the handoff and tell the caller to stop.

    Hub notifies the salesperson itself, so the Telegram alert and the
    escalation pause must not happen. Returns False outside a Hub turn.
    """
    turn = _hub_turn.get()
    if turn is None:
        return False
    text = " ".join(str(reason or "").split())[:200]
    if text and text not in turn.handoffs:
        turn.handoffs.append(text)
    return True


def hub_directives() -> tuple[str, ...]:
    turn = _hub_turn.get()
    return turn.directives if turn is not None else ()


class NoopMessaging:
    """Messaging stand-in for a Hub turn: nothing leaves Noor."""

    channel_id = HUB_CHANNEL

    def __init__(self) -> None:
        self.attempts: list[str] = []

    async def send_text(self, chat_id: str, text: str, **kwargs: Any) -> str:
        self.attempts.append("send_text")
        return ""

    async def send_media(self, chat_id: str, *args: Any, **kwargs: Any) -> str:
        self.attempts.append("send_media")
        return ""

    async def send_template(self, chat_id: str, *args: Any, **kwargs: Any) -> str:
        self.attempts.append("send_template")
        return ""

    async def send_typing(self, chat_id: str) -> bool:
        return True

    async def mark_read(self, chat_id: str, message_id: str) -> bool:
        return True


class ReadOnlyZoho:
    """Zoho Inventory for a Hub turn: reads pass through, writes are refused."""

    _WRITES = frozenset({"create_contact", "activate_contact", "create_sale_order"})

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        if name in self._WRITES:

            async def _blocked(*args: Any, **kwargs: Any) -> Any:
                raise HubWriteBlocked(name)

            return _blocked
        return getattr(self._client, name)


# ---------------------------------------------------------------- request


def _text(value: Any, limit: int = 4000) -> str:
    return str(value or "").strip()[:limit]


def _parse_at(value: Any, fallback: datetime) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return fallback
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _message_text(message: dict[str, Any]) -> str:
    text = _STAFF_PREFIX.sub("", _text(message.get("text")))
    media = message.get("media")
    if not text and isinstance(media, dict):
        kind = _text(media.get("kind"), 20) or "file"
        name = _text(media.get("name"), 120)
        text = f"[The customer sent a {kind}{': ' + name if name else ''}]"
    return text


def hub_phone(payload: dict[str, Any]) -> str:
    """Stable chat key for the Hub conversation: the phone, else the Hub id."""
    conversation = payload.get("conversation") or {}
    customer = conversation.get("customer") or {}
    digits = re.sub(r"\D", "", str(customer.get("phone") or ""))
    if len(digits) >= 7:
        return digits
    return f"hub-{_text(conversation.get('id'), 64)}"


def build_directives(payload: dict[str, Any]) -> tuple[str, ...]:
    """Hub rules, discount limits and customer memory as prompt directives."""
    conversation = payload.get("conversation") or {}
    out: list[str] = [
        "This chat runs through Treejar Hub. You cannot create a quotation, an "
        "order or a CRM record here. When the customer is ready for a quotation "
        "or an order, say that our manager will prepare it and reply right here.",
    ]
    rules = conversation.get("rules")
    if isinstance(rules, list):
        for rule in rules[:MAX_RULES]:
            text = _text(rule.get("text") if isinstance(rule, dict) else rule, 600)
            if text:
                out.append(f"Sales rule approved by Treejar management: {text}")
    discounts = conversation.get("discounts")
    if isinstance(discounts, dict):
        scale = [
            f"from {tier.get('from'):g} AED up to {tier.get('pct'):g}%"
            for tier in discounts.get("scale") or []
            if isinstance(tier, dict)
            and isinstance(tier.get("from"), int | float)
            and isinstance(tier.get("pct"), int | float)
            and tier.get("pct")
        ]
        if scale:
            out.append(
                "Discount limits by order total excluding VAT (never offer more; "
                "the manager confirms the final price): " + "; ".join(scale) + "."
            )
        transit = discounts.get("transit")
        steps = (
            [
                f"arrival within {step.get('days')} days: {step.get('prepay'):g}% "
                f"with 100% prepayment or {step.get('deposit'):g}% with a deposit"
                for step in transit.get("scale") or []
                if isinstance(step, dict)
                and isinstance(step.get("prepay"), int | float)
                and isinstance(step.get("deposit"), int | float)
                and step.get("prepay")
            ]
            if isinstance(transit, dict)
            else []
        )
        if steps:
            out.append(
                "Goods in transit: quote the regular price; a transit discount "
                "only if the customer asks, by days until arrival: "
                + "; ".join(steps)
                + ". No other transit discount."
            )
    memory = conversation.get("customerMemory")
    if isinstance(memory, dict):
        facts: list[str] = []
        if memory.get("returning"):
            facts.append("returning customer")
        if memory.get("segment"):
            facts.append(f"price segment {_text(memory.get('segment'), 20)}")
        debt = memory.get("debt")
        if isinstance(debt, dict) and debt.get("overdue"):
            facts.append("has an overdue balance (do not discuss amounts)")
        orders = memory.get("openOrders")
        if isinstance(orders, list) and orders:
            facts.append(f"{len(orders)} open order(s)")
        if facts:
            out.append(
                "Hub customer record (internal, do not quote): "
                + ", ".join(facts)
                + "."
            )
    return tuple(out)


async def find_or_create_conversation(
    db: AsyncSession, payload: dict[str, Any]
) -> Conversation:
    phone = hub_phone(payload)
    hub_conversation = payload.get("conversation") or {}
    result = await db.execute(
        select(Conversation)
        .where(
            Conversation.phone == phone,
            Conversation.metadata_["inbound_channel_id"].as_string() == HUB_CHANNEL,
        )
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    conv = result.scalars().first()
    if conv is None:
        conv = Conversation(
            phone=phone,
            metadata_={
                "inbound_channel_id": HUB_CHANNEL,
                "hub_conversation_id": _text(hub_conversation.get("id"), 64),
            },
        )
        db.add(conv)
        await db.flush()
    name = _text((hub_conversation.get("customer") or {}).get("name"), 120)
    if name and not _text(conv.customer_name):
        conv.customer_name = name
    return conv


async def mirror_messages(
    db: AsyncSession, conv: Conversation, messages: list[dict[str, Any]]
) -> str:
    """Copy the Hub transcript into Noor's history; return the customer's turn.

    Hub is the source of truth for what was said. Every message is stored once
    under `hub:<id>`. A colleague's reply and another bot's reply are stored as
    `assistant` turns: Noor's history builder only reads `user` and
    `assistant`, and the customer saw both the same way.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [m for m in messages if isinstance(m, dict) and m.get("id") is not None]
    rows = rows[-MAX_MIRRORED_MESSAGES:]
    keys = {f"hub:{m['id']}" for m in rows}
    existing: set[str] = set()
    if keys:
        result = await db.execute(
            select(Message.wazzup_message_id).where(Message.wazzup_message_id.in_(keys))
        )
        existing = {key for key in result.scalars().all() if key}
    pending: list[str] = []
    for message in rows:
        text = _message_text(message)
        role = "user" if message.get("role") == "customer" else "assistant"
        if role == "user":
            pending.append(text)
        else:
            pending = []
        key = f"hub:{message['id']}"
        if key in existing or not text:
            continue
        db.add(
            Message(
                conversation_id=conv.id,
                role=role,
                content=text,
                message_type="text",
                wazzup_message_id=key,
                created_at=_parse_at(message.get("at"), now),
            )
        )
        existing.add(key)
    await db.flush()
    return "\n".join(part for part in pending if part)


def _suggestion_id(conversation_id: str, message_id: Any) -> str:
    digest = hashlib.sha256(f"{conversation_id}:{message_id}".encode()).hexdigest()
    return f"noor-{digest[:16]}"


def build_suggestion(
    payload: dict[str, Any], text: str, handoffs: list[str]
) -> dict[str, Any]:
    conversation = payload.get("conversation") or {}
    trigger = payload.get("trigger") or {}
    suggestion: dict[str, Any] = {
        "id": _suggestion_id(
            _text(conversation.get("id"), 64), trigger.get("messageId")
        ),
        "type": "reply",
        "text": text,
    }
    if trigger.get("manual") is not True:
        suggestion["auto"] = True
    if handoffs:
        suggestion["handoff"] = {"reason": "; ".join(handoffs)[:200]}
    return suggestion


async def generate_reply(
    db: AsyncSession, redis: Any, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Run Noor's reply pipeline for one Hub `suggest`; return a suggestion."""
    from src.integrations.inventory.zoho_inventory import ZohoInventoryClient
    from src.llm.engine import process_message
    from src.rag.embeddings import EmbeddingEngine
    from src.services.chat import _format_for_whatsapp

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    conv = await find_or_create_conversation(db, payload)
    combined_text = await mirror_messages(db, conv, messages)
    await db.commit()
    if not combined_text.strip():
        return None

    turn = HubTurn(directives=build_directives(payload))
    token = _hub_turn.set(turn)
    messaging = NoopMessaging()
    try:
        async with ZohoInventoryClient(redis_client=redis) as zoho_client:
            response = await asyncio.wait_for(
                process_message(
                    conversation_id=conv.id,
                    combined_text=combined_text,
                    db=db,
                    redis=redis,
                    embedding_engine=EmbeddingEngine(),
                    zoho_client=ReadOnlyZoho(zoho_client),  # type: ignore[arg-type]
                    crm_client=None,
                    messaging_client=messaging,  # type: ignore[arg-type]
                    source_message_id=None,
                ),
                timeout=HUB_TURN_TIMEOUT,
            )
    finally:
        _hub_turn.reset(token)
    await db.commit()
    if messaging.attempts:
        logger.warning("Hub turn tried to send via WhatsApp: %s", messaging.attempts)
    if str(getattr(response, "model", "") or "").endswith("|error"):
        # The model call failed and the engine substituted its stock apology.
        # In WhatsApp that apology is the lesser evil; in Hub it would sit next
        # to a working agent's answer or be auto-sent, so stay silent instead.
        logger.warning("Hub turn failed in the engine; no suggestion sent")
        return None
    text = _format_for_whatsapp(str(getattr(response, "text", "") or "")).strip()
    if not text:
        return None
    return build_suggestion(payload, text, turn.handoffs)


async def push_to_hub(payload: dict[str, Any], suggestion: dict[str, Any]) -> bool:
    conversation = payload.get("conversation") or {}
    trigger = payload.get("trigger") or {}
    base = settings.hub_api_url.rstrip("/")
    body: dict[str, Any] = {
        "conversationId": conversation.get("id"),
        "suggestions": [suggestion],
    }
    if trigger.get("messageId") is not None:
        body["messageId"] = trigger.get("messageId")
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{base}/api/agent-api/suggestions",
            json=body,
            headers={"Authorization": f"Bearer {settings.hub_api_key}"},
        )
    if response.status_code >= 400:
        logger.warning("Hub refused the suggestion: status=%s", response.status_code)
        return False
    return True


async def process_hub_suggest(ctx: dict[str, Any], payload: dict[str, Any]) -> str:
    """ARQ job: answer one Hub `suggest` and post the reply back to Hub."""
    from src.core.database import async_session_factory

    if not settings.hub_agent_enabled or not settings.hub_api_key:
        return "disabled"
    async with async_session_factory() as db:
        try:
            suggestion = await generate_reply(db, ctx["redis"], payload)
        except TimeoutError:
            logger.error("Hub turn timed out")
            return "timeout"
        except Exception:
            logger.exception("Hub turn failed")
            await db.rollback()
            return "failed"
    if suggestion is None:
        return "empty"
    return "sent" if await push_to_hub(payload, suggestion) else "refused"
