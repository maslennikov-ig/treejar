from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from arq import Retry
from sqlalchemy.dialects import postgresql

from src.integrations.zoho_oauth import ZohoOAuthError
from src.models.conversation import Conversation
from src.models.system_config import SystemConfig
from src.schemas.webhook import WazzupIncomingMessage
from src.services.chat import (
    INBOUND_EXECUTION_COMPLETED,
    INBOUND_EXECUTION_STARTED,
    InboundBatchTerminalError,
    _begin_inbound_side_effects,
    _handle_escalation_fallback,
    _mark_inbound_execution_completed,
    process_incoming_batch,
)
from src.services.inbound_batch import (
    inbound_chat_reference,
    inbound_execution_key,
    inbound_processing_key,
)
from src.services.proposal_followup import record_proposal_sent
from src.services.runtime_monitoring import ZOHO_OAUTH_FAILURES_KEY


@pytest.fixture(autouse=True)
def authorized_chat_batch_unit_fixture() -> Iterator[None]:
    """Batch routing doubles model business queries, not egress authorization.

    The real permission/transport boundary is covered in test_wazzup_outbound_safety.
    """
    with patch("src.services.outbound_safety._SendScope.check", new_callable=AsyncMock):
        yield


class MockResult:
    def __init__(self, val: object) -> None:
        self.val = val

    def scalar_one_or_none(self) -> object:
        return self.val

    def scalar_one(self) -> object:
        return self.val

    def scalars(self) -> MockResult:
        return self

    def first(self) -> object:
        if isinstance(self.val, list):
            return self.val[0] if self.val else None
        return self.val

    def all(self) -> object:
        if isinstance(self.val, list):
            return self.val
        return [self.val] if self.val is not None else []

    def __iter__(self) -> Iterator[object]:
        if isinstance(self.val, list):
            return iter(self.val)
        return iter(()) if self.val is None else iter((self.val,))


def _seed_inbound_redis(redis: AsyncMock, raw_messages: list[str]) -> None:
    redis.set.return_value = True
    redis.get.return_value = None
    redis.lrange.return_value = []
    redis.lmove.side_effect = [*raw_messages, None]
    redis.eval.return_value = 0


def _assert_bot_reply_sent(
    mock_wazzup: AsyncMock,
    *,
    chat_id: str,
    text: str,
    conversation_id: str,
) -> None:
    mock_wazzup.send_text.assert_awaited_once()
    assert mock_wazzup.send_text.await_args.args == (chat_id, text)
    assert mock_wazzup.send_text.await_args.kwargs["crm_message_id"].startswith(
        f"bot:{conversation_id}:"
    )


def _processing_finalization_calls(
    redis: AsyncMock,
    batch_ref: str,
) -> list[object]:
    processing_key = inbound_processing_key(batch_ref)
    return [
        awaited
        for awaited in redis.eval.await_args_list
        if len(awaited.args) >= 3
        and awaited.args[1] == 2
        and awaited.args[2] == processing_key
    ]


@pytest.mark.asyncio
async def test_shadow_takeover_commits_ownership_and_cancels_pending_quotation() -> (
    None
):
    from src.services.chat import _process_batch_inner

    conv = Conversation(
        id=UUID(int=1),
        phone="1234567890",
        escalation_status="none",
        metadata_={"inbound_channel_id": "chan-1", "pending_quotation": {"items": []}},
    )
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),
        MockResult(conv),
        MockResult([]),
    ]
    db.scalar.return_value = "manual_takeover"  # Accepted external echo in the mirror.
    committed_states: list[tuple[str, dict[str, object]]] = []

    async def capture_commit() -> None:
        committed_states.append((conv.escalation_status, dict(conv.metadata_ or {})))

    db.commit.side_effect = capture_commit
    msg = WazzupIncomingMessage(
        messageId="m-payment",
        chatId=conv.phone,
        chatType="whatsapp",
        type="text",
        text="Can I order three with a payment link?",
        channelId="chan-1",
    )
    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch("src.services.chat.async_session_factory") as factory,
        patch("src.services.chat.WazzupProvider") as provider,
        patch("src.services.chat.process_message") as llm,
    ):
        factory.return_value.__aenter__.return_value = db
        await _process_batch_inner(AsyncMock(), conv.phone, [msg.model_dump_json()])

    llm.assert_not_awaited()
    provider.return_value.__aenter__.return_value.send_text.assert_not_called()
    assert committed_states[-1][0] == "manual_takeover"
    assert "pending_quotation" not in committed_states[-1][1]


@pytest.mark.asyncio
async def test_started_execution_guard_remains_until_batch_reaches_terminal_state() -> (
    None
):
    redis = AsyncMock()
    redis.set.return_value = True

    await _begin_inbound_side_effects(redis, "batch-in-progress")

    redis.set.assert_awaited_once_with(
        inbound_execution_key("batch-in-progress"),
        INBOUND_EXECUTION_STARTED,
        nx=True,
    )


@pytest.mark.asyncio
async def test_completed_execution_guard_remains_until_processing_copy_is_deleted() -> (
    None
):
    redis = AsyncMock()

    await _mark_inbound_execution_completed(redis, "batch-completed")

    redis.set.assert_awaited_once_with(
        inbound_execution_key("batch-completed"),
        INBOUND_EXECUTION_COMPLETED,
    )


