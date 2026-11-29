from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from arq import Retry
from pydantic import ValidationError
from sqlalchemy import DateTime, Float, and_, case, cast, exists, func, or_, select
from sqlalchemy.sql.selectable import Exists

from src.core.config import settings
from src.core.database import async_session_factory
from src.dialogue.decision_state import clear_assistant_proposal
from src.integrations.crm.zoho_crm import ZohoCRMClient
from src.integrations.inventory.zoho_inventory import ZohoInventoryClient
from src.integrations.messaging.wazzup import WazzupProvider
from src.integrations.notifications.escalation import notify_manager_escalation
from src.integrations.zoho_oauth import ZohoOAuthError
from src.llm.conversation_summary import should_enqueue_conversation_summary_refresh
from src.llm.engine import ProductMediaPayload, process_message
from src.llm.response_runtime import dedupe_product_media
from src.models.admin_action_audit import AdminActionAudit
from src.models.conversation import Conversation
from src.models.conversation_summary import ConversationSummary
from src.models.escalation import Escalation
from src.models.message import (
    Message,
    message_created_at_from_wazzup,
    message_created_at_now,
)
from src.models.outbound_message import OutboundMessageAudit
from src.models.shadow_webhook_event import ShadowWebhookEvent
from src.models.system_config import SystemConfig
from src.rag.embeddings import EmbeddingEngine
from src.schemas.webhook import WazzupIncomingMessage
from src.services.chat_latency import (
    CHAT_LATENCY_EVENT,
    ChatLatencyTrace,
    format_chat_latency,
)
from src.services.customer_identity import (
    apply_source_attribution_metadata,
    extract_inbound_source_attribution,
)
from src.services.customer_language import is_arabic_customer_language
from src.services.escalation_state import (
    should_pause_bot_for_escalation,
    should_send_escalation_fallback,
)
from src.services.inbound_batch import (
    INBOUND_BATCH_QUARANTINE_PREFIX,
    WAZZUP_SYSTEM_AUTO_REPLY_SUBSTRING,
    has_queued_manager_message,
    inbound_chat_reference,
    inbound_execution_key,
    inbound_grace_key,
    inbound_lock_key,
    inbound_processing_key,
    inbound_queue_key,
    is_inbound_chat_reference,
    is_wazzup_system_auto_reply,
    wait_for_inbound_quiet,
)
from src.services.inbound_channels import update_conversation_inbound_channel
from src.services.inbound_media import (
    CustomerMediaNote,
    is_customer_media,
    read_customer_media,
)
from src.services.outbound_audit import (
    deterministic_crm_message_id,
    find_noor_outbound_audit_matches,
    product_media_crm_message_ids,
    resolve_quoted_product_skus,
    send_wazzup_media_with_audit,
    send_wazzup_text_with_audit,
)
from src.services.proposal_followup import record_customer_reply
from src.services.public_media import build_signed_product_image_url
from src.services.runtime_execution_evidence import (
    record_runtime_turn_evidence,
    snapshot_runtime_inventory,
)
from src.services.runtime_monitoring import (
    INBOUND_BATCH_FAILURES_KEY,
    ZOHO_OAUTH_FAILURES_KEY,
)

logger = logging.getLogger(__name__)

# Maximum time to wait for LLM response (seconds)
LLM_TIMEOUT = 120
TYPING_REFRESH_INTERVAL_SECONDS = 4.0
INBOUND_BATCH_MAX_TRIES = 3
INBOUND_BATCH_LOCK_TTL_SECONDS = 660
INBOUND_EXECUTION_STARTED = "started"
INBOUND_EXECUTION_COMPLETED = "completed"
_INBOUND_BATCH_FAILURE_HISTORY_LIMIT = 1000
_ZOHO_OAUTH_FAILURE_HISTORY_LIMIT = 1000
_RELEASE_INBOUND_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""
_RELEASE_OR_CONTINUE_INBOUND_SCRIPT = """
if redis.call("get", KEYS[1]) ~= ARGV[1] then
    return -1
end
if redis.call("llen", KEYS[2]) > 0 then
    redis.call("expire", KEYS[1], ARGV[2])
    return 1
end
redis.call("del", KEYS[1])
return 0
"""
_FINALIZE_INBOUND_BATCH_SCRIPT = """
redis.call("del", KEYS[1])
return redis.call("expire", KEYS[2], ARGV[1])
"""

VOICE_TRANSCRIPTION_TOO_LARGE_MARKER = (
    "[System: Unreadable voice message (file too large)]"
)
VOICE_TRANSCRIPTION_ERROR_MARKER = (
    "[System: Unreadable voice message (error during processing)]"
)
VOICE_FALLBACK_MODEL = "voice_fallback"
VOICE_FALLBACK_EN = (
    "Sorry, I couldn't understand the voice message. Could you please type it instead?"
)
VOICE_FALLBACK_AR = "عذراً، لم أتمكن من فهم الرسالة الصوتية. هل يمكنك كتابتها من فضلك؟"


@dataclass(frozen=True, slots=True)
class _AudioProcessingResult:
    url: str
    transcription: str
    failed: bool = False
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost: float | None = None
    model: str | None = None
    total_tokens: int | None = None
    duration_seconds: float | None = None
    request_duration_seconds: float | None = None
    generation_id: str | None = None


