"""Legacy schedules and cross-group bindings cannot restart after migration."""

import json
import time

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import video_relay
from astrbot.dashboard.responses import ApiError
from tests.test_wangshangliao_native_video import prepared as prepared
from tests.test_wangshangliao_video_delivery import flow as flow
from tests.test_wangshangliao_video_runtime import worker as worker

ACCOUNT, SOURCE, TARGET = "43506527", "1459282", "1459283"


async def configure(flow, operation, **kwargs):
    return await video_relay.control(
        flow.path,
        ACCOUNT,
        TARGET,
        "admin",
        "r",
        {"operation": operation, "version": 0, "revision": "r", **kwargs},
        lambda: None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,source",
    [(True, ""), (True, SOURCE), (False, SOURCE), (True, TARGET), (False, TARGET)],
)
@pytest.mark.parametrize("stale_preview", [False, True])
async def test_old_schedules_and_follow_bindings_rejected_without_writes(
    flow, enabled, source, stale_preview
):
    config = video_relay.RelayConfig(cms_url="https://news.example.com/api")
    draft = config.model_dump()
    if stale_preview:
        preview = await configure(flow, "preview", config=draft)
    draft.update(enabled=enabled, follow_group_id=source)
    if stale_preview:
        with video_relay.database(flow.path) as db:
            assert (
                db.execute(
                    "UPDATE relay_previews SET config=? WHERE account=? AND group_id=?",
                    (json.dumps(draft), ACCOUNT, TARGET),
                ).rowcount
                == 1
            )
    with pytest.raises(ApiError) as rejected:
        if stale_preview:
            await configure(flow, "commit", token=preview["token"])
        else:
            await configure(flow, "preview", config=draft)
    assert rejected.value.status_code == 409
    assert (
        "旧定时预览" if stale_preview else "仅支持本群点播"
    ) in rejected.value.message
    with video_relay.database(flow.path) as db:
        assert not db.execute(
            "SELECT 1 FROM relay_configs WHERE group_id=?", (TARGET,)
        ).fetchone()
        assert not db.execute("SELECT 1 FROM relay_schedules").fetchone()
        assert not db.execute("SELECT 1 FROM relay_follow_starts").fetchone()
    flow.fetch.assert_not_awaited()
    flow.send.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("explicit", [None, False, True])
def test_legacy_follow_config_migrates_only_to_local_requests(enabled, explicit):
    raw = {
        "enabled": enabled,
        "cms_url": "https://news.example.com/api",
        "follow_group_id": SOURCE,
    }
    if explicit is not None:
        raw["trigger_enabled"] = explicit
    saved = video_relay.saved_config(json.dumps(raw))
    assert not saved.enabled and not saved.follow_group_id
    assert saved.trigger_enabled is (enabled if explicit is None else explicit)
    assert video_relay.saved_config(saved.model_dump_json()) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["accepted", "unknown", "failed"])
@pytest.mark.parametrize("state", ["scheduled", "running", "blocked"])
async def test_restart_never_replays_source_publications_to_legacy_follower(
    worker, receipt, state
):
    service, flow, row = worker
    flow.adapter.config["enabled_groups"].append(TARGET)
    legacy = json.loads(row["config"])
    legacy["follow_group_id"] = SOURCE
    now = time.time()
    with video_relay.database(flow.path) as db:
        db.execute(
            "INSERT INTO relay_configs VALUES(?,?,?,?,?,?)",
            (ACCOUNT, TARGET, 1, json.dumps(legacy), now, "admin"),
        )
        db.execute(
            "INSERT INTO relay_schedules VALUES(?,?,?,?,?,?)",
            (ACCOUNT, TARGET, 1, now - 1, state, ""),
        )
        db.execute(
            "INSERT INTO relay_follow_starts VALUES(?,?,?,?)",
            (ACCOUNT, TARGET, SOURCE, now - 5),
        )
        db.execute(
            "INSERT INTO relay_publications VALUES(?,?,?,?,?,?,?,?,?)",
            (ACCOUNT, SOURCE, legacy["cms_url"], 1, "c" * 64, "job", receipt, now, now),
        )
    try:
        for _ in range(2):
            await service.tick()
            assert not service.tasks
            service.recovered.clear()
        with video_relay.database(flow.path) as db:
            assert dict(db.execute("SELECT group_id,state FROM relay_schedules")) == {
                SOURCE: "stopped",
                TARGET: "stopped" if state == "scheduled" else "blocked",
            }
            assert [
                tuple(r)
                for r in db.execute("SELECT group_id,state FROM relay_publications")
            ] == [(SOURCE, receipt)]
        flow.fetch.assert_not_awaited()
        flow.upload.assert_not_awaited()
        flow.send.assert_not_awaited()
    finally:
        await service.close()
