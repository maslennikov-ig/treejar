from __future__ import annotations

import datetime
import inspect
import json
import logging
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import wraps
from time import monotonic
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, SkipValidation, ValidationError
from pydantic_ai import RunContext, ToolReturn
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.text_utils import (
    SKU_HOMOGLYPH_TRANSLATION as _SKU_HOMOGLYPH_TRANSLATION,
)
from src.core.text_utils import (
    normalize_text as _normalize_text,
)
from src.dialogue.claim_contract import (
    AttributeClaim,
    ClaimInput,
    ContractResult,
    RetrievedRow,
    apply_contract,
    assumption_eligible_paths,
    signals_a_project,
)
from src.dialogue.count_words import COUNT_PATTERN, count_value, head_count
from src.dialogue.decision_state import REQUIREMENTS_SUMMARY_DIRECTIVE
from src.dialogue.state import DialogueState
from src.integrations.crm.zoho_crm import ZohoCRMClient
from src.integrations.inventory.zoho_inventory import ZohoInventoryClient
from src.integrations.messaging.base import MessagingProvider
from src.llm.catalog_families import (
    CATALOG_PRODUCT_FAMILIES,
    CatalogFamily,
    catalog_text_families,
    contains_catalog_term,
)
from src.llm.company_faq import grounded_faq_amounts, has_quote_delivery_context
from src.llm.money import (
    AMOUNT_TOKEN_PATTERN,
    BUDGET_AED_CURRENCY_PATTERN,
    BUDGET_AR_CURRENCY_PATTERN,
    amount_with_uae_vat,
    canonical_amount,
)
from src.llm.outbound_reply_guard import looks_like_structured_payload
from src.llm.package_math import PricedLine
from src.llm.response_policy import AskKind, append_required_tool_disclosure
from src.llm.response_runtime import ProductMediaPayload
from src.llm.safety import extract_run_usage
from src.llm.verified_answers import query_names_specific_item
from src.models.conversation import Conversation
from src.rag.embeddings import EmbeddingEngine
from src.services.customer_language import is_arabic_customer_language
from src.services.runtime_execution_evidence import (
    RuntimeToolTrace,
    build_runtime_tool_trace,
)

logger = logging.getLogger("src.llm.engine")

_CROSS_SELL_REQUEST_RE = re.compile(r"\bcross(?:-|\s)?sell\b", re.IGNORECASE)


def _engine_runtime() -> Any:
    return sys.modules["src.llm.engine"]


def _coerce_inventory_item(
    raw_item: Any,
    *,
    require_item_id: bool,
) -> dict[str, Any] | None:
    return cast(
        "dict[str, Any] | None",
        _engine_runtime()._coerce_inventory_item(
            raw_item,
            require_item_id=require_item_id,
        ),
    )


def _string_value(value: Any) -> str:
    return cast("str", _engine_runtime()._string_value(value))


_ACTIVE_PRODUCT_MEDIA_AUDIT_STATUSES = (
    "pending",
    "sent",
    "delivered",
    "read",
    "edited",
    "provider_duplicate",
)


def _search_products_limit_message(*, include_no_results: bool = False) -> str:
    prefix = "No products found matching the query. " if include_no_results else ""
    return (
        prefix + "Search limit reached for this customer message. "
        "Do not call search_products again. "
        "Answer using the previous search results if you already have relevant items. "
        "Otherwise explain plainly that no matching item was found in our catalog "
        "and offer nearby categories we carry or one clarifying question. "
        "Never promise to check with the team or come back later on unsearched or "
        "unfound items unless escalate_to_manager confirmed a handoff."
    )


def _explicit_product_option_cap(text: str) -> int | None:
    """Return a small explicit recommendation cap from the customer request."""
    normalized = " ".join(text.casefold().split())
    if not normalized:
        return None

    if re.search(
        r"\b(?:one|1)\s+(?:or|to)\s+(?:two|2)\b"
        r"(?=.{0,80}\b(?:options?|alternatives?|recommendations?|products?)\b)",
        normalized,
    ):
        return 2
    if re.search(r"(?:خيارًا|خيارا)\s+أو\s+خيارين", normalized):
        return 2

    count_match = re.search(
        r"\b(?:up to|at most|no more than|recommend|show|suggest|give|compare)"
        r"(?:\s+me)?\s+(?P<count>one|two|three|1|2|3)\b"
        r"(?=.{0,80}\b(?:options?|alternatives?|recommendations?|products?)\b)",
        normalized,
    )
    if count_match is None:
        return None

    return {
        "one": 1,
        "1": 1,
        "two": 2,
        "2": 2,
        "three": 3,
        "3": 3,
    }[count_match.group("count")]


_CATALOG_CAPACITY_RE = re.compile(
    rf"\b(?P<count>{COUNT_PATTERN})(?:[\s-]+)"
    r"(?:person|people|staff|employees?|users?|seats?)\b",
    re.IGNORECASE,
)
_CATALOG_UNIT_PRODUCT_TERMS = (
    "chair",
    "desk",
    "stool",
)
CatalogFactDomain = Literal["acoustic", "footprint"]
CatalogAmount = Annotated[float, Field(ge=0, le=10_000_000)]
_ACOUSTIC_FACT_GAP = "acoustic_performance=not_stated"
_FOOTPRINT_FACT_GAP = "footprint_dimensions=not_stated"
_CATALOG_PRODUCT_FAMILIES = CATALOG_PRODUCT_FAMILIES
_GENERIC_OFFICE_OPENING_RE = re.compile(
    r"\b(?:small|new|our|the|an?|your)?\s*office\b|(?:مكتب|مكاتب)",
    re.IGNORECASE,
)
_CATALOG_PLANNING_KEY = "catalog_planning_v1"
_CATALOG_BUDGET_CAP_RE = re.compile(
    r"(?:\b(?:under|below|within|up\s+to|maximum|max(?:imum)?\s+of)\s+"
    rf"(?:(?P<currency_before>{BUDGET_AED_CURRENCY_PATTERN})\s*)?"
    rf"(?P<amount_before>{AMOUNT_TOKEN_PATTERN})"
    rf"(?:\s*(?P<currency_after>{BUDGET_AED_CURRENCY_PATTERN}))?\b|"
    rf"\b(?P<currency_leading>{BUDGET_AED_CURRENCY_PATTERN})\s*"
    rf"(?P<amount_leading>{AMOUNT_TOKEN_PATTERN})\s+"
    r"(?:or\s+less|max(?:imum)?|cap)\b"
    # tj-asty.1: the budget named as such, in English or Arabic, before or
    # after its amount (see `test_package_math` for the phrasings).
    rf"|\bbudget\b\s*(?:(?:is|of|:|=|around|about)\s*)?"
    rf"(?:{BUDGET_AED_CURRENCY_PATTERN})\s*(?P<amount_budget_a>{AMOUNT_TOKEN_PATTERN})"
    rf"|\bbudget\b\s*(?:(?:is|of|:|=|around|about)\s*)?"
    rf"(?P<amount_budget_b>{AMOUNT_TOKEN_PATTERN})\s*(?:{BUDGET_AED_CURRENCY_PATTERN})\b"
    rf"|\bbudget\b[^.?!\n]{{0,60}}?\b(?:is|of)\s+"
    rf"(?:(?:{BUDGET_AED_CURRENCY_PATTERN})\s*)?(?P<amount_budget_c>{AMOUNT_TOKEN_PATTERN})"
    rf"(?:\s*(?:{BUDGET_AED_CURRENCY_PATTERN}))?\b"
    r"|(?:ال|ب)?ميزاني[ةه](?:\s+(?:الإجمالية|الاجمالية|الكلية))?\s*(?:هي\s*|:\s*)?"
    rf"(?P<amount_budget_ar>{AMOUNT_TOKEN_PATTERN})(?:\s*(?:{BUDGET_AR_CURRENCY_PATTERN}))?)",
    re.IGNORECASE,
)
_BUDGET_AMOUNT_GROUPS = (
    "amount_before",
    "amount_leading",
    "amount_budget_a",
    "amount_budget_b",
    "amount_budget_c",
    "amount_budget_ar",
)
_PER_ITEM_PRICE_RE = re.compile(
    r"\b(?:each|apiece|per\s+[\w-]+)\b|(?:لكل|للقطعة)",
    re.IGNORECASE,
)
_TOTAL_BUDGET_RE = re.compile(
    r"\b(?:total|overall|combined|complete\s+total)\b|"
    r"(?:الإجمالي|الاجمالي)",
    re.IGNORECASE,
)
_BUDGET_CLAUSE_BOUNDARY_RE = re.compile(
    r"[.;\n،؛]|\b(?:and|but|then)\b",
    re.IGNORECASE,
)
_CATALOG_COMPLETE_COVERAGE_TERMS = (
    "cheaper",
    "lowest cost",
    "complete configuration",
    "full configuration",
    "cover all",
    "all seats",
    "all staff",
    "الأرخص",
    "اقل تكلفة",
    "أقل تكلفة",
    "تكوين كامل",
)
_CATALOG_CONTINUATION_TERMS = (
    "this",
    "that",
    "same",
    "selected",
    "configuration",
    "cheaper",
    "alternative",
    "cross-sell",
    "cross sell",
    "remaining",
    "continue",
    "instead",
    "correction",
    "update",
    "هذا",
    "هذه",
    "نفس",
    "التكوين",
    "المتبقي",
    "استمر",
    "بدلا",
    "تحديث",
)
_NEW_CATALOG_INTENT_RE = re.compile(
    r"\b(?:now\s+)?(?:i|we)\s+(?:need|want|am\s+looking\s+for|"
    r"are\s+looking\s+for)\b|(?:أحتاج|احتاج|نحتاج|أريد|اريد)",
    re.IGNORECASE,
)
_NEW_CATALOG_ACTION_RE = re.compile(
    r"\b(?:new|another)\b|"
    r"(?:جديد|الجديد|جديدة|الجديدة|آخر|اخر|أخرى|اخرى)",
    re.IGNORECASE,
)
_NEW_CATALOG_CONTEXT_RE = re.compile(
    r"\b(?:office|order|configuration|request|project)\b|"
    r"(?:مكتب|التكوين|طلب|مشروع)",
    re.IGNORECASE,
)
_CATALOG_OPTION_CONTEXT_RE = re.compile(
    r"\b(?:option|alternative|variant)\b|(?:خيار|بديل)",
    re.IGNORECASE,
)
_CATALOG_PLAN_REFERENCE_RE = re.compile(
    r"\b(?:this|that|same|selected)\s+(?:selected\s+)?"
    r"(?:configuration|selection|plan)\b|"
    r"(?:هذا|هذه|نفس)\s+(?:التكوين|الاختيار|الخطة)",
    re.IGNORECASE,
)
_ADD_CATALOG_ACTION_RE = re.compile(
    r"\b(?:add|also|too)\b|(?:أضف|اضف|أيضاً|أيضا|ايضاً|ايضا)",
    re.IGNORECASE,
)
_REPLACE_CATALOG_ACTION_RE = re.compile(
    r"\b(?:instead|replace|switch|swap)\b|(?:بدلا|بدلاً|استبدل)",
    re.IGNORECASE,
)


