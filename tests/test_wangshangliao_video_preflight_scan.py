"""Bounded manifest-only scanning must not starve a later eligible candidate."""

import asyncio
import json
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
DATA = b"\x00\x00\x00\x0cftyp" + b"fixture-data"


def _record(source_id):
    return {
        "vod_id": source_id,
        "vod_name": "protocol fixture",
        "type_id": 38,
        "vod_play_from": "bkplayer",
        "vod_play_url": f"media${source_id:032x}",
    }


def _document(ids, *, page=1, pagecount=1):
    return Response(
        json.dumps(
            {
                "code": 1,
                "page": page,
                "pagecount": pagecount,
                "list": [_record(source_id) for source_id in ids],
            }
        ).encode()
    )


def _playlist(size=20, durations=("2.0",)):
    lines = ["#EXTM3U", f'#EXT-X-MAP:URI="{EDGE}",BYTERANGE="12@0"']
    offset = 12
    length = (size - offset) // len(durations)
    for index, duration in enumerate(durations):
        part = size - offset if index == len(durations) - 1 else length
        lines.extend(
            [f"#EXTINF:{duration},", f"#EXT-X-BYTERANGE:{part}@{offset}", EDGE]
        )
        offset += part
    return "\n".join([*lines, "#EXT-X-ENDLIST"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["video_size_limit", "video_duration_limit"])
async def test_durable_scan_reaches_66th_candidate_without_downloads_for_skips(
    monkeypatch, reason
):
    skipped = set(range(5, 101, 5))
    responses = []
    for page in range(1, 6):
        ids = range((page - 1) * 20 + 1, page * 20 + 1)
        responses.append(_document(ids, page=page, pagecount=5))
        responses.extend(
            _document([source_id])
            for source_id in ids
            if source_id not in skipped and source_id <= 82
        )
    first = Response(DATA[:12], status=206)
    first.headers = {"Content-Range": "bytes 0-11/20"}
    second = Response(DATA[12:], status=206)
    second.headers = {"Content-Range": "bytes 12-19/20"}
    session = Session([*responses, first, second])

    async def resolve(http, resource, gateway, guard):
        if int(resource, 16) == 82:
            return _playlist(), MANIFEST
        if reason == "video_size_limit":
            return _playlist(216334547), MANIFEST
        return _playlist(
            durations=(f"{delivery.VIDEO_SOURCE_DURATION_LIMIT}.000001",)
        ), MANIFEST

    resolve = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(delivery, "_tmzyz_playlist", resolve)
    rejected, validate, advance = AsyncMock(), AsyncMock(), AsyncMock()
    item, data = await delivery.fetch_cms_video(
        video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL, max_video_mb=96),
        skipped,
        Mock(),
        reject_candidate=rejected,
        validate_candidate=validate,
        advance_cursor=advance,
    )

    assert item.vod_id == 82 and data == DATA
    assert resolve.await_count == 66
    assert rejected.await_count == 65
    assert {args.args[1] for args in rejected.await_args_list} == {reason}
    assert advance.await_args == call(5, 2)
    validate.assert_awaited_once_with(DATA)
    media_requests = [entry for entry in session.calls if entry[1] == EDGE]
    assert len(media_requests) == 2
    assert all(kwargs["allow_redirects"] is False for _, _, kwargs in session.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_metadata_scan_has_hard_cap_and_preserves_one_off_budget(
    monkeypatch, durable
):
    attempts = 100 if durable else 20
    session = Session(
        [
            _document(range(1, 101), pagecount=2),
            *[_document([source_id]) for source_id in range(1, attempts + 1)],
        ]
    )
    resolve = AsyncMock(return_value=(_playlist(216334547), MANIFEST))
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(delivery, "_tmzyz_playlist", resolve)
    rejected, advance = AsyncMock(), AsyncMock()

    with pytest.raises(ProtocolError, match="^video_size_limit$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            reject_candidate=rejected,
            advance_cursor=advance if durable else None,
        )

    assert resolve.await_count == rejected.await_count == attempts
    assert len(session.calls) == attempts + 1
    assert not any("headers" in kwargs for _, _, kwargs in session.calls)
    if durable:
        assert advance.await_args == call(2, 0)
    else:
        advance.assert_not_awaited()


@pytest.mark.asyncio
async def test_metadata_scan_keeps_five_page_limit(monkeypatch):
    responses = []
    for page in range(1, 6):
        responses.extend(
            [_document([page], page=page, pagecount=42), _document([page])]
        )
    session = Session(responses)
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery,
        "_tmzyz_playlist",
        AsyncMock(return_value=(_playlist(216334547), MANIFEST)),
    )
    advance = AsyncMock()

    with pytest.raises(ProtocolError, match="^video_size_limit$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            advance_cursor=advance,
        )

    assert len(session.calls) == 10
    assert advance.await_args == call(6, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("durations", [("86400.000001",), ("43200", "43200.000001")])
async def test_overlong_declared_duration_is_rejected_before_media(
    monkeypatch, durations
):
    session = Session([_document([11])])
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery,
        "_tmzyz_playlist",
        AsyncMock(return_value=(_playlist(durations=durations), MANIFEST)),
    )
    rejected, validate = AsyncMock(), AsyncMock()

    with pytest.raises(ProtocolError, match="^video_duration_limit$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            vod_id=11,
            reject_candidate=rejected,
            validate_candidate=validate,
        )

    rejected.assert_awaited_once_with(11, "video_duration_limit")
    validate.assert_not_awaited()
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", ["2.0", "1200.000000", "NaN"])
async def test_small_or_unknown_declared_duration_still_requires_local_validation(
    monkeypatch, duration
):
    first = Response(DATA[:12], status=206)
    first.headers = {"Content-Range": "bytes 0-11/20"}
    second = Response(DATA[12:], status=206)
    second.headers = {"Content-Range": "bytes 12-19/20"}
    session = Session([_document([11]), first, second])
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery,
        "_tmzyz_playlist",
        AsyncMock(return_value=(_playlist(durations=(duration,)), MANIFEST)),
    )
    validate = AsyncMock(side_effect=ProtocolError("video_duration_limit"))

    reason = (
        "video_manifest_structure_invalid"
        if duration == "NaN"
        else "video_duration_limit"
    )
    with pytest.raises(ProtocolError, match=f"^{reason}$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            vod_id=11,
            validate_candidate=validate,
        )

    if duration == "NaN":
        validate.assert_not_awaited()
        assert len(session.calls) == 1
        return
    validate.assert_awaited_once_with(DATA)
    assert len(session.calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_extended_metadata_scan_stops_on_revocation_or_cancellation(
    monkeypatch, cancelled
):
    session = Session(
        [
            _document(range(1, 101), pagecount=2),
            *[_document([source_id]) for source_id in range(1, 22)],
        ]
    )
    error = (
        asyncio.CancelledError()
        if cancelled
        else ProtocolError("video_configuration_changed")
    )
    resolve = AsyncMock(side_effect=[*([(_playlist(216334547), MANIFEST)] * 20), error])
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(delivery, "_tmzyz_playlist", resolve)
    rejected, advance = AsyncMock(), AsyncMock()

    with pytest.raises(type(error)):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            reject_candidate=rejected,
            advance_cursor=advance,
        )

    assert resolve.await_count == 21
    assert rejected.await_count == 20
    assert advance.await_args == call(1, 21)
    assert len(session.calls) == 22


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 403, 404, 429, 500, 503])
@pytest.mark.parametrize("part", ["first", "second", "tail"])
async def test_range_http_refusal_skips_without_weakening_byte_range_checks(
    monkeypatch, status, part
):
    total = 24 if part == "tail" else 20
    first = Response(DATA[:12], status=206)
    first.headers = {"Content-Range": f"bytes 0-11/{total}"}
    second = Response(DATA[12:], status=206)
    second.headers = {"Content-Range": f"bytes 12-19/{total}"}
    responses = [_document([11])]
    if part != "first":
        responses.append(first)
    if part == "tail":
        responses.append(second)
    read = Mock()
    refused = Response(b"untrusted error page", status=status, after_read=read)
    responses.append(refused)
    session = Session(responses)
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery, "_tmzyz_playlist", AsyncMock(return_value=(_playlist(), MANIFEST))
    )
    rejected, validate = AsyncMock(), AsyncMock()

    with pytest.raises(ProtocolError, match="^video_source_rejected$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            vod_id=11,
            reject_candidate=rejected,
            validate_candidate=validate,
        )
    rejected.assert_awaited_once_with(11, "video_source_rejected")
    validate.assert_not_awaited()
    read.assert_not_called()
    assert all(kwargs["allow_redirects"] is False for _, _, kwargs in session.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["oversize", "changed_total"])
async def test_range_object_size_is_bounded_early_and_consistent(monkeypatch, failure):
    first = Response(DATA[:12], status=206)
    first.headers = {
        "Content-Range": f"bytes 0-11/{200 * 1024 * 1024 if failure == 'oversize' else 20}"
    }
    second = Response(DATA[12:], status=206)
    second.headers = {"Content-Range": "bytes 12-19/24"}
    session = Session([_document([11]), first, second])
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery, "_tmzyz_playlist", AsyncMock(return_value=(_playlist(), MANIFEST))
    )
    validate = AsyncMock()
    with pytest.raises(
        ProtocolError,
        match="^video_size_limit$"
        if failure == "oversize"
        else "^video_range_invalid$",
    ):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            vod_id=11,
            validate_candidate=validate,
        )
    assert len(session.calls) == (2 if failure == "oversize" else 3)
    validate.assert_not_awaited()
