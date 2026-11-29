import re
from unittest.mock import AsyncMock, patch

import pytest

from src.llm.communication_policy import (
    COMMERCIAL_CAPABILITIES,
    EVIDENCE_GROUNDING_POLICY,
    TREEJAR_SHOWROOM_MAP_URL,
)
from src.llm.prompts import build_system_prompt
from src.schemas.common import SalesStage


@pytest.mark.asyncio
async def test_build_system_prompt_default_language() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None
    prompt = await build_system_prompt(
        db, redis, SalesStage.GREETING.value, language="ru"
    )

    assert "You are Noor" in prompt
    assert "You work for Treejar" in prompt
    assert "The user prefers to communicate in English" in prompt
    assert "Russian" not in prompt
    assert not re.search(r"[Ѐ-ӿ]", prompt)
    assert "STAGE: GREETING" in prompt
    assert "Noor from Treejar" in prompt
    # The greeting stage asks for an answer, not for a name: the name request
    # is folded in deterministically by `apply_opening_guard`, so the stage
    # rule spends the model's attention on the customer's actual question.
    assert "Answer what the customer asked" in prompt
    assert "ask how you should address them" not in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_custom_language() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None
    prompt = await build_system_prompt(
        db, redis, SalesStage.SOLUTION.value, language="en"
    )

    assert "The user prefers to communicate in English" in prompt
    assert "STAGE: SOLUTION" in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_includes_compact_communication_policy() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.SOLUTION.value, language="en"
    )

    marker = "[COMMUNICATION RULES POLICY]"
    assert marker in prompt
    policy = prompt.split(marker, maxsplit=1)[1].split(
        "IMPORTANT: The user prefers", maxsplit=1
    )[0]
    assert "Source: docs/04-sales-dialogue-guidelines.md" in policy
    assert "preserved RU" not in policy
    assert "Opening and trust" in policy
    assert "sincere, specific compliment" in policy
    assert "tailors solutions" in policy
    assert "solution, not just a product" in policy
    assert "multiple options" in policy
    assert "approved discount" not in policy
    assert "FU1 before the 24h WhatsApp window closes" in policy
    assert "3d/7d via allowed templates" in policy
    assert "exact next step" in policy
    assert not re.search(r"[Ѐ-ӿ]", policy)
    assert len(policy) < 1600


@pytest.mark.asyncio
async def test_build_system_prompt_keeps_policy_when_base_prompt_is_overridden() -> (
    None
):
    db, redis = AsyncMock(), AsyncMock()

    async def fake_component(
        _db: AsyncMock, _redis: AsyncMock, name: str, default: str
    ) -> str:
        if name == "base_prompt":
            return "CUSTOM BASE PROMPT"
        if name.startswith("stage_"):
            return "CUSTOM STAGE RULE"
        return default

    with patch(
        "src.llm.prompts.get_system_prompt_component",
        side_effect=fake_component,
    ):
        prompt = await build_system_prompt(
            db, redis, SalesStage.SOLUTION.value, language="en"
        )

    assert "CUSTOM BASE PROMPT" in prompt
    assert "[COMMUNICATION RULES POLICY]" in prompt
    assert "CUSTOM STAGE RULE" in prompt
    assert prompt.index("CUSTOM BASE PROMPT") < prompt.index(
        "[COMMUNICATION RULES POLICY]"
    )
    assert prompt.index("[COMMUNICATION RULES POLICY]") < prompt.index(
        "The user prefers to communicate in English"
    )
    assert prompt.index("The user prefers to communicate in English") < prompt.index(
        "CUSTOM STAGE RULE"
    )


def test_commercial_capability_registry_uses_evidence_authorization_modes() -> None:
    expected_modes = {
        "quotation": "tool_required",
        "operational_price": "tool_required",
        "stock": "tool_required",
        "order_status": "tool_required",
        "product_options": "tool_required",
        "product_alternative": "tool_required",
        "supply_categories": "direct",
        "help_find": "direct",
        "selection_confirmation": "direct",
        "deferred_answer": "conditional",
        "showroom_visit": "direct",
        "project_samples": "conditional",
        "delivery_time_range": "direct",
        "assembly_installation": "direct",
        "specific_delivery_date": "manager_required",
        "made_to_order": "manager_required",
        "discount": "manager_required",
        "payment_terms": "manager_required",
        "warranty_after_sales": "manager_required",
        "off_catalog_sourcing": "manager_required",
        "site_visit": "manager_required",
        "manager_callback": "manager_required",
        "customer_owned_furniture": "not_offered",
        "recruitment": "not_offered",
        "partnership_supplier_pitch": "not_offered",
    }

    assert {
        name: capability.mode for name, capability in COMMERCIAL_CAPABILITIES.items()
    } == expected_modes
    assert all(
        capability.source.strip() for capability in COMMERCIAL_CAPABILITIES.values()
    )
    assert "docs/faq.md" in COMMERCIAL_CAPABILITIES["showroom_visit"].source
    assert "specific product will be available to try" in (
        COMMERCIAL_CAPABILITIES["showroom_visit"].instruction
    )
    assert "depending on project requirements" in (
        COMMERCIAL_CAPABILITIES["project_samples"].instruction
    )


