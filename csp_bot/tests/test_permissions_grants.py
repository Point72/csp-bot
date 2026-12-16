"""Permissions translated into grants decide what the permissions themselves decide."""

import itertools

import pytest

from csp_bot.grants import Grant, GrantStore
from csp_bot.permissions import CommandPermissions, Permissions

POOLS = [[], ["alice"], ["slack:U2"], ["slack:*"]]
COMMANDS = {"ask": False, "ops": True}
CALLERS = [("U1", "alice"), ("U2", None), ("U3", None)]


def _by_id(grants: list[Grant]) -> dict[str, Grant]:
    return {grant.id: grant for grant in grants}


def test_translation_table():
    permissions = Permissions(
        admins=["alice"],
        denied=["slack:U3"],
        commands={"ask": CommandPermissions(admins=["slack:U2"], allowed=["slack:U4"], denied=["slack:U5"])},
    )
    grants = _by_id(permissions.to_grants({"ask": False, "echo": False, "ops": True}, {"slack": False, "discord": True}))
    assert grants["permissions:bot:admins"].actions == ["bot.admin"]
    assert grants["permissions:bot:admins"].subjects == ["identity:alice"]
    assert (grants["permissions:bot:denied"].effect, grants["permissions:bot:denied"].actions) == ("deny", ["bot.use", "command.*.run"])
    assert grants["permissions:bot:open"].rooms == ["slack:*"]
    assert grants["permissions:bot:open"].subjects == ["*"]
    assert grants["permissions:bot:access:discord"].subjects == ["access:discord"]
    assert grants["permissions:bot:access:discord"].rooms == ["discord:*"]
    assert grants["permissions:ask:admins"].actions == ["command.ask.admin"]
    assert grants["permissions:ask:allowed"].subjects == ["slack:U4"]
    assert grants["permissions:ask:denied"].actions == ["command.ask.run"]
    assert grants["permissions:echo:allowed"].subjects == ["*"]
    assert not any(grant.startswith("permissions:ops:") for grant in grants)
    assert "permissions:bot:allowed" not in grants


def test_open_bot_without_access_channels_covers_every_room():
    grants = _by_id(Permissions().to_grants({}, {"slack": False}))
    assert grants["permissions:bot:open"].rooms == ["*"]


def test_allowed_bot_users():
    grants = _by_id(Permissions(allowed=["slack:U1"]).to_grants({}, {"slack": False}))
    assert grants["permissions:bot:allowed"].subjects == ["slack:U1"]
    assert "permissions:bot:open" not in grants


def _cases():
    for bot, ask in itertools.product(itertools.product(POOLS, repeat=3), itertools.product(POOLS, repeat=3)):
        yield Permissions(
            admins=bot[0], allowed=bot[1], denied=bot[2], commands={"ask": CommandPermissions(admins=ask[0], allowed=ask[1], denied=ask[2])}
        )


@pytest.mark.parametrize("access", [False, True])
def test_equivalence(access):
    for permissions in _cases():
        store = GrantStore([], {})
        store.set_derived(permissions.to_grants(COMMANDS, {"slack": access}))
        store.set_command_tiers({"ask": "read", "ops": "admin"})
        for (user_id, identity), member in itertools.product(CALLERS, [False, True]):
            if member and not access:
                continue
            principals = {f"slack:{user_id}", "slack:*"} | ({identity} if identity else set())
            subjects = store.subjects_for_account("slack", user_id, identity, member)
            context = (permissions, user_id, member)
            assert permissions.may_use_bot(principals, member if access else None) == store.allows(subjects, "bot.use", "slack", "C1"), context
            assert permissions.is_admin(principals) == store.allows(subjects, "bot.admin", "slack", "C1"), context
            for command, admin_only in COMMANDS.items():
                expected = permissions.may_run(principals, command, admin_only)
                assert expected == store.allows(subjects, f"command.{command}.run", "slack", "C1"), (context, command)
                assert permissions.is_admin(principals, command) == store.allows(subjects, f"command.{command}.admin", "slack", "C1"), (
                    context,
                    command,
                )
