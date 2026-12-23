"""Protocol-only manifest size classification and bounded fallback regressions."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import video_relay
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_delivery as delivery,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from tests.test_wangshangliao_native_guide_upload import Response, Session

MANIFEST = "b" * 32
EDGE = "https://edge.eos-dongguan-6.cmecloud.cn/object?signature=fixture"
RECORDS = [
    {
        "vod_id": value,
        "vod_name": "protocol fixture",
        "type_id": 38,
        "vod_play_from": "bkplayer",
        "vod_play_url": "media$" + str(value)[0] * 32,
    }
    for value in (11, 22)
]


def _playlist(total_bytes):
    return "\n".join(
        [
            "#EXTM3U",
            f'#EXT-X-MAP:URI="{EDGE}",BYTERANGE="12@0"',
            "#EXTINF:2.0,",
            f"#EXT-X-BYTERANGE:{total_bytes - 12}@12",
            EDGE,
            "#EXT-X-ENDLIST",
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_oversized_valid_manifest_never_requests_media(
    monkeypatch, tmp_path, fallback
):
    session = Session([Response(json.dumps({"code": 1, "list": RECORDS[:1]}).encode())])
    gateway = SimpleNamespace(prefer=True)
    oversized = (_playlist(216334547), MANIFEST)
    resolve = AsyncMock(
        side_effect=[("invalid playlist", MANIFEST), oversized]
        if fallback
        else [oversized, ProtocolError("video_manifest_invalid")]
    )
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(delivery, "_gateway", Mock(return_value=gateway))
    monkeypatch.setattr(delivery, "_tmzyz_playlist", resolve)
    rejected, validate = AsyncMock(), AsyncMock()
    guard = Mock()

    with pytest.raises(ProtocolError, match="^video_size_limit$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL, max_video_mb=96),
            set(),
            guard,
            database_path=tmp_path / "control.sqlite3",
            vod_id=11,
            reject_candidate=rejected,
            validate_candidate=validate,
        )

    assert resolve.await_args_list == [
        call(session, "1" * 32, gateway, guard),
        *([call(session, "1" * 32, None, guard)] if fallback else []),
    ]
    rejected.assert_awaited_once_with(11, "video_size_limit")
    validate.assert_not_awaited()
    assert len(session.calls) == 1
    assert session.calls[0][2]["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_gateway", [False, True])
@pytest.mark.parametrize("invalid_range", [False, True])
async def test_size_skip_and_malformed_fallback_keep_cursor_and_range_fences(
    monkeypatch, tmp_path, malformed_gateway, invalid_range
):
    data = b"\x00\x00\x00\x0cftyp" + b"fixture-data"
    first = Response(data[:12], status=206)
    first.headers = {"Content-Range": f"bytes 0-11/{len(data)}"}
    second = Response(data[12:], status=206)
    second.headers = {
        "Content-Range": f"bytes {0 if invalid_range else 12}-{len(data) - 1}/{len(data)}"
    }
    responses = [
        Response(
            json.dumps(
                {"code": 1, "page": 1, "pagecount": 42, "list": RECORDS}
            ).encode()
        ),
        Response(json.dumps({"code": 1, "list": RECORDS[:1]}).encode()),
    ]
    if not malformed_gateway:
        responses.append(
            Response(json.dumps({"code": 1, "list": RECORDS[1:]}).encode())
        )
    session = Session([*responses, first, second])
    gateway = SimpleNamespace(prefer=True)
    resolve = AsyncMock(
        side_effect=[
            (
                _playlist(len(data)).replace("cmecloud.cn", "example.com")
                if malformed_gateway
                else _playlist(216334547),
                MANIFEST,
            ),
            (_playlist(len(data)), MANIFEST),
        ]
    )
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(delivery, "_gateway", Mock(return_value=gateway))
    monkeypatch.setattr(delivery, "_tmzyz_playlist", resolve)
    rejected, validate, advance = AsyncMock(), AsyncMock(), AsyncMock()
    guard = Mock()

    async def fetch():
        return await delivery.fetch_cms_video(
            video_relay.RelayConfig(
                cms_url=video_relay.TMZYZ_CMS_URL, category_id=38, max_video_mb=96
            ),
            set(),
            guard,
            database_path=tmp_path / "control.sqlite3",
            reject_candidate=rejected,
            validate_candidate=validate,
            advance_cursor=advance,
        )

    if invalid_range:
        with pytest.raises(ProtocolError, match="^video_range_invalid$"):
            await fetch()
        validate.assert_not_awaited()
    else:
        item, media = await fetch()
        assert item.vod_id == (11 if malformed_gateway else 22)
        assert media == data
        validate.assert_awaited_once_with(data)

    assert resolve.await_args_list == [
        call(session, "1" * 32, gateway, guard),
        call(
            session,
            ("1" if malformed_gateway else "2") * 32,
            None if malformed_gateway else gateway,
            guard,
        ),
    ]
    if malformed_gateway:
        rejected.assert_not_awaited()
        advance.assert_awaited_once_with(1, 1)
    else:
        rejected.assert_awaited_once_with(11, "video_size_limit")
        assert advance.await_args_list == [call(1, 1), call(2, 0)]
    assert session.calls[-2][2]["headers"] == {"Range": "bytes=0-11"}
    assert session.calls[-1][2]["headers"] == {"Range": f"bytes=12-{len(data) - 1}"}
    assert all(kwargs["allow_redirects"] is False for _, _, kwargs in session.calls)