@pytest.mark.asyncio
async def test_process_incoming_batch_retries_transient_zoho_failure_from_durable_copy() -> (
    None
):
    redis = AsyncMock()
    raw_messages = [
        '{"messageId":"msg-1","chatId":"sensitive-chat","type":"text"}',
        '{"messageId":"msg-2","chatId":"sensitive-chat","type":"text"}',
    ]
    _seed_inbound_redis(redis, raw_messages)
    error = ZohoOAuthError("invalid_payload", retryable=True)

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=error),
        ),
        pytest.raises(Retry) as exc_info,
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            "sensitive-chat",
        )

    redis.lpush.assert_not_awaited()
    assert not _processing_finalization_calls(
        redis,
        inbound_chat_reference("sensitive-chat"),
    )
    oauth_call = redis.rpush.await_args
    assert oauth_call.args[0] == ZOHO_OAUTH_FAILURES_KEY
    oauth_record = json.loads(oauth_call.args[1])
    assert oauth_record["error_kind"] == "invalid_payload"
    assert "sensitive-chat" not in oauth_call.args[1]
    assert exc_info.value.defer_score == 2000


@pytest.mark.asyncio
async def test_process_incoming_batch_requeues_unexpected_failure_with_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = AsyncMock()
    chat_id = "+971500001234"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-generic",
            "chatId": chat_id,
            "text": "private customer request",
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])

    with (
        caplog.at_level(logging.INFO),
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        pytest.raises(Retry) as exc_info,
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            batch_ref=batch_ref,
        )

    redis.lpush.assert_not_awaited()
    assert not _processing_finalization_calls(redis, batch_ref)
    assert exc_info.value.defer_score == 2000
    assert chat_id not in caplog.text
    assert "private customer request" not in caplog.text


@pytest.mark.asyncio
async def test_process_incoming_batch_recovers_durable_processing_batch_after_crash() -> (
    None
):
    redis = AsyncMock()
    redis.set.return_value = True
    chat_id = "+971500001237"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-crash-recovery",
            "chatId": chat_id,
            "text": "recover me",
            "type": "text",
        }
    )
    redis.lrange.return_value = [raw_message]
    redis.lmove.return_value = None
    redis.eval.return_value = 0
    inner = AsyncMock()

    with patch("src.services.chat._process_batch_inner", inner):
        await process_incoming_batch(
            {"redis": redis, "job_try": 2},
            batch_ref=batch_ref,
        )

    inner.assert_awaited_once()
    assert inner.await_args.args == (redis, batch_ref, [raw_message])
    assert isinstance(inner.await_args.kwargs["quiet_wait_seconds"], float)
    assert isinstance(inner.await_args.kwargs["pickup_time"], datetime)
    redis.lpop.assert_not_awaited()
    redis.lmove.assert_not_awaited()
    assert len(_processing_finalization_calls(redis, batch_ref)) == 1


@pytest.mark.asyncio
async def test_process_incoming_batch_keeps_processing_batch_on_retryable_failure() -> (
    None
):
    redis = AsyncMock()
    redis.set.return_value = True
    chat_id = "+971500001238"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-durable-retry",
            "chatId": chat_id,
            "text": "keep me durable",
            "type": "text",
        }
    )
    redis.lrange.return_value = []
    redis.lmove.side_effect = [raw_message, None]
    redis.eval.return_value = 0

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=RuntimeError("worker dependency failed")),
        ),
        pytest.raises(Retry),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            batch_ref=batch_ref,
        )

    redis.lpop.assert_not_awaited()
    redis.lpush.assert_not_awaited()
    assert not _processing_finalization_calls(redis, batch_ref)


@pytest.mark.asyncio
async def test_process_incoming_batch_keeps_processing_batch_on_cancellation() -> None:
    redis = AsyncMock()
    chat_id = "+971500001242"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-cancelled",
            "chatId": chat_id,
            "text": "keep me after cancellation",
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            batch_ref=batch_ref,
        )

    assert not _processing_finalization_calls(redis, batch_ref)


@pytest.mark.asyncio
async def test_process_incoming_batch_lock_contention_does_not_consume_queue() -> None:
    redis = AsyncMock()
    redis.set.return_value = False
    batch_ref = inbound_chat_reference("+971500001239")

    with pytest.raises(Retry):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            batch_ref=batch_ref,
        )

    redis.lmove.assert_not_awaited()
    redis.lrange.assert_not_awaited()
    redis.lpop.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_incoming_batch_acknowledges_completed_batch_without_replay() -> (
    None
):
    from src.services import chat

    redis = AsyncMock()
    chat_id = "+971500001240"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-completed",
            "chatId": chat_id,
            "text": "already handled",
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])
    redis.get.return_value = INBOUND_EXECUTION_COMPLETED
    inner = AsyncMock()

    with patch("src.services.chat._process_batch_inner", inner):
        await process_incoming_batch(
            {"redis": redis, "job_try": 2},
            batch_ref=batch_ref,
        )

    inner.assert_not_awaited()
    batch_id = next(
        call.args[0].removeprefix("wazzup:inbound:execution:")
        for call in redis.get.await_args_list
    )
    assert inbound_execution_key(batch_id) == redis.get.await_args.args[0]
    finalization_calls = _processing_finalization_calls(redis, batch_ref)
    assert len(finalization_calls) == 1
    assert finalization_calls[0].args[3:] == (
        inbound_execution_key(batch_id),
        str(chat.settings.inbound_batch_quarantine_ttl_seconds),
    )


