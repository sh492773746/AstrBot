"""Failure-only video scope labels never widen acceptance or reach submission."""

from dataclasses import make_dataclass, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import native_video as video
from astrbot.core.platform.sources.wangshangliao import diagnostics, wire
from tests.test_wangshangliao_native_video import adapter as adapter
from tests.test_wangshangliao_native_video import asset as asset
from tests.test_wangshangliao_native_video import prepared as prepared

GROUP = "1459282"


@pytest.fixture
def scope(monkeypatch, adapter, asset):
    """Provide only synthetic transport, ledger and diagnostic doubles.

    Args:
        monkeypatch: Test-scoped diagnostic replacement.
        adapter: Existing native sender adapter fixture.
        asset: Existing valid native asset fixture.

    Returns:
        Mutable sender inputs and the original submission doubles.
    """
    ledger = SimpleNamespace(
        reserve=AsyncMock(return_value=(1, "unknown")), finish=AsyncMock()
    )
    adapter.ledger = ledger
    original_record = video.record
    emit = Mock()
    monkeypatch.setattr(video, "record", emit)
    return SimpleNamespace(
        adapter=adapter,
        asset=asset,
        group=GROUP,
        ledger=ledger,
        request=adapter.nim.request,
        emit=emit,
        original_record=original_record,
        authorize=Mock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,label",
    [
        ("type", "asset_type"),
        ("account", "asset_account"),
        ("asset_id", "asset_id"),
        ("identity", "identity_shape"),
        ("size_zero", "media_limits"),
        ("size_over", "media_limits"),
        ("width_small", "media_limits"),
        ("width_over", "media_limits"),
        ("height_small", "media_limits"),
        ("height_over", "media_limits"),
        ("duration_short", "media_limits"),
        ("duration_over", "media_limits"),
        ("team_missing", "team_missing"),
        ("team_changed", "team_changed"),
        ("nim", "transport_changed"),
        ("business", "transport_changed"),
        ("ledger", "transport_changed"),
        ("nim_account", "transport_changed"),
        ("stopped", "stopped"),
        ("offline", "offline"),
        ("policy", "policy_inactive"),
        ("disabled", "account_disabled"),
        ("group", "group_disabled"),
        ("proactive", "proactive_disabled"),
        ("target", "proactive_scope"),
    ],
)
async def test_original_scope_failures_emit_fixed_label_before_submission(
    scope, change, label
):
    if change == "type":
        scope.asset = object()
    elif change == "account":
        scope.asset = replace(scope.asset, account="31846829")
    elif change == "asset_id":
        scope.asset = replace(scope.asset, asset_id="invalid\nprivate-token")
    elif change == "identity":
        scope.group = "01459282"
    elif change.startswith(("size_", "width_", "height_", "duration_")):
        field = change.split("_")[0]
        value = {
            "size_zero": 0,
            "size_over": video.VIDEO_LIMIT + 1,
            "width_small": 1,
            "width_over": 2049,
            "height_small": 1,
            "height_over": 2049,
            "duration_short": 0,
            "duration_over": video.VIDEO_DURATION_LIMIT + 1,
        }[change]
        scope.asset = replace(scope.asset, **{field: value})
    elif change == "team_missing":
        scope.adapter.groups.clear()
    elif change == "team_changed":
        scope.authorize.side_effect = lambda: scope.adapter.groups.clear()
    elif change in {"nim", "business", "ledger", "nim_account"}:
        scope.authorize.side_effect = lambda: setattr(scope.adapter, change, object())
    elif change == "stopped":
        scope.adapter.stopping.set()
    elif change == "offline":
        scope.adapter.connection_state = "offline"
    elif change == "policy":
        scope.adapter.config["_business_active"] = False
    elif change == "disabled":
        scope.adapter.config["enable"] = False
    elif change == "group":
        scope.adapter.enabled_groups.clear()
    elif change == "proactive":
        scope.adapter.config["proactive_send"]["enabled"] = False
    elif change == "target":
        scope.adapter.config["proactive_send"]["targets"].clear()
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter,
            scope.group,
            scope.asset,
            "private-operation-key",
            authorize=scope.authorize,
        )
    scope.authorize.assert_called_once_with()
    scope.emit.assert_called_once_with(
        scope.adapter, "video_scope", "rejected", action=label
    )
    scope.ledger.reserve.assert_not_awaited()
    scope.ledger.finish.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_identical_fields_from_another_class_are_still_rejected(scope):
    other_class = make_dataclass(
        "VideoAsset", list(scope.asset.__dataclass_fields__), frozen=True
    )
    scope.asset = other_class(**scope.asset.__dict__)
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter, GROUP, scope.asset, "key", authorize=scope.authorize
        )
    scope.emit.assert_called_once_with(
        scope.adapter, "video_scope", "rejected", action="asset_type"
    )
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "early,label",
    [
        ("type", "asset_type"),
        ("account", "asset_account"),
        ("asset_id", "asset_id"),
        ("media", "media_limits"),
        ("team", "team_missing"),
        ("offline", "offline"),
        ("group", "group_disabled"),
    ],
)
async def test_label_is_first_failure_not_a_later_proactive_failure(
    scope, early, label
):
    scope.adapter.config["proactive_send"]["enabled"] = False
    scope.adapter.config["proactive_send"]["targets"].clear()
    if early == "type":
        scope.asset = object()
    elif early == "account":
        scope.asset = replace(scope.asset, account="31846829", size=0)
    elif early == "asset_id":
        scope.asset = replace(scope.asset, asset_id="", size=0)
    elif early == "media":
        scope.asset = replace(scope.asset, size=0)
    elif early == "team":
        scope.adapter.groups.clear()
    elif early == "offline":
        scope.adapter.connection_state = "offline"
    elif early == "group":
        scope.adapter.enabled_groups.clear()
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter, GROUP, scope.asset, "key", authorize=scope.authorize
        )
    assert scope.emit.call_args.kwargs == {"action": label}
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_scope_is_silent_and_does_not_reevaluate_for_diagnostics(
    scope, monkeypatch
):
    validate = Mock(wraps=video.is_native_asset_id)
    monkeypatch.setattr(video, "is_native_asset_id", validate)
    assert (
        await video.send_video(
            scope.adapter, GROUP, scope.asset, "key", authorize=scope.authorize
        )
        == "unknown"
    )
    assert validate.call_count == 2
    scope.emit.assert_not_called()
    scope.ledger.reserve.assert_awaited_once()
    scope.ledger.finish.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_authority_guard_still_precedes_scope_diagnostics_and_submission(scope):
    scope.asset = object()
    scope.authorize.side_effect = wire.ProtocolError("fixture_revoked")
    with pytest.raises(wire.ProtocolError, match="^fixture_revoked$"):
        await video.send_video(
            scope.adapter, GROUP, scope.asset, "key", authorize=scope.authorize
        )
    scope.emit.assert_not_called()
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["after_wait", "before_send"])
async def test_later_scope_checks_still_reject_before_reserving(
    scope, monkeypatch, point
):
    async def revoke(*_):
        scope.adapter.enabled_groups.clear()

    if point == "after_wait":
        monkeypatch.setattr(video.asyncio, "sleep", revoke)
    before_send = revoke if point == "before_send" else None
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter,
            GROUP,
            scope.asset,
            "key",
            authorize=scope.authorize,
            before_send=before_send,
        )
    scope.emit.assert_called_once_with(
        scope.adapter, "video_scope", "rejected", action="group_disabled"
    )
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnostic_failure_cannot_replace_original_rejection(scope):
    scope.asset = object()
    scope.emit.side_effect = RuntimeError("private-diagnostic-failure")
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter, GROUP, scope.asset, "key", authorize=scope.authorize
        )
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_diagnostic_contains_only_fixed_labels_and_no_payload(
    scope, monkeypatch
):
    entries = []
    monkeypatch.setattr(video, "record", scope.original_record)
    monkeypatch.setattr(
        diagnostics,
        "logger",
        SimpleNamespace(
            isEnabledFor=lambda _: True,
            log=lambda level, template, *args: entries.append(template % args),
        ),
    )
    scope.asset = replace(
        scope.asset,
        account="private-account\ncredential=not-for-logs",
        asset_id="private-asset-id",
        digest="private-digest",
    )
    with pytest.raises(wire.ProtocolError, match="^video_send_scope_changed$"):
        await video.send_video(
            scope.adapter,
            GROUP,
            scope.asset,
            "private-operation-key",
            authorize=scope.authorize,
        )
    assert len(entries) == 1
    text = entries[0]
    assert "stage=video_scope outcome=rejected" in text
    assert "action=asset_account" in text
    for raw in (
        "private-",
        "credential",
        scope.adapter.account,
        GROUP,
        scope.adapter.nim_account,
        scope.adapter.groups[GROUP],
        "\n",
    ):
        assert raw not in text
    scope.ledger.reserve.assert_not_awaited()
    scope.request.assert_not_awaited()
