"""Authenticated group command scope and cancellation."""

from astrbot.core.platform.sources.wangshangliao.identity import ActorIdentity
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError


class CommandMenu:
    """Bind group operations without private routing or numbered menus."""

    def __init__(self, service):
        self.service = service

    def key(self, event):
        """Return an authenticated account, actor and current-group key.

        Args:
            event: Native group message with its verified transport identity.

        Returns:
            Isolation key, or None when a group identity cannot be established.
        """
        if event.is_private_chat() or not event.get_group_id():
            return None
        actor = getattr(event, "actor_identity", None)
        origin = getattr(event, "unified_msg_origin", "")
        if (
            not isinstance(actor, ActorIdentity)
            or not origin
            or actor.account != str(event.platform.account)
            or actor.claimed_uid != str(event.get_sender_id())
        ):
            return None
        try:
            principal = actor.principal
        except (ProtocolError, UnicodeError):
            return None
        return actor.account, principal, str(origin), str(event.get_group_id())

    def stamp(self, event):
        """Freeze current group authority revisions.

        Args:
            event: Authenticated native group message.

        Returns:
            Revision tuple invalidating stale or revoked confirmations.
        """
        adapter = event.platform
        group = event.get_group_id()
        tenant = self.service.tenants.get((str(adapter.account), group), {})
        return (
            event.get_sender_id(),
            getattr(event, "policy_epoch", None),
            adapter.config.get("_business_revision"),
            group,
            tenant.get("version"),
            tenant.get("epoch"),
            tenant.get("native_role"),
            (str(adapter.account), group) in self.service.suspended_groups,
            bool(self.service.membership_receiving.get((str(adapter.account), group))),
            self.service.settings["version"],
        )

    def dismiss(self, event):
        """Cancel unsubmitted group confirmations and member-list drafts.

        Args:
            event: Authenticated cancellation message.
        """
        for name in ("member_whitelist", "member_blacklist"):
            owner = getattr(self.service, name, None)
            if owner is not None:
                owner.cancel(event)

    def accepts(self, event, text):
        """Claim only explicit cancellation.

        Args:
            event: Authenticated group message.
            text: Actual message text, not a model-selected operation.

        Returns:
            Whether a bounded group confirmation owns the input.
        """
        return text in {"取消", "0"} and self.key(event) is not None

    async def handle(self, event, text):
        """Dismiss pending member selections for the authenticated actor.

        Args:
            event: Fresh authenticated group message.
            text: Actual user input.

        Returns:
            Whether a confirmation or cancellation consumed the message.
        """
        if not self.accepts(event, text):
            return False
        event.set_extra("_component_claimed", True)
        event.set_extra("wsl_plain_command", True)
        self.dismiss(event)
        if self.service.admit_command(event):
            await event.send(event.plain_result("已取消尚未提交的操作。"))
        return True