def test_commercial_capability_registry_states_positive_permissions() -> None:
    forbidden_phrases = ("never", "do not", "don't", "cannot", "must not")

    offenders = {
        name: phrase
        for name, capability in COMMERCIAL_CAPABILITIES.items()
        for phrase in forbidden_phrases
        if phrase in capability.instruction.casefold()
    }

    assert offenders == {}
    assert "[WHAT NOOR MAY PROMISE]" in EVIDENCE_GROUNDING_POLICY
    assert "[AUTHORIZED COMMERCIAL CAPABILITIES]" not in EVIDENCE_GROUNDING_POLICY


def test_recruitment_redirect_keeps_the_application_with_the_sender() -> None:
    capability = COMMERCIAL_CAPABILITIES["recruitment"]
    instruction = capability.instruction.casefold()

    assert capability.mode == "not_offered"
    assert all(request in instruction for request in ("job", "internship", "cv"))
    assert "sales channel" in instruction
    assert "official application route" in instruction
    assert "leaving the application with the sender" in instruction
    assert not any(
        unsupported in instruction
        for unsupported in (
            "forward",
            "route your",
            "call you",
            "callback",
            "shortlist",
        )
    )


@pytest.mark.asyncio
async def test_customer_owned_furniture_redirect_covers_the_service_promise_family() -> (
    None
):
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.GREETING.value, language="en"
    )
    capability = COMMERCIAL_CAPABILITIES["customer_owned_furniture"]
    instruction = capability.instruction

    assert capability.mode == "not_offered"
    assert all(
        service in instruction
        for service in ("buy", "resell", "broker", "value", "assess")
    )
    assert "customer-owned furniture" in instruction
    assert "Treejar supplies office furniture" in instruction
    assert "choosing new items or furnishing the space" in instruction
    assert prompt.count(instruction) == 1
    assert "[CUSTOMER-OWNED FURNITURE POLICY]" not in prompt
    assert 'DO NOT reply with "I will check"' not in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_appends_immutable_evidence_grounding_policy() -> (
    None
):
    db, redis = AsyncMock(), AsyncMock()

    async def fake_component(
        _db: AsyncMock, _redis: AsyncMock, name: str, default: str
    ) -> str:
        if name == "base_prompt":
            return "CUSTOM BASE PROMPT WITHOUT GROUNDING"
        if name == "communication_rules_policy":
            return "CUSTOM COMMUNICATION POLICY WITHOUT GROUNDING"
        if name.startswith("stage_"):
            return "CUSTOM STAGE RULE WITHOUT GROUNDING"
        return default

    with patch(
        "src.llm.prompts.get_system_prompt_component",
        side_effect=fake_component,
    ):
        prompt = await build_system_prompt(
            db, redis, SalesStage.SOLUTION.value, language="en"
        )

    marker = "[EVIDENCE GROUNDING POLICY]"
    assert marker in EVIDENCE_GROUNDING_POLICY
    assert prompt.count(marker) == 1
    assert prompt.index("CUSTOM BASE PROMPT") < prompt.index(marker)
    assert prompt.index("CUSTOM COMMUNICATION POLICY") < prompt.index(marker)
    assert prompt.index("CUSTOM STAGE RULE") < prompt.index(marker)
    assert "Unknown or unconfirmed does not mean unavailable" in prompt
    assert "Do not infer medical" in prompt
    assert "showroom_visit [direct]" in prompt
    assert TREEJAR_SHOWROOM_MAP_URL in prompt
    assert "project_samples [conditional]" in prompt
    assert "stock [tool_required]" in prompt
    assert "discount [manager_required]" in prompt
    assert "payment links, invoices, card fees and payment confirmation" in prompt
    assert "A successful escalation confirms the referral only" in prompt
    assert "use one verified tool, one useful clarification, or manager handoff" in (
        prompt
    )
    assert COMMERCIAL_CAPABILITIES["deferred_answer"].instruction in prompt
    assert COMMERCIAL_CAPABILITIES["stock"].instruction in prompt
    future_check_prohibition = (
        "never offer or promise to check, confirm, look up, or verify it later"
    )
    assert future_check_prohibition not in prompt
    normalized_prompt = " ".join(prompt.split())
    assert (
        "A later disclaimer does not cancel an earlier positive promise"
        in normalized_prompt
    )
    assert (
        "do not suggest a showroom visit or trying a product as evidence or as "
        "a substitute for medical evidence"
    ) in normalized_prompt