@pytest.mark.asyncio
async def test_process_incoming_batch_quarantines_uncertain_replay_without_side_effects() -> (
    None
):
    from src.services import chat

    redis = AsyncMock()
    chat_id = "+971500001241"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-uncertain",
            "chatId": chat_id,
            "text": "do not replay tools",
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])
    redis.get.return_value = INBOUND_EXECUTION_STARTED
    inner = AsyncMock()

    with (
        patch("src.services.chat._process_batch_inner", inner),
        pytest.raises(InboundBatchTerminalError, match="uncertain_replay"),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 2},
            batch_ref=batch_ref,
        )

    inner.assert_not_awaited()
    quarantine_call = redis.set.await_args
    assert quarantine_call.args[0].startswith(chat.INBOUND_BATCH_QUARANTINE_PREFIX)
    assert json.loads(quarantine_call.args[1])["raw_messages"] == [raw_message]
    finalization_calls = _processing_finalization_calls(redis, batch_ref)
    assert len(finalization_calls) == 1
    assert finalization_calls[0].args[3:] == (
        redis.get.await_args.args[0],
        str(chat.settings.inbound_batch_quarantine_ttl_seconds),
    )


@pytest.mark.asyncio
async def test_process_incoming_batch_quarantines_exhausted_unexpected_failure() -> (
    None
):
    from src.services import chat

    redis = AsyncMock()
    redis.set.return_value = True
    chat_id = "+971500001235"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-generic-terminal",
            "chatId": chat_id,
            "text": "private terminal request",
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        pytest.raises(RuntimeError, match="database unavailable"),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": chat.INBOUND_BATCH_MAX_TRIES},
            batch_ref=batch_ref,
        )

    quarantine_call = redis.set.await_args
    assert quarantine_call.args[0].startswith(chat.INBOUND_BATCH_QUARANTINE_PREFIX)
    assert quarantine_call.kwargs == {
        "ex": chat.settings.inbound_batch_quarantine_ttl_seconds,
        "nx": True,
    }
    assert json.loads(quarantine_call.args[1])["raw_messages"] == [raw_message]
    redis.lpush.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_incoming_batch_retains_durable_copy_when_quarantine_fails() -> (
    None
):
    redis = AsyncMock()
    chat_id = "+971500001236"
    batch_ref = inbound_chat_reference(chat_id)
    raw_message = json.dumps(
        {
            "messageId": "msg-terminal-write",
            "chatId": chat_id,
            "type": "text",
        }
    )
    _seed_inbound_redis(redis, [raw_message])
    redis.set.side_effect = [True, RuntimeError("quarantine storage unavailable")]

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=InboundBatchTerminalError("invalid_payload")),
        ),
        pytest.raises(Retry),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": 1},
            batch_ref=batch_ref,
        )

    redis.lpush.assert_not_awaited()
    assert not _processing_finalization_calls(redis, batch_ref)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retryable", "job_try"),
    [
        (True, 3),
        (False, 1),
    ],
)
async def test_process_incoming_batch_quarantines_terminal_zoho_failure(
    retryable: bool,
    job_try: int,
) -> None:
    from src.services import chat

    redis = AsyncMock()
    raw_message = '{"messageId":"msg-terminal","chatId":"sensitive-chat","type":"text"}'
    _seed_inbound_redis(redis, [raw_message])
    error = ZohoOAuthError(
        "invalid_payload" if retryable else "invalid_credentials",
        retryable=retryable,
    )

    with (
        patch(
            "src.services.chat._process_batch_inner",
            new=AsyncMock(side_effect=error),
        ),
        pytest.raises(ZohoOAuthError),
    ):
        await process_incoming_batch(
            {"redis": redis, "job_try": job_try},
            "sensitive-chat",
        )

    redis.lpush.assert_not_awaited()
    oauth_call, failure_call = redis.rpush.await_args_list
    assert oauth_call.args[0] == chat.ZOHO_OAUTH_FAILURES_KEY
    quarantine_call = redis.set.await_args
    quarantine_key = quarantine_call.args[0]
    assert quarantine_key.startswith(chat.INBOUND_BATCH_QUARANTINE_PREFIX)
    assert json.loads(quarantine_call.args[1])["raw_messages"] == [raw_message]
    assert quarantine_call.kwargs == {
        "ex": chat.settings.inbound_batch_quarantine_ttl_seconds,
        "nx": True,
    }
    assert failure_call.args[0] == chat.INBOUND_BATCH_FAILURES_KEY
    failure_record = json.loads(failure_call.args[1])
    assert (
        failure_record.items()
        >= {
            "attempt": job_try,
            "batch_id": quarantine_key.removeprefix(
                chat.INBOUND_BATCH_QUARANTINE_PREFIX
            ),
            "error_kind": error.kind,
            "message_count": 1,
            "retryable": retryable,
            "status": "terminal",
        }.items()
    )
    assert failure_record["failed_at"].endswith("+00:00")
    assert "sensitive-chat" not in failure_call.args[1]
    assert redis.ltrim.await_args_list[0].args == (
        chat.ZOHO_OAUTH_FAILURES_KEY,
        -1000,
        -1,
    )
    assert redis.ltrim.await_args_list[1].args == (
        chat.INBOUND_BATCH_FAILURES_KEY,
        -1000,
        -1,
    )


def test_bot_reply_id_is_stable_for_replayed_inbound_batch() -> None:
    from src.services.chat import _bot_reply_crm_message_id

    first = _bot_reply_crm_message_id(
        conversation_id="conv-1",
        source_message_id="msg-1",
        combined_text="Need two desks",
    )
    replay = _bot_reply_crm_message_id(
        conversation_id="conv-1",
        source_message_id="msg-1",
        combined_text="Need two desks",
    )

    assert first == replay == "bot:conv-1:msg-1"


