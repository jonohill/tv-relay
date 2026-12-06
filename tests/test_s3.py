import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from tv_relay.config import Settings
from tv_relay.s3 import S3Uploader, UploadError, sign

EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
S3_SETTINGS = {
    "s3_endpoint": "https://storage.test/",
    "s3_access_key_id": "key",
    "s3_secret_access_key": "secret",
    "s3_bucket": "bucket",
    "s3_public_url": "https://cdn.test/",
}


def test_sign_aws_suite_get_vanilla():
    headers = sign(
        "GET",
        "https://example.amazonaws.com/",
        {},
        access_key="AKIDEXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="service",
        payload_hash=EMPTY_SHA256,
        now=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
    )
    assert headers["X-Amz-Date"] == "20150830T123600Z"
    assert headers["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/"
        "aws4_request, SignedHeaders=host;x-amz-date, Signature="
        "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
    )


def test_sign_s3_get_object_example():
    headers = sign(
        "GET",
        "https://examplebucket.s3.amazonaws.com/test.txt",
        {"Range": "bytes=0-9", "x-amz-content-sha256": EMPTY_SHA256},
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="s3",
        payload_hash=EMPTY_SHA256,
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["Authorization"].endswith(
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, Signature="
        "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_partial_s3_settings_rejected():
    assert Settings(**S3_SETTINGS).s3_enabled
    assert not Settings().s3_enabled
    partial = S3_SETTINGS | {"s3_bucket": None, "s3_public_url": None}
    with pytest.raises(ValidationError, match="TV_RELAY_S3_BUCKET"):
        Settings(**partial)


def test_empty_s3_env_vars_count_as_unset(monkeypatch):
    for name in S3_SETTINGS:
        monkeypatch.setenv(f"TV_RELAY_{name.upper()}", "")
    assert not Settings().s3_enabled


def test_s3_public_url_needs_scheme():
    with pytest.raises(ValidationError, match="s3_public_url"):
        Settings(**S3_SETTINGS | {"s3_public_url": "cdn.test"})


async def uploader_with(handler, **overrides):
    uploader = S3Uploader(Settings(**S3_SETTINGS | overrides))
    await uploader.start()
    await uploader.client.aclose()
    uploader.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return uploader


async def test_put_uploads_and_returns_public_url(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200)

    uploader = await uploader_with(handler, s3_region="eu-west-2")
    (tmp_path / "run1-0.ts").write_bytes(b"\x47" * 188)
    url = await uploader.put("ts/abc/run1-0.ts", tmp_path / "run1-0.ts")
    await uploader.stop()
    assert url == "https://cdn.test/ts/abc/run1-0.ts"
    request = requests[0]
    assert request.method == "PUT"
    assert str(request.url) == ("https://storage.test/bucket/ts/abc/run1-0.ts")
    assert request.content == b"\x47" * 188
    assert request.headers["content-type"] == "video/mp2t"
    assert request.headers["x-amz-content-sha256"] == "UNSIGNED-PAYLOAD"
    assert "Credential=key/" in request.headers["authorization"]
    assert "/eu-west-2/s3/aws4_request" in request.headers["authorization"]


@pytest.mark.parametrize("failure", ["status", "timeout"])
async def test_failed_put_opens_breaker(tmp_path, failure):
    async def handler(request):
        if failure == "timeout":
            await asyncio.sleep(1)
        return httpx.Response(503)

    uploader = await uploader_with(
        handler, s3_upload_timeout=0.05, s3_retry_interval=0.2
    )
    (tmp_path / "a.ts").touch()
    assert uploader.available
    with pytest.raises(UploadError):
        await uploader.put("a.ts", tmp_path / "a.ts")
    assert not uploader.available
    await asyncio.sleep(0.25)
    assert uploader.available
    await uploader.stop()
