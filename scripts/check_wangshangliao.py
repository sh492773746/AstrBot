"""Check native Wangshangliao readiness without connecting or exposing secrets."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from astrbot.core.platform.sources.wangshangliao.business import (
    Deployment,  # noqa: E402
)
from astrbot.core.platform.sources.wangshangliao.runtime_policy import (  # noqa: E402
    PolicyRuntime,
)
from astrbot.core.platform.sources.wangshangliao.storage import Vault  # noqa: E402
from astrbot.core.utils.astrbot_path import (  # noqa: E402
    get_astrbot_data_path,
    get_astrbot_plugin_data_path,
)


def _saved_group_count(bot: dict, integrated: bool) -> int | None:
    """Count saved group grants, not live connections or platform permissions.

    Args:
        bot: Transport configuration for one instance.
        integrated: Whether tenant grants override the base policy.

    Returns:
        Distinct configured groups, or None if their scope cannot be verified.
    """
    root = Path(get_astrbot_plugin_data_path())
    policy = root / "wangshangliao_moderation/settings.sqlite3"
    identity = (str(bot["id"]), str(bot.get("account_id") or ""))
    if not identity[1]:
        return None
    has_policy = policy.is_file()
    if has_policy:
        runtime = PolicyRuntime()
        runtime.restore_observation(bot, policy)
        if identity not in runtime.observation_groups:
            return None
        groups = set(runtime.observation_groups[identity])
    else:
        configured = bot.get("enabled_groups", [])
        if not isinstance(configured, list) or any(
            not isinstance(group, str) for group in configured
        ):
            return None
        groups = set(configured)
    if not integrated:
        return len(groups) if has_policy or "enabled_groups" in bot else None

    path = root / "wangshangliao_open/open-service.sqlite3"
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            # A known tenant overrides the base grant even after it is disabled.
            db.execute("BEGIN")
            retired = {r[0] for r in db.execute("SELECT group_id FROM retired_groups")}
            for group, granted in db.execute(
                "SELECT group_id, present AND active AND NOT paused "
                "AND admission IN ('legacy','verified') FROM tenants WHERE account=?",
                (identity[1],),
            ):
                if granted:
                    groups.add(group)
                else:
                    groups.discard(group)
            return len(groups - retired)
    except sqlite3.Error:
        return None


def main() -> int:
    """Print readiness counts and fixed diagnostic labels.

    Returns:
        Zero when the deployment is valid and at least one session is bound.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", help="Check one saved bot instance")
    args = parser.parse_args()
    result = {"deployment": "unchecked", "instances": [], "connection": "not_checked"}
    try:
        deployment = Deployment.load()
        result["deployment"] = "valid"
        result["messaging"] = (
            "configured"
            if deployment.message_key.get_secret_value()
            else "message_key_missing"
        )
    except ValueError as exc:
        result["deployment"] = (
            "deployment_missing"
            if str(exc) == "deployment_missing"
            else "deployment_invalid"
        )
    path = Path(get_astrbot_data_path()) / "cmd_config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        integrated = config.get("wangshangliao_open", {}).get("mode") == "integrated"
        for bot in config.get("platform", []):
            if bot.get("type") != "wangshangliao" or (
                args.instance and bot.get("id") != args.instance
            ):
                continue
            state = {
                "enabled": bool(bot.get("enable")),
                "enabled_group_count": _saved_group_count(bot, integrated),
                "session": "missing",
            }
            try:
                saved = Vault(bot["id"]).load()
                if saved:
                    state["session"] = (
                        "bound"
                        if bot.get("account_id")
                        and str(saved.get("business", {}).get("uid"))
                        == str(bot.get("account_id"))
                        else "identity_mismatch"
                    )
            except (ValueError, OSError):
                state["session"] = "invalid"
            result["instances"].append(state)
    except (ValueError, OSError, TypeError, KeyError):
        result["configuration"] = "invalid_or_missing"
    result["live_acceptance"] = "not_performed"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return (
        0
        if "configuration" not in result
        and result["deployment"] == "valid"
        and result.get("messaging") == "configured"
        and any(item["session"] == "bound" for item in result["instances"])
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
