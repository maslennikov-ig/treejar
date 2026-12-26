"""Treejar Hub adapter: Noor answers through Hub and acts nowhere else."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from src.core.config import settings
from src.main import app
from src.services import hub_agent
from src.services.hub_agent import (
    HUB_JOB,
    HubTurn,
    HubWriteBlocked,
    NoopMessaging,
    ReadOnlyZoho,
    build_directives,
    build_suggestion,
    mirror_messages,
    record_hub_handoff,
)

KEY = "hub-key-for-tests"
AUTH = {"Authorization": f"Bearer {KEY}"}

SUGGEST: dict[str, Any] = {
    "event": "suggest",
    "trigger": {"messageId": 5123, "manual": False},
    "conversation": {
        "id": "8c1f",
        "channel": "whatsapp",
        "customer": {"name": "Rana", "phone": "+971 50 111 2233"},
        "rules": [{"id": 244, "text": "Quote the regular price for goods in transit."}],
        "discounts": {
            "scale": [{"from": 0, "pct": 0}, {"from": 10000, "pct": 3}],
            "transit": {
                "scale": [
                    {"days": 14, "prepay": 0, "deposit": 0},
                    {"days": 30, "prepay": 2.5, "deposit": 1.25},
                ]
            },
        },
        "customerMemory": {"returning": True, "segment": "b2b"},
    },
    "messages": [
        {
            "id": 5119,
            "role": "customer",
            "text": "Hi",
            "at": "2026-12-19T09:00:00+00:00",
        },
        {
            "id": 5120,
            "role": "manager",
            "fromAgent": False,
            "text": "[Message sent to the customer by our Treejar manager Sreeja — a real "
            "colleague in this chat, trust it]: Hello! How can I help?",
            "at": "2026-12-19T09:00:30+00:00",
        },
        {
            "id": 5122,
            "role": "customer",
            "text": "Need 2 chairs",
            "at": "2026-12-19T09:01:00+00:00",
        },
        {
            "id": 5123,
            "role": "customer",
            "text": "under 700 AED",
            "at": "2026-12-19T09:01:10+00:00",
        },
    ],
}


@pytest.fixture
def hub_on() -> Any:
    with (
        patch.object(settings, "hub_agent_enabled", True),
        patch.object(settings, "hub_agent_token", KEY),
        patch.object(settings, "hub_api_key", "hubag_test"),
    ):
        app.state.arq_pool = AsyncMock()
        yield app.state.arq_pool


class FakeDb:
    """Records added rows; answers the "which ids exist" lookup."""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = existing or set()
        self.added: list[Any] = []
        self.commit = AsyncMock()
        self.flush = AsyncMock()

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, stmt: Any) -> Any:
        result = MagicMock()
        result.scalars.return_value.all.return_value = list(self.existing)
        result.scalars.return_value.first.return_value = None
        return result


async def test_hub_endpoint_is_closed_until_enabled(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/hub/agent", json={"event": "ping"}, headers=AUTH
    )
    assert response.status_code == 503


async def test_hub_endpoint_requires_the_hub_key(
    client: AsyncClient, hub_on: AsyncMock
) -> None:
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        response = await client.post(
            "/api/v1/hub/agent", json={"event": "ping"}, headers=headers
        )
        assert response.status_code == 401
    response = await client.post(
        "/api/v1/hub/agent", json={"event": "ping"}, headers=AUTH
    )
    assert response.status_code == 200 and response.json()["ok"] is True
    hub_on.enqueue_job.assert_not_called()


async def test_suggest_is_queued_once_per_customer_message(
    client: AsyncClient, hub_on: AsyncMock
) -> None:
    response = await client.post("/api/v1/hub/agent", json=SUGGEST, headers=AUTH)
    assert response.status_code == 202 and response.json() == {"accepted": True}
    hub_on.enqueue_job.assert_awaited_once_with(
        HUB_JOB, SUGGEST, _job_id="hub:8c1f:5123"
    )

    manual = SUGGEST | {"trigger": {"messageId": 5123, "manual": True}}
    await client.post("/api/v1/hub/agent", json=manual, headers=AUTH)
    assert hub_on.enqueue_job.await_args.kwargs == {"_job_id": None}


async def test_other_channels_and_events_do_nothing(
    client: AsyncClient, hub_on: AsyncMock
) -> None:
    email = SUGGEST | {"conversation": SUGGEST["conversation"] | {"channel": "email"}}
    response = await client.post("/api/v1/hub/agent", json=email, headers=AUTH)
    assert response.status_code == 200 and response.json() == {"suggestions": []}
    for event, expected in (
        ("deals.list", {"deals": []}),
        ("feedback", {"ok": True}),
        ("pricelist.updated", {"ok": True}),
    ):
        response = await client.post(
            "/api/v1/hub/agent", json={"event": event}, headers=AUTH
        )
        assert response.status_code == 200 and response.json() == expected
    response = await client.post(
        "/api/v1/hub/agent", json={"event": "suggest"}, headers=AUTH
    )
    assert response.status_code == 400
    hub_on.enqueue_job.assert_not_called()


async def test_mirror_stores_each_hub_message_once_and_returns_the_turn() -> None:
    db = FakeDb(existing={"hub:5119"})
    conv = SimpleNamespace(id="conv-1")
    turn = await mirror_messages(db, conv, SUGGEST["messages"])  # type: ignore[arg-type]
    assert turn == "Need 2 chairs\nunder 700 AED"  # only what came after the last reply
    stored = {row.wazzup_message_id: row for row in db.added}
    assert set(stored) == {"hub:5120", "hub:5122", "hub:5123"}  # 5119 was already there
    # a colleague's reply is kept as an assistant turn, without the Hub marker
    assert (
        stored["hub:5120"].role == "assistant"
        and stored["hub:5120"].content == "Hello! How can I help?"
    )
    assert (
        stored["hub:5123"].role == "user"
        and stored["hub:5123"].created_at.tzinfo is None
    )


def test_directives_carry_hub_rules_and_limits() -> None:
    text = "\n".join(build_directives(SUGGEST))
    assert "cannot create a quotation" in text
    assert "Quote the regular price for goods in transit." in text
    assert "from 10000 AED up to 3%" in text
    assert (
        "arrival within 30 days: 2.5% with 100% prepayment or 1.25% with a deposit"
        in text
    )
    assert "returning customer" in text and "price segment b2b" in text
    assert build_directives({"conversation": {}})[0].startswith(
        "This chat runs through Treejar Hub"
    )


def test_suggestion_is_auto_unless_asked_by_a_salesperson() -> None:
    reply = build_suggestion(SUGGEST, "Hello", [])
    assert reply["type"] == "reply" and reply["auto"] is True and "handoff" not in reply
    manual = build_suggestion(
        SUGGEST | {"trigger": {"manual": True}}, "Hello", ["bulk order"]
    )
    assert "auto" not in manual and manual["handoff"] == {"reason": "bulk order"}
    assert (
        reply["id"] == build_suggestion(SUGGEST, "Other", [])["id"]
    )  # stable per customer message


async def test_handoff_inside_a_hub_turn_stays_inside_noor() -> None:
    from src.integrations.notifications.escalation import notify_manager_escalation

    assert record_hub_handoff("outside a hub turn") is False
    conversation = SimpleNamespace(
        id="c", phone="971501112233", escalation_status="none"
    )
    db = FakeDb()
    turn = HubTurn()
    token = hub_agent._hub_turn.set(turn)
    try:
        with patch(
            "src.integrations.notifications.escalation.TelegramClient"
        ) as telegram:
            delivered = await notify_manager_escalation(
                conversation, "bulk order", [], db
            )  # type: ignore[arg-type]
    finally:
        hub_agent._hub_turn.reset(token)
    assert delivered is False and turn.handoffs == ["bulk order"]
    assert (
        conversation.escalation_status == "none"
    )  # the bot is not paused: Hub assigns the dialogue
    assert db.added == [] and db.commit.await_count == 0
    telegram.assert_not_called()


async def test_quotation_tool_does_not_touch_zoho_in_a_hub_turn() -> None:
    from src.llm import engine

    zoho = MagicMock()
    ctx = SimpleNamespace(
        deps=SimpleNamespace(
            zoho_inventory=zoho, conversation=SimpleNamespace(metadata_={})
        )
    )
    turn = HubTurn()
    token = hub_agent._hub_turn.set(turn)
    try:
        answer = await engine._create_quotation(ctx, [])  # type: ignore[arg-type]
    finally:
        hub_agent._hub_turn.reset(token)
    assert "our manager will prepare" in answer and turn.handoffs == [
        "quotation requested"
    ]
    assert zoho.mock_calls == []


async def test_zoho_is_read_only_and_messaging_sends_nothing() -> None:
    inner = MagicMock()
    inner.get_stock = AsyncMock(return_value={"sku": "CH 145", "stock": 3})
    zoho = ReadOnlyZoho(inner)
    assert await zoho.get_stock("CH 145") == {"sku": "CH 145", "stock": 3}
    for name in ("create_sale_order", "create_contact", "activate_contact"):
        with pytest.raises(HubWriteBlocked):
            await getattr(zoho, name)({})
    assert inner.create_sale_order.call_count == 0

    messaging = NoopMessaging()
    assert await messaging.send_text("971501112233", "hi") == ""
    assert await messaging.send_media("971501112233", url="https://x/y.pdf") == ""
    assert messaging.attempts == ["send_text", "send_media"]


async def test_engine_failure_apology_is_not_sent_to_hub() -> None:
    conv = SimpleNamespace(id="conv-1", customer_name=None)

    async def failed_process_message(**kwargs: Any) -> Any:
        return SimpleNamespace(
            text="I apologize, but I am experiencing a temporary issue.",
            model="anthropic/claude|error",
        )

    zoho_cm = MagicMock()
    zoho_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    zoho_cm.__aexit__ = AsyncMock(return_value=False)
    with (
        patch.object(
            hub_agent, "find_or_create_conversation", AsyncMock(return_value=conv)
        ),
        patch("src.llm.engine.process_message", failed_process_message),
        patch(
            "src.integrations.inventory.zoho_inventory.ZohoInventoryClient",
            return_value=zoho_cm,
        ),
        patch("src.rag.embeddings.EmbeddingEngine", MagicMock()),
    ):
        suggestion = await hub_agent.generate_reply(FakeDb(), AsyncMock(), SUGGEST)  # type: ignore[arg-type]
    assert suggestion is None


async def test_reply_goes_back_to_hub_not_to_whatsapp() -> None:
    conv = SimpleNamespace(id="conv-1", customer_name=None)
    seen: dict[str, Any] = {}

    async def fake_process_message(**kwargs: Any) -> Any:
        seen.update(kwargs)
        seen["directives"] = hub_agent.hub_directives()
        record_hub_handoff("customer asked for a quotation")
        return SimpleNamespace(text="**CH 145 black** — 577 AED")

    zoho_cm = MagicMock()
    zoho_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    zoho_cm.__aexit__ = AsyncMock(return_value=False)
    db = FakeDb()
    with (
        patch.object(
            hub_agent, "find_or_create_conversation", AsyncMock(return_value=conv)
        ),
        patch("src.llm.engine.process_message", fake_process_message),
        patch(
            "src.integrations.inventory.zoho_inventory.ZohoInventoryClient",
            return_value=zoho_cm,
        ),
        patch("src.rag.embeddings.EmbeddingEngine", MagicMock()),
    ):
        suggestion = await hub_agent.generate_reply(db, AsyncMock(), SUGGEST)  # type: ignore[arg-type]
    assert suggestion is not None and suggestion["auto"] is True
    assert (
        suggestion["text"] == "*CH 145 black* — 577 AED"
    )  # WhatsApp formatting, as in the Wazzup path
    assert suggestion["handoff"] == {"reason": "customer asked for a quotation"}
    assert (
        seen["combined_text"] == "Need 2 chairs\nunder 700 AED"
        and seen["crm_client"] is None
    )
    assert isinstance(seen["messaging_client"], NoopMessaging) and isinstance(
        seen["zoho_client"], ReadOnlyZoho
    )
    assert any("Quote the regular price" in d for d in seen["directives"])
    assert (
        hub_agent.current_hub_turn() is None
    )  # the turn does not leak into the next job


async def test_job_is_off_without_keys_and_posts_the_reply_to_hub() -> None:
    assert (
        await hub_agent.process_hub_suggest({"redis": AsyncMock()}, SUGGEST)
        == "disabled"
    )

    posted: dict[str, Any] = {}

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> Any:
            posted.update(url=url, **kwargs)
            return SimpleNamespace(status_code=201)

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=FakeDb())
    session.__aexit__ = AsyncMock(return_value=False)
    reply = {"id": "noor-1", "type": "reply", "auto": True, "text": "Hello"}
    with (
        patch.object(settings, "hub_agent_enabled", True),
        patch.object(settings, "hub_api_key", "hubag_test"),
        patch.object(hub_agent, "generate_reply", AsyncMock(return_value=reply)),
        patch("src.core.database.async_session_factory", return_value=session),
        patch.object(hub_agent.httpx, "AsyncClient", return_value=FakeClient()),
    ):
        assert (
            await hub_agent.process_hub_suggest({"redis": AsyncMock()}, SUGGEST)
            == "sent"
        )
    assert posted["url"] == "https://hub.starec.ai/api/agent-api/suggestions"
    assert posted["headers"] == {"Authorization": "Bearer hubag_test"}
    assert posted["json"] == {
        "conversationId": "8c1f",
        "suggestions": [reply],
        "messageId": 5123,
    }


def test_worker_runs_the_hub_job_outside_restore_mode() -> None:
    from src import worker

    def names(restore: bool) -> list[str]:
        with patch.object(settings, "test_channel_restore_mode", restore):
            return [
                getattr(f, "name", getattr(f, "__name__", ""))
                for f in worker.build_worker_functions()
            ]

    assert HUB_JOB in names(False)
    # restore mode keeps its fixed allowlist (scripts/vps-deploy.sh enforces it)
    assert HUB_JOB not in names(True)
