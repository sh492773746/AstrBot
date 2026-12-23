import pytest

from astrbot.builtin_stars.wangshangliao_moderation.video_relay import (
    hls_master_variant,
    hls_segments,
)


def test_duration_variants_keep_segment_order_and_reject_malformed_input():
    base = "https://media.example.org/index.m3u8"
    playlist = (
        "#EXTM3U\n#EXTINF: 6.123456789012 ,\na.ts\n#EXTINF:5\nb.ts\n#EXT-X-ENDLIST"
    )
    assert hls_segments(playlist, base_url=base) == [
        base.replace("index.m3u8", name) for name in ("a.ts", "b.ts")
    ]
    for malformed in ("-5", "5junk", "NaN", "5.1.1"):
        assert (
            hls_segments(playlist.replace("INF:5", "INF:" + malformed), base_url=base)
            is None
        )


def test_invalid_bandwidth_cannot_abort_variant_selection():
    playlist = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=²\na.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=400\nb.m3u8"
    assert (
        hls_master_variant(playlist, base_url="https://media.example.org/index.m3u8")
        == "https://media.example.org/b.m3u8"
    )


@pytest.mark.asyncio
async def test_encrypted_playlist_skipped_before_segment_download(monkeypatch):
    from unittest.mock import AsyncMock

    from astrbot.builtin_stars.wangshangliao_moderation import (
        video_relay_delivery as delivery,
    )

    fetch = AsyncMock(
        return_value=b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n#EXT-X-ENDLIST'
    )
    monkeypatch.setattr(delivery, "_fetch", fetch)
    with pytest.raises(delivery.ProtocolError, match="video_encrypted_playlist"):
        await delivery._hls_media(
            None, "https://media.example.org/index.m3u8", 4096, lambda: None
        )
    assert fetch.await_count == 1
    assert "video_encrypted_playlist" in delivery.CANDIDATE_SKIP_ERRORS
