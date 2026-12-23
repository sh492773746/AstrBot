"""Authenticated capability introductions and outgoing privacy boundaries."""

from astrbot.builtin_stars.wangshangliao_moderation.command_capabilities import (
    COMMAND_SPECS,
    command_help,
)
from astrbot.core.platform.sources.wangshangliao.text import plain_text, redact_reply


def test_help_examples_preserve_public_commands_but_mask_recognizable_secrets():
    answer = (
        "群内发送“排名”“参加抽奖”“我的邀请”。\n"
        "公开联系人 @public_contact\n"
        "密码：synthetic-secret\n验证码：123456\n"
        "API Key=sk-synthetic123456789\n"
        "Bearer synthetic-token\n"
        "电话 13812345678 邮箱 sample@example.com\n"
        "确认设置 abcdef1234567890"
    )
    result = redact_reply(plain_text(answer))
    for secret in (
        "synthetic-secret",
        "123456\n",
        "sk-synthetic123456789",
        "synthetic-token",
        "13812345678",
        "sample@example.com",
    ):
        assert secret not in result
    for public in (
        "排名",
        "参加抽奖",
        "我的邀请",
        "@public_contact",
        "确认设置 abcdef1234567890",
    ):
        assert public in result
    assert redact_reply(result) == result


def test_group_help_preserves_lists_schedule_and_native_authority():
    text = command_help("group", {"group_manager"}, include_server=True)
    for fragment in (
        "无需搜索、选择或确认",
        "加入后立即按本群时长禁言",
        "后台添加只登记",
        "移出名单并解禁，分别反馈",
        "范围1—41760整分钟",
        "普通禁言24小时上限不变",
        "定时禁言 23:00 08:00",
        "本人本群授权及机器人原生群管理权限",
        "未知结果暂停核对，不自动重试",
        "不向普通群管理授予全局后台登录",
    ):
        assert fragment in text
    assert "选择群" not in text
    assert "确认客服" not in text


def test_active_declarations_exclude_all_private_commands_and_aliases():
    from astrbot.builtin_stars.wangshangliao_moderation import command_capabilities

    assert not hasattr(command_capabilities, "RETIRED_DM_COMMANDS")
    removed = {"菜单", "完整菜单", "群帮助", "我的权限", "客服设置", "/chat", "/exit"}
    assert not (removed & COMMAND_SPECS.keys())
    for spec in COMMAND_SPECS.values():
        assert "private" not in spec.locations
        assert not (removed & set(spec.aliases))
        assert not spec.retired
        assert spec.locations == (() if spec.role == "server" else ("group",))
    for command in (
        "黑名单",
        "白名单",
        "移除黑名单",
        "选择白名单",
        "确认白名单",
        "关键词回复",
        "定时广告",
        "我的邀请",
    ):
        assert command in COMMAND_SPECS
    assert "解除黑名单" in COMMAND_SPECS["移除黑名单"].aliases
    assert "定时发言" in COMMAND_SPECS["定时广告"].aliases
    assert "黑名单禁言时长" not in COMMAND_SPECS
