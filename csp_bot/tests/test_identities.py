"""Adding and removing the accounts of a csp-bot identity, from chat or the dashboard."""

import threading
import time

import pytest
from chatom import Account, LinkedIdentity

from csp_bot import Bot, BotConfig
from csp_bot.identities import add_account, identity_rows, remove_account, remove_email, remove_identity, set_email
from csp_bot.persistence import InMemoryStateStore


def _bot(**config) -> Bot:
    bot = Bot(config=BotConfig(**config))
    bot.set_state_store(InMemoryStateStore())
    return bot


def _last_audit(bot: Bot):
    bot.audit.flush()
    return bot.audit.entries()[-1]


def test_add_account_creates_identity_and_audits():
    bot = _bot()
    add_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    assert "slack:U1" in {str(ref) for ref in bot.identities().identity_named("alice").refs}
    entry = _last_audit(bot)
    assert (entry.principal, entry.action, entry.room, entry.ref, entry.detail) == ("tim", "identity", "*", "alice", "add slack:U1")


def test_removing_last_account_deletes_identity():
    bot = _bot()
    add_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    remove_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    assert bot.identities().identity_named("alice") is None
    assert _last_audit(bot).detail == "remove slack:U1"


def test_config_account_cannot_be_removed():
    bot = _bot(identities={"alice": LinkedIdentity(refs=["slack:U1"])})
    with pytest.raises(ValueError, match="no accounts linked through chat"):
        remove_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    add_account(bot, "alice", Account(backend="discord", id="7"), by="tim")
    with pytest.raises(ValueError, match="configuration"):
        remove_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    assert "slack:U1" in {str(ref) for ref in bot.identities().identity_named("alice").refs}


def test_account_owned_elsewhere_is_refused():
    bot = _bot(identities={"bob": LinkedIdentity(refs=["slack:U1"])})
    with pytest.raises(ValueError, match="already linked to bob"):
        add_account(bot, "alice", Account(backend="slack", id="U1"), by="tim")
    assert bot.identities().identity_named("alice") is None


def test_identity_rows_mark_config_accounts_and_principals():
    bot = _bot(identities={"alice": LinkedIdentity(refs=["slack:U1"])}, principal_links={"alice-p": "alice"})
    add_account(bot, "alice", Account(backend="discord", id="7"), by="tim")
    (row,) = identity_rows(bot)
    assert (row.name, row.principal) == ("alice", "alice-p")
    assert row.accounts == [("discord:7", False), ("slack:U1", True)]


def test_concurrent_edits_keep_every_account(monkeypatch):
    bot = _bot()
    save = bot.save_identities

    def slow_save(stored):
        time.sleep(0.05)
        save(stored)

    monkeypatch.setattr(type(bot), "save_identities", lambda self, stored: slow_save(stored))
    threads = [threading.Thread(target=add_account, args=(bot, "alice", Account(backend="slack", id=f"U{n}"), "tim")) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {str(ref) for ref in bot._stored_identities["alice"].refs} == {"slack:U0", "slack:U1", "slack:U2"}


def test_email_edits():
    bot = _bot()
    set_email(bot, "alice", "alice@example.com", by="tim")
    assert bot.identities().identity_for_email("alice@example.com").name == "alice"
    with pytest.raises(ValueError, match="already belongs to alice"):
        set_email(bot, "bob", "alice@example.com", by="tim")
    with pytest.raises(ValueError, match="is not bob's email address"):
        remove_email(bot, "bob", "alice@example.com", by="tim")
    remove_email(bot, "alice", "alice@example.com", by="tim")
    # An identity with no accounts and no email is gone
    assert "alice" not in bot._stored_identities
    assert _last_audit(bot).detail == "remove alice@example.com"


def test_remove_identity_keeps_configured_accounts():
    bot = _bot(identities={"tim": LinkedIdentity(refs=["discord:7"])})
    with pytest.raises(ValueError, match="tim has no accounts linked through chat"):
        remove_identity(bot, "tim", by="boss")
    add_account(bot, "tim", Account(backend="slack", id="U5"), by="boss")
    remove_identity(bot, "tim", by="boss")
    assert bot.identities().identity_for("slack", "U5") is None
    assert bot.identities().identity_for("discord", "7").name == "tim"
    assert _last_audit(bot).detail == "remove all"
