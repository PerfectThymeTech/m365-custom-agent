import re
from datetime import UTC, datetime

import aiohttp
from app.core.settings import settings
from app.logs import setup_logging
from app.models.attachments import AttachmentContent
from app.models.core import AuthorizationTypes
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from opentelemetry.instrumentation.utils import suppress_instrumentation
from yarl import URL

logger = setup_logging(__name__)

TEMPAUTH_CUTOFF = datetime(2027, 3, 1, tzinfo=UTC)
SHAREPOINT_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sharepoint\.com",
    re.IGNORECASE | re.ASCII,
)


class FileDownloadError(Exception):
    """A download failure safe to display without the original URL or response."""


def _teams_url(value: str) -> URL:
    invalid = "Invalid Teams file link. Please attach the file again."
    if not value.isascii() or re.search(r"[\x00-\x20\x7f\\#]", value):
        raise FileDownloadError(invalid)
    try:
        # SharePoint signs the raw path and query, including apostrophes and escapes.
        url = URL(value, encoded=True)
        if (
            url.scheme != "https"
            or not SHAREPOINT_HOST.fullmatch(url.raw_host or "")
            or url.raw_authority not in (url.raw_host, f"{url.raw_host}:443")
            or not value.endswith(url.raw_path_qs)
        ):
            raise FileDownloadError(invalid)
    except ValueError:
        raise FileDownloadError(invalid) from None
    return url


async def _file_token(url: URL, tenant_id: str | None) -> str:
    # ManagedIdentityCredential ignores tenant_id. Never substitute a home-tenant
    # token for a file from another tenant, or let an empty client ID select system MI.
    if not tenant_id or not settings.TENANT_ID:
        raise FileDownloadError("Missing file tenant. Contact the bot administrator.")
    if tenant_id.casefold() != settings.TENANT_ID.casefold():
        raise FileDownloadError("Only files from the bot's own tenant are supported.")
    if (
        settings.AUTH_TYPE != AuthorizationTypes.USER_MANAGED_IDENTITY
        or not settings.CLIENT_ID
    ):
        raise FileDownloadError("The bot needs a user-assigned managed identity.")

    try:
        async with ManagedIdentityCredential(
            client_id=settings.CLIENT_ID
        ) as credential:
            token = await credential.get_token(f"https://{url.raw_host}/.default")
    except ValueError:
        raise FileDownloadError("Invalid bot identity configuration.") from None
    if not token.token:
        raise FileDownloadError("The bot received an empty file token.")
    return token.token


async def download_teams_file(
    content: AttachmentContent, channel_data: object
) -> bytes:
    url = _teams_url(content.download_url)
    tenant_id = content.tenant_id
    if tenant_id is None and isinstance(channel_data, dict):
        tenant = channel_data.get("tenant")
        if isinstance(tenant, dict) and isinstance(tenant.get("id"), str):
            tenant_id = tenant["id"]

    # The application's aiohttp instrumentation otherwise records the signed URL.
    has_tempauth = any(key.casefold() == "tempauth" for key in url.query)
    with suppress_instrumentation():
        try:
            token = await _file_token(url, tenant_id)
            headers = {"Authorization": f"Bearer {token}"}
        except (AzureError, TimeoutError, aiohttp.ClientError):
            if not has_tempauth or datetime.now(UTC) >= TEMPAUTH_CUTOFF:
                raise FileDownloadError(
                    "File authentication failed. Contact the bot administrator."
                ) from None
            logger.warning("Teams file token unavailable; using temporary access.")
            headers = {}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url, headers=headers, allow_redirects=False
                ) as response:
                    data = await _read_file(response)
        except (aiohttp.ClientError, TimeoutError):
            raise FileDownloadError("Download failed. Please try again.") from None

    logger.info(
        "Teams file downloaded.",
        extra={
            "code": "TEAMS_FILE_DOWNLOADED",
            "auth_mode": "bearer" if headers else "tempauth",
            "has_tempauth": has_tempauth,
        },
    )
    return data


async def download_webchat_file(content_url: str | None) -> bytes:
    if not content_url:
        raise FileDownloadError("Missing file link. Please attach the file again.")
    with suppress_instrumentation():
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(content_url) as response:
                    return await _read_file(response)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise FileDownloadError("Download failed. Please try again.") from None


async def _read_file(response: aiohttp.ClientResponse) -> bytes:
    if response.status in (401, 403):
        raise FileDownloadError("Access denied. Check file sharing and app consent.")
    if response.status in (404, 410):
        raise FileDownloadError("File unavailable or link expired. Attach it again.")
    if response.status != 200:
        raise FileDownloadError(f"Download failed (HTTP {response.status}). Try again.")
    data = await response.read()
    if not data:
        raise FileDownloadError("The downloaded file was empty.")
    return data