@pytest.mark.asyncio
@patch("src.services.chat.send_wazzup_text_with_audit", new_callable=AsyncMock)
async def test_escalation_fallback_normalizes_legacy_arabic_language_marker(
    mock_send_text: AsyncMock,
) -> None:
    conv = MagicMock()
    conv.id = "conv-arabic-fallback"
    conv.phone = "+971501234567"
    conv.language = "العربية"

    redis = AsyncMock()
    redis.get.side_effect = [None, "1"]
    db = AsyncMock()
    wazzup = AsyncMock()

    await _handle_escalation_fallback(
        conv,
        "Any update?",
        wazzup,
        redis,
        db,
    )

    assert "شكراً" in mock_send_text.await_args.kwargs["text"]
    assert "Thank you" not in mock_send_text.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity_limited", [False, True])
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_new_conversation(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
    capacity_limited: bool,
) -> None:
    # Set up mocks
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    added_objects: list[object] = []
    mock_session.add = MagicMock(side_effect=added_objects.append)

    async def _assign_new_conversation_id() -> None:
        for obj in added_objects:
            if (
                obj.__class__.__name__ == "Conversation"
                and getattr(obj, "id", None) is None
            ):
                obj.id = "conv-uuid-123"

    mock_session.flush.side_effect = _assign_new_conversation_id

    # Mock conversation to return from scalar_one_or_none on 2nd call
    mock_conv = MagicMock()
    mock_conv.id = "conv-uuid-123"
    mock_conv.phone = "1234567890"
    mock_conv.escalation_status = "none"

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(None),  # conv lookup (None = create new)
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    # Simulate LLM response
    from src.llm import LLMResponse

    mock_llm_response = LLMResponse(
        text="Hello from AI",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
        provider_capacity_limited=capacity_limited,
    )
    mock_process_message.return_value = mock_llm_response

    # Mock EmbeddingEngine
    mock_embedding_cls.return_value = MagicMock()

    # Mock ZohoInventoryClient context manager
    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    # Mock ZohoCRMClient context manager
    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    # Mock WazzupProvider context manager
    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg_out_1"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    # Mock Redis lpop to return one message then None
    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-1",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi there",
        channelId="chan-1",
        timestamp=1704067200,
        received_at=1704067202,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    ctx = {"redis": mock_redis}
    chat_id = "1234567890"

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch(
            "src.services.chat.notify_manager_escalation",
            new_callable=AsyncMock,
            return_value=True,
        ) as notify,
    ):
        await process_incoming_batch(ctx, chat_id)

    created = next(obj for obj in added_objects if isinstance(obj, Conversation))
    assert created.created_at == datetime(2024, 1, 1, 0, 0, 2)

    if capacity_limited:
        notify.assert_awaited_once()
        assert notify.await_args.kwargs["pause_bot"] is False
        assert notify.await_args.kwargs["recent_messages"] == ["Hi there"]
    else:
        notify.assert_not_awaited()

    # Assertions
    mock_session.commit.assert_awaited()
    mock_process_message.assert_awaited_once()
    assert mock_process_message.await_args.kwargs["source_message_id"] == "msg-1"
    _assert_bot_reply_sent(
        mock_wazzup,
        chat_id=chat_id,
        text="Hello from AI",
        conversation_id="conv-uuid-123",
    )
    execution_states = [
        call.args[1]
        for call in mock_redis.set.await_args_list
        if len(call.args) > 1
        and call.args[1] in {INBOUND_EXECUTION_STARTED, INBOUND_EXECUTION_COMPLETED}
    ]
    assert execution_states == [
        INBOUND_EXECUTION_STARTED,
        INBOUND_EXECUTION_COMPLETED,
    ]
    mock_redis.enqueue_job.assert_not_called()

    if not capacity_limited:
        return

    # Further customer messages still reach the model and the transcript.
    # A second refusal adds neither an acknowledgement nor a Sales alert.
    active_conv = next(
        obj for obj in added_objects if type(obj).__name__ == "Conversation"
    )
    newer = msg.model_copy(update={"messageId": "msg-2", "text": "Any chair options?"})
    _seed_inbound_redis(mock_redis, [newer.model_dump_json()])
    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(active_conv),
        MockResult([]),  # msg dedup check
    ]
    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch("src.services.chat.notify_manager_escalation", notify),
    ):
        await process_incoming_batch(ctx, chat_id)

    assert mock_process_message.await_count == 2
    assert {
        obj.content
        for obj in added_objects
        if type(obj).__name__ == "Message" and obj.role == "user"
    } == {"Hi there", "Any chair options?"}
    mock_wazzup.send_text.assert_awaited_once()
    notify.assert_awaited_once()

    recovered = msg.model_copy(update={"messageId": "msg-3", "text": "Black please"})
    _seed_inbound_redis(mock_redis, [recovered.model_dump_json()])
    mock_process_message.return_value = LLMResponse(
        text="We have black office chairs.",
        tokens_in=10,
        tokens_out=12,
        cost=0.05,
        model="test-model",
    )
    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),
        MockResult(active_conv),
        MockResult([]),
        MockResult(None),  # outbound audit
        MockResult(4),
        MockResult(None),  # summary lookup
    ]
    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch(ctx, chat_id)

    assert mock_wazzup.send_text.await_count == 2
    assert mock_wazzup.send_text.await_args.args[1] == "We have black office chairs."
    assert "provider_capacity_notice" not in active_conv.metadata_


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_keeps_batch_successful_when_bot_reply_send_fails(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-send-fail"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="I can help with that.",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.side_effect = RuntimeError("Wazzup send failed")
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-send-fail",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_process_message.assert_awaited_once()
    mock_wazzup.send_text.assert_awaited_once()
    added_messages = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if getattr(call.args[0], "__class__", None).__name__ == "Message"
    ]
    assert any(
        message.role == "assistant" and message.content == "I can help with that."
        for message in added_messages
    )


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_sends_deferred_product_media_after_bot_reply(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse
    from src.llm.engine import ProductMediaPayload

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-deferred-media"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # bot_reply audit idempotency lookup
        MockResult(None),  # product media audit idempotency lookup
        MockResult(None),  # product caption audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="Hello, here are table options.",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
        deferred_product_media=(
            ProductMediaPayload(
                url="https://example.com/table.jpg",
                caption="Operative table — 179.00 AED",
                product_key="table-1",
                zoho_item_id=None,
            ),
        ),
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.send_media.return_value = "msg-media"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-1",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi! I need 15 table",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    provider_calls = [call[0] for call in mock_wazzup.method_calls]
    assert provider_calls.index("send_text") < provider_calls.index("send_media")
    mock_wazzup.send_text.assert_awaited_once()
    assert mock_wazzup.send_text.await_args.args[1] == (
        "Hello, here are table options."
    )
    mock_wazzup.send_media.assert_awaited_once()
    assert mock_wazzup.send_media.await_args.kwargs["url"] == (
        "https://example.com/table.jpg"
    )
    assert mock_wazzup.send_media.await_args.kwargs["caption"] is None
    assert mock_wazzup.send_media.await_args.kwargs["caption_crm_message_id"] is None
    caption_audits = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if getattr(call.args[0], "message_type", None) == "caption"
    ]
    assert len(caption_audits) == 1
    assert caption_audits[0].content == "Operative table — 179.00 AED"
    assert caption_audits[0].provider_message_id is None
    assert caption_audits[0].details == {
        "customer_visible": False,
        "source_message_id": "msg-1",
        "follow_up_suppressed": False,
    }


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_refreshes_typing_while_llm_runs(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-typing"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    async def _slow_process_message(**_: object) -> LLMResponse:
        await asyncio.sleep(0.025)
        return LLMResponse(
            text="Typing-aware reply",
            tokens_in=10,
            tokens_out=20,
            cost=0.05,
            model="test-model",
        )

    mock_process_message.side_effect = _slow_process_message
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.send_typing = AsyncMock()
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-typing",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch("src.services.chat.TYPING_REFRESH_INTERVAL_SECONDS", 0.01),
    ):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    assert mock_wazzup.send_typing.await_count >= 2
    mock_wazzup.send_typing.assert_any_await("1234567890")
    mock_wazzup.send_text.assert_awaited_once()
    mock_wazzup_cls.assert_called_once_with(channel_id="chan-1")


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_ignores_typing_failures(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-typing-failure"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="Reply despite typing failure",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.send_typing = AsyncMock(side_effect=RuntimeError("unsupported"))
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-typing-failure",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_wazzup.send_typing.assert_awaited()
    mock_wazzup.send_text.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_skips_typing_loop_when_provider_unsupported(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-no-typing-support"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="Reply without typing churn",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup.supports_typing_indicator = False
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.send_typing = AsyncMock()
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-no-typing-support",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_wazzup.send_typing.assert_not_awaited()
    mock_wazzup.send_text.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_stops_proposal_followup_on_customer_reply(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    from src.llm import LLMResponse

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-proposal-followup"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}
    record_proposal_sent(
        existing_conv,
        sent_at=datetime.fromisoformat("2026-05-04T08:00:00+00:00"),
        kp_message_id="quotation-media-1",
    )

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="I will update the quotation details.",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-proposal-reply",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Please update it for five chairs.",
        channelId="chan-1",
        timestamp=1777896000,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    proposal_state = existing_conv.metadata_["proposal_followup"]
    assert proposal_state["chain_stopped"] is True
    assert proposal_state["stop_reason"] == "customer_reply"
    mock_process_message.assert_awaited_once()
    mock_wazzup.send_text.assert_awaited_once()


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_typing_failure_does_not_block_timeout_fallback(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-typing-timeout"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.language = "en"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # timeout fallback audit idempotency lookup
    ]

    async def _never_finishes(**_: object) -> None:
        await asyncio.sleep(0.05)

    mock_process_message.side_effect = _never_finishes
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-timeout"
    mock_wazzup.send_typing = AsyncMock(side_effect=RuntimeError("unsupported"))
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-typing-timeout",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch("src.services.chat.LLM_TIMEOUT", 0.01),
    ):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_wazzup.send_typing.assert_awaited()
    mock_wazzup.send_text.assert_awaited_once()
    assert mock_wazzup.send_text.await_args.args == (
        "1234567890",
        "Sorry, I'm currently overloaded. Please try again in a minute.",
    )


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_prefers_non_empty_conversation_when_duplicates_exist(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session

    duplicate_empty = MagicMock()
    duplicate_empty.id = "conv-empty"
    duplicate_empty.phone = "1234567890"
    duplicate_empty.escalation_status = "none"
    duplicate_empty.metadata_ = {"inbound_channel_id": "chan-1"}

    populated_conv = MagicMock()
    populated_conv.id = "conv-live"
    populated_conv.phone = "1234567890"
    populated_conv.escalation_status = "none"
    populated_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult([duplicate_empty, populated_conv]),  # duplicate conv lookup
        MockResult(["conv-live"]),  # conversations that already have messages
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(10),  # total messages after assistant commit
        MockResult(None),  # no existing summary yet
    ]

    from src.llm import LLMResponse

    mock_process_message.return_value = LLMResponse(
        text="Hello from AI",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg_out_1"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-1",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi there",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    assert mock_process_message.await_args.kwargs["conversation_id"] == "conv-live"
    _assert_bot_reply_sent(
        mock_wazzup,
        chat_id="1234567890",
        text="Hello from AI",
        conversation_id="conv-live",
    )
    mock_redis.enqueue_job.assert_awaited_once_with(
        "refresh_conversation_summary",
        "conv-live",
    )


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
@patch(
    "src.services.chat._enqueue_summary_refresh_if_needed",
    new_callable=AsyncMock,
)
async def test_process_incoming_batch_enqueues_summary_refresh_when_summary_exists(
    mock_enqueue_summary: AsyncMock,
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session

    existing_conv = MagicMock()
    existing_conv.id = "conv-with-summary"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # single existing conversation
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
    ]

    from src.llm import LLMResponse

    mock_process_message.return_value = LLMResponse(
        text="Hello again",
        tokens_in=12,
        tokens_out=18,
        cost=0.04,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    events: list[str] = []

    async def _send_text(*_: object, **__: object) -> str:
        events.append("text_sent")
        return "msg_out_1"

    async def _enqueue_summary(*_: object, **__: object) -> None:
        events.append("summary_enqueued")

    mock_wazzup.send_text.side_effect = _send_text
    mock_enqueue_summary.side_effect = _enqueue_summary
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-2",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Any update?",
        channelId="chan-1",
        timestamp=1704067201,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_enqueue_summary.assert_awaited_once_with(
        mock_redis,
        mock_session,
        "conv-with-summary",
    )
    assert events == ["text_sent", "summary_enqueued"]


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_persists_inbound_channel_metadata(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session

    existing_conv = MagicMock()
    existing_conv.id = "conv-with-inbound"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # existing conversation
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    from src.llm import LLMResponse

    mock_process_message.return_value = LLMResponse(
        text="Hello from AI",
        tokens_in=10,
        tokens_out=20,
        cost=0.05,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg_out_1"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    mock_redis = AsyncMock()
    msg = WazzupIncomingMessage(
        messageId="msg-1",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi there",
        channelId="chan-1",
        timestamp=1704067200,
        source="instagram",
        utm_source="instagram",
        utm_campaign="retargeting",
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    assert existing_conv.metadata_["inbound_channel_id"] == "chan-1"
    assert existing_conv.metadata_["inbound_channel_phone"] == "+971551220665"
    assert existing_conv.metadata_["source_attribution"]["original"] == {
        "source": "instagram",
        "channel": "whatsapp",
        "utm": {
            "utm_source": "instagram",
            "utm_campaign": "retargeting",
        },
    }
    assert existing_conv.metadata_["source_attribution"]["latest"] == {
        "source": "instagram",
        "channel": "whatsapp",
        "utm": {
            "utm_source": "instagram",
            "utm_campaign": "retargeting",
        },
    }


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
async def test_process_incoming_batch_quarantines_without_expected_channel(
    mock_session_factory: MagicMock,
) -> None:
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True
    msg = WazzupIncomingMessage(
        messageId="msg-1",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi there",
        channelId="chan-1",
        timestamp=1704067200,
    )
    _seed_inbound_redis(mock_redis, [msg.model_dump_json()])

    with (
        patch("src.services.chat.settings.wazzup_channel_id", ""),
        pytest.raises(
            InboundBatchTerminalError,
            match="wazzup_channel_not_configured",
        ),
    ):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    mock_session_factory.assert_not_called()
    assert mock_redis.set.await_args.kwargs["ex"] > 0


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_persists_order_and_resolves_quoted_product(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
) -> None:
    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session

    existing_conv = MagicMock()
    existing_conv.id = UUID("8ed68f77-c37b-416f-9d8c-05effc7b4a94")
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"

    product_id = UUID("18e2df22-a5af-41e9-86db-769599c0d008")
    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # existing conversation
        MockResult([]),  # msg dedup check
        MockResult(
            [("quoted-photo", f"product:{existing_conv.id}:{product_id}:media")]
        ),
        MockResult([(product_id, "CH 145 M grey NEW")]),
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(3),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    from src.llm import LLMResponse

    mock_process_message.return_value = LLMResponse(
        text="Ordered reply",
        tokens_in=5,
        tokens_out=7,
        cost=0.01,
        model="test-model",
    )
    mock_embedding_cls.return_value = MagicMock()

    mock_zoho_inv = AsyncMock()
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_inv)
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_zoho_crm = AsyncMock()
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=mock_zoho_crm)
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg_out_1"
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    later_msg = WazzupIncomingMessage(
        messageId="msg-later",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="second in time",
        channelId="chan-1",
        dateTime="2026-04-03T10:00:01.000",
        quotedMessage={"messageId": "quoted-photo", "type": "image"},
    )
    earlier_msg = WazzupIncomingMessage(
        messageId="msg-earlier",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="first in time",
        channelId="chan-1",
        dateTime="2026-04-03T10:00:00.000",
        quotedMessage="malformed optional field",
    )

    mock_redis = AsyncMock()
    _seed_inbound_redis(
        mock_redis,
        [
            later_msg.model_dump_json(),
            earlier_msg.model_dump_json(),
        ],
    )

    with patch("src.services.chat.settings.wazzup_channel_id", "chan-1"):
        await process_incoming_batch({"redis": mock_redis}, "1234567890")

    added_messages = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if getattr(call.args[0], "__class__", None).__name__ == "Message"
    ]
    inbound_messages = added_messages[:2]

    assert [message.content for message in inbound_messages] == [
        "first in time",
        "second in time",
    ]
    assert all(isinstance(message.created_at, datetime) for message in inbound_messages)
    assert inbound_messages[0].created_at < inbound_messages[1].created_at
    assert mock_process_message.await_args.kwargs["combined_text"] == (
        "first in time\nsecond in time"
    )
    assert mock_process_message.await_args.kwargs["quoted_products"] == (
        ("second in time", "CH 145 M grey NEW"),
    )
    audit_stmt = mock_session.execute.await_args_list[3].args[0]
    audit_params = audit_stmt.compile(dialect=postgresql.dialect()).params
    assert existing_conv.id in audit_params.values()
    assert existing_conv.phone in audit_params.values()
    assert ["quoted-photo"] in audit_params.values()


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_uses_server_received_at_and_arq_enqueue_time(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Upstream Wazzup dateTime lag must not inflate queue_wait_ms when received_at is stamped."""
    from datetime import UTC, timedelta

    from src.llm import LLMResponse
    from src.services.chat_latency import parse_chat_latency_line
    from src.services.inbound_batch import serialize_inbound_message

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-latency"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}

    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),  # bot_enabled
        MockResult(existing_conv),  # conversation lookup
        MockResult([]),  # msg dedup check
        MockResult(None),  # outbound audit idempotency lookup
        MockResult(2),  # total messages after assistant commit
        MockResult(None),  # no existing summary
    ]

    mock_process_message.return_value = LLMResponse(
        text="Hello there!",
        tokens_in=10,
        tokens_out=10,
        cost=0.01,
        model="test-model",
    )

    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-latency-reply"
    mock_wazzup.send_typing = AsyncMock()
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    now_utc = datetime.now(UTC)
    server_received_at = (now_utc - timedelta(seconds=6)).timestamp()
    arq_enqueue_at = now_utc - timedelta(seconds=5)
    # Upstream Wazzup dateTime is years stale (e.g. timezone/delivery skew).
    msg = WazzupIncomingMessage(
        messageId="msg-skewed-upstream",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
        dateTime="2020-01-01T00:00:00.000Z",
    )

    mock_redis = AsyncMock()
    _seed_inbound_redis(
        mock_redis,
        [serialize_inbound_message(msg, received_at=server_received_at)],
    )

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        caplog.at_level("INFO", logger="src.services.chat"),
    ):
        await process_incoming_batch(
            {"redis": mock_redis, "enqueue_time": arq_enqueue_at},
            "1234567890",
        )

    parsed_records = [
        parsed
        for record in caplog.records
        if (parsed := parse_chat_latency_line(record.getMessage())) is not None
    ]
    assert len(parsed_records) == 1
    timings = parsed_records[0]["latency_ms"]
    assert 5000.0 <= timings["queue_wait"] < 15000.0
    assert 4000.0 <= timings["arq_queue_wait"] < 15000.0
    assert timings["quiet_wait"] == 0.0


@pytest.mark.asyncio
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_incoming_batch_splits_quiet_wait_and_defers_summary_after_media(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from datetime import UTC, timedelta

    from src.llm import LLMResponse
    from src.llm.engine import ProductMediaPayload
    from src.services.chat_latency import parse_chat_latency_line
    from src.services.inbound_batch import serialize_inbound_message

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    existing_conv = MagicMock()
    existing_conv.id = "conv-quiet-media"
    existing_conv.phone = "1234567890"
    existing_conv.escalation_status = "none"
    existing_conv.metadata_ = {"inbound_channel_id": "chan-1"}
    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),
        MockResult(existing_conv),
        MockResult([]),
        MockResult(None),
    ]

    mock_process_message.return_value = LLMResponse(
        text="Here is the chair.",
        tokens_in=10,
        tokens_out=12,
        cost=0.01,
        model="test-model",
        deferred_product_media=(
            ProductMediaPayload(
                url="https://example.com/chair.jpg",
                caption="Ergonomic Chair",
                product_key="chair-1",
                zoho_item_id=None,
            ),
        ),
    )
    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-text"
    mock_wazzup.send_typing = AsyncMock()
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    events: list[str] = []

    async def _send_media(*_args: object, **_kwargs: object) -> None:
        events.append("deferred_media")

    async def _enqueue_summary(*_args: object, **_kwargs: object) -> None:
        events.append("summary_refresh_enqueue")

    now_utc = datetime.now(UTC)
    arq_enqueue_at = now_utc - timedelta(seconds=2)
    msg = WazzupIncomingMessage(
        messageId="msg-quiet-split",
        chatId="1234567890",
        chatType="whatsapp",
        type="text",
        text="Hi",
        channelId="chan-1",
    )
    mock_redis = AsyncMock()
    _seed_inbound_redis(
        mock_redis,
        [serialize_inbound_message(msg, received_at=now_utc.timestamp())],
    )

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch(
            "src.services.chat.wait_for_inbound_quiet",
            AsyncMock(return_value=12.5),
        ),
        patch(
            "src.services.chat._send_deferred_product_media",
            AsyncMock(side_effect=_send_media),
        ),
        patch(
            "src.services.chat._enqueue_summary_refresh_if_needed",
            AsyncMock(side_effect=_enqueue_summary),
        ),
        caplog.at_level("INFO", logger="src.services.chat"),
    ):
        await process_incoming_batch(
            {"redis": mock_redis, "enqueue_time": arq_enqueue_at},
            "1234567890",
        )

    assert events == ["deferred_media", "summary_refresh_enqueue"]
    parsed_records = [
        parsed
        for record in caplog.records
        if (parsed := parse_chat_latency_line(record.getMessage())) is not None
    ]
    assert len(parsed_records) == 1
    timings = parsed_records[0]["latency_ms"]
    assert timings["quiet_wait"] == 12500.0
    assert 1500.0 <= timings["arq_queue_wait"] < 10000.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_status"),
    [
        ("voice_fallback", "voice_fallback"),
        ("escalation_fallback", "escalation_fallback"),
        ("manual_takeover_before_llm", "manual_takeover"),
        ("manual_takeover_pre_llm", "manual_takeover"),
        ("manual_takeover_timeout", "manual_takeover"),
        ("manual_takeover_post_llm", "manual_takeover"),
        ("skipped_superseded", "skipped"),
    ],
)
@patch("src.services.chat.async_session_factory")
@patch("src.services.chat.process_message")
@patch("src.services.chat.WazzupProvider")
@patch("src.services.chat.ZohoCRMClient")
@patch("src.services.chat.ZohoInventoryClient")
@patch("src.services.chat.EmbeddingEngine")
async def test_process_batch_inner_emits_chat_latency_on_early_returns(
    mock_embedding_cls: MagicMock,
    mock_zoho_inv_cls: MagicMock,
    mock_zoho_crm_cls: MagicMock,
    mock_wazzup_cls: MagicMock,
    mock_process_message: AsyncMock,
    mock_session_factory: MagicMock,
    scenario: str,
    expected_status: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.llm import LLMResponse
    from src.services.chat import _process_batch_inner
    from src.services.chat_latency import parse_chat_latency_line

    mock_session = AsyncMock()
    mock_session_factory.return_value.__aenter__.return_value = mock_session
    mock_session.add = MagicMock()

    conv = MagicMock()
    conv.id = "conv-early"
    conv.phone = "1234567890"
    conv.language = "en"
    conv.escalation_status = (
        "pending"
        if scenario == "escalation_fallback"
        else ("manual_takeover" if scenario == "manual_takeover_pre_llm" else "none")
    )
    conv.metadata_ = {"inbound_channel_id": "chan-1"}
    mock_session.execute.side_effect = [
        MockResult(SystemConfig(key="bot_enabled", value=True)),
        MockResult(conv),
        MockResult([]),
        MockResult(None),
    ]

    mock_zoho_inv_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_inv_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_zoho_crm_cls.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    mock_zoho_crm_cls.return_value.__aexit__ = AsyncMock(return_value=False)

    mock_wazzup = AsyncMock()
    mock_wazzup_cls.return_value.__aenter__ = AsyncMock(return_value=mock_wazzup)
    mock_wazzup_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_wazzup.send_text.return_value = "msg-early"
    mock_wazzup.send_typing = AsyncMock()
    mock_wazzup.resolve_channel_phone = AsyncMock(return_value="+971551220665")

    if scenario == "manual_takeover_timeout":
        mock_process_message.side_effect = TimeoutError()
    else:
        mock_process_message.return_value = LLMResponse(
            text="Draft reply",
            tokens_in=5,
            tokens_out=5,
            cost=0.01,
            model="test-model",
        )

    msg = WazzupIncomingMessage(
        messageId=f"msg-{scenario}",
        chatId="1234567890",
        chatType="whatsapp",
        type="voice" if scenario == "voice_fallback" else "text",
        text=None if scenario == "voice_fallback" else "Hello",
        contentUri="https://cdn.example.com/voice.ogg"
        if scenario == "voice_fallback"
        else None,
        channelId="chan-1",
    )
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True
    mock_redis.get.return_value = None

    takeover_side_effect = {
        "manual_takeover_before_llm": [True],
        "manual_takeover_timeout": [False, True],
        "manual_takeover_post_llm": [False, True],
    }.get(scenario, [False, False])

    with (
        patch("src.services.chat.settings.wazzup_channel_id", "chan-1"),
        patch(
            "src.integrations.voice.voxtral.transcribe_audio_with_metadata",
            AsyncMock(side_effect=RuntimeError("asr down")),
        ),
        patch("src.services.chat._handle_escalation_fallback", AsyncMock()),
        patch(
            "src.services.chat._manager_takeover_active",
            AsyncMock(side_effect=takeover_side_effect),
        ),
        patch(
            "src.services.chat._reply_may_be_superseded",
            return_value=(scenario == "skipped_superseded"),
        ),
        patch(
            "src.services.chat._newer_customer_messages_waiting",
            AsyncMock(return_value=(scenario == "skipped_superseded")),
        ),
        caplog.at_level("INFO", logger="src.services.chat"),
    ):
        await _process_batch_inner(
            mock_redis,
            "1234567890",
            [msg.model_dump_json()],
            quiet_wait_seconds=1.5,
        )

    parsed_records = [
        parsed
        for record in caplog.records
        if (parsed := parse_chat_latency_line(record.getMessage())) is not None
    ]
    assert len(parsed_records) == 1
    assert parsed_records[0]["status"] == expected_status
    assert parsed_records[0]["latency_ms"]["quiet_wait"] == 1500.0