class InboundBatchTerminalError(RuntimeError):
    """A batch failure that should be quarantined without ordinary retries."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(kind)


_VOICE_AUDIT_MAX_RECORDS = 16
_VOICE_AUDIT_MAX_ID_LENGTH = 256
_VOICE_AUDIT_MAX_MODEL_LENGTH = 128


def _bounded_voice_audit_value(value: str | None, *, max_length: int) -> str | None:
    if value is None or len(value) <= max_length:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    prefix_length = max_length - len(digest) - 1
    return f"{value[:prefix_length]}:{digest}"


def _voice_fallback_text(language: str | None) -> str:
    return VOICE_FALLBACK_AR if language == "ar" else VOICE_FALLBACK_EN


def _voice_fallback_crm_message_id(
    conversation_id: object,
    message_ids: Sequence[str],
) -> str:
    stable_ids = sorted({message_id for message_id in message_ids if message_id})
    return deterministic_crm_message_id(
        "voice-fallback",
        conversation_id,
        *(stable_ids or ["missing-source"]),
    )


def _record_voice_transcription_audit(
    conversation: Any,
    audio_results: Mapping[str, _AudioProcessingResult],
) -> None:
    successful_results = [
        (message_id, result)
        for message_id, result in sorted(audio_results.items())
        if not result.failed
    ][:_VOICE_AUDIT_MAX_RECORDS]
    records = [
        {
            "message_id": _bounded_voice_audit_value(
                message_id,
                max_length=_VOICE_AUDIT_MAX_ID_LENGTH,
            ),
            "model": _bounded_voice_audit_value(
                result.model,
                max_length=_VOICE_AUDIT_MAX_MODEL_LENGTH,
            ),
            "generation_id": _bounded_voice_audit_value(
                result.generation_id,
                max_length=_VOICE_AUDIT_MAX_ID_LENGTH,
            ),
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "total_tokens": result.total_tokens,
            "cost": result.cost,
            "duration_seconds": result.duration_seconds,
            "request_duration_seconds": result.request_duration_seconds,
        }
        for message_id, result in successful_results
    ]
    if not records:
        return
    metadata = dict(getattr(conversation, "metadata_", None) or {})
    metadata["voice_transcription_audit"] = {
        "schema_version": 1,
        "records": records,
    }
    conversation.metadata_ = metadata


def _inbound_batch_id(raw_messages: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for raw_message in raw_messages:
        digest.update(raw_message.encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()[:24]


def _bot_reply_crm_message_id(
    *,
    conversation_id: object,
    source_message_id: str | None,
    combined_text: str,
) -> str:
    stable_source = (
        source_message_id
        or hashlib.sha256(combined_text.encode("utf-8")).hexdigest()[:16]
    )
    return deterministic_crm_message_id(
        "bot",
        conversation_id,
        stable_source,
    )


async def _record_zoho_oauth_failure(
    redis: Any,
    *,
    batch_id: str,
    attempt: int,
    error: ZohoOAuthError,
    failed_at: datetime,
) -> None:
    record = {
        "attempt": attempt,
        "batch_id": batch_id,
        "error_kind": error.kind,
        "failed_at": failed_at.isoformat(),
        "retryable": error.retryable,
    }
    try:
        await redis.rpush(
            ZOHO_OAUTH_FAILURES_KEY,
            json.dumps(record, sort_keys=True),
        )
        await redis.ltrim(
            ZOHO_OAUTH_FAILURES_KEY,
            -_ZOHO_OAUTH_FAILURE_HISTORY_LIMIT,
            -1,
        )
    except Exception:
        logger.exception(
            "Could not record sanitized Zoho OAuth failure: batch_id=%s",
            batch_id,
        )


async def _record_inbound_batch_failure(
    redis: Any,
    *,
    batch_id: str,
    attempt: int,
    error_kind: str,
    message_count: int,
    retryable: bool,
    failed_at: datetime,
) -> None:
    record = {
        "attempt": attempt,
        "batch_id": batch_id,
        "error_kind": error_kind,
        "failed_at": failed_at.isoformat(),
        "message_count": message_count,
        "retryable": retryable,
        "status": "terminal",
    }
    try:
        await redis.rpush(
            INBOUND_BATCH_FAILURES_KEY,
            json.dumps(record, sort_keys=True),
        )
        await redis.ltrim(
            INBOUND_BATCH_FAILURES_KEY,
            -_INBOUND_BATCH_FAILURE_HISTORY_LIMIT,
            -1,
        )
    except Exception:
        logger.exception(
            "Could not record sanitized inbound batch failure: batch_id=%s",
            batch_id,
        )


async def _store_inbound_quarantine(
    redis: Any,
    *,
    batch_id: str,
    raw_messages: Sequence[str],
) -> str:
    quarantine_key = f"{INBOUND_BATCH_QUARANTINE_PREFIX}{batch_id}"
    quarantine_payload = json.dumps(
        {
            "batch_id": batch_id,
            "raw_messages": list(raw_messages),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    stored = await redis.set(
        quarantine_key,
        quarantine_payload,
        ex=settings.inbound_batch_quarantine_ttl_seconds,
        nx=True,
    )
    if stored is not True:
        await redis.expire(
            quarantine_key,
            settings.inbound_batch_quarantine_ttl_seconds,
        )
    return quarantine_key


# tj-uz6j.7. Tools whose effects are recorded state the next turn re-reads.
# A reply built only on these may be withdrawn when newer customer messages
# arrived while it was generated; anything that reached a person or a system
# of record (quotation, deal, escalation, referral, feedback) may not.
_SUPERSEDABLE_TOOL_NAMES = frozenset(
    {
        "search_products",
        "get_stock",
        "recommend_products",
        "lookup_customer",
        "check_order_status",
        "update_language",
        "advance_stage",
        "record_customer_requirements",
        "record_customer_intent",
    }
)
# Bounds the merge: a batch this large is answered even if the customer is
# still typing, so a steady stream of messages cannot starve the reply.
MAX_SUPERSEDED_BATCH_MESSAGES = 5


async def _newer_customer_messages_waiting(redis: Any, queue_token: str) -> bool:
    try:
        pending = await redis.llen(inbound_queue_key(queue_token))
    except Exception:
        logger.warning("Could not inspect inbound queue before reply", exc_info=True)
        return False
    return isinstance(pending, int) and pending > 0


async def _queued_manager_message_waiting(redis: Any, queue_token: str) -> bool:
    try:
        pending = await redis.llen(inbound_queue_key(queue_token))
        if isinstance(pending, bool) or not isinstance(pending, int) or pending <= 0:
            return False
        queued = await redis.lrange(inbound_queue_key(queue_token), 0, -1)
    except Exception:
        logger.warning(
            "Could not inspect inbound queue for manager takeover",
            exc_info=True,
        )
        return False
    return has_queued_manager_message(queued or [])


def _shadow_manager_echo_exists(conv_id: UUID) -> Exists:
    # Delivery/read callbacks may first arrive after a reset or manual release.
    # Compare both first receipt and Wazzup's original message time in UTC.
    stamp = ShadowWebhookEvent.provider_timestamp
    provider_at = case(
        (
            stamp.op("~")(r"^[0-9]{10}(\.[0-9]+)?$"),
            func.to_timestamp(cast(stamp, Float)),
        ),
        (
            func.pg_input_is_valid(stamp, "timestamptz"),
            cast(stamp, DateTime(timezone=True)),
        ),
    )
    # The router also sends minute buckets with a millisecond sequence, e.g.
    # 07:47:00.002Z received at 07:47:37. An event can be ruled out only
    # when the entire provider minute precedes release; receipt is still exact.
    provider_end = case(
        (
            stamp.like("%:00.___Z"),
            func.date_trunc("minute", provider_at)
            + timedelta(minutes=1, microseconds=-1),
        ),
        else_=provider_at,
    )
    event_at = func.least(
        ShadowWebhookEvent.created_at, func.timezone("UTC", provider_end)
    )
    reset = Conversation.metadata_["reset_at"].as_string()
    reset_at = case(
        (
            func.pg_input_is_valid(reset, "timestamptz"),
            func.timezone("UTC", cast(reset, DateTime(timezone=True))),
        ),
    )
    # These are the persisted release events from the admin conversation
    # editor, escalation close, and Telegram reply/order-decision paths.
    # Other conversation updates must not move the ownership boundary.
    resumed_status = AdminActionAudit.after["escalation_status"].as_string()
    admin_resumed = (
        select(func.max(AdminActionAudit.created_at))
        .where(
            AdminActionAudit.entity_type == "conversation",
            AdminActionAudit.entity_id == str(conv_id),
            AdminActionAudit.action == "conversation.update",
            resumed_status.in_(("none", "resolved")),
            or_(
                AdminActionAudit.before["escalation_status"].as_string()
                != resumed_status,
                and_(
                    AdminActionAudit.before["status"].as_string() != "active",
                    AdminActionAudit.after["status"].as_string() == "active",
                ),
            ),
        )
        .scalar_subquery()
    )
    escalation_resolved = (
        select(func.max(Escalation.updated_at))
        .where(
            Escalation.conversation_id == conv_id,
            Escalation.status.in_(("none", "resolved")),
        )
        .scalar_subquery()
    )
    telegram_resolved = (
        select(func.max(Message.created_at))
        .where(
            Message.conversation_id == conv_id,
            Message.role == "assistant",
            Message.model.in_(("manager_reply", "manager_decision")),
        )
        .scalar_subquery()
    )
    ownership_start = func.greatest(
        Conversation.created_at,
        reset_at,
        func.timezone("UTC", admin_resumed),
        escalation_resolved,
        telegram_resolved,
    )
    return exists(
        select(1).where(
            ShadowWebhookEvent.chat_id == Conversation.phone,
            ShadowWebhookEvent.channel_id
            == Conversation.metadata_["inbound_channel_id"].as_string(),
            ShadowWebhookEvent.created_at >= Conversation.created_at,
            event_at >= ownership_start,
            ShadowWebhookEvent.is_echo.is_(True),
            ShadowWebhookEvent.status.in_(("sent", "delivered", "read")),
            or_(
                ShadowWebhookEvent.text.is_not(None),
                ShadowWebhookEvent.content_uri.is_not(None),
            ),
            or_(
                ShadowWebhookEvent.text.is_(None),
                ~ShadowWebhookEvent.text.ilike(
                    f"%{WAZZUP_SYSTEM_AUTO_REPLY_SUBSTRING}%"
                ),
            ),
            ~exists(
                select(1).where(
                    OutboundMessageAudit.provider_message_id
                    == ShadowWebhookEvent.message_id
                )
            ),
        )
    )


async def _manager_takeover_active(
    redis: Any,
    db: Any,
    *,
    queue_token: str,
    conv: Any,
) -> bool:
    """Return True if a human manager took over while the current turn was running."""
    if getattr(conv, "escalation_status", None) == "manual_takeover":
        return True
    if await _queued_manager_message_waiting(redis, queue_token):
        return True
    conv_id = getattr(conv, "id", None)
    if conv_id is not None:
        try:
            fresh_status = await db.scalar(
                select(
                    case(
                        (
                            or_(
                                Conversation.escalation_status == "manual_takeover",
                                _shadow_manager_echo_exists(conv_id),
                            ),
                            "manual_takeover",
                        ),
                        else_=Conversation.escalation_status,
                    )
                ).where(Conversation.id == conv_id)
            )
            if fresh_status == "manual_takeover":
                return True
        except Exception:
            logger.debug(
                "Could not recheck conversation escalation_status before send",
                exc_info=True,
            )
    return False


def _record_manual_takeover(
    conv: Conversation, *, manager_message_at: datetime | None = None
) -> None:
    """Cancel outstanding bot actions when a human owns the conversation."""
    conv.escalation_status = "manual_takeover"
    metadata = clear_assistant_proposal(
        conv.metadata_ if isinstance(conv.metadata_, dict) else None
    )
    if manager_message_at is not None:
        metadata["last_manager_message_at"] = manager_message_at.isoformat()
    metadata.pop("pending_quotation", None)
    metadata.pop(_PROVIDER_CAPACITY_NOTICE_KEY, None)
    conv.metadata_ = metadata


_RUNTIME_MANAGER_ALERT_METADATA_KEYS = (
    "wholesale_handoff_notified_at",
    "non_sales_team_notice",
    "team_followup_notice",
    "team_followup_quote_notice",
)
_PROVIDER_CAPACITY_NOTICE_KEY = "provider_capacity_notice"
_PROVIDER_SPENDING_REASON = (
    "OpenRouter declined this reply because of a spending limit. "
    "Check the conversation and reply to the customer's outstanding request."
)
_LEGACY_PROVIDER_CAPACITY_REASON = (
    "OpenRouter temporarily rejected this turn because its "
    "in-flight budget was exhausted. Review the existing "
    "conversation and follow up if the request is still open."
)


async def _notify_provider_capacity_followup(
    conv: Conversation, db: Any, combined_text: str, notice: dict[str, Any]
) -> None:
    if notice.get("manager_notified"):
        return
    if await notify_manager_escalation(
        conversation=conv,
        reason=_PROVIDER_SPENDING_REASON,
        recent_messages=[combined_text],
        db=db,
        pause_bot=False,
        reuse_open_reasons=(
            _PROVIDER_SPENDING_REASON,
            _LEGACY_PROVIDER_CAPACITY_REASON,
        ),
    ):
        conv.metadata_ = {
            **(conv.metadata_ or {}),
            _PROVIDER_CAPACITY_NOTICE_KEY: {**notice, "manager_notified": True},
        }
        await db.commit()


def _snapshot_manager_alert_state(conv: Any) -> tuple[str, dict[str, Any]]:
    status = str(getattr(conv, "escalation_status", "") or "")
    metadata = getattr(conv, "metadata_", None)
    alert_markers = (
        {
            key: metadata[key]
            for key in _RUNTIME_MANAGER_ALERT_METADATA_KEYS
            if key in metadata
        }
        if isinstance(metadata, Mapping)
        else {}
    )
    return status, alert_markers


def _reply_may_be_superseded(
    llm_response: Any,
    message_count: int,
    *,
    escalation_mutated: bool = False,
) -> bool:
    """A generated reply that newer messages may replace instead of following.

    Two customer messages sent seconds apart ("of course", then "4") used to
    get two replies: the first answered without the second, and the second
    answered a conversation whose last reply already missed it. When the
    customer wrote again while the reply was generated, and the reply's run
    changed nothing but re-readable state, it is withdrawn and its messages
    are answered together with the new ones in one reply.
    """

    if escalation_mutated or message_count >= MAX_SUPERSEDED_BATCH_MESSAGES:
        return False
    if any(
        name not in _SUPERSEDABLE_TOOL_NAMES
        for name in getattr(llm_response, "failed_turn_tool_names", ())
    ):
        return False
    traces = getattr(llm_response, "tool_traces", ()) or ()
    return all(
        getattr(trace, "tool_name", None) in _SUPERSEDABLE_TOOL_NAMES
        for trace in traces
    )


def _decode_redis_message(raw: str | bytes) -> str:
    return raw if isinstance(raw, str) else raw.decode()


async def _claim_inbound_messages(
    redis: Any,
    *,
    queue_key: str,
    processing_key: str,
) -> list[str]:
    """Recover an interrupted batch and atomically move newly queued messages."""
    existing = await redis.lrange(processing_key, 0, -1)
    raw_messages = [_decode_redis_message(raw) for raw in existing]
    if raw_messages:
        return raw_messages

    while True:
        raw = await redis.lmove(queue_key, processing_key, "LEFT", "RIGHT")
        if raw is None:
            break
        raw_messages.append(_decode_redis_message(raw))
    return raw_messages


async def _release_inbound_lock(
    redis: Any,
    *,
    lock_key: str,
    owner_token: str,
) -> bool:
    released = await redis.eval(
        _RELEASE_INBOUND_LOCK_SCRIPT,
        1,
        lock_key,
        owner_token,
    )
    return bool(released)


async def _release_or_continue_inbound_lock(
    redis: Any,
    *,
    lock_key: str,
    queue_key: str,
    owner_token: str,
) -> int:
    result = await redis.eval(
        _RELEASE_OR_CONTINUE_INBOUND_SCRIPT,
        2,
        lock_key,
        queue_key,
        owner_token,
        str(INBOUND_BATCH_LOCK_TTL_SECONDS),
    )
    return int(result)


def _normalize_execution_state(raw: Any) -> str | None:
    if isinstance(raw, bytes):
        return raw.decode()
    return raw if isinstance(raw, str) else None


async def _begin_inbound_side_effects(redis: Any, batch_id: str) -> None:
    """Claim the at-most-once boundary before LLM or provider side effects."""
    execution_key = inbound_execution_key(batch_id)
    claimed = await redis.set(
        execution_key,
        INBOUND_EXECUTION_STARTED,
        nx=True,
    )
    if claimed is True:
        return

    state = _normalize_execution_state(await redis.get(execution_key))
    if state == INBOUND_EXECUTION_COMPLETED:
        raise InboundBatchTerminalError("already_completed")
    raise InboundBatchTerminalError("uncertain_replay")


async def _mark_inbound_execution_completed(redis: Any, batch_id: str) -> None:
    await redis.set(
        inbound_execution_key(batch_id),
        INBOUND_EXECUTION_COMPLETED,
    )


async def _finalize_inbound_batch(
    redis: Any,
    *,
    processing_key: str,
    batch_id: str,
) -> None:
    """Atomically remove the durable copy and bound its terminal guard."""
    await redis.eval(
        _FINALIZE_INBOUND_BATCH_SCRIPT,
        2,
        processing_key,
        inbound_execution_key(batch_id),
        str(settings.inbound_batch_quarantine_ttl_seconds),
    )


# WhatsApp Formatting Regexes
WHATSAPP_HEADERS_RE = re.compile(
    r"^#{1,6}\s*\*{0,3}\s*(.+?)\s*\*{0,3}\s*$", flags=re.MULTILINE
)
WHATSAPP_BOLD_RE = re.compile(r"\*{2,3}(.*?)\*{2,3}")
WHATSAPP_INLINE_CODE_RE = re.compile(r"(?<!`)(`)([^`]+)\1(?!`)")
WHATSAPP_IMG_RE = re.compile(r"!\[(.*?)\]\((.*?)\)")
WHATSAPP_LINK_RE = re.compile(r"\[(.*?)\]\((.*?)\)")
# Matches a markdown table separator row: | --- | --- | or |:---:|:---|
WHATSAPP_TABLE_SEP_RE = re.compile(
    r"^\|?[\s:]*-{2,}[\s:]*(\|[\s:]*-{2,}[\s:]*)+\|?\s*$"
)
WHATSAPP_HR_RE = re.compile(r"^\s*-{3,}\s*$", flags=re.MULTILINE)
WHATSAPP_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _convert_markdown_table(text: str) -> str:
    """Detect Markdown tables and convert them into key-value lists.

    A Markdown table is identified by:
    - A header row with pipes: | Col1 | Col2 |
    - A separator row: | --- | --- |
    - One or more data rows: | val1 | val2 |

    Converted into:
    *Col1:* val1
    *Col2:* val2
    (blank line between rows)
    """
    lines = text.split("\n")
    result: list[str] = []
    i = 0

    while i < len(lines):
        # Look for a separator row to identify a table
        if i >= 1 and WHATSAPP_TABLE_SEP_RE.match(lines[i]):
            # Header is the line before the separator
            header_line = lines[i - 1]
            headers = [h.strip() for h in header_line.strip().strip("|").split("|")]
            headers = [h for h in headers if h]

            if not headers:
                result.append(lines[i])
                i += 1
                continue

            # Remove the header line we already added to result
            if result and result[-1] == lines[i - 1]:
                result.pop()

            # Skip the separator row
            i += 1

            # Process data rows
            data_rows: list[str] = []
            while (
                i < len(lines)
                and "|" in lines[i]
                and not lines[i].strip().startswith("#")
            ):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                row_parts: list[str] = []
                for col_idx, cell in enumerate(cells):
                    if col_idx < len(headers) and cell:
                        row_parts.append(f"*{headers[col_idx]}:* {cell}")
                if row_parts:
                    data_rows.append("\n".join(row_parts))
                i += 1

            result.append("\n\n".join(data_rows))
        else:
            result.append(lines[i])
            i += 1

    return "\n".join(result)


def _format_for_whatsapp(text: str) -> str:
    """Convert standard Markdown from LLM into WhatsApp-native formatting.

    WhatsApp supports: *bold*, _italic_, ~strikethrough~, ```monospace```
    """
    if not text:
        return text

    # 0. Markdown tables -> key-value lists (must run first, line-based)
    text = _convert_markdown_table(text)

    # 1. Headers: ### Title or ### **Title** -> *Title*
    text = WHATSAPP_HEADERS_RE.sub(r"*\1*", text)

    # 2. Bold/Italic-Bold: ***text*** or **text** -> *text*
    text = WHATSAPP_BOLD_RE.sub(r"*\1*", text)

    # 3. Inline Code: `text` -> ```text```
    text = WHATSAPP_INLINE_CODE_RE.sub(r"```\2```", text)

    # 4. Image markdown: ![alt](url) -> alt
    text = WHATSAPP_IMG_RE.sub(r"\1", text)

    # 5. Links: [text](url) -> text: url
    text = WHATSAPP_LINK_RE.sub(r"\1: \2", text)

    # 6. B11: Horizontal rules --- -> empty line
    text = WHATSAPP_HR_RE.sub("", text)

    # 7. Collapse 3+ consecutive newlines into 2
    text = WHATSAPP_MULTI_NEWLINE_RE.sub("\n\n", text)

    # 8. Final cleanup: strip any remaining ** or *** (e.g. nested bold from LLM)
    text = text.replace("***", "").replace("**", "")

    return text


# Cooldown for re-notifying the manager (seconds)
_ESCALATION_RENOTIFY_COOLDOWN = 300  # 5 minutes
_ESCALATION_REPEAT_SUPPRESSION_SECONDS = 30 * 60


def _normalize_escalation_repeat_text(value: str) -> str:
    return " ".join(value.split()).strip()


def _build_escalation_repeat_key(conversation_id: Any, combined_text: str = "") -> str:
    """Key for suppressing repeat canned fallback messages to the customer on WhatsApp.

    Once acknowledged, subsequent messages from the customer while an escalation
    is pending/active do not trigger duplicate canned replies; the customer's text
    is saved and forwarded to the manager in Telegram.
    """
    return f"escalation_repeat:{conversation_id}"


async def _enqueue_summary_refresh_if_needed(
    redis: Any,
    db: Any,
    conversation_id: Any,
) -> None:
    total_messages_result = await db.execute(
        select(func.count(Message.id)).where(Message.conversation_id == conversation_id)
    )
    total_messages = int(total_messages_result.scalar_one())

    summary_result = await db.execute(
        select(ConversationSummary.id).where(
            ConversationSummary.conversation_id == conversation_id
        )
    )
    has_summary = summary_result.scalar_one_or_none() is not None

    if should_enqueue_conversation_summary_refresh(total_messages, has_summary):
        await redis.enqueue_job("refresh_conversation_summary", str(conversation_id))


async def _handle_escalation_fallback(
    conv: Any,
    combined_text: str,
    wazzup: WazzupProvider,
    redis: Any,
    db: Any,
) -> None:
    """Send a contextual fallback to client + re-notify manager with cooldown.

    Called when a client message arrives while escalation is active.
    Instead of silently saving the message, we:
      1. Send a brief acknowledgement to the client (in their language).
      2. Save the fallback as an assistant message in DB.
      3. Re-notify the manager in Telegram (with 5-min cooldown to prevent spam).
    """
    repeat_key = _build_escalation_repeat_key(conv.id, combined_text)
    client_already_acknowledged = bool(await redis.get(repeat_key))

    # 1. Client fallback — contextual ack (sent once per conversation window to avoid spam)
    if not client_already_acknowledged:
        if is_arabic_customer_language(getattr(conv, "language", "en")):
            fallback = (
                "شكراً لتواصلك! 🙏\n"
                "تم إبلاغ المدير بطلبك وسيتواصل معك قريباً.\n"
                "يرجى الانتظار قليلاً."
            )
        else:
            fallback = (
                "Thank you for your message! 🙏\n"
                "A manager has been notified and will get back to you shortly.\n"
                "Please bear with us."
            )

        await send_wazzup_text_with_audit(
            db,
            provider=wazzup,
            conversation_id=conv.id,
            chat_id=conv.phone,
            text=fallback,
            source="escalation_fallback",
            crm_message_id=deterministic_crm_message_id(
                "fallback",
                conv.id,
                hashlib.sha256(combined_text.encode("utf-8")).hexdigest()[:16],
            ),
        )

        # Save fallback as assistant message
        fb_msg = Message(
            conversation_id=conv.id,
            role="assistant",
            content=fallback,
            model="fallback",
            created_at=message_created_at_now(),
        )
        db.add(fb_msg)
        await db.commit()
        await redis.setex(repeat_key, _ESCALATION_REPEAT_SUPPRESSION_SECONDS, "1")
    else:
        logger.info(
            "Suppressing duplicate escalation fallback to client: chat_ref=%s",
            inbound_chat_reference(conv.phone),
        )

    # 2. Re-notify manager (with cooldown)
    cooldown_key = f"escalation_renotify:{conv.id}"
    already_notified = await redis.get(cooldown_key)
    if not already_notified:
        await redis.setex(cooldown_key, _ESCALATION_RENOTIFY_COOLDOWN, "1")
        client: Any = None
        try:
            from src.integrations.notifications.telegram import TelegramClient

            client = TelegramClient(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_chat_id,
            )
            phone_display = (
                conv.phone if conv.phone.startswith("+") else f"+{conv.phone}"
            )
            # R3-1: HTML-escape client text to prevent Telegram API 400 errors
            safe_text = (
                combined_text[:200]
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            await client.send_message(
                f"⚠️ <b>Customer is writing again</b> (escalation active)\n\n"
                f'📞 <a href="tel:{phone_display}">{phone_display}</a>\n'
                f"💬 <i>{safe_text}</i>"
            )
        except Exception:
            logger.exception(
                "Failed to re-notify manager: chat_ref=%s",
                inbound_chat_reference(conv.phone),
            )
        finally:
            if client is not None:
                aclose = getattr(client, "aclose", None) or getattr(
                    client, "close", None
                )
                if callable(aclose):
                    res = aclose()
                    if inspect.isawaitable(res):
                        await res


_MANUAL_TAKEOVER_STALE_SECONDS = 7200  # 2 hours without a manager reply
_MANUAL_TAKEOVER_RENOTIFY_COOLDOWN = 1800  # 30 minutes between Telegram reminders


async def _notify_stale_manual_takeover_followup(
    conv: Any,
    combined_text: str,
    redis: Any,
) -> None:
    """Alert managers in Telegram if a customer returns to a stale manual_takeover chat.

    Keeps Noor 100% silent on WhatsApp while ensuring warm returning leads (e.g. a
    customer writing 'No one came back to me' hours or days after a manager promised
    a quote) never go unnoticed in Wazzup.
    """
    if not combined_text or not combined_text.strip() or redis is None:
        return
    metadata = getattr(conv, "metadata_", None)
    if not isinstance(metadata, dict):
        return
    raw_last_mgr = metadata.get("last_manager_message_at")
    if not isinstance(raw_last_mgr, str) or not raw_last_mgr.strip():
        return
    try:
        last_mgr_dt = datetime.fromisoformat(raw_last_mgr.replace("Z", "+00:00"))
        if last_mgr_dt.tzinfo is None:
            last_mgr_dt = last_mgr_dt.replace(tzinfo=UTC)
    except ValueError:
        return

    silence_seconds = (datetime.now(UTC) - last_mgr_dt).total_seconds()
    if silence_seconds < _MANUAL_TAKEOVER_STALE_SECONDS:
        return

    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return

    cooldown_key = f"manual_takeover_renotify:{conv.id}"
    try:
        if await redis.get(cooldown_key):
            return
        await redis.setex(cooldown_key, _MANUAL_TAKEOVER_RENOTIFY_COOLDOWN, "1")
    except Exception:
        logger.warning(
            "Redis cooldown check failed in _notify_stale_manual_takeover_followup",
            exc_info=True,
        )
        return

    client: Any = None
    try:
        from src.integrations.notifications.telegram import TelegramClient

        client = TelegramClient(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
        )
        phone_raw = str(getattr(conv, "phone", "") or "")
        phone_display = phone_raw if phone_raw.startswith("+") else f"+{phone_raw}"
        safe_text = (
            combined_text[:200]
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        hours = silence_seconds / 3600.0
        await client.send_message(
            f"⚠️ <b>Customer returned to manager-handled chat</b> "
            f"(no manager reply for {hours:.1f}h)\n\n"
            f'📞 <a href="tel:{phone_display}">{phone_display}</a>\n'
            f"💬 <i>{safe_text}</i>"
        )
    except Exception:
        logger.exception(
            "Failed to alert manager on stale manual_takeover follow-up: chat_ref=%s",
            inbound_chat_reference(str(getattr(conv, "phone", ""))),
        )
    finally:
        if client is not None:
            aclose = getattr(client, "aclose", None) or getattr(client, "close", None)
            if callable(aclose):
                res = aclose()
                if inspect.isawaitable(res):
                    await res


async def _send_deferred_product_media(
    db: Any,
    *,
    provider: Any,
    conversation_id: Any,
    chat_id: str,
    source_message_id: str | None,
    follow_up_suppressed: bool,
    media_items: Sequence[ProductMediaPayload],
    redis: Any = None,
    queue_token: str | None = None,
    conv: Any = None,
) -> None:
    """Send queued product images after the customer-facing text reply."""
    for item in dedupe_product_media(media_items):
        if (
            redis is not None
            and queue_token is not None
            and conv is not None
            and await _manager_takeover_active(
                redis, db, queue_token=queue_token, conv=conv
            )
        ):
            _record_manual_takeover(conv)
            await db.commit()
            logger.info(
                "Stopping deferred product media: manager takeover detected: "
                "conversation_ref=%s",
                inbound_chat_reference(str(conversation_id)),
            )
            break
        try:
            send_url = item.url
            if (
                item.zoho_item_id
                and "zoho-image" not in item.url
                and "zoho" in item.url
            ):
                send_url = build_signed_product_image_url(item.zoho_item_id)

            media_crm_id, caption_crm_id = product_media_crm_message_ids(
                conversation_id, item.product_key, item.resend_turn_id
            )
            await send_wazzup_media_with_audit(
                db,
                provider=provider,
                conversation_id=conversation_id,
                chat_id=chat_id,
                source="product_media",
                crm_message_id=media_crm_id,
                caption_crm_message_id=caption_crm_id,
                url=send_url,
                caption=item.caption,
                content=None,
                content_type=None,
                send_caption=False,
                audit_details={
                    "source_message_id": source_message_id,
                    "follow_up_suppressed": follow_up_suppressed,
                },
            )
            await db.commit()
        except Exception as exc:
            logger.warning(
                "Failed to send deferred product image: conversation_ref=%s "
                "error_type=%s",
                inbound_chat_reference(str(conversation_id)),
                type(exc).__name__,
            )


def _provider_supports_typing_indicator(provider: Any) -> bool:
    return getattr(provider, "supports_typing_indicator", True) is not False


async def _send_typing_best_effort(provider: Any, chat_id: str) -> bool:
    if not _provider_supports_typing_indicator(provider):
        return False
    try:
        result = await provider.send_typing(chat_id)
    except Exception:
        logger.warning("Failed to send typing indicator; continuing")
        return True
    return result is not False


async def _typing_refresh_loop(provider: Any, chat_id: str) -> None:
    while True:
        if not await _send_typing_best_effort(provider, chat_id):
            return
        await asyncio.sleep(TYPING_REFRESH_INTERVAL_SECONDS)


def _start_typing_refresh(provider: Any, chat_id: str) -> asyncio.Task[None] | None:
    if not _provider_supports_typing_indicator(provider):
        return None
    return asyncio.create_task(_typing_refresh_loop(provider, chat_id))


async def _stop_typing_refresh(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


# Mirrors `src.api.v1.webhook.MANAGER_ECHO_STATUSES`; Noor's own echoes in
# any of these states are dropped by the outbound audit match below.
_MANAGER_ECHO_STATUSES = frozenset({"sent", "delivered", "read"})


def _determine_role(msg: WazzupIncomingMessage) -> str:
    """Determine message role based on Wazzup authorType / isEcho fields.

    Returns:
        'manager' if authorType is 'manager' or isEcho is True, otherwise 'user'.
    """
    if msg.authorType == "manager" or (msg.isEcho is True and msg.authorType != "bot"):
        return "manager"
    return "user"


async def process_incoming_batch(
    ctx: dict[str, Any],
    batch_ref: str | None = None,
    *,
    chat_id: str | None = None,
) -> None:
    """Process a batch of incoming messages from a single chat.

    New jobs use a keyed, privacy-safe ``batch_ref``. ``chat_id`` remains a
    migration-only keyword for jobs that were already queued before rollout.

    1. Recover any durable in-flight batch and atomically claim queued messages.
    2. Validate and recover the chat identifier from the queued payload.
    3. Save incoming messages (with correct role: user/manager).
    4. If escalation is active or message is from manager → skip LLM.
    5. Otherwise generate LLM response, save, and send via Wazzup.
    """
    # ARQ automatically injects its Redis pool as ctx["redis"]
    redis = ctx["redis"]
    queue_token = batch_ref or chat_id
    if not queue_token:
        raise InboundBatchTerminalError("missing_batch_reference")
    safe_batch_ref = (
        queue_token
        if is_inbound_chat_reference(queue_token)
        else inbound_chat_reference(queue_token)
    )
    queue_key = inbound_queue_key(queue_token)
    processing_key = inbound_processing_key(safe_batch_ref)
    lock_key = inbound_lock_key(safe_batch_ref)
    owner_token = secrets.token_hex(16)
    attempt = max(1, int(ctx.get("job_try", 1)))

    try:
        claimed = await redis.set(
            lock_key,
            owner_token,
            ex=INBOUND_BATCH_LOCK_TTL_SECONDS,
            nx=True,
        )
    except Exception as exc:
        raise Retry(defer=2 ** min(attempt, INBOUND_BATCH_MAX_TRIES)) from exc
    if not claimed:
        logger.info("Inbound batch is already owned: batch_ref=%s", safe_batch_ref)
        raise Retry(defer=INBOUND_BATCH_LOCK_TTL_SECONDS + 1)

    lock_released = False
    is_initial_claim = True
    try:
        while True:
            # Answer a burst of customer messages once, after they stop typing.
            pickup_time = datetime.now(UTC)
            quiet_waited = await wait_for_inbound_quiet(redis, queue_key)
            try:
                raw_messages = await _claim_inbound_messages(
                    redis,
                    queue_key=queue_key,
                    processing_key=processing_key,
                )
            except Exception as exc:
                logger.warning(
                    "Could not claim inbound messages: batch_ref=%s",
                    safe_batch_ref,
                )
                raise Retry(defer=2 ** min(attempt, INBOUND_BATCH_MAX_TRIES)) from exc

            if not raw_messages:
                is_initial_claim = False
                release_state = await _release_or_continue_inbound_lock(
                    redis,
                    lock_key=lock_key,
                    queue_key=queue_key,
                    owner_token=owner_token,
                )
                lock_released = release_state == 0
                if release_state == 1:
                    continue
                if release_state < 0:
                    logger.warning(
                        "Inbound batch lock ownership changed: batch_ref=%s",
                        safe_batch_ref,
                    )
                return

            claim_enqueue_time = ctx.get("enqueue_time") if is_initial_claim else None
            is_initial_claim = False
            batch_id = _inbound_batch_id(raw_messages)
            try:
                execution_state = _normalize_execution_state(
                    await redis.get(inbound_execution_key(batch_id))
                )
                if execution_state == INBOUND_EXECUTION_COMPLETED:
                    logger.info(
                        "Acknowledging completed inbound batch without replay: "
                        "batch_id=%s",
                        batch_id,
                    )
                elif execution_state == INBOUND_EXECUTION_STARTED:
                    raise InboundBatchTerminalError("uncertain_replay")
                else:
                    enqueue_token = _CURRENT_BATCH_ENQUEUE_TIME.set(claim_enqueue_time)
                    try:
                        await _process_batch_inner(
                            redis,
                            queue_token,
                            raw_messages,
                            quiet_wait_seconds=quiet_waited,
                            pickup_time=pickup_time,
                        )
                    finally:
                        _CURRENT_BATCH_ENQUEUE_TIME.reset(enqueue_token)
                    await _mark_inbound_execution_completed(redis, batch_id)
            except Exception as exc:
                failed_at = datetime.now(UTC)
                error_kind: str
                if isinstance(exc, ZohoOAuthError):
                    await _record_zoho_oauth_failure(
                        redis,
                        batch_id=batch_id,
                        attempt=attempt,
                        error=exc,
                        failed_at=failed_at,
                    )
                    retryable = exc.retryable
                    error_kind = exc.kind
                elif isinstance(exc, InboundBatchTerminalError):
                    retryable = False
                    error_kind = exc.kind
                else:
                    retryable = True
                    error_kind = "unexpected_error"

                if retryable and attempt < INBOUND_BATCH_MAX_TRIES:
                    defer_seconds = 2**attempt
                    logger.warning(
                        "Retrying durable inbound batch after processing failure: "
                        "batch_id=%s attempt=%d/%d error_kind=%s defer_seconds=%d",
                        batch_id,
                        attempt,
                        INBOUND_BATCH_MAX_TRIES,
                        error_kind,
                        defer_seconds,
                    )
                    raise Retry(defer=defer_seconds) from exc

                try:
                    await _store_inbound_quarantine(
                        redis,
                        batch_id=batch_id,
                        raw_messages=raw_messages,
                    )
                except Exception:
                    logger.exception(
                        "Inbound batch quarantine failed; durable processing "
                        "copy retained: batch_id=%s",
                        batch_id,
                    )
                    raise Retry(
                        defer=2 ** min(attempt, INBOUND_BATCH_MAX_TRIES)
                    ) from exc

                await _record_inbound_batch_failure(
                    redis,
                    batch_id=batch_id,
                    attempt=attempt,
                    error_kind=error_kind,
                    message_count=len(raw_messages),
                    retryable=retryable,
                    failed_at=failed_at,
                )
                await _finalize_inbound_batch(
                    redis,
                    processing_key=processing_key,
                    batch_id=batch_id,
                )
                logger.error(
                    "Inbound batch quarantined after processing failure: "
                    "batch_id=%s attempt=%d/%d error_kind=%s retryable=%s",
                    batch_id,
                    attempt,
                    INBOUND_BATCH_MAX_TRIES,
                    error_kind,
                    retryable,
                )
                raise

            await _finalize_inbound_batch(
                redis,
                processing_key=processing_key,
                batch_id=batch_id,
            )
            release_state = await _release_or_continue_inbound_lock(
                redis,
                lock_key=lock_key,
                queue_key=queue_key,
                owner_token=owner_token,
            )
            lock_released = release_state == 0
            if release_state == 1:
                continue
            if release_state < 0:
                logger.warning(
                    "Inbound batch lock ownership changed after processing: "
                    "batch_ref=%s",
                    safe_batch_ref,
                )
            return
    finally:
        if not lock_released:
            try:
                await _release_inbound_lock(
                    redis,
                    lock_key=lock_key,
                    owner_token=owner_token,
                )
            except Exception:
                logger.exception(
                    "Could not release inbound batch lock: batch_ref=%s",
                    safe_batch_ref,
                )


_CURRENT_BATCH_ENQUEUE_TIME: ContextVar[Any] = ContextVar(
    "_CURRENT_BATCH_ENQUEUE_TIME",
    default=None,
)


def _coerce_utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(float(value))
        and float(value) > 0
    ):
        return datetime.fromtimestamp(float(value), tz=UTC)
    return None


def _inbound_message_received_at_utc(message: WazzupIncomingMessage) -> datetime:
    received_at = _coerce_utc_datetime(getattr(message, "received_at", None))
    if received_at is not None:
        return received_at
    return message_created_at_from_wazzup(
        date_time=message.dateTime,
        timestamp=message.timestamp,
    ).replace(tzinfo=UTC)


def _log_chat_latency(latency_trace: ChatLatencyTrace, *, status: str) -> None:
    logger.info(
        "%s %s",
        CHAT_LATENCY_EVENT,
        format_chat_latency(latency_trace, status=status),
    )


async def _process_batch_inner(
    redis: Any,
    queue_token: str,
    raw_messages: Sequence[str],
    *,
    enqueue_time: Any = None,
    quiet_wait_seconds: float | None = None,
    pickup_time: Any = None,
) -> None:
    """Inner implementation — separated for clean error handling."""
    batch_id = _inbound_batch_id(raw_messages)
    side_effects_started = False

    async def _ensure_side_effect_guard() -> None:
        nonlocal side_effects_started
        if side_effects_started:
            return
        await _begin_inbound_side_effects(redis, batch_id)
        side_effects_started = True

    latency_trace = ChatLatencyTrace()
    pre_llm_started = latency_trace.start_phase()
    try:
        messages = [
            WazzupIncomingMessage.model_validate_json(raw) for raw in raw_messages
        ]
    except ValidationError as exc:
        raise InboundBatchTerminalError("invalid_payload") from exc
    if not messages:
        raise InboundBatchTerminalError("empty_batch")

    chat_ids = {message.chatId for message in messages}
    if len(chat_ids) != 1:
        raise InboundBatchTerminalError("mixed_chat_batch")
    chat_id = next(iter(chat_ids))
    batch_ref = inbound_chat_reference(chat_id)
    if is_inbound_chat_reference(queue_token):
        if queue_token != batch_ref:
            raise InboundBatchTerminalError("batch_reference_mismatch")
    elif queue_token != chat_id:
        raise InboundBatchTerminalError("legacy_chat_mismatch")

    logger.info(
        "Processing inbound batch: batch_ref=%s message_count=%d",
        batch_ref,
        len(messages),
    )

    # Sort messages by dateTime (Wazzup v3 format) or timestamp (legacy)
    messages.sort(key=lambda m: m.dateTime or str(m.timestamp or 0))
    now_utc = datetime.now(UTC)
    oldest_received_at = min(
        _inbound_message_received_at_utc(message) for message in messages
    )
    queue_wait_ms = max(
        (now_utc - oldest_received_at).total_seconds() * 1000.0,
        0.0,
    )
    latency_trace.set_queue_wait_ms(queue_wait_ms)
    effective_enqueue_time = _coerce_utc_datetime(
        enqueue_time if enqueue_time is not None else _CURRENT_BATCH_ENQUEUE_TIME.get()
    )
    if effective_enqueue_time is not None:
        effective_pickup_time = _coerce_utc_datetime(pickup_time) or now_utc
        arq_queue_wait_ms = max(
            (effective_pickup_time - effective_enqueue_time).total_seconds() * 1000.0,
            0.0,
        )
        latency_trace.set_arq_queue_wait_ms(arq_queue_wait_ms)
    if quiet_wait_seconds is not None:
        latency_trace.set_quiet_wait_ms(max(float(quiet_wait_seconds) * 1000.0, 0.0))

    expected_channel = settings.wazzup_channel_id
    if not expected_channel:
        raise InboundBatchTerminalError("wazzup_channel_not_configured")

    filtered_messages = [m for m in messages if m.channelId == expected_channel]
    skipped_count = len(messages) - len(filtered_messages)
    if skipped_count:
        logger.warning(
            "Skipping messages from unexpected or missing Wazzup channel IDs: "
            "batch_ref=%s skipped_count=%d",
            batch_ref,
            skipped_count,
        )

    messages = [
        m
        for m in filtered_messages
        if m.type != "missing_call" and not is_wazzup_system_auto_reply(m.text)
    ]
    if not messages:
        logger.warning(
            "No actionable messages left after Wazzup channel/system filtering: batch_ref=%s",
            batch_ref,
        )
        return

    channel_id = expected_channel
    inbound_channel_phone: str | None = None

    # Read customer photos and documents into text so the turn can see them.
    media_notes: dict[str, CustomerMediaNote] = {}
    media_text: dict[str, str] = {}
    customer_media = [
        m
        for m in messages
        if m.messageId and _determine_role(m) == "user" and is_customer_media(m)
    ]
    if customer_media:
        # A superseded turn can requeue messages that were already persisted.
        # Use the stored attachment evidence again, including unreadable notes.
        async with async_session_factory() as db:
            result = await db.execute(
                select(Message.wazzup_message_id, Message.content)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.wazzup_message_id.in_(
                        [m.messageId for m in customer_media]
                    ),
                    Message.role == "user",
                    Message.content.contains("[The customer sent "),
                    Conversation.phone == chat_id,
                    Conversation.metadata_["inbound_channel_id"].as_string()
                    == channel_id,
                )
            )
            saved_media_text = {
                message_id: content
                for message_id, content in result.tuples().all()
                if message_id is not None
            }
        unread_media = [
            m for m in customer_media if m.messageId not in saved_media_text
        ]
        if unread_media:
            await _ensure_side_effect_guard()
            media_notes = await read_customer_media(
                unread_media, channel_id=channel_id, batch_ref=batch_ref
            )
        media_text = {
            **saved_media_text,
            **{k: v.content for k, v in media_notes.items()},
        }
    # Check for audio/voice messages and transcribe them
    audio_results: dict[str, _AudioProcessingResult] = {}
    audio_messages = [
        m
        for m in messages
        if m.type in ("audio", "voice") and (m.contentUri or (m.media and m.media.url))
    ]

    if audio_messages:
        await _ensure_side_effect_guard()
        from src.integrations.voice.voxtral import (
            MAX_AUDIO_SIZE,
            detect_audio_format,
            transcribe_audio_with_metadata,
        )

        async def _process_single_audio(
            audio_msg: Any,
            wazzup_dl: WazzupProvider,
            shared_client: httpx.AsyncClient,
        ) -> tuple[str, _AudioProcessingResult | None]:
            msg_id = audio_msg.messageId or ""
            audio_url = audio_msg.contentUri or (
                audio_msg.media.url if audio_msg.media else None
            )

            if not audio_url:
                return msg_id, None

            try:
                logger.info(
                    "Audio message detected: batch_ref=%s",
                    batch_ref,
                )

                audio_bytes = await wazzup_dl.download_media(
                    audio_url, max_retries=2, client=shared_client
                )

                if len(audio_bytes) > MAX_AUDIO_SIZE:
                    logger.warning(
                        "Audio too large: batch_ref=%s bytes=%d max_bytes=%d",
                        batch_ref,
                        len(audio_bytes),
                        MAX_AUDIO_SIZE,
                    )
                    return (
                        msg_id,
                        _AudioProcessingResult(
                            url=audio_url,
                            transcription=VOICE_TRANSCRIPTION_TOO_LARGE_MARKER,
                            failed=True,
                        ),
                    )

                mime = (
                    (audio_msg.media.mimeType if audio_msg.media else "")
                    .split(";")[0]
                    .strip()
                )
                audio_format = detect_audio_format(
                    audio_bytes,
                    mime_type=mime,
                )

                transcription = await transcribe_audio_with_metadata(
                    audio_bytes, audio_format=audio_format, client=shared_client
                )
                if transcription.text:
                    logger.info(
                        "Audio transcription completed: batch_ref=%s",
                        batch_ref,
                    )
                    return (
                        msg_id,
                        _AudioProcessingResult(
                            url=audio_url,
                            transcription=transcription.text,
                            tokens_in=transcription.tokens_in,
                            tokens_out=transcription.tokens_out,
                            cost=transcription.cost,
                            model=transcription.model,
                            total_tokens=getattr(
                                transcription,
                                "total_tokens",
                                None,
                            ),
                            duration_seconds=getattr(
                                transcription,
                                "duration_seconds",
                                None,
                            ),
                            request_duration_seconds=getattr(
                                transcription,
                                "request_duration_seconds",
                                None,
                            ),
                            generation_id=getattr(
                                transcription,
                                "generation_id",
                                None,
                            ),
                        ),
                    )

                return (
                    msg_id,
                    _AudioProcessingResult(
                        url=audio_url,
                        transcription=VOICE_TRANSCRIPTION_ERROR_MARKER,
                        failed=True,
                    ),
                )

            except Exception as exc:
                logger.warning(
                    "Failed to process audio message: batch_ref=%s error_type=%s",
                    batch_ref,
                    type(exc).__name__,
                )
                url = audio_msg.contentUri or (
                    audio_msg.media.url if audio_msg.media else None
                )
                return (
                    msg_id,
                    _AudioProcessingResult(
                        url=url or "",
                        transcription=VOICE_TRANSCRIPTION_ERROR_MARKER,
                        failed=True,
                    ),
                )

        try:
            async with (
                WazzupProvider(channel_id=channel_id) as wazzup_dl,
                httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as shared_client,
            ):
                tasks = [
                    _process_single_audio(msg, wazzup_dl, shared_client)
                    for msg in audio_messages
                ]
                results = await asyncio.gather(*tasks)

            for msg_id, audio_result_item in results:
                if msg_id and audio_result_item is not None:
                    audio_results[msg_id] = audio_result_item
        except Exception as exc:
            logger.warning(
                "Unexpected audio batch processing error: batch_ref=%s error_type=%s",
                batch_ref,
                type(exc).__name__,
            )

    async with async_session_factory() as db:
        # 0a. Defense-in-depth: if a Wazzup status='sent' echo slipped past the
        # webhook before OutboundMessageAudit committed, drop Noor's own sends
        # here (inside the per-chat lock, after the previous turn committed).
        if any(
            m.status in _MANAGER_ECHO_STATUSES and _determine_role(m) == "manager"
            for m in messages
        ):
            matched_provider, matched_crm = await find_noor_outbound_audit_matches(
                db,
                provider_message_ids={
                    m.messageId
                    for m in messages
                    if m.status in _MANAGER_ECHO_STATUSES and m.messageId
                },
                crm_message_ids={
                    m.crmMessageId
                    for m in messages
                    if m.status in _MANAGER_ECHO_STATUSES and m.crmMessageId
                },
            )
            if matched_provider or matched_crm:
                messages = [
                    m
                    for m in messages
                    if not (
                        m.status in _MANAGER_ECHO_STATUSES
                        and (
                            (m.messageId and m.messageId in matched_provider)
                            or (m.crmMessageId and m.crmMessageId in matched_crm)
                        )
                    )
                ]
                if not messages:
                    logger.info(
                        "Skipping Noor outbound echo batch: batch_ref=%s",
                        batch_ref,
                    )
                    return
        # Determine roles for each message
        has_manager_message = any(_determine_role(m) == "manager" for m in messages)
        manager_name = next(
            (
                m.authorName
                for m in messages
                if _determine_role(m) == "manager" and m.authorName
            ),
            None,
        )
        source_message_id = next(
            (
                m.messageId
                for m in reversed(messages)
                if m.messageId and _determine_role(m) == "user"
            ),
            None,
        )

        # Assemble the turn from the surviving messages and their readings once.
        # Raw Wazzup text may be empty or just the filename for an attachment.
        turn_parts = [
            media_text.get(m.messageId, m.text or "")
            for m in messages
            if m.messageId in media_text or m.text
        ]
        surviving_audio = [
            audio_results[m.messageId] for m in messages if m.messageId in audio_results
        ]
        turn_parts.extend(
            a.transcription for a in surviving_audio if not a.failed and a.transcription
        )
        combined_text = "\n".join(turn_parts)
        should_send_voice_fallback = False
        if not combined_text.strip():
            combined_text = "\n".join(
                a.transcription for a in surviving_audio if a.failed and a.transcription
            )
            should_send_voice_fallback = bool(combined_text) and not has_manager_message
        if not combined_text.strip() and not has_manager_message:
            logger.warning("No text content in batch: batch_ref=%s", batch_ref)
            return

        # 0. Check if bot is enabled (fail-closed, matching outbound_safety.py)
        cfg_stmt = select(SystemConfig).where(SystemConfig.key == "bot_enabled")
        cfg_result = await db.execute(cfg_stmt)
        bot_enabled_cfg = cfg_result.scalars().first()
        enabled_val = bot_enabled_cfg.value if bot_enabled_cfg is not None else None
        if enabled_val is not True and not (
            isinstance(enabled_val, str) and enabled_val.lower() == "true"
        ):
            logger.info(
                "Bot is globally disabled or not enabled: batch_ref=%s",
                batch_ref,
            )
            return

        # 1. Keep channel ownership immutable for retained conversation IDs.
        # A matching phone is not proof that its history/order belongs to this
        # inbound channel. Foreign or unattributed rows get a separate dialogue.
        stmt = (
            select(Conversation)
            .where(
                Conversation.phone == chat_id,
                Conversation.metadata_["inbound_channel_id"].as_string() == channel_id,
            )
            .order_by(Conversation.updated_at.desc(), Conversation.created_at.desc())
        )
        result = await db.execute(stmt)
        conversations = result.scalars().all()

        if not conversations:
            conv = None
        elif len(conversations) == 1:
            conv = conversations[0]
        else:
            existing_conv_ids = [conversation.id for conversation in conversations]
            message_conv_result = await db.execute(
                select(Message.conversation_id)
                .where(Message.conversation_id.in_(existing_conv_ids))
                .distinct()
            )
            conv_ids_with_messages = set(message_conv_result.scalars().all())
            conv = next(
                (
                    conversation
                    for conversation in conversations
                    if conversation.id in conv_ids_with_messages
                ),
                conversations[0],
            )
            logger.warning(
                "Found duplicate conversations: batch_ref=%s count=%d "
                "conversation_ref=%s has_messages=%s",
                batch_ref,
                len(conversations),
                inbound_chat_reference(str(conv.id)),
                conv.id in conv_ids_with_messages,
            )

        if not conv:
            logger.info("Creating new conversation: batch_ref=%s", batch_ref)
            # The first inbound receipt starts this conversation. A manager
            # can write during the grace interval before the worker inserts it.
            first_receipt = min(
                _coerce_utc_datetime(getattr(m, "received_at", None)) or now_utc
                for m in messages
            )
            conv = Conversation(
                phone=chat_id, created_at=first_receipt.replace(tzinfo=None)
            )
            db.add(conv)
            await db.flush()

        apply_source_attribution_metadata(
            conv,
            extract_inbound_source_attribution(messages),
        )

        # CR-WA-01 fix: pass channel_id from settings to WazzupProvider
        async with WazzupProvider(channel_id=channel_id) as wazzup_provider:
            if (
                isinstance(WazzupProvider, type)
                and isinstance(wazzup_provider, WazzupProvider)
                and wazzup_provider.redis is None
            ):
                wazzup_provider.redis = redis
            if isinstance(channel_id, str):
                try:
                    resolved_phone = await wazzup_provider.resolve_channel_phone(
                        channel_id
                    )
                except Exception:
                    logger.exception(
                        "Failed to resolve inbound channel phone: batch_ref=%s",
                        batch_ref,
                    )
                    resolved_phone = None

                inbound_channel_phone = (
                    resolved_phone if isinstance(resolved_phone, str) else None
                )
                update_conversation_inbound_channel(
                    conv,
                    channel_id=channel_id,
                    channel_phone=inbound_channel_phone,
                )

            # 2. Manual takeover: manager writes.
            # AC08: a manager reply (including one during an active escalation
            # or inside the first-turn grace window) pauses the bot via the
            # manual_takeover status, which stays silent instead of sending
            # the PENDING fallback reply or calling the LLM.
            if has_manager_message:
                if conv.escalation_status != "manual_takeover":
                    logger.info(
                        "Manual takeover activated: batch_ref=%s manager_present=%s",
                        batch_ref,
                        bool(manager_name),
                    )
                _record_manual_takeover(conv, manager_message_at=datetime.now(UTC))

            # 3. Save incoming messages (deduplicate by wazzup_message_id)
            message_ids = [m.messageId for m in messages if m.messageId]
            existing_msgs_stmt = select(Message.wazzup_message_id).where(
                Message.wazzup_message_id.in_(message_ids)
            )
            existing_result = await db.execute(existing_msgs_stmt)
            existing_ids = set(existing_result.scalars().all())
            latest_customer_reply_at: datetime | None = None

            for index, m in enumerate(messages):
                if m.messageId and m.messageId not in existing_ids:
                    role = _determine_role(m)
                    is_audio = m.type in ("audio", "voice")
                    created_at = message_created_at_from_wazzup(
                        date_time=m.dateTime,
                        timestamp=m.timestamp,
                        sequence=index,
                    )

                    audio_url = None
                    transcription = None
                    tokens_in = None
                    tokens_out = None
                    cost = None
                    model = None
                    if is_audio and m.messageId in audio_results:
                        audio_result = audio_results[m.messageId]
                        audio_url = audio_result.url
                        transcription = audio_result.transcription
                        tokens_in = audio_result.tokens_in
                        tokens_out = audio_result.tokens_out
                        cost = audio_result.cost
                        model = audio_result.model
                    media_note = media_notes.get(m.messageId)
                    if media_note is not None:
                        tokens_in = media_note.tokens_in
                        tokens_out = media_note.tokens_out
                        cost = media_note.cost
                        model = media_note.model

                    new_msg = Message(
                        conversation_id=conv.id,
                        role=role,
                        content=transcription
                        if is_audio and transcription
                        else (
                            media_note.content
                            if media_note is not None
                            else m.text
                            if m.text
                            else (f"[{m.type}]" if role == "manager" else "")
                        ),
                        message_type=m.type,
                        wazzup_message_id=m.messageId,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost=cost,
                        model=model,
                        audio_url=audio_url,
                        transcription=transcription,
                        created_at=created_at,
                    )
                    db.add(new_msg)
                    existing_ids.add(m.messageId)
                    if role == "user":
                        latest_customer_reply_at = created_at

            _record_voice_transcription_audit(conv, audio_results)

            if latest_customer_reply_at is not None:
                record_customer_reply(
                    conv,
                    text=combined_text,
                    received_at=latest_customer_reply_at,
                )

            await db.commit()

            if has_manager_message:
                with suppress(Exception):
                    await redis.delete(inbound_grace_key(batch_ref))
                logger.info(
                    "Manager message persisted; skipping automated response: "
                    "batch_ref=%s",
                    batch_ref,
                )
                return

            if await _manager_takeover_active(
                redis, db, queue_token=queue_token, conv=conv
            ):
                if conv.escalation_status != "manual_takeover":
                    _record_manual_takeover(conv)
                    await db.commit()
                await _notify_stale_manual_takeover_followup(conv, combined_text, redis)
                logger.info(
                    "Manager takeover detected before automated reply; skipping LLM: "
                    "batch_ref=%s",
                    batch_ref,
                )
                _log_chat_latency(latency_trace, status="manual_takeover")
                return

            if should_send_voice_fallback:
                await _ensure_side_effect_guard()
                fallback_text = _voice_fallback_text(conv.language)
                await send_wazzup_text_with_audit(
                    db,
                    provider=wazzup_provider,
                    conversation_id=conv.id,
                    chat_id=chat_id,
                    text=fallback_text,
                    source="voice_fallback",
                    crm_message_id=_voice_fallback_crm_message_id(
                        conv.id,
                        [
                            message_id
                            for message_id, result in audio_results.items()
                            if result.failed
                        ],
                    ),
                )
                db.add(
                    Message(
                        conversation_id=conv.id,
                        role="assistant",
                        content=fallback_text,
                        model=VOICE_FALLBACK_MODEL,
                        created_at=message_created_at_now(),
                    )
                )
                await db.commit()
                _log_chat_latency(latency_trace, status="voice_fallback")
                return

            # 4. Active human handoff: send fallback to client + re-notify manager.
            # Resolved escalations should not keep the bot in fallback mode.
            if should_send_escalation_fallback(conv.escalation_status):
                logger.info(
                    "Escalation active: status=%s batch_ref=%s",
                    conv.escalation_status,
                    batch_ref,
                )
                await _ensure_side_effect_guard()
                await _handle_escalation_fallback(
                    conv=conv,
                    combined_text=combined_text,
                    wazzup=wazzup_provider,
                    redis=redis,
                    db=db,
                )
                _log_chat_latency(latency_trace, status="escalation_fallback")
                return
            if conv.escalation_status == "manual_takeover":
                logger.info(
                    "Manual takeover active; skipping LLM: batch_ref=%s",
                    batch_ref,
                )
                _log_chat_latency(latency_trace, status="manual_takeover")
                return

            # 5. Generate LLM response
            quoted_messages = [
                (m.text or "", quoted_id)
                for m in messages
                if _determine_role(m) == "user"
                and (quoted_id := m.quoted_message_id) is not None
            ]
            quoted_skus = await resolve_quoted_product_skus(
                db,
                conversation_id=conv.id,
                chat_id=chat_id,
                provider_message_ids={quoted_id for _, quoted_id in quoted_messages},
            )
            quoted_products = tuple(
                (text, quoted_skus[quoted_id])
                for text, quoted_id in quoted_messages
                if quoted_id in quoted_skus
            )
            embedding_engine = EmbeddingEngine()

            async with (
                ZohoInventoryClient(redis_client=redis) as zoho_client,
                ZohoCRMClient(redis_client=redis) as crm_client,
            ):
                latency_trace.finish_phase("pre_llm", pre_llm_started)
                logger.info(
                    "Calling LLM: batch_ref=%s timeout_seconds=%d",
                    batch_ref,
                    LLM_TIMEOUT,
                )
                await _ensure_side_effect_guard()
                llm_started = latency_trace.start_phase()
                runtime_received_at = datetime.now(UTC)
                runtime_baseline_inventory = snapshot_runtime_inventory(conv)
                baseline_alert_state = _snapshot_manager_alert_state(conv)
                try:
                    typing_task = _start_typing_refresh(wazzup_provider, chat_id)
                    await asyncio.sleep(0)
                    try:
                        llm_response = await asyncio.wait_for(
                            process_message(
                                conversation_id=conv.id,
                                combined_text=combined_text,
                                db=db,
                                redis=redis,
                                embedding_engine=embedding_engine,
                                zoho_client=zoho_client,
                                crm_client=crm_client,
                                messaging_client=wazzup_provider,
                                source_message_id=source_message_id,
                                latency_trace=latency_trace,
                                quoted_products=quoted_products,
                            ),
                            timeout=LLM_TIMEOUT,
                        )
                    finally:
                        await _stop_typing_refresh(typing_task)
                except TimeoutError:
                    latency_trace.finish_phase("llm", llm_started)
                    logger.error(
                        "LLM timeout: batch_ref=%s timeout_seconds=%d",
                        batch_ref,
                        LLM_TIMEOUT,
                    )
                    if await _manager_takeover_active(
                        redis, db, queue_token=queue_token, conv=conv
                    ):
                        _record_manual_takeover(conv)
                        await db.commit()
                        logger.info(
                            "Manager takeover detected during LLM timeout; "
                            "skipping timeout fallback: batch_ref=%s",
                            batch_ref,
                        )
                        _log_chat_latency(latency_trace, status="manual_takeover")
                        return
                    # R3-11: Send timeout fallback in client's language
                    timeout_msg = (
                        "عذراً، أنا مشغول حالياً. يرجى إعادة المحاولة بعد دقيقة."
                        if is_arabic_customer_language(getattr(conv, "language", "en"))
                        else "Sorry, I'm currently overloaded. Please try again in a minute."
                    )
                    await send_wazzup_text_with_audit(
                        db,
                        provider=wazzup_provider,
                        conversation_id=conv.id,
                        chat_id=chat_id,
                        text=timeout_msg,
                        source="llm_timeout",
                        crm_message_id=deterministic_crm_message_id(
                            "timeout",
                            conv.id,
                            hashlib.sha256(combined_text.encode("utf-8")).hexdigest()[
                                :16
                            ],
                        ),
                    )
                    latency_trace.mark_text_delivered()
                    await db.commit()
                    logger.info(
                        "%s %s",
                        CHAT_LATENCY_EVENT,
                        format_chat_latency(latency_trace, status="timeout"),
                    )
                    return
                latency_trace.finish_phase("llm", llm_started)

                if await _manager_takeover_active(
                    redis, db, queue_token=queue_token, conv=conv
                ):
                    _record_manual_takeover(conv)
                    await db.commit()
                    logger.info(
                        "Manager takeover detected during LLM generation; "
                        "aborting outbound reply: batch_ref=%s",
                        batch_ref,
                    )
                    _log_chat_latency(latency_trace, status="manual_takeover")
                    return

                escalation_mutated = _snapshot_manager_alert_state(
                    conv
                ) != baseline_alert_state or should_pause_bot_for_escalation(
                    conv.escalation_status
                )
                if _reply_may_be_superseded(
                    llm_response,
                    len(raw_messages),
                    escalation_mutated=escalation_mutated,
                ) and await _newer_customer_messages_waiting(redis, queue_token):
                    # Put this batch back in front of the newer messages so the
                    # next claim answers all of them in one reply. Its messages
                    # are already stored and are not saved twice.
                    await redis.lpush(
                        inbound_queue_key(queue_token), *reversed(raw_messages)
                    )
                    # The withdrawn reply never reached the customer, so a
                    # "yes" cannot be answering its question.
                    conv.metadata_ = clear_assistant_proposal(conv.metadata_)
                    await db.commit()
                    logger.info(
                        "Reply superseded by newer customer messages: "
                        "batch_ref=%s batch_messages=%d",
                        batch_ref,
                        len(raw_messages),
                    )
                    _log_chat_latency(latency_trace, status="skipped")
                    return

                provider_followup = (
                    llm_response.provider_capacity_limited and not escalation_mutated
                )
                prior_notice = (conv.metadata_ or {}).get(_PROVIDER_CAPACITY_NOTICE_KEY)
                capacity_notice = prior_notice if isinstance(prior_notice, dict) else {}
                if provider_followup and capacity_notice.get("acknowledged"):
                    # The inbound is already saved. Keep checking future turns
                    # for recovery, without repeating the same technical reply.
                    capacity_notice = {
                        **capacity_notice,
                        "last_rejected_at": datetime.now(UTC).isoformat(),
                    }
                    conv.metadata_ = {
                        **(conv.metadata_ or {}),
                        _PROVIDER_CAPACITY_NOTICE_KEY: capacity_notice,
                    }
                    await _notify_provider_capacity_followup(
                        conv, db, combined_text, capacity_notice
                    )
                    await db.commit()
                    logger.info(
                        "%s %s",
                        CHAT_LATENCY_EVENT,
                        format_chat_latency(
                            latency_trace, status="provider_capacity_followup_pending"
                        ),
                    )
                    return

                # 4. Save response to DB
                persist_started = latency_trace.start_phase()
                assistant_msg = Message(
                    conversation_id=conv.id,
                    role="assistant",
                    content=llm_response.text,
                    tokens_in=llm_response.tokens_in,
                    tokens_out=llm_response.tokens_out,
                    cost=llm_response.cost,
                    model=llm_response.model,
                    created_at=message_created_at_now(),
                )
                db.add(assistant_msg)
                await db.flush()
                record_runtime_turn_evidence(
                    conv,
                    source_message_id=source_message_id,
                    assistant_message_id=str(assistant_msg.id),
                    received_at=runtime_received_at,
                    recorded_at=datetime.now(UTC),
                    usage_provenance=llm_response.usage_provenance,
                    text_provenance=llm_response.text_provenance,
                    tool_traces=getattr(llm_response, "tool_traces", ()),
                    baseline_inventory=runtime_baseline_inventory,
                    final_inventory=snapshot_runtime_inventory(conv),
                )
                await db.commit()
                latency_trace.finish_phase("persist_response", persist_started)

                # 5. Send via Wazzup
                logger.info("Sending reply via Wazzup: batch_ref=%s", batch_ref)
                whatsapp_text = _format_for_whatsapp(llm_response.text)
                bot_reply_sent = False
                outbound_started = latency_trace.start_phase()
                try:
                    runtime_follow_up_suppressed = (
                        isinstance(conv.metadata_, dict)
                        and conv.metadata_.get("runtime_e2e_follow_up_suppressed")
                        is True
                    )
                    await send_wazzup_text_with_audit(
                        db,
                        provider=wazzup_provider,
                        conversation_id=conv.id,
                        chat_id=chat_id,
                        text=whatsapp_text,
                        source="bot_reply",
                        crm_message_id=_bot_reply_crm_message_id(
                            conversation_id=conv.id,
                            source_message_id=source_message_id,
                            combined_text=combined_text,
                        ),
                        audit_details={
                            "source_message_id": source_message_id,
                            "follow_up_suppressed": runtime_follow_up_suppressed,
                        },
                    )
                except (httpx.HTTPError, RuntimeError):
                    logger.warning(
                        "Failed to send persisted bot reply via Wazzup; "
                        "keeping inbound batch successful: batch_ref=%s",
                        batch_ref,
                    )
                else:
                    bot_reply_sent = True
                    latency_trace.mark_text_delivered()
                    if provider_followup:
                        capacity_notice = {**capacity_notice, "acknowledged": True}
                        conv.metadata_ = {
                            **(conv.metadata_ or {}),
                            _PROVIDER_CAPACITY_NOTICE_KEY: capacity_notice,
                        }
                    elif capacity_notice and not llm_response.model.endswith("|error"):
                        metadata = dict(conv.metadata_ or {})
                        metadata.pop(_PROVIDER_CAPACITY_NOTICE_KEY, None)
                        conv.metadata_ = metadata
                    await db.commit()
                    if should_send_escalation_fallback(conv.escalation_status):
                        with suppress(Exception):
                            await redis.setex(
                                _build_escalation_repeat_key(conv.id),
                                _ESCALATION_REPEAT_SUPPRESSION_SECONDS,
                                "1",
                            )
                finally:
                    latency_trace.finish_phase("outbound_text", outbound_started)

                if provider_followup:
                    await _notify_provider_capacity_followup(
                        conv, db, combined_text, capacity_notice
                    )

                if bot_reply_sent and llm_response.deferred_product_media:
                    media_started = latency_trace.start_phase()
                    try:
                        await _send_deferred_product_media(
                            db,
                            provider=wazzup_provider,
                            conversation_id=conv.id,
                            chat_id=chat_id,
                            source_message_id=source_message_id,
                            follow_up_suppressed=runtime_follow_up_suppressed,
                            media_items=llm_response.deferred_product_media,
                            redis=redis,
                            queue_token=queue_token,
                            conv=conv,
                        )
                    finally:
                        latency_trace.finish_phase("deferred_media", media_started)

                summary_started = latency_trace.start_phase()
                try:
                    await _enqueue_summary_refresh_if_needed(redis, db, conv.id)
                finally:
                    latency_trace.finish_phase(
                        "summary_refresh_enqueue",
                        summary_started,
                    )
                if bot_reply_sent:
                    logger.info("Reply sent successfully: batch_ref=%s", batch_ref)
                logger.info(
                    "%s %s",
                    CHAT_LATENCY_EVENT,
                    format_chat_latency(
                        latency_trace,
                        status="sent" if bot_reply_sent else "send_failed",
                    ),
                )