class CatalogPlanningContext(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    version: Literal[1, 2] = 2
    epoch: int = Field(default=1, ge=1, le=1_000_000)
    requested_seats: int | None = Field(default=None, gt=0, le=1000)
    families: tuple[CatalogFamily, ...] = ()
    complete_coverage: bool = False
    budget_cap: float | None = Field(default=None, gt=0, le=10_000_000)
    per_item_cap: float | None = Field(default=None, gt=0, le=10_000_000)
    family_totals: dict[CatalogFamily, CatalogAmount] = Field(default_factory=dict)

    @property
    def selected_total(self) -> float | None:
        required_families = set(self.families)
        if not required_families or not required_families.issubset(self.family_totals):
            return None
        return round(
            sum(self.family_totals[family] for family in required_families),
            2,
        )


@dataclass(frozen=True, slots=True)
class VerifiedCatalogLine:
    family: CatalogFamily
    name: str
    sku: str
    quantity: int
    unit_price: float
    total: float
    currency: str
    stock: int
    capacity: int


@dataclass(frozen=True, slots=True)
class StockSnapshot:
    sku: str
    available: int
    source: Literal["zoho", "catalog"]
    as_of: datetime.datetime
    provenance: Literal["authoritative", "unconfirmed"] = "authoritative"


@dataclass(frozen=True, slots=True)
class VerifiedCrossSell:
    name: str
    sku: str | None
    price: float
    currency: str
    stock: int


@dataclass(frozen=True, slots=True)
class VerifiedCatalogFactProduct:
    name: str
    sku: str
    price: float | None
    currency: str
    stock: int
    description: str
    capacity: int | None
    fact_gaps: tuple[str, ...]
    search_call: int = 0
    result_rank: int = 0


@dataclass(frozen=True, slots=True)
class _CatalogCoverageCandidate:
    family: CatalogFamily
    name: str
    sku: str
    capacity: int
    stock: int
    unit_price: float
    currency: str


@dataclass(frozen=True)
class CatalogBudgetConstraints:
    total_cap: float | None = None
    per_item_cap: float | None = None


def _requested_seat_count(text: str) -> int | None:
    # "6 senior designers", "a team of fifteen", "لفريق من ستة أشخاص".
    return head_count(_normalize_text(text), allow_modifiers=True)


@dataclass(frozen=True)
class AnchorFamily:
    """One family the anchor is allowed to name, and how a row joins it."""

    key: str
    name_terms: tuple[str, ...]
    taxonomy_terms: tuple[str, ...]
    label_en: str
    label_ar: str


@dataclass(frozen=True)
class AnchorCatalogRow:
    """One catalog row as the anchor reads it."""

    name: str
    category: str | None
    subcategory: str | None
    price: float | None
    stock: int | None


@dataclass(frozen=True)
class CatalogAnchor:
    """Rendered floor plus the volume caveat the winning rows require."""

    line: str
    has_limited_stock: bool
    grounded_amounts: tuple[float, ...]


# Narrower than the family term lists on purpose: the anchor names what it
# prices. A row joins a family only when its name *and* its catalog taxonomy
# both say so, and it joins exactly one -- the first it matches.
#
# `tj-3jo0`: the name alone was not enough. "Desk height pedestal", a Storage /
# Pedestal row, headed "desks and workstations" and priced the whole clause at
# AED 154 while the cheapest orderable desk or workstation was AED 491. The same
# rule counted workstation chairs as desks. Requiring the taxonomy to agree
# removes both, and the order below settles the overlap the honest way: a
# workstation chair is a chair.
_ANCHOR_FAMILIES: tuple[AnchorFamily, ...] = (
    AnchorFamily(
        key="seating",
        name_terms=("chair",),
        taxonomy_terms=("chair",),
        label_en="Chairs",
        label_ar="الكراسي",
    ),
    AnchorFamily(
        key="workspace",
        name_terms=("desk", "workstation"),
        taxonomy_terms=("desk", "workstation"),
        label_en="desks and workstations",
        label_ar="المكاتب ومحطات العمل",
    ),
)
# An anchor is the price one customer can act on now. Owner decision 2026-08-14:
# one available unit is a real purchasable floor; volume is a separate promise
# and is disclosed whenever the winning row has fewer than five units.
_ANCHOR_MIN_STOCK = 1
_anchor_line_cache: dict[str, CatalogAnchor | None] = {}


def _rounded_anchor_amount(lowest: float) -> float:
    """Return the whole-AED floor printed by the approved `from` convention."""

    return float(f"{float(lowest):.0f}")


def _anchor_part(lowest: float, *, label: str, is_arabic: bool) -> str:
    amount = f"{_rounded_anchor_amount(lowest):,.0f}"
    return f"{label} من {amount} درهم" if is_arabic else f"{label} from AED {amount}"


def anchor_family_of_row(row: AnchorCatalogRow) -> AnchorFamily | None:
    """The one family this row may be priced under, or none."""

    name = str(row.name or "").casefold()
    taxonomy = f"{row.category or ''} {row.subcategory or ''}".casefold()
    for family in _ANCHOR_FAMILIES:
        names_it = any(term in name for term in family.name_terms)
        catalogued_as_it = any(term in taxonomy for term in family.taxonomy_terms)
        if names_it and catalogued_as_it:
            return family
    return None


def catalog_anchor_from_catalog_rows(
    rows: Iterable[AnchorCatalogRow],
    *,
    language: str,
) -> CatalogAnchor | None:
    """The same anchor as `catalog_anchor`, from rows already in hand.

    `tj-rdqc`: the measured round has no database. It has the pinned catalog
    snapshot the retrieval evidence was built on, which holds the same rows the
    query below reads, so it derives the anchor here rather than sending an
    opening with no price where production adds one. The families, the stock
    floor and the wording are declared once and used by both callers, so a
    round follows production when production changes.

    A row missing either number is skipped exactly as the query's `IS NOT NULL`
    skips it.
    """

    is_arabic = is_arabic_customer_language(language)
    lowest: dict[str, tuple[float, int]] = {}
    for row in rows:
        price, stock = row.price, row.stock
        if price is None or stock is None or price <= 0 or stock < _ANCHOR_MIN_STOCK:
            continue
        family = anchor_family_of_row(row)
        if family is None:
            continue
        current = lowest.get(family.key)
        if current is None or price < current[0]:
            lowest[family.key] = (price, stock)
    parts = [
        _anchor_part(
            lowest[family.key][0],
            label=(family.label_ar if is_arabic else family.label_en),
            is_arabic=is_arabic,
        )
        for family in _ANCHOR_FAMILIES
        if family.key in lowest
    ]
    if not parts:
        return None
    # `tj-b8il`: Arabic separates clauses with its own comma. The full stop is
    # the Latin one in both languages -- Modern Standard Arabic writes it that
    # way, and U+06D4 belongs to Urdu and Persian, not to a UAE customer.
    separator = "، " if is_arabic else ", "
    return CatalogAnchor(
        line=separator.join(parts) + ".",
        has_limited_stock=any(stock < 5 for _price, stock in lowest.values()),
        grounded_amounts=tuple(
            _rounded_anchor_amount(lowest[family.key][0])
            for family in _ANCHOR_FAMILIES
            if family.key in lowest
        ),
    )


def anchor_line_from_catalog_rows(
    rows: Iterable[AnchorCatalogRow],
    *,
    language: str,
) -> str | None:
    """Compatibility surface for callers that only need the exact line."""

    anchor = catalog_anchor_from_catalog_rows(rows, language=language)
    return anchor.line if anchor is not None else None


async def catalog_anchor(db: AsyncSession, language: str) -> CatalogAnchor | None:
    """Build the live purchasable price floor and its volume qualification.

    The cheapest live row in each of the two families a customer names first.
    It exists so the opening reply carries a real number before the customer has
    told us anything, which is what both research reports of 2026-08-09 say the
    first message must do.

    Every figure is a catalog row. There is no fallback text with a number in
    it: if the catalog cannot answer, the reply simply goes out without an
    anchor rather than with an invented one.

    `tj-3jo0`: this used to run one `MIN(price)` per family in SQL, which is why
    it could not tell a Storage / Pedestal row from a desk -- the query only saw
    the name. It reads the orderable rows and hands them to the same pure
    function the measured round uses, so there is one family rule and not two.
    """

    from src.models.product import Product

    is_arabic = is_arabic_customer_language(language)
    cache_key = "ar" if is_arabic else "en"
    if cache_key in _anchor_line_cache:
        return _anchor_line_cache[cache_key]

    result = await db.execute(
        select(
            Product.name_en,
            Product.category,
            Product.subcategory,
            Product.price,
            Product.stock,
        ).where(
            Product.price.is_not(None),
            Product.price > 0,
            Product.stock >= _ANCHOR_MIN_STOCK,
        )
    )
    rows = [
        AnchorCatalogRow(
            name=str(name or ""),
            category=category,
            subcategory=subcategory,
            price=(float(price) if isinstance(price, int | float | Decimal) else None),
            stock=stock,
        )
        for name, category, subcategory, price, stock in result.all()
    ]

    anchor = catalog_anchor_from_catalog_rows(rows, language=language)
    _anchor_line_cache[cache_key] = anchor
    return anchor


async def catalog_anchor_line(db: AsyncSession, language: str) -> str | None:
    """Compatibility surface for callers that only need the exact line."""

    anchor = await catalog_anchor(db, language)
    return anchor.line if anchor is not None else None


# `tj-7vhq`. The anchor puts a price on the table before the customer has asked
# for one, and on a bare greeting -- a third of every conversation this channel
# has -- that is the whole point of it. On a message that is not about furniture
# it is worse than silence: on 2026-08-13 a job application received chair and
# desk prices and, three sentences later, the news that this channel cannot
# process applications.
#
# The test is deliberately one-sided. Saying nothing about furniture still earns
# the anchor, because that is the case it was built for; only a message that
# positively says it is about something else loses it. A named piece of
# furniture then wins the argument back, so a supplier pitching chairs is still
# answered with our own prices.
#
# The word "furniture" is not one of those names, and that is the whole
# calibration: the applicant on dialog 28 wrote it about the industry they want
# to work in. A need is stated in items -- a chair, a desk, ten workstations --
# and the industry is stated in the abstract noun.
_ANCHORLESS_OPENING_RE = re.compile(
    r"\bcv\b|\bresum(?:e|es)\b|curriculum\s+vitae|\bvacanc(?:y|ies)\b"
    r"|\bjob\s+(?:application|vacanc(?:y|ies)|opening|opportunit(?:y|ies)|interview)\b"
    r"|\b(?:looking|apply(?:ing)?)\s+for\s+(?:a\s+|any\s+)?job\b"
    r"|\bhiring\b|\brecruit(?:er|ment|ing)?\b|\bapplicants?\b"
    r"|\bapply\s+for\s+(?:a|the|this|any)\s+(?:position|role|vacancy)\b"
    r"|\bemployment\b|\bsalary\b|\binternship\b|\bfresher\b"
    r"|tracking\s+number|\bawb\b|\bwaybill\b|out\s+for\s+delivery|\bconsignment\b"
    r"|\bcourier\b|\bshipments?\b|has\s+been\s+(?:shipped|dispatched|delivered)"
    r"|investment\s+opportunit(?:y|ies)|\bseo\b|digital\s+marketing|\bbacklinks?\b"
    r"|\bcrypto\w*|business\s+proposal|partnership\s+proposal"
    r"|سيرة\s*ذاتية|وظيف|وظائف|توظيف|أبحث\s+عن\s+عمل|راتب"
    r"|رقم\s+التتبع|شحنة|الشحنة|تم\s+الشحن"
    r"|تسويق\s+رقمي|فرصة\s+استثمار",
    re.IGNORECASE | re.UNICODE,
)
_FURNITURE_MENTION_RE = re.compile(
    r"\bchairs?\b|\bdesks?\b|\btables?\b|\bsofas?\b|\bcabinets?\b"
    r"|\bworkstations?\b|\bpedestals?\b|\bwardrobes?\b|\bshel(?:f|ves|ving)\b"
    r"|\bcredenzas?\b|\bpartitions?\b|\bcatalogue?s?\b"
    r"|كرسي|كراسي|مكتب|مكاتب|طاولة|طاولات|كنب|خزانة|خزائن|رفوف|كتالوج",
    re.IGNORECASE | re.UNICODE,
)

# `tj-loge.4`. "I am interested in purchasing office furniture. Could you
# assist me?" (2026-11-05, a Google Ads lead) states that the customer wants to
# buy, and nothing about what. The first reply searched "office furniture" and
# led with three workstation frames before the customer had named any need.
# Wanting furniture in general is not a category: such a message earns the
# list of what Treejar supplies and one question, never products or prices.
#
# The test is narrow on purpose. It needs a purchase-interest or help phrase,
# and it is cancelled by anything that already reads as a need: a named item or
# family, a number, a head count or space, or a question about price. "Hello"
# and "How much are your prices?" keep the anchor they were calibrated for.
_GENERIC_PURCHASE_INTEREST_RE = re.compile(
    r"\bfurniture\b|\bfurnish\w*|\bassist\w*|\bhelp\b"
    r"|\binterested\b|\bpurchas\w*|\bbuy\w*|\benquir\w*|\binquir\w*"
    r"|أثاث|مساعد|شراء",
    re.IGNORECASE | re.UNICODE,
)
_STATED_NEED_RE = re.compile(
    r"\d|\bpods?\b|\bbooths?\b|\blockers?\b|\bsafes?\b|\bstools?\b|\bseating\b"
    r"|\bwork\s*stations?\b|\bpeople\b|\bpersons?\b|\bstaff\b|\bemployees?\b"
    r"|\bteam\b|\bseats?\b|\brooms?\b|\bfloors?\b|\bvilla\b|\bbudget\b"
    r"|\bprices?\b|\bpricing\b|\bcosts?\b|\bquot\w*|\bdelivery\b|\bstock\b",
    re.IGNORECASE | re.UNICODE,
)


def names_no_furniture_need(customer_text: str) -> bool:
    """A message that wants to buy furniture without saying which furniture.

    True only for a generic purchase-interest or help request ("I am interested
    in purchasing office furniture. Could you assist me?"). Any named item,
    family, quantity, space or price question makes it a stated need.
    """

    text = str(customer_text or "")
    if not _GENERIC_PURCHASE_INTEREST_RE.search(text):
        return False
    return not text_states_a_furniture_need(text)


def text_states_a_furniture_need(text: str) -> bool:
    """Whether text names an item, family, quantity, space or price question."""

    text = str(text or "")
    if _FURNITURE_MENTION_RE.search(text) or _STATED_NEED_RE.search(text):
        return True
    if _catalog_product_families(text):
        return True
    return _requested_seat_count(text) is not None


def opening_wants_a_price_anchor(customer_text: str) -> bool:
    """Whether a first turn on this message should carry the catalog anchor."""

    text = str(customer_text or "")
    if names_no_furniture_need(text):
        return False
    if not _ANCHORLESS_OPENING_RE.search(text):
        return True
    return bool(_FURNITURE_MENTION_RE.search(text))


GENERIC_INTEREST_SEARCH_CONTRACT = (
    "The customer has said they want office furniture but has not named any "
    "item, category, quantity or space yet, so no products were searched. Do "
    "not list products, models or prices in this reply. Say in one sentence "
    "what Treejar supplies (office chairs, desks and manager desks, "
    "workstations, meeting tables, storage, sofas and acoustic pods) and ask "
    "one question about what they are furnishing."
)

# `tj-loge.4`. On 2026-11-05 "Work station with cabinet" was answered first
# with WK 360 and WK 120 frames ("frame-only; tabletops and cabinets are not
# included") and only then with the SKYLAND EVOQ workstation with a fixed
# cabinet. Vector order cannot tell a frame from the desk it belongs to, so a
# component row is recognised from its own text and moved behind every
# complete product, unless the customer asked for frames or parts.
_COMPONENT_ONLY_TEXT_RE = re.compile(
    r"\bframe[\s-]+only\b|\bonly\s+(?:the\s+)?frames?\b"
    r"|\b(?:base|legs?)[\s-]+only\b"
    r"|\b(?:table\s*)?tops?(?:\s*(?:,|and|&)\s*\w+)*\s+(?:is\s+|are\s+)?"
    r"(?:not\s+included|sold\s+separately)"
    r"|\bwithout\s+(?:the\s+|a\s+)?(?:table\s*)?tops?\b"
    r"|\bspare\s+parts?\b|\breplacement\s+parts?\b",
    re.IGNORECASE,
)
# A desk "with steel frame" or "white top, black frame" is a desk; a row whose
# name is just a frame ("WK 360 6-seat workstation frame") is not.
_COMPONENT_ONLY_NAME_RE = re.compile(
    r"(?<!metal\s)(?<!steel\s)(?<!chrome\s)(?<!wooden\s)"
    r"(?<!aluminium\s)(?<!aluminum\s)\bframes?\b",
    re.IGNORECASE,
)
_COMPLETE_ITEM_NAME_RE = re.compile(
    r"\bwith\b|\btops?\b|\btabletops?\b|\bchairs?\b|\bstools?\b|\bsofas?\b",
    re.IGNORECASE,
)
_COMPONENT_REQUEST_RE = re.compile(
    r"\bframes?\b|\bbases?\b|\blegs\b|\bspare\s+parts?\b|\breplacement\s+parts?\b"
    r"|\bcomponents?\b|\bwithout\s+(?:the\s+|a\s+)?(?:table\s*)?tops?\b",
    re.IGNORECASE,
)
_EXPLICIT_COMPONENT_REQUEST_RE = re.compile(
    r"\bframe[\s-]+only\b|\bframes?\s+only\b|\bonly\s+(?:the\s+)?frames?\b"
    r"|\b(?:base|legs?)[\s-]+only\b|\bonly\s+(?:the\s+)?(?:base|legs)\b"
    r"|\bwithout\s+(?:the\s+|a\s+)?(?:table\s*)?tops?\b"
    r"|\bspare\s+parts?\b|\breplacement\s+(?:parts?|frames?|bases?|legs)\b"
    r"|\bcomponents?\b|\b(?:table\s*)?tops?\s+only\b",
    re.IGNORECASE,
)
_COMPONENT_MODIFIER_CLAUSE_RE = re.compile(
    r"\b(?:with|on|having|featuring)\b[^.!?\n,;]{0,60}\b(?:frames?|bases?|legs)\b",
    re.IGNORECASE,
)
_COMPLETE_TOP_ITEM_RE = re.compile(
    r"(?=.*\b(?:table\s*)?tops?\b)"
    r"(?=.*\b(?:desks?|tables?|workstations?)\b)",
    re.IGNORECASE | re.DOTALL,
)
_ECONOMICAL_REQUEST_RE = re.compile(
    r"\b(?:economical|budget[\s-]+friendly|on\s+a\s+budget|"
    r"(?:low|tight|small)\s+budget|affordable|cheap(?:er|est)?|inexpensive|"
    r"cost[\s-]+effective|low[\s-]*(?:cost|price)|entry[\s-]*level)\b"
    r"|\bbudget\s+(?:office\s+)?(?:chairs?|desks?|tables?|workstations?|"
    r"sofas?|options?|models?|range|tier)\b"
    r"|(?:اقتصاد(?:ي|ية)|رخيص(?:ة)?|بسعر\s+(?:مناسب|معقول|اقتصادي)|"
    r"أسعار\s+(?:مناسبة|معقولة|اقتصادية)|ميزانية\s+(?:محدودة|منخفضة))",
    re.IGNORECASE,
)
_COLOUR_VARIANT_REQUEST_RE = re.compile(
    r"\b(?:colou?rs?|finishes?|shades?|variants?)\b"
    r"|(?:ألوان|الألوان|لون)",
    re.IGNORECASE,
)
_DIVERSITY_COLOUR_WORDS = frozenset(
    {
        "beige",
        "black",
        "blue",
        "brown",
        "gray",
        "green",
        "grey",
        "orange",
        "red",
        "white",
        "yellow",
    }
)
_REQUESTED_STORAGE_FEATURE_RE = re.compile(
    r"\bwith\s+(?:an?\s+|the\s+)?(?:fixed\s+|mobile\s+|attached\s+)?"
    r"(?:cabinets?|pedestals?|drawers?|storage)\b",
    re.IGNORECASE,
)
# A requested storage feature is met by any of these words in the product row.
_STORAGE_FEATURE_TERMS = ("cabinet", "pedestal", "drawer", "storage")

_SPEC_SKIP_KEY_RE = re.compile(
    r"\b(?:package|parentage|batteries|unit(?:\s+of\s+measure)?|number\s+of\s+boxes|"
    r"number\s+of\s+items|is\s+customizable|country\s+of\s+origin|"
    r"recommended\s+uses|theme)\b",
    re.IGNORECASE,
)
_FEATURE_BOILERPLATE_RE = re.compile(
    r"^(?:fast\s+delivery\s+across\s+uae|professional\s+(?:smart\s+furniture|adjustable\s+tables))$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CatalogConcept:
    """Semantic/attribute concept bridging customer vocabulary and catalog naming."""

    name: str
    family: CatalogFamily
    query_re: re.Pattern[str]
    product_match_re: re.Pattern[str]
    sql_terms: tuple[str, ...]
    product_exclude_re: re.Pattern[str] | None = None


_BARE_HEIGHT_ADJUSTABLE_RE = re.compile(
    r"\b(?:height[\s-]+adjustable|adjustable[\s-]+height)\b|(?:تعديل\s+الارتفاع)",
    re.IGNORECASE,
)
_SEATING_OR_CHAIR_PART_RE = re.compile(
    r"\b(?:chairs?|stools?|sofas?|seating|armrests?|headrests?|lumbar|backrests?|seats?)\b"
    r"|(?:كرسي|كراسي|مقعد|مسند)",
    re.IGNORECASE,
)


CATALOG_CONCEPTS: tuple[CatalogConcept, ...] = (
    CatalogConcept(
        name="height_adjustable_desk",
        family="workspace",
        query_re=re.compile(
            r"\b(?:(?:height[\s-]+adjustable|adjustable[\s-]+height|motorized|electric)\s+"
            r"(?:[a-z0-9-]+\s+){0,2}(?:desks?|tables?|workstations?|frames?)|"
            r"(?:desks?|tables?|workstations?|frames?)\s+(?:with\s+|for\s+)?"
            r"(?:height[\s-]+adjustable|adjustable[\s-]+height|height[\s-]+adjustment)|"
            r"sit[\s-]+stand|standing\s+(?:desks?|tables?)|"
            r"adjustable[\s-]+(?:desks?|tables?)|electric\s+standing|smart\s+furniture)\b"
            r"|(?:(?:طاول[ةه]|مكتب)\s+(?:قابل[ةه]\s+للتعديل|(?:ب)?تعديل\s+الارتفاع)|مكتب\s+وقوف)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:adjustable\s+(?:table|desk|frame)|adjustable\s+tables|"
            r"standing\s+desk|height[\s-]+adjustable|sit[\s-]+stand|lifting\s+mechanism)\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:chairs?|stools?|sofas?|fridge|cabinets?|lockers?)\b",
            re.IGNORECASE,
        ),
        sql_terms=(
            "adjustable table",
            "adjustable desk",
            "adjustable tables",
            "standing desk",
            "height adjustable",
            "sit-stand",
            "adjustable frame",
        ),
    ),
    CatalogConcept(
        name="acoustic_pod",
        family="privacy",
        query_re=re.compile(
            r"\b(?:(?:acoustic|sound[\s-]?proof|silence|phone|meeting|work)\s+(?:pods?|booths?)|"
            r"pods?|booths?)\b|(?:كبسول[ةه]|مقصور[ةه]\s+صوتي)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:pods?|booths?|acoustic|soundproof)\b",
            re.IGNORECASE,
        ),
        sql_terms=("pod", "booth", "acoustic"),
    ),
    CatalogConcept(
        name="bar_stool",
        family="seating",
        query_re=re.compile(
            r"\b(?:bar\s+stools?|counter\s+stools?|high\s+stools?|stools?)\b"
            r"|(?:كرسي\s+بار|مقعد\s+مرتفع)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(r"\bstools?\b", re.IGNORECASE),
        sql_terms=("stool",),
    ),
    CatalogConcept(
        name="office_sofa",
        family="seating",
        query_re=re.compile(
            r"\b(?:sofas?|couch(?:es)?|settees?|loveseats?|lounge\s+seating|beam\s+seating|upholstered\s+beam|waiting\s+bench(?:es)?)\b"
            r"|(?:كنب[ةه]?|أريكة|اريكة|صوفا)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:sofas?|couch(?:es)?|settees?|loveseats?|office\s+bench)\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:desks?|tables?|workstations?|chairs?|stools?|cabinets?|lockers?)\b",
            re.IGNORECASE,
        ),
        sql_terms=("sofa",),
    ),
    CatalogConcept(
        name="l_shape_desk",
        family="workspace",
        query_re=re.compile(
            r"\b(?:l[\s-]+shap(?:e|ed)|corner)\s+(?:desks?|tables?|workstations?)\b"
            r"|(?:مكتب\s+زاوي[ةه]|على\s+شكل\s+L)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:l[\s-]+shap(?:e|ed)|corner)\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:sofas?|chairs?|cabinets?)\b",
            re.IGNORECASE,
        ),
        sql_terms=("l-shape", "l shape", "l-shaped", "corner"),
    ),
    CatalogConcept(
        name="reception_desk",
        family="workspace",
        query_re=re.compile(
            r"\b(?:reception\s+(?:desks?|tables?|counters?)|front\s+desk)\b"
            r"|(?:مكتب\s+استقبال|كاونتر\s+استقبال)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(r"\breception\b", re.IGNORECASE),
        product_exclude_re=re.compile(
            r"\b(?:chairs?|sofas?|seating)\b",
            re.IGNORECASE,
        ),
        sql_terms=("reception",),
    ),
    CatalogConcept(
        name="meeting_table",
        family="workspace",
        query_re=re.compile(
            r"\b(?:meeting\s+tables?|conference\s+tables?|boardroom\s+tables?|"
            r"discussion\s+tables?|training\s+tables?)\b|(?:طاول[ةه]\s+اجتماع)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:meeting|conference|boardroom|discussion|training)\s+tables?\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(r"\bchairs?\b", re.IGNORECASE),
        sql_terms=("meeting table", "discussion table", "conference"),
    ),
    CatalogConcept(
        name="steel_storage",
        family="storage",
        query_re=re.compile(
            r"\b(?:lockers?|mobile\s+(?:pedestals?|drawers?)|filing\s+cabinets?|"
            r"steel\s+(?:cabinets?|storage|lockers?))\b"
            r"|(?:خزان[ةه]\s+ملفات|لوكر|وحدة\s+أدراج)",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:lockers?|pedestals?|mobile\s+drawer|filing|stel\s+ss)\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:desks?|workstations?)\b",
            re.IGNORECASE,
        ),
        sql_terms=("locker", "pedestal", "mobile drawer", "stel "),
    ),
    CatalogConcept(
        name="low_storage_cabinet",
        family="storage",
        query_re=re.compile(
            r"\b(?:low|small|short|under[\s-]?desk)\s+(?:2[\s-]?door\s+|two[\s-]?door\s+)?"
            r"(?:office\s+|storage\s+)?(?:cabinets?|cupboards?)\b"
            r"|\bcredenzas?\b"
            r"|\boffice\s+small\s+cabinet\b"
            r"|(?:خزان[ةه]\s+(?:منخفض[ةه]|صغير[ةه]))",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:credenzas?|low\s+cabinet|service\s+cabinet|"
            r"simple\s+cabinet\s+with\s+wooden\s+doors)\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:workstations?|work\s+stations?|desks?|chairs?|stools?|sofas?|"
            r"hanging\s+cabinet|mobile\s+drawer)\b",
            re.IGNORECASE,
        ),
        sql_terms=(
            "credenza",
            "low cabinet",
            "service cabinet",
            "simple cabinet with wooden doors",
        ),
    ),
    CatalogConcept(
        name="office_cabinet",
        family="storage",
        query_re=re.compile(
            r"\b(?:(?:office|storage|file|filing|freestanding|closed|"
            r"2[\s-]?door|two[\s-]?door|wooden|wood|tall|medium)\s+)+"
            r"(?:cabinets?|cupboards?)\b"
            r"|(?:خزان[ةه]\s+(?:مكتبي[ةه]|تخزين|ملفات|ببابين))",
            re.IGNORECASE,
        ),
        product_match_re=re.compile(
            r"\b(?:file\s+cabinet|metal\s+file|cabinet\s+with\s+wooden|"
            r"cabinet\s+closed\s+doors|medium\s+cabinet|low\s+cabinet|"
            r"credenzas?|door\s+locker|service\s+cabinet|stel\s+ss[cl])\b",
            re.IGNORECASE,
        ),
        product_exclude_re=re.compile(
            r"\b(?:workstations?|work\s+stations?|desks?|chairs?|stools?|sofas?|"
            r"hanging\s+cabinet|mobile\s+drawer|pedestals?)\b",
            re.IGNORECASE,
        ),
        sql_terms=(
            "cabinet with wooden",
            "metal file",
            "file cabinet",
            "cabinet closed doors",
            "door locker",
            "low cabinet",
            "credenza",
            "medium cabinet",
        ),
    ),
)


def extract_product_specifications_summary(
    attributes: Mapping[str, Any] | None,
    *,
    max_chars: int = 320,
) -> str:
    """Format concise, non-boilerplate specs/features from ``Product.attributes``."""
    if not isinstance(attributes, Mapping):
        return ""
    parts: list[str] = []
    seen_values: set[str] = set()
    source = attributes.get("raw_source")
    configs = source.get("configurations") if isinstance(source, Mapping) else None
    if isinstance(configs, list):
        for config in configs:
            if not isinstance(config, Mapping) or not isinstance(
                config.get("name"), str
            ):
                continue
            options = config.get("options")
            if not isinstance(options, list):
                continue
            labels = [
                option["label"].strip()
                for option in options
                if isinstance(option, Mapping)
                and isinstance(option.get("label"), str)
                and option["label"].strip()
            ]
            if labels:
                parts.append(f"{config['name']} options: {', '.join(labels)}")
    specs = attributes.get("specifications")
    if isinstance(specs, Mapping):
        for raw_key, raw_val in specs.items():
            key = " ".join(str(raw_key).split()).strip()
            val = " ".join(str(raw_val).split()).strip()
            if not key or not val or _SPEC_SKIP_KEY_RE.search(key):
                continue
            dedupe_key = f"{key.casefold()}:{val.casefold()}"
            if dedupe_key in seen_values:
                continue
            seen_values.add(dedupe_key)
            parts.append(f"{key}: {val}")
    features = attributes.get("features")
    if isinstance(features, Sequence) and not isinstance(features, (str, bytes)):
        for raw_feat in features:
            feat = " ".join(str(raw_feat).split()).strip()
            if not feat or _FEATURE_BOILERPLATE_RE.match(feat):
                continue
            if feat.casefold() in seen_values:
                continue
            seen_values.add(feat.casefold())
            parts.append(feat)
    if not parts:
        return ""
    summary_parts: list[str] = []
    total_len = 0
    for part in parts:
        added = len(part) + (2 if summary_parts else 0)
        if total_len + added > max_chars:
            if not summary_parts:
                summary_parts.append(part[: max_chars - 3].rstrip() + "...")
            break
        summary_parts.append(part)
        total_len += added
    return "; ".join(summary_parts)


def requested_catalog_concepts(request_text: str) -> tuple[CatalogConcept, ...]:
    """Return catalog concepts named by the customer or tool search text."""
    text = str(request_text or "")
    if not text.strip():
        return ()
    wants_hanging = bool(re.search(r"\b(?:hanging|wall[\s-]?mounted)\b", text, re.I))
    desk_with_cabinet = bool(
        re.search(
            r"\b(?:work\s?stations?|desks?)\s+(?:with|and|&)\s+"
            r"(?:a\s+)?(?:fixed\s+|side\s+|low\s+|storage\s+)?cabinets?\b",
            text,
            re.I,
        )
    )
    matched: list[CatalogConcept] = []
    for concept in CATALOG_CONCEPTS:
        if concept.name in {"low_storage_cabinet", "office_cabinet"} and (
            wants_hanging or desk_with_cabinet
        ):
            continue
        if concept.query_re.search(text):
            matched.append(concept)
            continue
        if (
            concept.name == "height_adjustable_desk"
            and _BARE_HEIGHT_ADJUSTABLE_RE.search(text)
            and not _SEATING_OR_CHAIR_PART_RE.search(text)
        ):
            matched.append(concept)
    return tuple(matched)


def resolve_search_concepts(
    effective_query: str,
    user_query: str | None = None,
) -> tuple[CatalogConcept, ...]:
    """Resolve active concepts for a search call without cross-family leakage.

    When the LLM's explicit search query already identifies one or more catalog
    concepts, keep only those concepts so unrelated items in a multi-item turn or
    background objects in a vision photo note do not hijack the search. When the
    search query is broader (e.g. "desk" or "cabinet"), inherit only user-turn
    concepts compatible with the search query's product families.
    """
    query_concepts = requested_catalog_concepts(effective_query)
    if query_concepts:
        return query_concepts
    user_concepts = requested_catalog_concepts(user_query or "")
    if not user_concepts:
        return ()
    query_families = catalog_text_families(effective_query)
    if query_families:
        return tuple(
            concept for concept in user_concepts if concept.family in query_families
        )
    return user_concepts


def product_matches_concept(
    concept: CatalogConcept,
    *,
    name: str,
    description: str | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a catalog row matches ``concept`` via name, category, description, or specs."""
    identity_text = f"{name}\n{category or ''}\n{subcategory or ''}"
    if concept.product_exclude_re and concept.product_exclude_re.search(identity_text):
        return False
    specs_summary = extract_product_specifications_summary(attributes, max_chars=800)
    full_text = f"{identity_text}\n{description or ''}\n{specs_summary}"
    return bool(concept.product_match_re.search(full_text))


def is_component_only_product(name: str, description: str | None = None) -> bool:
    """Whether a catalog row is a frame, base or part rather than a whole item."""

    name_text = str(name or "")
    if _COMPONENT_ONLY_TEXT_RE.search(f"{name_text}\n{description or ''}"):
        return True
    return bool(
        _COMPONENT_ONLY_NAME_RE.search(name_text)
        and not _COMPLETE_ITEM_NAME_RE.search(name_text)
    )


def request_wants_components(request_text: str) -> bool:
    """Whether the customer or search asked for frames, bases or parts."""

    text = str(request_text or "")
    if _EXPLICIT_COMPONENT_REQUEST_RE.search(text):
        return True
    if _COMPLETE_TOP_ITEM_RE.search(text):
        return False
    stripped = _COMPONENT_MODIFIER_CLAUSE_RE.sub(" ", text)
    return bool(_COMPONENT_REQUEST_RE.search(stripped))


def wants_economical_options(request_text: str) -> bool:
    """Whether the request asks for economical or budget-friendly options."""

    return bool(_ECONOMICAL_REQUEST_RE.search(str(request_text or "")))


def _wants_colour_variants(request_text: str) -> bool:
    return bool(_COLOUR_VARIANT_REQUEST_RE.search(str(request_text or "")))


def _product_diversity_key(name: str) -> str:
    tokens = [
        token
        for token in re.findall(r"[a-z0-9]+", str(name or "").casefold())
        if token not in _DIVERSITY_COLOUR_WORDS
    ]
    return " ".join(tokens) or str(name or "").casefold().strip()


def requested_storage_feature(request_text: str) -> bool:
    """Whether the request asks for an item *with* a cabinet/pedestal/storage."""

    return bool(_REQUESTED_STORAGE_FEATURE_RE.search(str(request_text or "")))


def _product_has_storage_feature(product_text: str) -> bool:
    text = product_text.casefold()
    for term in _STORAGE_FEATURE_TERMS:
        if term not in text:
            continue
        excluded = re.search(
            rf"\b{term}s?\s+(?:is\s+|are\s+)?not\s+included"
            rf"|\bwithout\s+(?:an?\s+)?{term}",
            text,
        )
        if not excluded:
            return True
    return False


def _offer_tier(
    name: str,
    description: str | None,
    *,
    demote_components: bool,
    wants_storage: bool,
) -> tuple[int, int]:
    component = demote_components and is_component_only_product(name, description)
    missing_feature = wants_storage and not _product_has_storage_feature(
        f"{name}\n{description or ''}"
    )
    return (int(component), int(missing_feature))


def _product_family_mismatch(
    name: str,
    category: str | None,
    requested_families: tuple[CatalogFamily, ...],
) -> int:
    if not requested_families:
        return 0
    product_families = catalog_text_families(f"{name} {category or ''}")
    return int(not bool(set(requested_families) & set(product_families)))


def _has_duplicate_colour_siblings[T](
    products: Sequence[T],
    *,
    name_of: Callable[[T], str],
) -> bool:
    seen: set[str] = set()
    for product in products:
        key = _product_diversity_key(name_of(product))
        if key in seen:
            return True
        seen.add(key)
    return False


def count_concept_matches[T](
    products: Sequence[T],
    concepts: Sequence[CatalogConcept],
    *,
    name_of: Callable[[T], str],
    description_of: Callable[[T], str | None],
    category_of: Callable[[T], str | None] | None = None,
    subcategory_of: Callable[[T], str | None] | None = None,
    attributes_of: Callable[[T], Mapping[str, Any] | None] | None = None,
) -> int:
    """Count products matching at least one requested catalog concept."""
    if not concepts:
        return len(products)
    return sum(
        1
        for product in products
        if any(
            product_matches_concept(
                concept,
                name=name_of(product),
                description=description_of(product),
                category=category_of(product) if category_of is not None else None,
                subcategory=(
                    subcategory_of(product) if subcategory_of is not None else None
                ),
                attributes=(
                    attributes_of(product) if attributes_of is not None else None
                ),
            )
            for concept in concepts
        )
    )


def rank_products_for_request[T](
    products: Sequence[T],
    request_text: str,
    *,
    name_of: Callable[[T], str],
    description_of: Callable[[T], str | None],
    price_of: Callable[[T], float | None] | None = None,
    category_of: Callable[[T], str | None] | None = None,
    subcategory_of: Callable[[T], str | None] | None = None,
    attributes_of: Callable[[T], Mapping[str, Any] | None] | None = None,
    stock_of: Callable[[T], int] | None = None,
    max_price: float | None = None,
    active_concepts: Sequence[CatalogConcept] | None = None,
    preferred_families: Sequence[CatalogFamily] | None = None,
) -> list[T]:
    """Order search rows so complete, feature-matching products come first.

    Stable: rows keep their vector order inside each tier. Concept-matching rows
    go before non-matching rows, and in-stock concept matches precede zero-stock
    concept matches. Component rows go last unless the request asks for
    components; when the request asks for an item with storage, complete rows
    that have it go first. When the customer asks for economical/budget options
    without a numeric ceiling, affordable in-family candidates come first.
    Duplicate colour variants of the same model are placed behind distinct
    models unless colour variants were asked.
    """

    resolved_concepts = (
        tuple(active_concepts)
        if active_concepts is not None
        else requested_catalog_concepts(request_text)
    )
    demote_components = not request_wants_components(request_text)
    wants_storage = requested_storage_feature(request_text)
    economical_sort = (
        max_price is None
        and price_of is not None
        and wants_economical_options(request_text)
    )
    requested_families = (
        (
            tuple(preferred_families)
            if preferred_families
            else catalog_text_families(request_text)
        )
        if economical_sort
        else ()
    )

    def _base_key(product: T) -> tuple[int, int, int, int, int, int, float]:
        name = name_of(product)
        description = description_of(product)
        category = category_of(product) if category_of is not None else None
        subcategory = subcategory_of(product) if subcategory_of is not None else None
        attributes = attributes_of(product) if attributes_of is not None else None
        concept_misses = (
            sum(
                int(
                    not product_matches_concept(
                        concept,
                        name=name,
                        description=description,
                        category=category,
                        subcategory=subcategory,
                        attributes=attributes,
                    )
                )
                for concept in resolved_concepts
            )
            if resolved_concepts
            else 0
        )
        matched_any_concept = (not resolved_concepts) or (
            concept_misses < len(resolved_concepts)
        )
        stock_tier = (
            int(stock_of(product) <= 0)
            if stock_of is not None and matched_any_concept
            else 0
        )
        comp_tier, storage_tier = _offer_tier(
            name,
            description,
            demote_components=demote_components,
            wants_storage=wants_storage,
        )
        if not economical_sort:
            return (concept_misses, comp_tier, storage_tier, stock_tier, 0, 0, 0.0)
        assert price_of is not None
        raw_price = price_of(product)
        family_tier = _product_family_mismatch(name, category, requested_families)
        price_missing = int(raw_price is None or raw_price <= 0)
        price_val = (
            float(raw_price) if not price_missing and raw_price is not None else 0.0
        )
        return (
            concept_misses,
            comp_tier,
            storage_tier,
            stock_tier,
            family_tier,
            price_missing,
            price_val,
        )

    ordered = sorted(products, key=_base_key)
    if _wants_colour_variants(request_text):
        return ordered

    primary: list[T] = []
    siblings: list[T] = []
    seen_keys: set[str] = set()
    for product in ordered:
        key = _product_diversity_key(name_of(product))
        if key in seen_keys:
            siblings.append(product)
        else:
            seen_keys.add(key)
            primary.append(product)
    return [*primary, *siblings]


def products_need_reranking[T](
    products: Sequence[T],
    request_text: str,
    *,
    name_of: Callable[[T], str],
    description_of: Callable[[T], str | None],
    price_of: Callable[[T], float | None] | None = None,
    category_of: Callable[[T], str | None] | None = None,
    subcategory_of: Callable[[T], str | None] | None = None,
    attributes_of: Callable[[T], Mapping[str, Any] | None] | None = None,
    stock_of: Callable[[T], int] | None = None,
    max_price: float | None = None,
    active_concepts: Sequence[CatalogConcept] | None = None,
) -> bool:
    """Whether any row is a demotable component, misses a concept, or needs budget/diversity reranking."""

    resolved_concepts = (
        tuple(active_concepts)
        if active_concepts is not None
        else requested_catalog_concepts(request_text)
    )
    if resolved_concepts:
        matches = count_concept_matches(
            products,
            resolved_concepts,
            name_of=name_of,
            description_of=description_of,
            category_of=category_of,
            subcategory_of=subcategory_of,
            attributes_of=attributes_of,
        )
        if matches < len(products):
            return True

    if stock_of is not None and any(stock_of(p) <= 0 for p in products):
        return True

    demote_components = not request_wants_components(request_text)
    wants_storage = requested_storage_feature(request_text)
    if any(
        _offer_tier(
            name_of(product),
            description_of(product),
            demote_components=demote_components,
            wants_storage=wants_storage,
        )
        != (0, 0)
        for product in products
    ):
        return True
    if (
        max_price is None
        and price_of is not None
        and wants_economical_options(request_text)
    ):
        return True
    return not _wants_colour_variants(request_text) and _has_duplicate_colour_siblings(
        products, name_of=name_of
    )


def _turn_owes_the_company_question(deps: SalesDeps) -> bool:
    """Does rule 13 apply to this turn, and has nobody asked yet?

    Three conditions, all of them about the world or about stored state, none
    about what Noor believes she already did. That distinction is the one four
    rules died on in `tj-2m5m.8`, and it is why the last condition reads the
    `company_activity` slot rather than the transcript: the slot is written only
    by `record_customer_requirements`, which is to say only when the customer
    actually said it.

    The middle condition is what stops this firing on a seven-chair order. Rule
    13 is expertise on a fit-out and friction on a shopping trip, which is the
    whole point of the 2026-08-09 fork.
    """

    conversation = deps.conversation
    state = DialogueState.from_conversation(conversation)
    if _string_value(state.slots.company_activity):
        return False
    if not _string_value(state.slots.company) and not _string_value(
        getattr(conversation, "zoho_contact_id", None)
    ):
        return False
    customer_texts = [text for text in (deps.user_query,) if text]
    customer_texts.extend(
        entry.split(":", 1)[1] if ":" in entry else entry
        for entry in (deps.recent_history or ())
        if entry.startswith("user:")
    )
    return any(signals_a_project(text) for text in customer_texts)


def _catalog_product_capacity(product_text: str) -> int | None:
    normalized = _normalize_text(product_text)
    match = _CATALOG_CAPACITY_RE.search(normalized)
    if match and (value := count_value(match.group("count"))) is not None:
        return value
    if any(
        _contains_catalog_term(normalized, term) for term in _CATALOG_UNIT_PRODUCT_TERMS
    ):
        return 1
    return None


def _contains_catalog_term(normalized: str, term: str) -> bool:
    return contains_catalog_term(normalized, term)


def _catalog_product_families(text: str) -> tuple[CatalogFamily, ...]:
    return catalog_text_families(_normalize_text(text))


def _catalog_product_family(text: str) -> CatalogFamily | None:
    matched = _catalog_product_families(text)
    return matched[0] if len(matched) == 1 else None


def _catalog_search_query_with_constraints(
    query: str,
    customer_text: str,
    planning: CatalogPlanningContext | None = None,
) -> str:
    requested_seats = (
        planning.requested_seats
        if planning is not None and planning.requested_seats is not None
        else _requested_seat_count(customer_text)
    )
    enriched = " ".join(query.split())
    # tj-uz6j.2. A query that already names a model or SKU is about that item,
    # and a seat count or privacy words appended to it only make the named row
    # look like a partial match. Chairs are counted in units, not seats per
    # item, so neither addition describes a seating product either.
    if query_names_specific_item(enriched) or "seating" in _catalog_product_families(
        enriched
    ):
        return enriched
    if requested_seats is not None and _requested_seat_count(enriched) is None:
        enriched = f"{enriched} {requested_seats} person"

    normalized_customer = _normalize_text(customer_text)
    normalized_query = _normalize_text(enriched)
    customer_needs_privacy = any(
        term in normalized_customer
        for term in ("private", "privacy", "divider", "panel", "screen", "enclosed")
    )
    query_has_privacy = any(
        term in normalized_query
        for term in ("private", "privacy", "divider", "panel", "screen", "enclosed")
    )
    if customer_needs_privacy and not query_has_privacy:
        enriched = f"{enriched} privacy panels"
    return enriched


def _requests_complete_catalog_coverage(text: str) -> bool:
    normalized = _normalize_text(text)
    return any(
        _contains_catalog_term(normalized, term)
        for term in _CATALOG_COMPLETE_COVERAGE_TERMS
    )


def _needs_complete_catalog_coverage(text: str) -> bool:
    return _requested_seat_count(text) is not None and (
        _requests_complete_catalog_coverage(text)
    )


def _budget_clause(
    normalized: str,
    amount_match: re.Match[str],
) -> str:
    boundaries = tuple(_BUDGET_CLAUSE_BOUNDARY_RE.finditer(normalized))
    clause_start = max(
        (
            boundary.end()
            for boundary in boundaries
            if boundary.end() <= amount_match.start()
        ),
        default=0,
    )
    clause_end = min(
        (
            boundary.start()
            for boundary in boundaries
            if boundary.start() >= amount_match.end()
        ),
        default=len(normalized),
    )
    return normalized[clause_start:clause_end]


_ARABIC_AMOUNT_CHARS = str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,.")


def _catalog_budget_constraints(text: str) -> CatalogBudgetConstraints:
    normalized = _normalize_text(text).translate(_ARABIC_AMOUNT_CHARS)
    total_cap: float | None = None
    per_item_cap: float | None = None
    for match in _CATALOG_BUDGET_CAP_RE.finditer(normalized):
        raw_amount = next(
            (match.group(name) for name in _BUDGET_AMOUNT_GROUPS if match.group(name)),
            None,
        )
        normalized_amount = canonical_amount(raw_amount)
        if normalized_amount is None:
            continue
        amount = float(normalized_amount)
        if not 0 < amount <= 10_000_000:
            continue
        clause = _budget_clause(normalized, match)
        if _PER_ITEM_PRICE_RE.search(clause) and not _TOTAL_BUDGET_RE.search(clause):
            per_item_cap = amount
        else:
            total_cap = amount
    return CatalogBudgetConstraints(
        total_cap=total_cap,
        per_item_cap=per_item_cap,
    )


def _catalog_budget_cap(text: str) -> float | None:
    return _catalog_budget_constraints(text).total_cap


def _catalog_replacement_families(
    text: str,
    current_families: tuple[CatalogFamily, ...],
    previous_families: tuple[CatalogFamily, ...],
) -> tuple[CatalogFamily, ...]:
    normalized = _normalize_text(text)
    target_text = normalized
    if " instead of " in normalized:
        target_text = normalized.split(" instead of ", maxsplit=1)[0]
    elif " بدلا من " in normalized or " بدلاً من " in normalized:
        marker = " بدلا من " if " بدلا من " in normalized else " بدلاً من "
        target_text = normalized.split(marker, maxsplit=1)[0]
    elif match := re.search(
        r"\b(?:replace\b.+?\bwith|switch\b.+?\bto)\b(?P<target>.+)",
        normalized,
    ):
        target_text = match.group("target")

    target_families = _catalog_product_families(target_text)
    if target_families:
        return target_families
    non_previous = tuple(
        family for family in current_families if family not in previous_families
    )
    return non_previous or current_families


def _catalog_planning_from_metadata(
    conversation: Conversation,
) -> CatalogPlanningContext:
    metadata = (
        conversation.metadata_ if isinstance(conversation.metadata_, Mapping) else {}
    )
    raw = metadata.get(_CATALOG_PLANNING_KEY)
    if not isinstance(raw, Mapping):
        return CatalogPlanningContext()
    try:
        planning = CatalogPlanningContext.model_validate(raw)
        planning.version = 2
        return planning
    except ValidationError:
        logger.warning(
            "Ignored invalid catalog planning state for conversation %s",
            conversation.id,
        )
        return CatalogPlanningContext()


def _catalog_planning_for_turn(
    conversation: Conversation,
    recent_history: Sequence[str],
    current_text: str,
) -> CatalogPlanningContext:
    planning = _catalog_planning_from_metadata(conversation)
    user_turns = [
        entry.removeprefix("user:").strip()
        for entry in recent_history[-5:]
        if entry.startswith("user:")
    ]
    if not user_turns or user_turns[-1] != current_text:
        user_turns.append(current_text)

    normalized_current = _normalize_text(current_text)
    current_families = _catalog_product_families(current_text)
    disjoint_family_request = bool(
        current_families and set(current_families).isdisjoint(planning.families)
    )
    has_new_marker = _NEW_CATALOG_ACTION_RE.search(current_text) is not None
    starts_new_epoch = (
        has_new_marker
        and _CATALOG_OPTION_CONTEXT_RE.search(current_text) is None
        and (
            _NEW_CATALOG_CONTEXT_RE.search(current_text) is not None
            or (
                disjoint_family_request
                and _NEW_CATALOG_INTENT_RE.search(current_text) is not None
            )
        )
    )
    replaces_family = _REPLACE_CATALOG_ACTION_RE.search(current_text) is not None
    adds_family = _ADD_CATALOG_ACTION_RE.search(current_text) is not None
    explicit_new_intent = _NEW_CATALOG_INTENT_RE.search(current_text) is not None
    references_plan = _CATALOG_PLAN_REFERENCE_RE.search(current_text) is not None
    references_existing = any(
        _contains_catalog_term(normalized_current, term)
        for term in _CATALOG_CONTINUATION_TERMS
    )
    is_continuation = adds_family or (
        not starts_new_epoch and not replaces_family and references_existing
    )
    starts_independent_intent = (
        bool(planning.families)
        and bool(current_families)
        and not replaces_family
        and not adds_family
        and (
            starts_new_epoch
            or (explicit_new_intent and not references_plan)
            or (not is_continuation and disjoint_family_request)
        )
    )
    if starts_independent_intent:
        planning = CatalogPlanningContext(epoch=planning.epoch + 1)
        user_turns = [current_text]

    current_requested_seats = _requested_seat_count(current_text)
    if (
        current_requested_seats is not None
        and current_requested_seats != planning.requested_seats
    ):
        planning.family_totals = {}
    planning.requested_seats = current_requested_seats or planning.requested_seats
    if replaces_family and current_families:
        replacement_families = _catalog_replacement_families(
            current_text,
            current_families,
            planning.families,
        )
        planning.families = replacement_families
        planning.family_totals = {
            family: total
            for family, total in planning.family_totals.items()
            if family in replacement_families
        }
    elif current_families:
        planning.families = (
            tuple(dict.fromkeys((*planning.families, *current_families)))
            if is_continuation
            else current_families
        )
    current_budget = _catalog_budget_constraints(current_text)
    planning.budget_cap = current_budget.total_cap or planning.budget_cap
    planning.per_item_cap = current_budget.per_item_cap or planning.per_item_cap
    for turn in reversed(user_turns):
        planning.requested_seats = planning.requested_seats or _requested_seat_count(
            turn
        )
        if not planning.families:
            planning.families = _catalog_product_families(turn)
        turn_budget = _catalog_budget_constraints(turn)
        planning.budget_cap = planning.budget_cap or turn_budget.total_cap
        planning.per_item_cap = planning.per_item_cap or turn_budget.per_item_cap

    planning.complete_coverage = planning.complete_coverage or any(
        _requests_complete_catalog_coverage(turn) for turn in user_turns
    )
    if (
        planning.requested_seats is not None
        and not planning.families
        and any(_GENERIC_OFFICE_OPENING_RE.search(turn) for turn in user_turns)
    ):
        # R02 names the use and headcount but not a product noun. That is
        # enough state to show one chair and one desk before asking anything;
        # it is not enough to claim a full fit-out or create a quotation.
        planning.families = ("seating", "workspace")
    return planning


async def _store_catalog_planning(
    db: AsyncSession,
    conversation: Conversation,
    planning: CatalogPlanningContext,
) -> None:
    metadata = dict(conversation.metadata_ or {})
    if not any(
        (
            planning.requested_seats,
            planning.complete_coverage,
            planning.budget_cap,
            planning.per_item_cap,
            planning.family_totals,
            metadata.get(_CATALOG_PLANNING_KEY),
        )
    ):
        return
    payload = planning.model_dump(mode="json")
    if metadata.get(_CATALOG_PLANNING_KEY) == payload:
        return
    metadata[_CATALOG_PLANNING_KEY] = payload
    conversation.metadata_ = metadata
    await db.flush()


def _minimum_catalog_coverage_total(
    variants: Sequence[tuple[int, int, float]],
    requested_seats: int,
) -> float | None:
    if requested_seats <= 0:
        return None
    costs: dict[int, float] = {0: 0.0}
    for capacity, stock, unit_price in variants:
        if capacity <= 0 or stock <= 0 or unit_price <= 0:
            continue
        max_units = min(stock, (requested_seats + capacity - 1) // capacity)
        updated = dict(costs)
        for covered, cost in costs.items():
            for quantity in range(1, max_units + 1):
                new_covered = min(requested_seats, covered + quantity * capacity)
                new_cost = cost + quantity * unit_price
                previous = updated.get(new_covered)
                if previous is None or new_cost < previous:
                    updated[new_covered] = new_cost
        costs = updated
    total = costs.get(requested_seats)
    return round(total, 2) if total is not None else None


def _minimum_catalog_coverage_selection(
    candidates: Sequence[_CatalogCoverageCandidate],
    requested_seats: int,
) -> tuple[VerifiedCatalogLine, ...] | None:
    return _catalog_coverage_selection(
        candidates,
        requested_seats,
        allow_partial=False,
    )


def _catalog_coverage_selection(
    candidates: Sequence[_CatalogCoverageCandidate],
    requested_seats: int,
    *,
    allow_partial: bool,
) -> tuple[VerifiedCatalogLine, ...] | None:
    if requested_seats <= 0 or not candidates:
        return None
    states: dict[int, tuple[int, float, tuple[int, ...]]] = {
        0: (0, 0.0, (0,) * len(candidates))
    }
    for index, candidate in enumerate(candidates):
        if candidate.capacity <= 0 or candidate.stock <= 0 or candidate.unit_price <= 0:
            continue
        max_units = min(
            candidate.stock,
            (requested_seats + candidate.capacity - 1) // candidate.capacity,
        )
        updated = dict(states)
        for covered, (sku_count, cost, quantities) in states.items():
            for quantity in range(1, max_units + 1):
                new_covered = min(
                    requested_seats,
                    covered + quantity * candidate.capacity,
                )
                new_cost = cost + quantity * candidate.unit_price
                previous = updated.get(new_covered)
                new_score = (sku_count + 1, new_cost)
                if previous is not None and previous[:2] <= new_score:
                    continue
                new_quantities = list(quantities)
                new_quantities[index] = quantity
                updated[new_covered] = (*new_score, tuple(new_quantities))
        states = updated

    selected = states.get(requested_seats)
    if selected is None and allow_partial:
        best_covered = max(states)
        selected = states[best_covered] if best_covered > 0 else None
    if selected is None:
        return None
    sku_count, _, quantities = selected
    if sku_count > 2:
        return None
    lines = tuple(
        VerifiedCatalogLine(
            family=candidate.family,
            name=candidate.name,
            sku=candidate.sku,
            quantity=quantity,
            unit_price=round(candidate.unit_price, 2),
            total=round(quantity * candidate.unit_price, 2),
            currency=candidate.currency,
            stock=candidate.stock,
            capacity=candidate.capacity,
        )
        for candidate, quantity in zip(candidates, quantities, strict=True)
        if quantity > 0
    )
    return lines or None


def _catalog_selection_total(
    selections: Mapping[CatalogFamily, tuple[VerifiedCatalogLine, ...]],
    families: Sequence[CatalogFamily],
) -> float | None:
    required_families = set(families)
    if not required_families or not required_families.issubset(selections):
        return None
    return round(
        sum(line.total for family in required_families for line in selections[family]),
        2,
    )


def _catalog_remaining_budget(
    planning: CatalogPlanningContext,
    selections: Mapping[CatalogFamily, tuple[VerifiedCatalogLine, ...]] | None = None,
) -> float | None:
    selected_total = (
        planning.selected_total
        if selections is None
        else _catalog_selection_total(selections, planning.families)
    )
    if planning.budget_cap is None or selected_total is None:
        return None
    return round(max(planning.budget_cap - selected_total, 0.0), 2)


_LUMBAR_SUPPORT_TERMS = (
    "lumbar",
    "lower back",
    "lower-back",
    "دعم قطني",
    "دعما قطنيا",
    "الدعم القطني",
    "أسفل الظهر",
    "اسفل الظهر",
)
_LUMBAR_CLAUSE_BOUNDARY_RE = re.compile(
    r"[.!?؟;؛\n]|\b(?:but|however)\b|(?:لكن|ولكن)",
    re.IGNORECASE,
)
_LUMBAR_PRE_NEGATION_RE = re.compile(
    r"(?:\bno\b|\bwithout\b|"
    r"\b(?:do|does|did)\s+not\s+"
    r"(?:need|require|want|include|provide|have|feature)\b|"
    r"\b(?:don't|doesn't|didn't)\s+"
    r"(?:need|require|want|include|provide|have|feature)\b|"
    r"\b(?:am|are|is|was|were)\s+not\s+"
    r"(?:(?:asking|looking)\s+for|interested\s+in)\b|"
    r"لا\s+(?:أحتاج|احتاج|نحتاج|أريد|اريد|نريد|يريد|يتضمن|تتضمن|"
    r"يوجد|يتوفر|تتوفر|يوفر|توفر|نبحث)|"
    r"بدون|دون|غير\s+مطلوب)"
    r"[^.!?؟;؛\n]{0,28}$",
    re.IGNORECASE,
)
_LUMBAR_POST_NEGATION_RE = re.compile(
    r"^\s*(?:support\s+)?(?:"
    r"(?:is|are|was|were)\s+(?:not|unconfirmed|unstated|unavailable|"
    r"unsupported|absent|missing)\b|"
    r"(?:isn't|aren't|wasn't|weren't)\b|"
    r"(?:does|do|did)\s+not\s+(?:exist|include|provide)\b|"
    r"غير\s+(?:متوفر|متضمن|موجود|مطلوب|مؤكد|مدمج|مدعوم)|"
    r"(?:ليس|ليست)\s+(?:متوفرا|متوفرة|متوفر|موجودا|موجودة|موجود)|"
    r"لا\s+(?:يتوفر|تتوفر|يتضمن|تتضمن|يوجد))",
    re.IGNORECASE,
)


def _lumbar_term_is_negated(
    normalized: str,
    *,
    start: int,
    end: int,
) -> bool:
    boundaries_before = list(_LUMBAR_CLAUSE_BOUNDARY_RE.finditer(normalized, 0, start))
    clause_start = boundaries_before[-1].end() if boundaries_before else 0
    boundary_after = _LUMBAR_CLAUSE_BOUNDARY_RE.search(normalized, end)
    clause_end = boundary_after.start() if boundary_after else len(normalized)
    prefix = normalized[clause_start:start]
    suffix = normalized[end:clause_end]
    return (
        _LUMBAR_PRE_NEGATION_RE.search(prefix) is not None
        or _LUMBAR_POST_NEGATION_RE.search(suffix) is not None
    )


def _has_unnegated_lumbar_term(text: str) -> bool:
    normalized = re.sub(
        r"[\u064b-\u065f\u0670\u06d6-\u06ed\u0640]",
        "",
        _normalize_text(text),
    )
    for term in _LUMBAR_SUPPORT_TERMS:
        start = 0
        while (index := normalized.find(term, start)) >= 0:
            end = index + len(term)
            if not _lumbar_term_is_negated(
                normalized,
                start=index,
                end=end,
            ):
                return True
            start = end
    return False


def _has_positive_lumbar_support(text: str) -> bool:
    return _has_unnegated_lumbar_term(text)


def _requests_confirmed_lumbar_support(text: str) -> bool:
    return _has_unnegated_lumbar_term(text)


_ACOUSTIC_MEASUREMENT_RE = re.compile(
    r"\b(?:NRC|STC)\s*:?\s*\d+(?:\.\d+)?\b"
    r"|\b(?:acoustic|sound|noise)\s+"
    r"(?:attenuation|reduction|isolation|separation|blocking|dampening)"
    r"(?:\s+(?:rating|performance))?\s*(?::|of)?\s*"
    r"(?:up\s+to\s+)?\d+(?:\.\d+)?\s*dB\b"
    r"|\b(?:rated\s+at\s+)?\d+(?:\.\d+)?\s*dB\s+"
    r"(?:acoustic|sound|noise)\s+"
    r"(?:attenuation|reduction|isolation|separation|blocking|dampening)\b",
    re.IGNORECASE,
)
_ACOUSTIC_PERFORMANCE_FACT_RE = re.compile(
    r"\b(?:absorbs?|dampens?|attenuates?|reduces?|blocks?)\s+"
    r"(?:the\s+)?(?:sound|noise)\b"
    r"|\b(?:sound|noise)[-\s]+"
    r"(?:absorbing|dampening|attenuating|reducing|blocking)\b",
    re.IGNORECASE,
)
_ACOUSTIC_QUERY_RE = re.compile(
    r"\bacoustic\b|\bnoise\b"
    r"|\bsound\s+(?:attenuation|reduction|isolation|separation|control|"
    r"proofing|privacy|absorbing|dampening)\b"
    r"|\b(?:absorbs?|dampens?|attenuates?|reduces?|blocks?)\s+"
    r"(?:the\s+)?sound\b"
    r"|(?:العزل\s+الصوتي|الأداء\s+الصوتي|اداء\s+صوتي|صوت|ضوضاء|ضجيج)",
    re.IGNORECASE,
)
_FOOTPRINT_QUERY_RE = re.compile(
    r"\b(?:footprint|dimensions?|space[-\s]?saving)\b"
    r"|\bfloor\s+(?:space|area)\b"
    r"|\b(?:occup(?:y|ies|ied)|requires?|uses?|takes?)\s+"
    r"(?:up\s+)?(?:(?:less|more)\s+)?(?:floor\s+)?(?:space|area)\b"
    r"|\b(?:physical|overall|product)\s+size\b"
    r"|(?:المساحة|مساحة|الأبعاد|ابعاد|الحجم)",
    re.IGNORECASE,
)
_COMPACT_PRODUCT_QUERY_RE = re.compile(
    r"\bcompact\s+(?:product|model|option|chair|desk|table|workstation|pod|booth)\b"
    r"|\b(?:product|model|option|chair|desk|table|workstation|pod|booth)s?\b"
    r"(?:\W+\w+){0,4}\W+(?:more\s+)?compact\b",
    re.IGNORECASE,
)
_COMPACT_NON_PRODUCT_RE = re.compile(
    r"\bcompact\s+(?:team|company|business|staff|workforce|office)\b",
    re.IGNORECASE,
)
_CATALOG_PRODUCT_SUBJECT = (
    r"(?:product|model|option|chair|desk|table|workstation|pod|booth)s?"
)
_ACOUSTIC_PRODUCT_QUERY_RE = re.compile(
    rf"\b{_CATALOG_PRODUCT_SUBJECT}\b(?:\W+\w+){{0,5}}\W+"
    r"(?:quiet(?:er|est)?|(?:less|least)\s+echo|chatter)\b"
    rf"|\b(?:quiet(?:er|est)?|(?:less|least)\s+echo|chatter)\b"
    rf"(?:\W+\w+){{0,5}}\W+{_CATALOG_PRODUCT_SUBJECT}\b",
    re.IGNORECASE,
)
_FOOTPRINT_PRODUCT_QUERY_RE = re.compile(
    rf"\b{_CATALOG_PRODUCT_SUBJECT}\b(?:\W+\w+){{0,6}}\W+"
    r"(?:(?:smallest|least)\s+(?:space|room)|"
    r"(?:fits?|needs?|requires?)\s+(?:the\s+)?(?:smallest|least)\s+"
    r"(?:space|room))\b",
    re.IGNORECASE,
)
_DIMENSION_UNIT = r"(?:mm|cm|m|in(?:ches?)?|ft|feet)"
_DIMENSION_PAIR_RE = re.compile(
    rf"\b\d+(?:\.\d+)?\s*(?:{_DIMENSION_UNIT})?\s*(?:x|×|х|by)\s*"
    rf"\d+(?:\.\d+)?\s*(?:{_DIMENSION_UNIT})?"
    rf"(?:\s*(?:x|×|х|by)\s*\d+(?:\.\d+)?\s*(?:{_DIMENSION_UNIT})?)?",
    re.IGNORECASE,
)
_DIMENSION_AXIS_RE = re.compile(
    r"(?P<axis>width|depth|length|height|العرض|العمق|الطول|الارتفاع)\s*:?\s*"
    r"\d+(?:\.\d+)?\s*(?:mm|cm|m|in(?:ches?)?|ft|feet|مم|سم|متر)\b",
    re.IGNORECASE,
)
_FOOTPRINT_AREA_RE = re.compile(
    r"\b(?:footprint|floor\s+area)\s*:?\s*\d+(?:\.\d+)?\s*"
    r"(?:m2|m²|sqm|sq\.?\s*ft)\b"
    r"|(?:المساحة)\s*:?\s*\d+(?:\.\d+)?\s*(?:م2|م²|متر\s+مربع)",
    re.IGNORECASE,
)
_NON_FOOTPRINT_COMPONENT_RE = re.compile(
    r"(?:cable\s+tray|mounting\s+plate|screen|panel|seat|armrest|cutout|opening)"
    r"(?:\s+\w+){0,2}\s*:?\s*$",
    re.IGNORECASE,
)
_FOOTPRINT_PAIR_CONTEXT_RE = re.compile(
    r"(?:^|[.;؛\n])\s*(?:(?:overall|product|footprint)\s+)?"
    r"dimensions?\s*"
    r"(?:(?:\(\s*)?(?:W\s*(?:x|×)\s*D|L\s*(?:x|×)\s*W)"
    r"(?:\s*(?:x|×)\s*H)?(?:\s*\))?\s*)?"
    r"(?::\s*|(?:are|is)\s*)$"
    r"|(?:^|[.;؛\n])\s*الأبعاد\s*(?::\s*|هي\s*)$",
    re.IGNORECASE,
)
_FOOTPRINT_AXIS_CONTEXT_RE = re.compile(
    r"(?:^|[.;؛\n])\s*(?:(?:overall|product|footprint)\s+)?dimensions?\s*:\s*"
    r"|(?:^|[.;؛\n])\s*الأبعاد\s*:\s*",
    re.IGNORECASE,
)


def _catalog_fact_match_is_negated(
    text: str,
    *,
    start: int,
    end: int,
) -> bool:
    before = text[max(0, start - 80) : start]
    before_clause = re.split(r"[.;؛\n]", before)[-1]
    after = text[end : end + 50]
    negative_prefix = re.search(
        r"\b(?:no|not|never|cannot|can['’]?t|doesn['’]?t|do\s+not|"
        r"unable(?:\s+to)?|fails?(?:\s+to)?|without|unrated|unknown|"
        r"unspecified|unconfirmed|"
        r"unavailable|absent|pending|tbd|awaiting)\b"
        r"(?:\W+\w+){0,5}\W*$"
        r"|(?:غير\s+(?:مؤكد|مذكور|محدد|متاح)|لا\s+يوجد|لا\s+توجد|بدون)"
        r"(?:\W+\w+){0,5}\W*$",
        before_clause,
        flags=re.IGNORECASE,
    )
    negative_suffix = re.match(
        r"^\W*(?:(?:is|are|remains?)\W+)?"
        r"(?:not|unrated|unknown|unspecified|unconfirmed|unavailable|"
        r"absent|pending|tbd|n\s*/\s*a)\b"
        r"|^\W*(?:awaiting\s+confirmation|to\s+be\s+"
        r"(?:confirmed|provided|tested))\b"
        r"|^\W*(?:غير\s+(?:مؤكد|مذكور|محدد|متاح))",
        after,
        flags=re.IGNORECASE,
    )
    return negative_prefix is not None or negative_suffix is not None


def _has_acoustic_performance_evidence(product_text: str) -> bool:
    for clause in re.split(r"[.;؛\n]+", product_text):
        matches = (
            *_ACOUSTIC_MEASUREMENT_RE.finditer(clause),
            *_ACOUSTIC_PERFORMANCE_FACT_RE.finditer(clause),
        )
        for match in matches:
            if not _catalog_fact_match_is_negated(
                clause,
                start=match.start(),
                end=match.end(),
            ):
                return True
    return False


def _requested_catalog_fact_domains(
    customer_text: str,
) -> tuple[CatalogFactDomain, ...]:
    normalized = _normalize_text(customer_text)
    domains: list[CatalogFactDomain] = []
    if _ACOUSTIC_QUERY_RE.search(normalized) or _ACOUSTIC_PRODUCT_QUERY_RE.search(
        normalized
    ):
        domains.append("acoustic")
    compact_product_request = bool(
        _COMPACT_PRODUCT_QUERY_RE.search(normalized)
        and not _COMPACT_NON_PRODUCT_RE.search(normalized)
    )
    if (
        _FOOTPRINT_QUERY_RE.search(normalized)
        or compact_product_request
        or _FOOTPRINT_PRODUCT_QUERY_RE.search(normalized)
    ):
        domains.append("footprint")
    return tuple(domains)


def _has_footprint_dimension_evidence(product_text: str) -> bool:
    for match in _DIMENSION_PAIR_RE.finditer(product_text):
        prefix = product_text[max(0, match.start() - 60) : match.start()]
        has_unit = re.search(_DIMENSION_UNIT, match.group(), re.IGNORECASE) is not None
        if (
            has_unit
            and _FOOTPRINT_PAIR_CONTEXT_RE.search(prefix)
            and not _NON_FOOTPRINT_COMPONENT_RE.search(prefix)
            and not _catalog_fact_match_is_negated(
                product_text,
                start=match.start(),
                end=match.end(),
            )
        ):
            return True

    area_match = _FOOTPRINT_AREA_RE.search(product_text)
    if area_match is not None and not _catalog_fact_match_is_negated(
        product_text,
        start=area_match.start(),
        end=area_match.end(),
    ):
        return True

    axis_groups = {
        "width": "width",
        "العرض": "width",
        "depth": "depth",
        "العمق": "depth",
        "length": "length",
        "الطول": "length",
        "height": "",
        "الارتفاع": "",
    }
    for context_match in _FOOTPRINT_AXIS_CONTEXT_RE.finditer(product_text):
        fragment_end_match = re.search(
            r"[.\n]",
            product_text[context_match.end() :],
        )
        fragment_end = (
            context_match.end() + fragment_end_match.start()
            if fragment_end_match is not None
            else len(product_text)
        )
        fragment = product_text[context_match.end() : fragment_end]
        planar_axes: set[str] = set()
        for segment in re.split(r"[,;؛]", fragment):
            normalized_segment = segment.strip()
            axis_match = _DIMENSION_AXIS_RE.match(normalized_segment)
            if axis_match is None:
                break
            if _catalog_fact_match_is_negated(
                normalized_segment,
                start=axis_match.start(),
                end=axis_match.end(),
            ):
                continue
            planar_axis = axis_groups[axis_match.group("axis").casefold()]
            if planar_axis:
                planar_axes.add(planar_axis)
        if len(planar_axes) >= 2:
            return True
    return False


def _requested_catalog_evidence_gaps(
    customer_text: str,
    product_text: str,
    *,
    required_facts: tuple[CatalogFactDomain, ...] | None = None,
    require_lumbar_support: bool | None = None,
) -> tuple[str, ...]:
    normalized_customer = _normalize_text(customer_text)
    requested_facts = (
        _requested_catalog_fact_domains(normalized_customer)
        if required_facts is None
        else required_facts
    )
    gaps: list[str] = []
    if "acoustic" in requested_facts and not _has_acoustic_performance_evidence(
        product_text
    ):
        gaps.append(_ACOUSTIC_FACT_GAP)
    if "footprint" in requested_facts and not _has_footprint_dimension_evidence(
        product_text
    ):
        gaps.append(_FOOTPRINT_FACT_GAP)
    lumbar_requested = (
        _requests_confirmed_lumbar_support(normalized_customer)
        if require_lumbar_support is None
        else require_lumbar_support
    )
    if lumbar_requested and not _has_positive_lumbar_support(product_text):
        gaps.append("lumbar_support=not_stated")
    return tuple(gaps)


VAT_MATH_CONTRACT = (
    "Catalog prices exclude 5% UAE VAT: whenever you state a price, label it "
    "excl. 5% VAT. When the tool output contains Verified line math, a "
    "Verified multi-item total, Verified turnkey package math or a Budget "
    "check, restate those exact figures -- subtotal excl. 5% VAT, total incl. "
    "5% VAT and the budget verdict -- and never compute a total of your own. "
    "You may add the Product page link of an option you name."
)
"""tj-asty.1/.3. The arithmetic is the tool's; the reply only restates it."""


_EXACT_SKU_STOCK_CHECK = (
    "If the customer supplied an exact model code and asks about availability, "
    "call get_stock with that code before concluding the item is unavailable "
    "or offering substitutes. Catalog discovery alone cannot settle warehouse stock."
)


def _product_search_response_contract(
    *,
    match_kind: Literal["exact", "generic", "nearby", "missing", "empty"] = "exact",
    search_budget_exhausted: bool = False,
    target_coverage_complete: bool | None = None,
    lower_verified_family_total: tuple[CatalogFamily, float, float] | None = None,
    closed_selection_skus: tuple[str, ...] = (),
    specific_item_requested: bool = True,
) -> str:
    if closed_selection_skus and match_kind in {"exact", "generic", "nearby"}:
        return " ".join(
            (
                *_closed_selection_contract_parts(closed_selection_skus),
                VAT_MATH_CONTRACT,
            )
        )
    if match_kind == "nearby":
        contract_parts = [
            "Catalog results were found, but they are the closest alternatives rather than a confirmed exact match."
            if specific_item_requested
            else "Relevant catalog options were found, but the search does not "
            "establish every requested detail.",
            "Lead with up to 3 closest alternatives that meet the customer's essential requirements. If the customer asks for an exact item and the alternatives differ in an essential feature, answer the availability question first and ask whether that feature can flex before listing alternatives. Respect an explicit smaller maximum in the customer's request."
            if specific_item_requested
            else "Lead with up to 3 concrete options relevant to the customer's "
            "actual need before qualifying questions; respect a smaller "
            "maximum the customer requested.",
            "Say honestly that the exact requested item is not confirmed from the catalog results."
            if specific_item_requested
            else "A broad furnishing need names no exact item to confirm: do not "
            "say the requested furniture set or exact item is missing or "
            "unconfirmed. Search-query expansions do not add requirements "
            "to the customer's actual request.",
            "Do not claim that these are the exact item requested."
            if specific_item_requested
            else "Describe only specific material gaps in what the customer "
            "actually requested (such as an unsupported property or an "
            "uncovered product family). Do not claim full requirement "
            "coverage or invent properties of these options.",
            "Use only facts already present in tool results; do not invent specs or allocate more units than returned catalog stock.",
            "Treejar Catalog price is the customer-facing commercial truth by default.",
            "Zoho rate is operational execution data and must not be used as a customer-facing replacement price or mismatch signal.",
            "Ask at most one narrow follow-up; do not offer sourcing or escalation for an ordinary no-match.",
            "Tie one verified fact to the stated need and end with one concrete next action.",
        ]
    elif match_kind == "generic":
        # tj-uz6j.2. A need such as "office furniture for four people" names no
        # item, so there is nothing whose absence could be confirmed. Telling
        # the customer "the exact requested item isn't confirmed" here reads as
        # the bot failing to find the very product it is showing.
        contract_parts = [
            "Catalog results were found for the customer's stated need; the request names no specific product, so there is no exact item to confirm.",
            "Lead with up to 3 of these results as options that fit the stated need, before any generic qualifying questions, but respect an explicit smaller maximum in the customer's request.",
            "Do not say the requested item is unconfirmed, missing, or only a closest alternative.",
            "Use only facts already present in tool results; do not invent specs, features the item details do not state, or more units than returned catalog stock.",
            "Treejar Catalog price is the customer-facing commercial truth by default.",
            "Zoho rate is operational execution data and must not be used as a customer-facing replacement price or mismatch signal.",
            "After presenting the options, you may ask at most one targeted follow-up to narrow the recommendation.",
            "Tie one verified fact to the stated need and end with one concrete next action.",
        ]
    elif match_kind == "empty":
        # tj-b93r. A search that returns nothing used to hand the model the
        # bare string "No products found matching the query." and no contract
        # at all, so the one turn with no grounding whatsoever was also the one
        # turn with no instructions. That is the shape the blinded sales review
        # caught inventing pod sizes after an empty search.
        contract_parts = [
            "The catalog search returned no products for this request.",
            "Say that plainly and do not present anything as a catalog option.",
            "Invent nothing: no specs, sizes, prices, lead times or quantities. "
            "Nothing was returned that could ground them.",
            "Ask one narrow clarification that could make a second search "
            "succeed, or name a related family you can then verify by searching.",
            "Do not offer sourcing or escalation for an ordinary no-match.",
            "End with one concrete next action.",
        ]
    elif match_kind == "missing":
        contract_parts = [
            "Current catalog results are too weak to establish a reliable match for this request.",
            "Do not present these results as exact options.",
            "Give relevant alternatives that meet the customer's essential requirements or ask one narrow clarification. When the customer wants an exact item, ask whether an essential feature can flex before showing alternatives that lack it. Do not offer sourcing or escalation for an ordinary no-match.",
            "Use only facts already present in tool results; do not invent specs, prices, or quantities above returned catalog stock.",
            "Treejar Catalog price is the customer-facing commercial truth by default for any catalog option you do show.",
            "Zoho rate is operational execution data and must not be used as a customer-facing replacement price or mismatch signal.",
            "If showing an alternative, tie one verified fact to the stated need and give one concrete next action.",
        ]
    else:
        contract_parts = [
            "Relevant catalog results were found for this customer message.",
            "The returned rows confirm the requested product references and "
            "stated catalog attributes for this search. Present those matches "
            "as verified products, using only the returned facts.",
            "When the customer chooses a matching model and gives its quantity "
            "as a requirement, call record_customer_requirements with every "
            "resolved chosen SKU and quantity before replying. Record the "
            "consultation selection even if quotation preparation is declined "
            "or deferred; recording items does not grant quotation consent. "
            "A request only to compare products or see their photos does not "
            "choose them. Preserve existing choices for unrelated photo "
            "requests, and change them only as the customer requests.",
            "In your next reply, lead with up to 3 concrete options from these results before any generic qualifying questions, but respect an explicit smaller maximum in the customer's request.",
            "Use only facts already present in tool results; do not invent specs or allocate more units than returned catalog stock.",
            "Treejar Catalog price is the customer-facing commercial truth by default.",
            "Zoho rate is operational execution data and must not be used as a customer-facing replacement price or mismatch signal.",
            "After presenting the options, you may ask at most one targeted follow-up to narrow the recommendation.",
            "Do not start with generic discovery like budget, use case, or timeline if the current results are already relevant enough to show options.",
            "Tie one verified fact to the stated need and end with one concrete next action.",
        ]

    if match_kind in {"empty", "missing", "nearby"}:
        contract_parts.append(_EXACT_SKU_STOCK_CHECK)

    if target_coverage_complete is not None:
        contract_parts.append(
            "Do not call a configuration viable unless it covers the full target; "
            "state any verified coverage gap explicitly."
        )

    if lower_verified_family_total is not None:
        family, prior_total, current_total = lower_verified_family_total
        contract_parts.append(
            f"An earlier verified {family} total of {prior_total:.2f} AED is lower "
            f"than this search's complete total of {current_total:.2f} AED; do not "
            "call the current option cheapest or minimum."
        )

    if match_kind != "empty":
        contract_parts.append(VAT_MATH_CONTRACT)

    if search_budget_exhausted:
        contract_parts.extend(
            [
                "Product search budget for this customer message is exhausted.",
                "Do not say that you lack catalog access or that you cannot browse the catalog.",
                "Use the product results already returned in this conversation. If offering the closest alternatives, carry forward the customer's essential requirements and limits on alternatives.",
            ]
        )

    return " ".join(contract_parts)


def _search_budget_fallback_contract(*, prior_results_seen: bool) -> str:
    if prior_results_seen:
        return (
            "Product search budget for this customer message is exhausted. "
            "Do not say that you lack catalog access or that you cannot browse the catalog. "
            "Use the product results already returned in this conversation. "
            "If the exact match is still missing, say that honestly. Offer only alternatives "
            "consistent with the customer's stated requirements and ask at most one narrow clarifying question. "
            f"{_EXACT_SKU_STOCK_CHECK}"
        )

    return (
        "Product search budget for this customer message is exhausted and no exact match was found. "
        "Do not search again. Be honest that no exact match was found, and offer nearby alternatives only "
        "if they meet the customer's essential requirements, and ask at most one narrow clarifying question. "
        f"{_EXACT_SKU_STOCK_CHECK}"
    )


_GROUNDING_CONTRACT_PARTS = (
    "Use only facts already present in tool results; do not invent specs or allocate more units than returned catalog stock.",
    "Treejar Catalog price is the customer-facing commercial truth by default.",
    "Zoho rate is operational execution data and must not be used as a customer-facing replacement price or mismatch signal.",
)


def _closed_selection_contract_parts(
    closed_selection_skus: tuple[str, ...],
) -> list[str]:
    # tj-uz6j.3. Once the customer has chosen, a search only confirms facts
    # about the chosen item. The option-mode contract ("lead with up to 3")
    # made the model re-list alternatives after "keep it" and after quote
    # consent.
    return [
        f"The customer has already chosen: {', '.join(closed_selection_skus)}. "
        "This search confirms facts; it does not reopen the choice.",
        "If a chosen item is in these results, use its row to answer what the "
        "customer asked (price, stock, specification) and continue the next step; "
        "do not list or price the other results.",
        "Show other results only if the current customer message asks for "
        "alternatives or names a different product.",
        *_GROUNDING_CONTRACT_PARTS,
    ]


def _stock_follow_up_contract(*, selection_closed: bool = False) -> str:
    if selection_closed:
        return (
            "Use this stock/price fact for the item the customer has already chosen "
            "and continue the next step; do not return to listing options. "
            "Zoho confirms operational stock; Treejar Catalog price remains the "
            "customer-facing commercial truth when present. "
            f"{VAT_MATH_CONTRACT}"
        )
    return (
        f"{VAT_MATH_CONTRACT} "
        "Use this stock/price fact to strengthen the concrete options you already have. "
        "Zoho confirms operational stock; Treejar Catalog price remains the customer-facing commercial truth when present. "
        "Do not replace or invalidate catalog price with Zoho rate in the customer reply. "
        "Keep the answer option-first, mention the relevant availability and customer-facing catalog price facts, "
        "and ask at most one targeted follow-up only after presenting options. "
        "Do not switch back to generic qualifying questions before showing the options."
    )


@dataclass(frozen=True)
class CustomerWriteRejection:
    reason: str
    required_fields: frozenset[str]


@dataclass
class SalesDeps:
    db: SkipValidation[AsyncSession]
    redis: SkipValidation[Redis]
    conversation: SkipValidation[Conversation]
    embedding_engine: SkipValidation[EmbeddingEngine]
    zoho_inventory: SkipValidation[ZohoInventoryClient]
    zoho_crm: SkipValidation[ZohoCRMClient | None]
    messaging_client: SkipValidation[MessagingProvider]
    pii_map: dict[str, str]
    crm_context: dict[str, Any] | None = None
    user_query: str = ""
    quoted_products: tuple[tuple[str, str], ...] = ()  # (customer text, SKU)
    faq_context: list[dict[str, str]] | None = None  # Cached FAQ search results
    behavior_rules: list[dict[str, Any]] | None = None
    recent_history: list[str] | None = None  # Last N messages for escalation context
    defer_product_media: bool = False
    pending_product_media: list[ProductMediaPayload] = field(default_factory=list)
    product_search_calls: int = 0
    product_results_seen: bool = False
    tool_mode: Literal[
        "full",
        "order_handoff",
        "service_policy",
        "exact_quote",
        "selection_confirmation",
        "catalog_materialization",
    ] = "full"
    runtime_directives: tuple[str, ...] = ()
    permitted_asks: frozenset[AskKind] | None = None
    customer_facts_context: str | None = None
    source_message_id: str | None = None
    catalog_planning: CatalogPlanningContext = field(
        default_factory=CatalogPlanningContext
    )
    inventory_confirmed: bool = False
    quotation_created: bool = False
    quotation_subtotal: float | None = None
    quote_acceptance_recorded_this_turn: bool = False
    catalog_mismatch_alerted: bool = False
    required_cross_sell_disclosure: str | None = None
    unsupported_catalog_facts: set[str] = field(default_factory=set)
    catalog_fact_products: dict[str, VerifiedCatalogFactProduct] = field(
        default_factory=dict
    )
    # Every catalog row that reached the model this turn, recorded whether or
    # not the customer asked about an attribute. The old guard only recorded
    # rows on request, which is exactly why a volunteered claim had nothing to
    # be checked against.
    claim_rows: dict[str, RetrievedRow] = field(default_factory=dict)
    verified_catalog_selections: dict[
        CatalogFamily, tuple[VerifiedCatalogLine, ...]
    ] = field(default_factory=dict)
    current_catalog_selections: dict[CatalogFamily, tuple[VerifiedCatalogLine, ...]] = (
        field(default_factory=dict)
    )
    verified_cross_sell: VerifiedCrossSell | None = None
    stock_snapshots: dict[str, StockSnapshot] = field(default_factory=dict)
    executed_tool_names: list[str] = field(default_factory=list)
    recovery_tool_traces: list[RuntimeToolTrace] = field(default_factory=list)
    pending_customer_write_rejections: dict[str, CustomerWriteRejection] = field(
        default_factory=dict
    )
    # tj-asty.1. Catalog rows priced at a defensible quantity this turn, so a
    # later search or stock check can total the package across them.
    turn_priced_lines: dict[str, PricedLine] = field(default_factory=dict)


_PRICE_FIGURE_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _turn_saw_catalog_evidence(deps: SalesDeps) -> bool:
    return bool(
        deps.product_results_seen
        or deps.claim_rows
        or deps.catalog_fact_products
        or deps.verified_catalog_selections
        or deps.current_catalog_selections
        or deps.pending_product_media
        or deps.stock_snapshots
    )


def grounded_amounts_for_turn(
    deps: SalesDeps,
    *,
    customer_text: str = "",
) -> tuple[object, ...] | None:
    """The sums this turn may say out loud, or `None` to leave the check off.

    Deliberately narrow. `tj-vz7o.10.1` measured one failure and this closes
    exactly that one: a bare "Good Afternoon" retrieved nothing, and the reply
    still named a confident starting price and attributed it to our catalog.
    When the turn touched no catalog at all, every sum in the reply is invented
    by construction, and the only honest exception is a figure the customer
    wrote first -- their own budget read back is theirs, not ours.

    The moment a row *is* retrieved this returns `None` and the check stands
    down, because a price-per-row claim is the claim contract's job and it has
    the field paths to do it. A blunter rule here would strip real quotations,
    which is a worse defect than the one being fixed.
    """

    if _turn_saw_catalog_evidence(deps):
        return None
    customer_figures = tuple(_PRICE_FIGURE_RE.findall(str(customer_text or "")))
    amounts: list[object] = list(customer_figures)
    # "Keep the same budget" does not repeat its digits. A validated retained
    # customer requirement is still evidence; catalog prices are not carried
    # forward here and must continue to be retrieved in the current turn.
    budget = DialogueState.from_conversation(deps.conversation).slots.budget_cap_aed
    if budget is not None and budget > 0:
        amounts.append(budget)
    faq_base_figures: list[object] = list(customer_figures)
    quote_subtotal = getattr(deps, "quotation_subtotal", None)
    if isinstance(quote_subtotal, (int, float)) and quote_subtotal > 0:
        excl, vat, incl = amount_with_uae_vat(float(quote_subtotal))
        amounts.extend((excl, vat, incl))
        faq_base_figures.append(excl)
    conv_metadata = getattr(deps.conversation, "metadata_", None)
    quote_delivery_active = has_quote_delivery_context(
        conv_metadata if isinstance(conv_metadata, Mapping) else None,
        quotation_active=bool(
            getattr(deps, "quotation_created", False)
            or (isinstance(quote_subtotal, (int, float)) and quote_subtotal > 0)
        ),
    )
    amounts.extend(
        grounded_faq_amounts(
            customer_text,
            deps.faq_context,
            recent_history=deps.recent_history,
            customer_amounts=faq_base_figures,
            quote_delivery_active=quote_delivery_active,
        )
    )
    return tuple(amounts)


_CLAIM_CONTRACT_CONTRACT = (
    'Return JSON only: {"claims":[{"claim_type":"catalog_fact|derived_fact|'
    'absence|explicit_assumption|recommendation","sku":"","field_path":"",'
    '"value":"","source_value":"","operation":"","inputs":[{"sku":"",'
    '"field_path":"","value":"","customer_stated":false}],'
    '"marker_present":false,"confirming_question":false}],"answer":""}. '
    "List one claim object for every product attribute the answer asserts, "
    "naming the exact field path it relies on. value is the value alone, not "
    "the sentence around it. Use absence when the answer reports an attribute "
    "the catalog is silent about. Use derived_fact for a comparison, total or "
    "calculation: set operation to comparison, sum, difference or product, and "
    "list every figure it rests on in inputs. Every input must do one of two "
    "things: name a sku and field_path from the retrieved rows, or set "
    "customer_stated true because the customer gave you that figure — a "
    "quantity they asked for is theirs, not the catalog's. A figure you "
    "assumed is neither, and belongs in an explicit_assumption instead. "
    "When value is not in English, put the English catalog "
    "value it translates in source_value. Technical provenance stays in "
    "the claims and never appears in answer. answer is the customer-facing "
    "reply and nothing else."
)


def _claim_contract_directive(
    repair_payload: str,
    withheld_field_paths: tuple[str, ...] = (),
) -> str:
    """The per-turn directive for the structured repair pass.

    The product system prompt is frozen, so the contract lives here, on the
    turn, where it can also name the exact paths a previous attempt failed on.
    """
    directive = (
        "Revise candidate_response against verified_catalog_facts. "
        "Preserve supported recommendation reasoning and remove unsupported "
        f"claims. {_CLAIM_CONTRACT_CONTRACT} {repair_payload}"
    )
    assumption_paths, plain_paths = assumption_eligible_paths(withheld_field_paths)
    if plain_paths:
        directive += (
            # Since 2026-08-06 a path only reaches this branch when the row
            # positively contradicts it, so the instruction is to use the value
            # the catalog holds rather than to fall back on not knowing.
            " The retrieved rows state a different value for these field "
            f"paths: {', '.join(plain_paths)}. Use the value the row states, or "
            "drop the claim. Do not tell the customer the catalog is silent "
            "about them, because it is not, and keep every other detail."
        )
    if assumption_paths:
        # Withholding these as flatly as the paths above is what produced the
        # false refusals `tj-feet.5` measured. The contract approves them when
        # they carry a marker and a confirming question, so the retry is told
        # to re-offer them that way rather than to drop the answer.
        directive += (
            " These field paths are not catalog facts and must not be stated "
            f"as facts: {', '.join(assumption_paths)}. Do not drop the answer. "
            "Re-offer each as an explicit assumption: mark it as an "
            "assumption, state the per-unit figure you are assuming, and ask "
            "one short question that confirms it."
        )
    # tj-7z1x. The sizing directive demands the arithmetic in the open and one
    # concrete next step; this one demanded neither, and reading the four turns
    # the contract still rewrites showed the worst of them losing exactly that
    # closing offer, 349 characters down to 271. Stated here so a repaired
    # reply is held to the same bar as an unrepaired one.
    directive += (
        " Keep the arithmetic visible where the answer rests on it, and close "
        f"with one concrete next step. {REQUIREMENTS_SUMMARY_DIRECTIVE}"
    )
    return directive


def _log_claim_contract(
    contract: ContractResult | None,
    conversation_id: Any,
    *,
    scope: str,
) -> None:
    """Record what the contract refuted and what it merely could not confirm.

    Since the owner decision of 2026-08-06 the contract blocks only a claim the
    row positively contradicts, so the unverified bucket is where the evidence
    now lives: it is how we find out, on live traffic, whether the strict rule
    was protecting anything. It is logged at info, because it changes no reply.
    """
    if contract is None:
        return
    if contract.withheld:
        logger.warning(
            "Claim contract refuted %s on a %s catalog turn for conversation %s",
            list(contract.withheld_field_paths),
            scope,
            conversation_id,
        )
    if contract.unverified:
        logger.info(
            "Claim contract could not confirm %s on a %s catalog turn for "
            "conversation %s; the reply was left intact",
            list(contract.unverified_field_paths),
            scope,
            conversation_id,
        )


class _ContractedResult:
    """A model result whose text is the contract-approved answer.

    Usage and telemetry are delegated, so cost accounting stays attached to the
    call that actually happened.
    """

    def __init__(self, source: Any, output: str, *, fell_back: bool = False) -> None:
        self._source = source
        self.output = output
        # True when the repair produced no usable answer and this carries the
        # pre-repair draft instead; the usage still belongs to the repair call.
        self.fell_back = fell_back

    @property
    def usage(self) -> Any:
        return extract_run_usage(self._source)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


def _unusable_repair(repaired_result: Any, fallback_result: Any | None) -> Any | None:
    """The pre-repair draft to send when the repair output cannot be used.

    None means the repair output stays as it is: either it is plain prose (the
    previous behaviour for a model that ignored the contract) or there is no
    draft to return to.
    """
    if fallback_result is None:
        return None
    if not looks_like_structured_payload(getattr(repaired_result, "output", "")):
        return None
    return _ContractedResult(
        repaired_result,
        str(getattr(fallback_result, "output", "") or ""),
        fell_back=True,
    )


def _parse_claim_payload(
    output: str,
) -> tuple[tuple[AttributeClaim, ...], str] | None:
    """Read the structured repair payload, or give up cleanly.

    A model that ignores the contract must not break the turn, so an
    unparseable payload falls back to the previous plain-text behaviour.
    """
    try:
        parsed = json.loads(str(output).strip())
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    answer = parsed.get("answer")
    raw_claims = parsed.get("claims")
    if not isinstance(answer, str) or not answer.strip():
        return None
    if raw_claims is None:
        raw_claims = []
    if not isinstance(raw_claims, list):
        return None
    claims: list[AttributeClaim] = []
    for raw in raw_claims:
        if not isinstance(raw, Mapping):
            continue
        claim_type = str(raw.get("claim_type") or "catalog_fact")
        if claim_type not in {
            "catalog_fact",
            "derived_fact",
            "absence",
            "explicit_assumption",
            "recommendation",
        }:
            claim_type = "catalog_fact"
        claims.append(
            AttributeClaim(
                claim_type=claim_type,  # type: ignore[arg-type]
                sku=str(raw.get("sku") or ""),
                field_path=str(raw.get("field_path") or ""),
                value=str(raw.get("value") or ""),
                marker_present=bool(raw.get("marker_present")),
                confirming_question=bool(raw.get("confirming_question")),
                source_value=str(raw.get("source_value") or ""),
                operation=str(raw.get("operation") or ""),
                inputs=_parse_claim_inputs(raw.get("inputs")),
            )
        )
    return tuple(claims), answer.strip()


def _parse_claim_inputs(raw_inputs: Any) -> tuple[ClaimInput, ...]:
    """The figures a derivation names, or nothing.

    A malformed input list must not break the turn any more than a malformed
    payload does; it leaves the derivation with nothing to verify against, which
    the contract already withholds.
    """
    if not isinstance(raw_inputs, list):
        return ()
    parsed: list[ClaimInput] = []
    for raw in raw_inputs:
        if not isinstance(raw, Mapping):
            continue
        parsed.append(
            ClaimInput(
                sku=str(raw.get("sku") or ""),
                field_path=str(raw.get("field_path") or ""),
                value=str(raw.get("value") or ""),
                customer_stated=bool(raw.get("customer_stated")),
            )
        )
    return tuple(parsed)


async def _enforce_claim_contract(
    repaired_result: Any,
    *,
    repair_deps: SalesDeps,
    repair_payload: str,
    run_agent: Any,
    fallback_result: Any | None = None,
) -> tuple[Any, ContractResult | None]:
    """Verify the emitted claims and keep unsupported ones off the wire.

    One bounded retry: the second attempt is told exactly which field paths the
    rows do not carry, so the answer becomes a useful partial one rather than a
    refusal or a quiet repetition of the same claim.

    `fallback_result` is the pre-repair draft. A repair that returns a JSON
    envelope the parser cannot read (typically truncated at the completion
    limit) is never customer text: the draft goes out instead, through the same
    output guards as any other reply.
    """
    parsed = _parse_claim_payload(getattr(repaired_result, "output", ""))
    if parsed is None:
        fallback = _unusable_repair(repaired_result, fallback_result)
        return (fallback if fallback is not None else repaired_result), None
    claims, answer = parsed
    contract = apply_contract(claims, repair_deps.claim_rows)
    if not contract.withheld:
        return _ContractedResult(repaired_result, answer), contract

    retry_deps = replace(
        repair_deps,
        runtime_directives=(
            *repair_deps.runtime_directives[:-1],
            _claim_contract_directive(
                repair_payload, withheld_field_paths=contract.withheld_field_paths
            ),
        ),
    )
    retried = await run_agent(retry_deps)
    retried_parsed = _parse_claim_payload(getattr(retried, "output", ""))
    if retried_parsed is None:
        if looks_like_structured_payload(getattr(retried, "output", "")):
            fallback = _unusable_repair(retried, fallback_result)
            if fallback is None:
                # No draft to return to: the first answer at least parsed.
                fallback = _ContractedResult(retried, answer)
            return fallback, contract
        return retried, contract
    retried_claims, retried_answer = retried_parsed
    retried_contract = apply_contract(retried_claims, repair_deps.claim_rows)
    return _ContractedResult(retried, retried_answer), retried_contract


CLAIM_CONTRACT_SCOPE_KEY = "claim_contract_scope"
_CLAIM_CONTRACT_SCOPE_EVERY_TURN = "every_catalog_turn"
_CLAIM_CONTRACT_ROW_LIMIT = 5
_CLAIM_CONTRACT_VALUE_MAX_CHARS = 256


def _claim_contract_runs_every_catalog_turn(configured: str) -> bool:
    """One config value decides the scope, and it defaults to today's behaviour.

    `tj-feet.10` costs an extra model call on every catalog turn, which is a
    latency decision the owner holds. So the widened scope ships switched off,
    reversible by a single `system_configs` row exactly like the model slot,
    and any value that is not the widened one leaves the old trigger in place.
    """
    return str(configured).strip().casefold() == _CLAIM_CONTRACT_SCOPE_EVERY_TURN


def _materialize_claim_rows(deps: SalesDeps) -> dict[str, dict[str, str]] | None:
    """The rows this turn retrieved, as the contract will check them.

    Structural, not lexical: the trigger is *a catalog row reached the model*,
    never a pattern over the reply text, which the specification rejects.
    """
    if not deps.claim_rows:
        return None
    rows: dict[str, dict[str, str]] = {}
    for sku, row in sorted(deps.claim_rows.items())[:_CLAIM_CONTRACT_ROW_LIMIT]:
        rows[sku] = {
            path: value[:_CLAIM_CONTRACT_VALUE_MAX_CHARS]
            for path, value in sorted(row.fields.items())
        }
    return rows or None


async def _verify_volunteered_claims(
    result: Any,
    *,
    run_deps: SalesDeps,
    run_agent: Any,
) -> tuple[Any, ContractResult | None]:
    """Check a catalog turn nobody asked a question about.

    The `tj-feet.3` repair pass fires only on one of two hardcoded requested
    gap types. On a turn where the customer asked nothing, the model's text was
    final and a volunteered attribute had nothing to be checked against.

    A clean turn keeps its original reply untouched: the check is paid, the
    rewrite is not. Only a turn that actually volunteered something unsupported
    is regenerated, and an answer that cannot be parsed leaves the turn exactly
    as it was.
    """
    rows = _materialize_claim_rows(run_deps)
    if rows is None:
        return result, None
    verify_payload = json.dumps(
        {"candidate_response": str(result.output), "retrieved_rows": rows},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    verify_deps = replace(
        run_deps,
        tool_mode="catalog_materialization",
        runtime_directives=(
            *run_deps.runtime_directives,
            _claim_contract_directive(verify_payload),
        ),
    )
    verified = await run_agent(verify_deps)
    parsed = _parse_claim_payload(getattr(verified, "output", ""))
    if parsed is None:
        return result, None
    claims, _answer = parsed
    contract = apply_contract(claims, run_deps.claim_rows)
    if not contract.withheld:
        return result, contract
    enforced, enforced_contract = await _enforce_claim_contract(
        verified,
        repair_deps=verify_deps,
        repair_payload=verify_payload,
        run_agent=run_agent,
        fallback_result=result,
    )
    if getattr(enforced, "fell_back", False):
        # An unreadable retry leaves the turn exactly as it was.
        return result, enforced_contract
    return enforced, enforced_contract


def _materialize_verified_catalog_facts(deps: SalesDeps) -> str | None:
    guarded_facts = deps.unsupported_catalog_facts.intersection(
        {
            _ACOUSTIC_FACT_GAP,
            _FOOTPRINT_FACT_GAP,
        }
    )
    products = tuple(
        sorted(
            deps.catalog_fact_products.values(),
            key=lambda product: (
                not bool(set(product.fact_gaps).intersection(guarded_facts)),
                -product.search_call,
                product.result_rank,
            ),
        )[:5]
    )
    if not guarded_facts or not products:
        return None

    arabic = is_arabic_customer_language(str(deps.conversation.language))
    lines = [
        (
            "إليك مقارنة تعتمد فقط على بيانات الكتالوج المؤكدة:"
            if arabic
            else "Here is a comparison using only verified catalog data:"
        )
    ]
    for product in products:
        lines.append(f"\n- {product.name} (SKU: {product.sku})")
        if product.price is not None:
            price = f"{product.price:.2f} {product.currency}"
        else:
            price = "يتطلب التحقق" if arabic else "requires verification"
        lines.append(f"  - {'السعر' if arabic else 'Price'}: {price}")
        snapshot = deps.stock_snapshots.get(product.sku.strip().casefold())
        # Only a Zoho figure is stated; without one the line is left out.
        if snapshot is not None and snapshot.provenance == "authoritative":
            lines.append(
                f"  - {'المخزون' if arabic else 'Stock'}: {snapshot.available}"
            )
        if product.capacity is not None and product.capacity > 1:
            basis = (
                f"وحدة كاملة لـ {product.capacity} مقاعد"
                if arabic
                else f"full {product.capacity}-seat SKU unit"
            )
            lines.append(f"  - {'أساس السعر' if arabic else 'Price basis'}: {basis}")
        description = " ".join(product.description.split())[:500]
        if description:
            lines.append(
                f"  - {'وصف الكتالوج' if arabic else 'Catalog description'}: "
                f"{description}"
            )
        product_gaps = set(product.fact_gaps)
        if _ACOUSTIC_FACT_GAP in product_gaps:
            lines.append(
                "  - الأداء الصوتي: غير مذكور في الكتالوج"
                if arabic
                else "  - Acoustic performance: not stated in the catalog"
            )
        if _FOOTPRINT_FACT_GAP in product_gaps:
            lines.append(
                "  - أبعاد المساحة: غير مذكورة في الكتالوج"
                if arabic
                else "  - Footprint dimensions: not stated in the catalog"
            )

    missing_acoustic = _ACOUSTIC_FACT_GAP in guarded_facts
    missing_footprint = _FOOTPRINT_FACT_GAP in guarded_facts
    if arabic:
        if missing_acoustic and missing_footprint:
            unavailable_facts = "بيانات صوتية أو أبعاد غير مؤكدة"
        elif missing_acoustic:
            unavailable_facts = "بيانات صوتية غير مؤكدة"
        else:
            unavailable_facts = "أبعاد غير مؤكدة"
        footer = (
            f"\nلن أرتب هذه الخيارات بناءً على {unavailable_facts}. "
            "ما عامل الكتالوج المؤكد الذي تريد اعتماده؟"
        )
    else:
        if missing_acoustic and missing_footprint:
            unavailable_facts = "unconfirmed acoustic or footprint claims"
        elif missing_acoustic:
            unavailable_facts = "unconfirmed acoustic claims"
        else:
            unavailable_facts = "unconfirmed footprint claims"
        footer = (
            f"\nI will not rank these options using {unavailable_facts}. "
            "Which confirmed catalog fact should drive the choice?"
        )
    lines.append(footer)
    return "\n".join(lines)


_ITEMIZED_PRODUCT_NOUN_RE = re.compile(
    r"\b(?:chairs?|sofas?|couch(?:es)?|settees?|loveseats?|stools?|desks?|"
    r"tables?|workstations?|work\s+stations?|cabinets?|cupboards?|lockers?|"
    r"pedestals?|pods?|booths?|counters?|bench(?:es)?|shel(?:f|ves)|"
    r"credenzas?)\b"
    r"|(?:كرسي|كراسي|كنب[ةه]?|أريكة|مكتب|مكاتب|طاول[ةه]|محط[ةه]\s+عمل|"
    r"خزان[ةه]|خزائن|لوكر|كبسول[ةه]|مقصور[ةه])",
    re.IGNORECASE,
)


def _itemized_product_request_count(text: str) -> int:
    """Count distinct product-item clauses in a multi-item request."""
    raw = str(text or "").strip()
    if not raw:
        return 0
    chunks = [
        part.strip(" \t•-*0123456789.)(")
        for part in re.split(r"[\n;]+|,(?=\s*[a-zA-Z\u0600-\u06ff0-9])", raw)
    ]
    matched = [
        chunk for chunk in chunks if chunk and _ITEMIZED_PRODUCT_NOUN_RE.search(chunk)
    ]
    return len(matched) if len(matched) >= 3 else 0


def _product_search_call_limit(deps: SalesDeps) -> int:
    user_query = str(getattr(deps, "user_query", "") or "")
    turn_families = _catalog_product_families(user_query)
    itemized_count = _itemized_product_request_count(user_query)
    planning = getattr(deps, "catalog_planning", None)
    planning_families = planning.families if planning is not None else ()
    if not turn_families and not planning_families and not itemized_count:
        for entry in reversed(getattr(deps, "recent_history", ()) or ()):
            if not isinstance(entry, str) or not entry.startswith("user:"):
                continue
            prior_text = entry[5:].strip()
            prior_families = _catalog_product_families(prior_text)
            prior_items = _itemized_product_request_count(prior_text)
            if prior_families or prior_items:
                turn_families = prior_families
                itemized_count = prior_items
                break
    family_count = len(set(turn_families or planning_families))
    family_limit = min(6, max(2, 2 * family_count))
    return min(8, max(family_limit, itemized_count))


def _append_required_tool_disclosures(text: str, deps: SalesDeps) -> str:
    return append_required_tool_disclosure(
        text,
        _string_value(deps.required_cross_sell_disclosure) or None,
    )


def _track_sales_tool(func: Callable[..., Any]) -> Callable[..., Any]:
    """Record every executed sales tool without changing its public signature."""

    @wraps(func)
    async def tracked(
        ctx: RunContext[SalesDeps],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        executed_tool_names = getattr(ctx.deps, "executed_tool_names", None)
        if isinstance(executed_tool_names, list):
            executed_tool_names.append(func.__name__)
        started = monotonic()
        outcome = "ok"
        logger.info("llm.sales_tool.start tool=%s", func.__name__)
        try:
            result = await func(ctx, *args, **kwargs)
            if isinstance(result, str) and result.startswith("Not recorded:"):
                outcome = "rejected"
            return result
        except BaseException as exc:
            outcome = type(exc).__name__
            raise
        finally:
            logger.info(
                "llm.sales_tool.finish tool=%s outcome=%s duration_ms=%.1f",
                func.__name__,
                outcome,
                (monotonic() - started) * 1000,
            )

    return tracked


def _record_recovery_tool_result(
    deps: SalesDeps,
    *,
    tool_name: str,
    arguments: Mapping[str, object],
    result: str | ToolReturn,
) -> str | ToolReturn:
    outcome = (
        {
            "return_value": result.return_value,
            "content": result.content,
        }
        if isinstance(result, ToolReturn)
        else result
    )
    traces = getattr(deps, "recovery_tool_traces", None)
    if isinstance(traces, list):
        traces.append(
            build_runtime_tool_trace(
                tool_name=tool_name,
                arguments={
                    "sequence": len(traces) + 1,
                    **arguments,
                },
                outcome=outcome,
            )
        )
    return result


async def _resolve_zoho_sku_map_by_item_id(
    zoho_inventory: Any,
    zoho_item_ids_by_sku: Mapping[str, str | None] | None,
) -> dict[str, str]:
    """Map catalog SKUs to live Zoho SKUs when warehouse renamed a SKU in Zoho."""
    if not zoho_item_ids_by_sku:
        return {}
    stock_store = getattr(zoho_inventory, "stock_store", None)
    if stock_store is None or not callable(getattr(stock_store, "read", None)):
        return {}
    try:
        read_res = stock_store.read()
        if not inspect.isawaitable(read_res):
            return {}
        state, _ = await read_res
    except Exception:
        return {}
    items_map = getattr(state, "items", None)
    if not isinstance(items_map, Mapping):
        return {}
    mapped: dict[str, str] = {}
    for catalog_sku, item_id in zoho_item_ids_by_sku.items():
        if not item_id:
            continue
        row = items_map.get(str(item_id))
        if not isinstance(row, Mapping) or row.get("status", "active") != "active":
            continue
        zoho_sku = row.get("sku")
        if isinstance(zoho_sku, str) and zoho_sku.strip():
            mapped[catalog_sku] = zoho_sku.strip()
    return mapped


async def _zoho_stock_for_catalog_candidates(
    deps: SalesDeps,
    skus: Sequence[str],
    *,
    zoho_item_ids_by_sku: Mapping[str, str | None] | None = None,
) -> tuple[dict[str, int], datetime.datetime] | None:
    if not skus:
        return None
    zoho_sku_map = await _resolve_zoho_sku_map_by_item_id(
        deps.zoho_inventory, zoho_item_ids_by_sku
    )
    lookup_skus = list(dict.fromkeys(zoho_sku_map.get(sku, sku) for sku in skus))
    try:
        raw_items = await deps.zoho_inventory.get_stock_bulk(lookup_skus)
    except Exception:
        logger.warning(
            "Zoho stock lookup failed for verified catalog plan", exc_info=True
        )
        return None
    if not isinstance(raw_items, list):
        return None

    stock_by_sku: dict[str, int] = {}
    for raw_item in raw_items:
        item = _coerce_inventory_item(raw_item, require_item_id=False)
        if item is None:
            continue
        stock_by_sku[str(item["sku"]).strip().casefold()] = item["sellable_units"]

    for catalog_sku, zoho_sku in zoho_sku_map.items():
        zoho_key = zoho_sku.strip().casefold()
        if zoho_key in stock_by_sku:
            stock_by_sku[catalog_sku.strip().casefold()] = stock_by_sku[zoho_key]

    return stock_by_sku, datetime.datetime.now(datetime.UTC)


__all__ = (
    "RuntimeToolTrace",
    "CLAIM_CONTRACT_SCOPE_KEY",
    "CatalogAmount",
    "CatalogBudgetConstraints",
    "CatalogFactDomain",
    "CatalogFamily",
    "CatalogPlanningContext",
    "SalesDeps",
    "StockSnapshot",
    "VerifiedCatalogFactProduct",
    "VerifiedCatalogLine",
    "VerifiedCrossSell",
    "_ACOUSTIC_FACT_GAP",
    "_ACOUSTIC_MEASUREMENT_RE",
    "_ACOUSTIC_PERFORMANCE_FACT_RE",
    "_ACOUSTIC_PRODUCT_QUERY_RE",
    "_ACOUSTIC_QUERY_RE",
    "_ACTIVE_PRODUCT_MEDIA_AUDIT_STATUSES",
    "_ADD_CATALOG_ACTION_RE",
    "_ANCHOR_FAMILIES",
    "_ANCHOR_MIN_STOCK",
    "_BUDGET_CLAUSE_BOUNDARY_RE",
    "_CATALOG_BUDGET_CAP_RE",
    "_CATALOG_CAPACITY_RE",
    "_CATALOG_COMPLETE_COVERAGE_TERMS",
    "_CATALOG_CONTINUATION_TERMS",
    "_CATALOG_OPTION_CONTEXT_RE",
    "_CATALOG_PLANNING_KEY",
    "_CATALOG_PLAN_REFERENCE_RE",
    "_CATALOG_PRODUCT_FAMILIES",
    "_CATALOG_PRODUCT_SUBJECT",
    "_CATALOG_UNIT_PRODUCT_TERMS",
    "_CLAIM_CONTRACT_CONTRACT",
    "_CLAIM_CONTRACT_ROW_LIMIT",
    "_CLAIM_CONTRACT_SCOPE_EVERY_TURN",
    "_CLAIM_CONTRACT_VALUE_MAX_CHARS",
    "_COMPACT_NON_PRODUCT_RE",
    "_COMPACT_PRODUCT_QUERY_RE",
    "_CROSS_SELL_REQUEST_RE",
    "_CatalogCoverageCandidate",
    "_ContractedResult",
    "_DIMENSION_AXIS_RE",
    "_DIMENSION_PAIR_RE",
    "_DIMENSION_UNIT",
    "_FOOTPRINT_AREA_RE",
    "_FOOTPRINT_AXIS_CONTEXT_RE",
    "_FOOTPRINT_FACT_GAP",
    "_FOOTPRINT_PAIR_CONTEXT_RE",
    "_FOOTPRINT_PRODUCT_QUERY_RE",
    "_FOOTPRINT_QUERY_RE",
    "_LUMBAR_CLAUSE_BOUNDARY_RE",
    "_LUMBAR_POST_NEGATION_RE",
    "_LUMBAR_PRE_NEGATION_RE",
    "_LUMBAR_SUPPORT_TERMS",
    "_NEW_CATALOG_ACTION_RE",
    "_NEW_CATALOG_CONTEXT_RE",
    "_NEW_CATALOG_INTENT_RE",
    "_NON_FOOTPRINT_COMPONENT_RE",
    "_PER_ITEM_PRICE_RE",
    "_PRICE_FIGURE_RE",
    "_REPLACE_CATALOG_ACTION_RE",
    "_SKU_HOMOGLYPH_TRANSLATION",
    "_TOTAL_BUDGET_RE",
    "_anchor_line_cache",
    "_append_required_tool_disclosures",
    "_budget_clause",
    "_catalog_budget_cap",
    "_catalog_budget_constraints",
    "_catalog_coverage_selection",
    "_catalog_fact_match_is_negated",
    "_catalog_planning_for_turn",
    "_catalog_planning_from_metadata",
    "_catalog_product_capacity",
    "_catalog_product_families",
    "_catalog_product_family",
    "_catalog_remaining_budget",
    "_catalog_replacement_families",
    "_catalog_search_query_with_constraints",
    "_catalog_selection_total",
    "_claim_contract_directive",
    "_claim_contract_runs_every_catalog_turn",
    "_contains_catalog_term",
    "_enforce_claim_contract",
    "_explicit_product_option_cap",
    "_has_acoustic_performance_evidence",
    "_has_footprint_dimension_evidence",
    "_has_positive_lumbar_support",
    "_has_unnegated_lumbar_term",
    "_log_claim_contract",
    "_lumbar_term_is_negated",
    "_materialize_claim_rows",
    "_materialize_verified_catalog_facts",
    "_minimum_catalog_coverage_selection",
    "_minimum_catalog_coverage_total",
    "_needs_complete_catalog_coverage",
    "_parse_claim_inputs",
    "_parse_claim_payload",
    "_product_search_call_limit",
    "_product_search_response_contract",
    "_record_recovery_tool_result",
    "_requested_catalog_evidence_gaps",
    "_requested_catalog_fact_domains",
    "_requested_seat_count",
    "_requests_complete_catalog_coverage",
    "_requests_confirmed_lumbar_support",
    "_search_budget_fallback_contract",
    "_search_products_limit_message",
    "_stock_follow_up_contract",
    "_store_catalog_planning",
    "_track_sales_tool",
    "_turn_owes_the_company_question",
    "_turn_saw_catalog_evidence",
    "_verify_volunteered_claims",
    "_resolve_zoho_sku_map_by_item_id",
    "_zoho_stock_for_catalog_candidates",
    "AnchorCatalogRow",
    "CatalogAnchor",
    "AnchorFamily",
    "anchor_family_of_row",
    "anchor_line_from_catalog_rows",
    "catalog_anchor",
    "catalog_anchor_from_catalog_rows",
    "catalog_anchor_line",
    "opening_wants_a_price_anchor",
    "names_no_furniture_need",
    "text_states_a_furniture_need",
    "GENERIC_INTEREST_SEARCH_CONTRACT",
    "is_component_only_product",
    "request_wants_components",
    "requested_storage_feature",
    "wants_economical_options",
    "rank_products_for_request",
    "products_need_reranking",
    "resolve_search_concepts",
    "build_runtime_tool_trace",
    "grounded_amounts_for_turn",
)
