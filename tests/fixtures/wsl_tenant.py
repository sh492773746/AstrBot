"""Offline native group shared by the Wangshangliao rule tests."""


def tenant(store, account="99", group="5", managers=None):
    store.discover(account, {group: {"name": "offline", "team": "100" + group}})
    store.import_group(
        account,
        group,
        {"advertising": True, "flood": True, "keywords": []},
        managers or ["1"],
        "test",
    )
    row = store.tenant(account, group)
    store.native_role(account, group, row["epoch"], "GROUP_ROLE_ADMIN")
    return store.tenant(account, group)
