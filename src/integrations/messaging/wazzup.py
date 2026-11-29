from __future__ import annotations

import asyncio
import html
import logging
import mimetypes
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from src.core.chat_id import base_chat_id
from src.core.config import settings
from src.integrations.messaging.base import MessagingProvider
from src.services.inbound_channels import normalize_channel_phone
from src.services.outbound_safety import require_wazzup_send

logger = logging.getLogger(__name__)


class MediaDownloadTooLarge(ValueError):
    """The decoded attachment exceeded the caller's byte limit."""


WAZZUP_CHANNEL_PHONE_CACHE_TTL_SECONDS = 600
WAZZUP_CHANNEL_PHONE_KEY_PREFIX = "wazzup:channel_phone:"
WAZZUP_OUTBOUND_CRM_KEY_PREFIX = "wazzup:outbound:crm:"
WAZZUP_OUTBOUND_MSG_KEY_PREFIX = "wazzup:outbound:msg:"
WAZZUP_OUTBOUND_ECHO_TTL_SECONDS = 3600
_CHANNEL_PHONE_CACHE_MAX_ENTRIES = 64
_channel_phone_cache: OrderedDict[tuple[str, str, str], tuple[str, float]] = (
    OrderedDict()
)
_channel_phone_cache_lock = threading.Lock()


def clear_channel_phone_cache() -> None:
    """Clear the process-local Wazzup channel phone cache."""
    with _channel_phone_cache_lock:
        _channel_phone_cache.clear()


def _get_cached_channel_phone(key: tuple[str, str, str]) -> str | None:
    now = time.monotonic()
    with _channel_phone_cache_lock:
        entry = _channel_phone_cache.get(key)
        if entry is None:
            return None
        phone, expires_at = entry
        if now >= expires_at:
            del _channel_phone_cache[key]
            return None
        _channel_phone_cache.move_to_end(key)
        return phone


def _store_cached_channel_phone(
    key: tuple[str, str, str],
    phone: str,
    *,
    ttl_seconds: float = WAZZUP_CHANNEL_PHONE_CACHE_TTL_SECONDS,
) -> None:
    expires_at = time.monotonic() + ttl_seconds
    with _channel_phone_cache_lock:
        _channel_phone_cache[key] = (phone, expires_at)
        _channel_phone_cache.move_to_end(key)
        while len(_channel_phone_cache) > _CHANNEL_PHONE_CACHE_MAX_ENTRIES:
            _channel_phone_cache.popitem(last=False)


# Temporary file hosting for Wazzup contentUri (files expire after ~1h).
# Wazzup v3 API requires a *public URL* for media — base64 is NOT supported.
_TMPFILES_UPLOAD_URL = "https://tmpfiles.org/api/v1/upload"
_TMPFILES_HOST = "tmpfiles.org"
_TMPFILES_MAX_DOWNLOAD_HOPS = 4
_DOWNLOAD_LINK_RE = re.compile(
    r"<a\b(?P<attrs>[^>]*)href=[\"'](?P<href>[^\"']+)[\"']"
    r"(?P<tail>[^>]*)>(?P<label>.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)


def _validated_tmpfiles_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != _TMPFILES_HOST
        or parsed.username
        or parsed.password
    ):
        raise RuntimeError("tmpfiles.org returned an invalid download URL")
    return value


def _tmpfiles_download_link(page_url: str, page_html: str) -> str | None:
    for match in _DOWNLOAD_LINK_RE.finditer(page_html):
        label = re.sub(r"<[^>]+>", " ", html.unescape(match.group("label")))
        attributes = f"{match.group('attrs')} {match.group('tail')}"
        if "download" not in label.casefold() and not re.search(
            r"\bdownload\b", attributes, re.IGNORECASE
        ):
            continue
        return _validated_tmpfiles_url(
            urljoin(page_url, html.unescape(match.group("href")))
        )
    return None


async def _resolve_tmpfiles_download_url(
    client: Any,
    page_url: str,
    expected_content: bytes,
) -> str:
    candidate = _validated_tmpfiles_url(page_url)
    seen: set[str] = set()
    for _ in range(_TMPFILES_MAX_DOWNLOAD_HOPS):
        if candidate in seen:
            break
        seen.add(candidate)
        response = await client.get(candidate)
        response.raise_for_status()
        resolved_url = _validated_tmpfiles_url(str(response.url))
        if response.content == expected_content:
            return resolved_url
        next_url = _tmpfiles_download_link(resolved_url, response.text)
        if next_url is None:
            break
        candidate = next_url
    raise RuntimeError("tmpfiles.org did not expose the uploaded bytes")