@pytest.mark.asyncio
async def test_build_system_prompt_unknown_stage() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None
    # If a database field has an invalid stage string, we default to generic
    prompt = await build_system_prompt(db, redis, "unknown_stage_123", language="ru")

    # Should contain base rules
    assert "You are Noor" in prompt
    assert "The user prefers to communicate in English" in prompt
    # Shouldn't crash and returns at least the base
    assert len(prompt) > 100


@pytest.mark.asyncio
async def test_build_system_prompt_keeps_first_turn_orders_autonomous() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.GREETING.value, language="en"
    )

    assert "installation, MOQ, quotation" in prompt
    assert "a first-turn order request below the wholesale threshold" in prompt
    assert "even with quantity\n  and logistics" in prompt
    assert "product confirmation and quotation first" in prompt
    assert "Escalate only for these critical situations" in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_requires_accepted_quote_before_order_handoff() -> (
    None
):
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.GREETING.value, language="en"
    )

    assert "accepted an already prepared quotation" in prompt
    assert "a human must" in prompt
    assert "process the confirmed order" in prompt
    assert "Never claim" in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_preserves_non_escalation_for_bulk_and_addon_decline() -> (
    None
):
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.GREETING.value, language="en"
    )

    # tj-asty.2: Victor's routes moved wholesale/bulk and made-to-order out of
    # the never-escalate list; MOQ, quotations and colour options stay in it.
    assert "installation, MOQ, quotation" in prompt
    assert "colour/finish option" in prompt
    assert "ordinary no-match search" in prompt
    assert "Treejar B2B handoff routes" in prompt
    assert "refusal of an optional add-on" in prompt
    assert '"No" to chairs after choosing a workstation' in prompt


@pytest.mark.asyncio
async def test_build_system_prompt_defers_product_search_budget_to_runtime() -> None:
    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None

    prompt = await build_system_prompt(
        db, redis, SalesStage.SOLUTION.value, language="en"
    )

    assert "at most ONE silent retry" not in prompt
    assert "Never do more than 2 `search_products` calls" not in prompt
    assert "If two product searches" not in prompt
    assert "Never send an interim message like" in prompt
    assert "Let me try a more specific search for you" in prompt


@pytest.mark.asyncio
async def test_get_system_prompt_component_accepts_str_and_bytes_from_redis() -> None:
    """Redis cache hits work with both decode_responses=True (str) and raw bytes (AD-33)."""
    from src.llm.prompts import get_system_prompt_component

    db, redis = AsyncMock(), AsyncMock()

    redis.get.return_value = "CACHED STRING PROMPT"
    str_result = await get_system_prompt_component(
        db, redis, "base_prompt", "DEFAULT PROMPT"
    )
    assert str_result == "CACHED STRING PROMPT"
    db.execute.assert_not_awaited()

    redis.get.return_value = b"CACHED BYTES PROMPT"
    bytes_result = await get_system_prompt_component(
        db, redis, "base_prompt", "DEFAULT PROMPT"
    )
    assert bytes_result == "CACHED BYTES PROMPT"
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_system_prompt_component_sentinel_serves_updated_code_default() -> (
    None
):
    """When DB has no override, Redis caches a code-default sentinel so deploys never serve stale prompts."""
    from unittest.mock import MagicMock

    from src.llm.prompts import (
        _PROMPT_CODE_DEFAULT_SENTINEL,
        get_system_prompt_component,
    )

    db, redis = AsyncMock(), AsyncMock()
    redis.get.return_value = None
    db_result = MagicMock()
    db_result.scalars.return_value.first.return_value = None
    db.execute.return_value = db_result

    first = await get_system_prompt_component(
        db, redis, "base_prompt", "CODE PROMPT V1"
    )
    assert first == "CODE PROMPT V1"
    redis.set.assert_awaited_once_with(
        "prompt:base_prompt", _PROMPT_CODE_DEFAULT_SENTINEL, ex=3600
    )

    # After a deploy updates default to V2 while Redis still holds the sentinel:
    redis.get.return_value = _PROMPT_CODE_DEFAULT_SENTINEL.encode("utf-8")
    second = await get_system_prompt_component(
        db, redis, "base_prompt", "CODE PROMPT V2"
    )
    assert second == "CODE PROMPT V2"
