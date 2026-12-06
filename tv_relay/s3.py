"""Segment uploads to S3-compatible storage."""

import asyncio
import hashlib
import hmac
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from .config import Settings

UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"


class UploadError(Exception):
    pass


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def sign(
    method: str,
    url: str,
    headers: dict[str, str],
    *,
    access_key: str,
    secret_key: str,
    region: str,
    service: str,
    payload_hash: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """Return `headers` plus `Host`, `X-Amz-Date` and a SigV4 `Authorization`.

    `url` must already be percent-encoded. Every header in `headers` is signed.
    """
    now = now or datetime.now(UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{amz_date[:8]}/{region}/{service}/aws4_request"
    parts = urlsplit(url)
    signed = {"host": parts.netloc, "x-amz-date": amz_date}
    signed |= {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    names = sorted(signed)
    query = sorted(
        (quote(k, safe="-_.~"), quote(v, safe="-_.~"))
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    )
    canonical = "\n".join(
        [
            method,
            parts.path or "/",
            "&".join(f"{k}={v}" for k, v in query),
            *(f"{name}:{signed[name]}" for name in names),
            "",
            ";".join(names),
            payload_hash,
        ]
    )
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ]
    )
    key = f"AWS4{secret_key}".encode()
    for part in (amz_date[:8], region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return headers | {
        "Host": parts.netloc,
        "X-Amz-Date": amz_date,
        "Authorization": authorization,
    }


class S3Uploader:
    """Uploads segments, and stops trying for a while after a failure."""

    def __init__(self, settings: Settings) -> None:
        assert settings.s3_enabled
        self._endpoint = str(settings.s3_endpoint).rstrip("/")
        self._region = settings.s3_region
        self._bucket = settings.s3_bucket
        self._public_url = str(settings.s3_public_url).rstrip("/")
        self._access_key = settings.s3_access_key_id
        self._secret_key = settings.s3_secret_access_key.get_secret_value()
        self._timeout = settings.s3_upload_timeout
        self._retry_interval = settings.s3_retry_interval
        self._failed_at: float | None = None
        self.client: httpx.AsyncClient

    async def start(self) -> None:
        # One upload per segment, so the connection must outlast the gaps.
        self.client = httpx.AsyncClient(
            timeout=None, limits=httpx.Limits(keepalive_expiry=60)
        )

    async def stop(self) -> None:
        await self.client.aclose()

    @property
    def available(self) -> bool:
        return (
            self._failed_at is None
            or time.monotonic() - self._failed_at >= self._retry_interval
        )

    async def put(self, key: str, path: Path) -> str:
        """Upload `path` as `key` and return its public URL. Raises `UploadError`."""
        data = await asyncio.to_thread(path.read_bytes)
        encoded = quote(key, safe="/~")
        url = f"{self._endpoint}/{self._bucket}/{encoded}"
        headers = sign(
            "PUT",
            url,
            {
                "Content-Type": "video/mp2t",
                "Cache-Control": "public, max-age=86400, immutable",
                "x-amz-content-sha256": UNSIGNED_PAYLOAD,
            },
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
            service="s3",
            payload_hash=UNSIGNED_PAYLOAD,
        )
        try:
            async with asyncio.timeout(self._timeout):
                response = await self.client.put(url, content=data, headers=headers)
            response.raise_for_status()
        except TimeoutError as e:
            self._failed_at = time.monotonic()
            raise UploadError(f"timed out after {self._timeout}s") from e
        except httpx.HTTPError as e:
            self._failed_at = time.monotonic()
            raise UploadError(str(e) or type(e).__name__) from e
        self._failed_at = None
        return f"{self._public_url}/{encoded}"