@dataclass(frozen=True)
class WazzupMediaSendResult:
    message_id: str
    caption_message_id: str | None
    content_uri: str
    outbound_chat_id: str


class WazzupProvider(MessagingProvider):
    """Wazzup API client implementing MessagingProvider protocol."""

    supports_typing_indicator = False

    def __init__(
        self,
        channel_id: str | None = None,
        *,
        redis_client: Any | None = None,
    ) -> None:
        """Initialize the Wazzup API client.

        Args:
            channel_id: Sender channel; omitted uses WAZZUP_CHANNEL_ID.
            redis_client: Optional Redis client for cross-turn channel metadata cache.
        """
        self.base_url = settings.wazzup_api_url
        self.api_key = settings.wazzup_api_key
        self.channel_id = (
            settings.wazzup_channel_id if channel_id is None else channel_id
        )
        self.redis = redis_client

        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=httpx.Timeout(30.0),
        )

    async def _request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Make an authenticated request to Wazzup API with retries and backoff."""
        max_retries = 3
        is_channel_lookup = method.upper() == "GET" and path == "/channels"

        for attempt in range(1, max_retries + 1):
            # Public read-only channel discovery does not need send permission.
            # All other requests fail closed, including direct _request callers.
            if not is_channel_lookup:
                await require_wazzup_send(
                    self,
                    chat_id=(json or {}).get("chatId"),
                    channel_id=(json or {}).get("channelId"),
                )
            try:
                response = await self.client.request(
                    method=method,
                    url=path,
                    json=json,
                )
                response.raise_for_status()
                return response

            except httpx.HTTPStatusError as e:
                if is_channel_lookup:
                    logger.error(
                        "Wazzup channel lookup HTTP error %s", e.response.status_code
                    )
                else:
                    logger.error(
                        "Wazzup HTTP error %s: %s",
                        e.response.status_code,
                        e.response.text,
                    )
                # 429 Too Many Requests
                if e.response.status_code == 429 and attempt < max_retries:
                    await asyncio.sleep(2**attempt)
                    continue
                raise

            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)
                    continue
                raise

        raise RuntimeError("Unreachable")

    @staticmethod
    async def _upload_to_tmpfiles(
        content: bytes,
        content_type: str | None = None,
    ) -> str:
        """Upload bytes to tmpfiles.org and return a direct-download URL.

        Wazzup v3 requires ``contentUri`` — a publicly accessible URL.
        tmpfiles.org provides free temporary hosting (files expire ~1 h),
        which is sufficient because WhatsApp caches media on delivery.

        Returns:
            Public direct-download URL (https://tmpfiles.org/dl/…).

        Raises:
            RuntimeError: If upload fails or the service is unavailable.
        """
        ext = (
            mimetypes.guess_extension(content_type or "application/octet-stream") or ""
        )
        filename = f"file{ext}"

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as http:
            resp = await http.post(
                _TMPFILES_UPLOAD_URL,
                files={
                    "file": (
                        filename,
                        content,
                        content_type or "application/octet-stream",
                    )
                },
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("status") != "success":
                raise RuntimeError(f"tmpfiles.org upload failed: {data}")

            page_url: str = data["data"]["url"]
            dl_url = await _resolve_tmpfiles_download_url(http, page_url, content)
        logger.info("Uploaded %d bytes to temporary media host", len(content))
        return dl_url

    async def download_media(
        self,
        url: str,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download media content (audio, images, etc.) from a URL.

        Uses a separate httpx.AsyncClient because media URLs are absolute
        CDN URLs (e.g. https://cdn.wazzup24.com/...), while self.client
        is configured with base_url=wazzup_api_url for API calls.

        Args:
            url: Full URL to the media file (typically from Wazzup CDN).
            max_retries: Number of retry attempts for transient failures.
            client: Optional shared httpx.AsyncClient to reuse connection.
            max_bytes: Stop reading once the decoded body exceeds this size.

        Returns:
            Raw bytes of the media file.
        """

        async def read(dl_client: httpx.AsyncClient) -> bytes:
            if max_bytes is None:
                response = await dl_client.get(url, timeout=30.0)
                response.raise_for_status()
                return response.content
            async with dl_client.stream("GET", url, timeout=30.0) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > max_bytes:
                        raise MediaDownloadTooLarge()
                    body.extend(chunk)
                return bytes(body)

        for attempt in range(1, max_retries + 1):
            try:
                if client is not None:
                    return await read(client)
                async with httpx.AsyncClient() as dl_client:
                    return await read(dl_client)
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)
                    continue
                raise
        raise RuntimeError("Unreachable")

    @staticmethod
    def _extract_message_id(data: Any) -> str:
        """Extract messageId from Wazzup response (dict or list)."""
        if isinstance(data, dict):
            return str(data.get("messageId", "unknown"))
        if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
            return str(data[0].get("messageId", "unknown"))
        return "unknown"

    @staticmethod
    def _outbound_chat_id(chat_id: str) -> str:
        """Strip repo-owned smoke suffixes before calling Wazzup.

        Our live smoke tooling may decorate the inbound chatId as
        ``+7999...#smoke-tag`` to keep the test conversation isolated in app
        storage. Wazzup only accepts the real WhatsApp chat id, so outbound
        delivery must use the base part before ``#``.
        """
        base = base_chat_id(chat_id)
        if base != chat_id.strip():
            logger.info(
                "Using base Wazzup chatId %s for synthetic profile suffix %s",
                base,
                chat_id.partition("#")[2],
            )
            return base
        return chat_id

    def outbound_chat_id(self, chat_id: str) -> str:
        return self._outbound_chat_id(chat_id)

    async def _record_outbound_echo_marker(
        self,
        *,
        crm_message_id: str | None = None,
        provider_message_id: str | None = None,
    ) -> None:
        redis_client = getattr(self, "redis", None)
        if redis_client is None:
            return
        try:
            if crm_message_id:
                await redis_client.set(
                    f"{WAZZUP_OUTBOUND_CRM_KEY_PREFIX}{crm_message_id}",
                    "1",
                    ex=WAZZUP_OUTBOUND_ECHO_TTL_SECONDS,
                )
            if provider_message_id and provider_message_id != "unknown":
                await redis_client.set(
                    f"{WAZZUP_OUTBOUND_MSG_KEY_PREFIX}{provider_message_id}",
                    "1",
                    ex=WAZZUP_OUTBOUND_ECHO_TTL_SECONDS,
                )
        except Exception:
            logger.debug("Wazzup outbound echo marker write failed", exc_info=True)

    async def send_text(
        self,
        chat_id: str,
        text: str,
        crm_message_id: str | None = None,
    ) -> str:
        """Send a text message. Returns message ID."""
        outbound_chat_id = self._outbound_chat_id(chat_id)
        payload: dict[str, Any] = {
            "chatId": outbound_chat_id,
            "chatType": "whatsapp",
            "text": text,
        }
        if self.channel_id:
            payload["channelId"] = self.channel_id
        if crm_message_id:
            payload["crmMessageId"] = crm_message_id

        await self._record_outbound_echo_marker(crm_message_id=crm_message_id)
        response = await self._request("POST", "/message", json=payload)
        msg_id = self._extract_message_id(response.json())
        await self._record_outbound_echo_marker(provider_message_id=msg_id)
        return msg_id

    async def send_typing(self, chat_id: str) -> bool:
        """Best-effort typing indicator.

        Public Wazzup API docs used by this project do not expose a supported
        typing endpoint, so this intentionally remains a no-op instead of
        guessing an undocumented request shape.
        """
        outbound_chat_id = self._outbound_chat_id(chat_id)
        logger.info(
            "Wazzup typing indicator is not supported; no-op for chat_id=%s",
            outbound_chat_id,
        )
        return False

    async def send_media_detailed(
        self,
        chat_id: str,
        url: str | None = None,
        caption: str | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        crm_message_id: str | None = None,
        caption_crm_message_id: str | None = None,
    ) -> WazzupMediaSendResult:
        """Send media and return both media and optional caption message IDs.

        Wazzup v3 constraints:
        - Files must be sent via ``contentUri`` (publicly accessible URL).
        - ``text`` and ``contentUri`` **cannot** coexist in the same request.

        When ``content`` (raw bytes) is provided, the file is first uploaded
        to a temporary hosting service to obtain a public URL.

        If both a file and a caption are provided, two messages are sent:
        first the file, then the caption text.
        """
        await require_wazzup_send(
            self,
            chat_id=self._outbound_chat_id(chat_id),
            channel_id=self.channel_id,
        )
        # Resolve the public URL for the file
        content_uri: str | None = url
        if content and not content_uri:
            content_uri = await self._upload_to_tmpfiles(content, content_type)

        if not content_uri:
            raise ValueError("send_media requires either url or content")

        outbound_chat_id = self._outbound_chat_id(chat_id)

        # --- Send the file (contentUri only, no text) ---
        payload: dict[str, Any] = {
            "chatId": outbound_chat_id,
            "chatType": "whatsapp",
            "contentUri": content_uri,
        }
        if self.channel_id:
            payload["channelId"] = self.channel_id
        if crm_message_id:
            payload["crmMessageId"] = crm_message_id

        await self._record_outbound_echo_marker(crm_message_id=crm_message_id)
        response = await self._request("POST", "/message", json=payload)
        msg_id = self._extract_message_id(response.json())
        await self._record_outbound_echo_marker(provider_message_id=msg_id)

        # --- Send caption as a separate text message (if provided) ---
        caption_msg_id: str | None = None
        if caption:
            try:
                caption_msg_id = await self.send_text(
                    outbound_chat_id,
                    caption,
                    crm_message_id=caption_crm_message_id,
                )
            except Exception:
                logger.warning(
                    "File sent (msg_id=%s) but caption failed", msg_id, exc_info=True
                )

        return WazzupMediaSendResult(
            message_id=msg_id,
            caption_message_id=caption_msg_id,
            content_uri=content_uri,
            outbound_chat_id=outbound_chat_id,
        )

    async def send_media(
        self,
        chat_id: str,
        url: str | None = None,
        caption: str | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        crm_message_id: str | None = None,
        caption_crm_message_id: str | None = None,
    ) -> str:
        """Send media (image/document/audio). Returns media message ID."""
        result = await self.send_media_detailed(
            chat_id=chat_id,
            url=url,
            caption=caption,
            content=content,
            content_type=content_type,
            crm_message_id=crm_message_id,
            caption_crm_message_id=caption_crm_message_id,
        )
        msg_id = result.message_id
        return msg_id

    async def send_template(
        self,
        chat_id: str,
        template_name: str,
        params: dict[str, str] | None = None,
        crm_message_id: str | None = None,
    ) -> str:
        """Send a pre-approved template message (for >24h follow-ups). Returns message ID."""
        outbound_chat_id = self._outbound_chat_id(chat_id)
        payload: dict[str, Any] = {
            "chatId": outbound_chat_id,
            "chatType": "whatsapp",
        }
        if template_name.strip().startswith("@template:"):
            payload["text"] = template_name
        else:
            payload["templateId"] = template_name
            if params:
                payload["templateValues"] = list(params.values())
        if self.channel_id:
            payload["channelId"] = self.channel_id
        if crm_message_id:
            payload["crmMessageId"] = crm_message_id

        await self._record_outbound_echo_marker(crm_message_id=crm_message_id)
        response = await self._request("POST", "/message", json=payload)
        msg_id = self._extract_message_id(response.json())
        await self._record_outbound_echo_marker(provider_message_id=msg_id)
        return msg_id

    async def _get_channel(self, channel_id: str) -> dict[str, Any] | None:
        response = await self._request("GET", "/channels")
        payload = response.json()
        if isinstance(payload, list):
            for channel in payload:
                if isinstance(channel, dict) and channel.get("channelId") == channel_id:
                    return channel
        return None

    async def get_channel_state(self, channel_id: str) -> str | None:
        """Read the live channel state without consulting the phone cache."""
        channel = await self._get_channel(channel_id)
        state = channel.get("state") if channel is not None else None
        return state if isinstance(state, str) and state else None

    async def resolve_channel_phone(self, channel_id: str) -> str | None:
        """Resolve a Wazzup channelId into a normalized plainId phone."""
        cache_key = (
            str(getattr(self.client, "base_url", "")),
            str(getattr(self, "api_key", "")),
            channel_id,
        )
        cached_local = _get_cached_channel_phone(cache_key)
        if cached_local is not None:
            return cached_local

        redis_client = getattr(self, "redis", None)
        redis_key = f"{WAZZUP_CHANNEL_PHONE_KEY_PREFIX}{channel_id}"
        if redis_client is not None:
            try:
                cached_raw = await redis_client.get(redis_key)
                if isinstance(cached_raw, bytes):
                    cached_raw = cached_raw.decode("utf-8", errors="ignore")
                if isinstance(cached_raw, str):
                    normalized_cached = normalize_channel_phone(cached_raw)
                    if normalized_cached:
                        _store_cached_channel_phone(cache_key, normalized_cached)
                        return normalized_cached
            except Exception:
                logger.debug("Wazzup channel phone Redis read failed", exc_info=True)

        channel = await self._get_channel(channel_id)
        plain_id = channel.get("plainId") if channel is not None else None
        if not isinstance(plain_id, str):
            return None
        normalized = normalize_channel_phone(plain_id)
        if normalized:
            _store_cached_channel_phone(cache_key, normalized)
            if redis_client is not None:
                try:
                    await redis_client.set(
                        redis_key,
                        normalized,
                        ex=WAZZUP_CHANNEL_PHONE_CACHE_TTL_SECONDS,
                    )
                except Exception:
                    logger.debug(
                        "Wazzup channel phone Redis write failed",
                        exc_info=True,
                    )
        return normalized

    async def __aenter__(self) -> WazzupProvider:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self.client.aclose()
