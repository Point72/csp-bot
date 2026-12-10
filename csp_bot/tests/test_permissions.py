import asyncio
import threading
from unittest.mock import AsyncMock, patch

import pytest
from chatom import Account, Channel, ChannelType, LinkedIdentity, Message, User
from hydra.utils import instantiate

from csp_bot import Bot, BotCommand, BotConfig, FsspecStateStore, InMemoryStateStore, Permissions
from csp_bot.commands import BaseCommand, BaseCommandModel, ReplyCommand
from csp_bot.commands.echo import EchoCommandModel
from csp_bot.commands.framework import Command, CommandContext, CommandModel
from csp_bot.commands.help import HelpCommandModel
from csp_bot.commands.management import LinkCommandModel, PermsCommandModel, WhoamiCommandModel


class JobsCommand(Command):
    """Anyone lists jobs; only admins of /jobs submit them."""

    name: str = "jobs"
    help: str = "List jobs, or submit one."
    usage: str = "/jobs list | /jobs submit <name>"

    def execute(self, ctx: CommandContext) -> str:
        if ctx.args[:1] == ["submit"]:
            if not ctx.is_admin:
                return "Only admins of /jobs can submit jobs."
            return f"Submitted {' '.join(ctx.args[1:])}."
        return "No jobs are running."


class QueueCommand(ReplyCommand):
    """The same split as JobsCommand, for BaseCommand subclasses."""

    def command(self) -> str:
        return "queue"

    def name(self) -> str:
        return "Queue"

    def help(self) -> str:
        return "List the queue, or submit to it."

    def execute(self, command: BotCommand) -> Message:
        content = "Submitted." if command.is_admin else "Only admins of /queue can submit."
        return Message(content=content, channel=command.channel, backend=command.backend)


class QueueCommandModel(BaseCommandModel):
    command: type[BaseCommand] = QueueCommand


def _identity(**fields) -> LinkedIdentity:
    return LinkedIdentity.model_validate(fields)


def _command(name, args=(), *, user="member", backend="slack", targets=(), direct=False):
    channel = Channel(id="room", channel_type=ChannelType.DIRECT if direct else ChannelType.UNKNOWN)
    return BotCommand.model_validate(
        {
            "command": name,
            "args": args,
            "backend": backend,
            "channel_id": "room",
            "channel_name": "room",
            "source": User(id=user, handle=user),
            "targets": tuple(User(id=target) for target in targets),
            "message": Message(content=f"/{name}", channel=channel, author=User(id=user)),
        }
    )


def _bot(permissions=None, store=None, **config):
    bot = Bot(config=BotConfig(permissions=permissions or Permissions(admins=["slack:boss"]), **config))
    if store is not None:
        bot.set_state_store(store)
    bot.load_commands(
        [
            HelpCommandModel(),
            EchoCommandModel(),
            PermsCommandModel(),
            LinkCommandModel(),
            WhoamiCommandModel(),
            CommandModel(command=JobsCommand),
            QueueCommandModel(),
        ]
    )
    return bot


def _content(bot, command):
    return bot._execute_command(command)[0].content


def _running_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return loop


class TestRules:
    rules = Permissions.model_validate(
        {
            "admins": ["boss"],
            "denied": ["slack:spammer", "boss", "irc:*"],
            "commands": {
                "jobs": {"admins": [{"backend": "slack", "id": "lead"}], "denied": ["slack:intern"]},
                "echo": {"allowed": [{"name": "fans", "refs": ["slack:fan", "discord:fan"]}]},
            },
        }
    )

    @pytest.mark.parametrize(
        "principals,command,admin_only,expected",
        [
            ({"boss"}, "anything", True, True),
            ({"slack:lead"}, "jobs", True, True),
            ({"slack:lead"}, "other", True, False),
            ({"slack:member"}, "jobs", False, True),
            ({"slack:intern"}, "jobs", False, False),
            ({"slack:spammer"}, "other", False, False),
            ({"irc:anyone", "irc:*"}, "other", False, False),
            ({"discord:fan"}, "echo", False, True),
            ({"fans"}, "echo", False, True),
            ({"slack:member"}, "echo", False, False),
        ],
    )
    def test_may_run(self, principals, command, admin_only, expected):
        assert self.rules.may_run(principals, command, admin_only) is expected

    @pytest.mark.parametrize(
        "principals,member,expected",
        [
            ({"slack:member"}, None, True),
            ({"slack:spammer"}, None, False),
            ({"boss"}, None, True),
            ({"slack:lead"}, False, True),
            ({"slack:member"}, False, False),
            ({"slack:member"}, True, True),
        ],
    )
    def test_may_use_bot(self, principals, member, expected):
        assert self.rules.may_use_bot(principals, member) is expected

    def test_allowed_users_restrict_every_backend_unless_a_backend_is_opened(self):
        rules = Permissions(allowed=["slack:fan"])
        assert rules.may_use_bot({"slack:fan", "slack:*"})
        assert not rules.may_use_bot({"discord:member", "discord:*"})
        assert Permissions(allowed=["slack:fan", "discord:*"]).may_use_bot({"discord:member", "discord:*"})

    def test_union_merges_every_scope(self):
        merged = Permissions(admins=["a"]).union(Permissions(admins=["b"], commands={"jobs": Permissions(denied=["irc:c"])}))
        assert merged.keys("admins") == {"a", "b"}
        assert merged.commands["jobs"].keys("denied") == {"irc:c"}

    def test_entries_round_trip(self):
        dumped = self.rules.model_dump(mode="json")
        assert dumped["commands"]["jobs"]["admins"] == ["slack:lead"]
        assert Permissions.model_validate(dumped).commands["echo"].keys("allowed") == {"fans", "slack:fan", "discord:fan"}


class TestIdentities:
    def _bot(self, **config):
        identities = {"tim": _identity(refs=["symphony:349", "discord:123", "irc:tkp"], email="tim@example.com")}
        return _bot(Permissions(admins=["tim"]), identities=identities, **config)

    @pytest.mark.parametrize("backend,user", [("symphony", "349"), ("discord", "123"), ("irc", "tkp")])
    def test_one_identity_is_admin_on_every_backend(self, backend, user):
        assert _content(self._bot(), _command("jobs", ("submit", "x"), user=user, backend=backend)) == "Submitted x."

    def test_other_accounts_are_not(self):
        assert _content(self._bot(), _command("jobs", ("submit", "x"), user="999", backend="discord")) == "Only admins of /jobs can submit jobs."

    def test_identity_names_must_match_their_key(self):
        with pytest.raises(ValueError, match="is named"):
            BotConfig(identities={"tim": LinkedIdentity(name="bob")})

    def test_an_account_cannot_belong_to_two_identities(self):
        with pytest.raises(ValueError, match="already belongs"):
            Bot(config=BotConfig(identities={"a": _identity(refs=["slack:1"]), "b": _identity(refs=["slack:1"])}))

    def test_email_matches_only_on_trusted_backends(self):
        author = User(id="U9", email="tim@example.com")
        assert "tim" in self._bot(trusted_email_backends={"slack"}).principals("slack", "U9", author)
        assert "tim" not in self._bot().principals("slack", "U9", author)

    def test_email_is_looked_up_once_and_cached(self):
        bot = self._bot(trusted_email_backends={"slack"})
        backend = AsyncMock()
        backend.fetch_user.return_value = User(id="U9", email="tim@example.com")
        with patch.object(Bot, "_ensure_backend_connected", return_value=(backend, _running_loop())):
            assert "tim" in bot.principals("slack", "U9")
            assert "tim" in bot.principals("slack", "U9")
        backend.fetch_user.assert_awaited_once_with(id="U9")

    def test_whoami_shows_the_identity(self):
        content = _content(self._bot(), _command("whoami", user="123", backend="discord"))
        assert "Role: admin" in content
        assert "Identity: tim (discord:123, irc:tkp, symphony:349)" in content


class TestBot:
    def test_denied_user_is_not_authorized(self):
        bot = _bot(Permissions(denied=["slack:spammer"]))
        assert not bot._is_authorized(Message(author=User(id="spammer")), "slack")
        assert bot._is_authorized(Message(author=User(id="member")), "slack")

    def test_command_denial_replies(self):
        bot = _bot(Permissions(commands={"echo": Permissions(denied=["slack:member"])}))
        assert _content(bot, _command("echo", ("hi",))) == "You are not allowed to use /echo."

    def test_help_hides_commands_the_user_cannot_run(self):
        bot = _bot(Permissions(commands={"echo": Permissions(denied=["slack:member"])}))
        assert "/echo" not in _content(bot, _command("help"))
        assert "/echo" in _content(bot, _command("help", user="other"))

    @pytest.mark.parametrize(
        "user,expected", [("member", "Only admins of /jobs can submit jobs."), ("lead", "Submitted nightly."), ("boss", "Submitted nightly.")]
    )
    def test_command_checks_its_admins(self, user, expected):
        bot = _bot(Permissions(admins=["slack:boss"], commands={"jobs": Permissions(admins=["slack:lead"])}))
        assert _content(bot, _command("jobs", ("submit", "nightly"), user=user)) == expected
        assert _content(bot, _command("jobs", ("list",), user=user)) == "No jobs are running."

    @pytest.mark.parametrize("user,expected", [("member", "Only admins of /queue can submit."), ("lead", "Submitted.")])
    def test_base_command_checks_its_admins(self, user, expected):
        bot = _bot(Permissions(commands={"queue": Permissions(admins=["slack:lead"])}))
        assert _content(bot, _command("queue", ("submit",), user=user)) == expected

    def test_whoami_names_administered_commands(self):
        bot = _bot(Permissions(commands={"jobs": Permissions(admins=["slack:lead"])}))
        assert "Role: admin of /jobs" in _content(bot, _command("whoami", user="lead"))


class TestPermsCommand:
    def test_changes_need_a_state_store(self):
        assert "state store" in _content(_bot(), _command("perms", ("admin", "add"), user="boss", targets=("lead",)))

    def test_change_without_users_shows_usage(self):
        assert _content(_bot(store=InMemoryStateStore()), _command("perms", ("admin", "add"), user="boss")).startswith("Usage: /perms")

    def test_bot_admin_grants_a_command_admin(self):
        bot = _bot(store=InMemoryStateStore())
        assert _content(bot, _command("perms", ("admin", "add", "jobs"), user="boss", targets=("lead",))) == "Added slack:lead to /jobs admins."
        assert _content(bot, _command("jobs", ("submit", "x"), user="lead")) == "Submitted x."

    @pytest.mark.parametrize("token,entry", [("spammer", "slack:spammer"), ("discord:42", "discord:42"), ("irc:*", "irc:*")])
    def test_typed_entries(self, token, entry):
        bot = _bot(store=InMemoryStateStore())
        assert _content(bot, _command("perms", ("deny", "add", token), user="boss")) == f"Added {entry} to bot denied users."

    def test_linked_accounts_are_added_as_their_identity(self):
        bot = _bot(store=InMemoryStateStore(), identities={"tim": _identity(refs=["slack:U1", "discord:2"])})
        assert _content(bot, _command("perms", ("admin", "add"), user="boss", targets=("U1",))) == "Added tim to bot admins."
        assert bot.permissions().is_admin(bot.principals("discord", "2"))

    def test_command_admin_manages_only_that_command(self):
        bot = _bot(Permissions(admins=["slack:boss"], commands={"jobs": Permissions(admins=["slack:lead"])}), InMemoryStateStore())
        assert _content(bot, _command("perms", ("deny", "add", "intern", "jobs"), user="lead")) == "Added slack:intern to /jobs denied users."
        assert "Only a bot admin or an admin of /echo" in _content(bot, _command("perms", ("deny", "add", "intern", "echo"), user="lead"))
        assert "Only a bot admin can" in _content(bot, _command("perms", ("deny", "add", "intern"), user="lead"))

    def test_users_without_admin_rights_cannot_use_perms(self):
        bot = _bot(store=InMemoryStateStore())
        assert _content(bot, _command("perms", user="member")) == "Admin access required."
        assert "/perms" not in _content(bot, _command("help", user="member"))

    def test_configured_entries_cannot_be_removed(self):
        bot = _bot(store=InMemoryStateStore())
        assert "through the bot's configuration" in _content(bot, _command("perms", ("admin", "remove", "boss"), user="boss"))
        assert bot.permissions().is_admin({"slack:boss"})

    def test_remove_undoes_an_add(self):
        bot = _bot(store=InMemoryStateStore())
        added = _content(bot, _command("perms", ("allow", "add", "echo"), user="boss", targets=("fan",)))
        assert added == "Added slack:fan to /echo allowed users.\nOnly allowed users can now use /echo."
        assert _content(bot, _command("echo", ("hi",))) == "You are not allowed to use /echo."
        assert (
            _content(bot, _command("perms", ("allow", "remove", "echo"), user="boss", targets=("fan",)))
            == "Removed slack:fan from /echo allowed users."
        )
        assert _content(bot, _command("echo", ("hi",))) == "hi"

    def test_list_marks_configured_entries(self):
        bot = _bot(store=InMemoryStateStore())
        _content(bot, _command("perms", ("admin", "add"), user="boss", targets=("deputy",)))
        listing = _content(bot, _command("perms", user="boss"))
        assert "admins: slack:boss (config), slack:deputy" in listing
        assert "allowed users: no restriction" in listing

    def test_command_admin_lists_only_their_commands(self):
        bot = _bot(Permissions(commands={"jobs": Permissions(admins=["slack:lead"])}), InMemoryStateStore())
        listing = _content(bot, _command("perms", user="lead"))
        assert "/jobs" in listing and "Bot" not in listing

    def test_changes_persist_in_the_state_store(self, tmp_path):
        url = f"file://{tmp_path}/state"
        _content(_bot(store=FsspecStateStore(url)), _command("perms", ("admin", "add", "jobs"), user="boss", targets=("lead",)))
        assert _bot(store=FsspecStateStore(url)).permissions().is_admin({"slack:lead"}, "jobs")


class TestAdminLinking:
    def test_admin_links_accounts_and_an_email(self):
        bot = _bot(store=InMemoryStateStore())
        reply = _content(bot, _command("perms", ("link", "ann", "discord:7", "ann@example.com"), user="boss", targets=("U5",)))
        assert reply == "Linked slack:U5 to ann.\nLinked discord:7 to ann.\nSet ann's email address to ann@example.com."
        assert bot.identities().identity_for("discord", "7").name == "ann"
        assert bot.identities().identity_for_email("ann@example.com").name == "ann"

    def test_only_bot_admins_link(self):
        assert _content(_bot(store=InMemoryStateStore()), _command("perms", ("link", "ann", "discord:7"), user="member")) == "Admin access required."
        bot = _bot(Permissions(admins=["slack:boss"], commands={"jobs": Permissions(admins=["slack:lead"])}), InMemoryStateStore())
        assert _content(bot, _command("perms", ("link", "ann", "discord:7"), user="lead")) == "Only a bot admin can link accounts."

    def test_an_account_already_linked_elsewhere_is_refused(self):
        bot = _bot(store=InMemoryStateStore(), identities={"tim": _identity(refs=["discord:7"])})
        assert _content(bot, _command("perms", ("link", "ann", "discord:7"), user="boss")) == "discord:7 is already linked to tim."

    def test_unlink_removes_only_chat_links(self):
        bot = _bot(store=InMemoryStateStore(), identities={"tim": _identity(refs=["discord:7"])})
        _content(bot, _command("perms", ("link", "tim", "slack:U5"), user="boss"))
        assert _content(bot, _command("perms", ("unlink", "tim", "slack:U5"), user="boss")) == "Unlinked slack:U5 from tim."
        assert _content(bot, _command("perms", ("unlink", "tim", "discord:7"), user="boss")) == "tim has no accounts linked through chat."
        assert bot.identities().identity_for("discord", "7").name == "tim"
        assert bot.identities().identity_for("slack", "U5") is None

    def test_unlink_with_an_email_reports_every_change(self):
        bot = _bot(store=InMemoryStateStore())
        _content(bot, _command("perms", ("link", "ann", "slack:U5"), user="boss"))
        reply = _content(bot, _command("perms", ("unlink", "ann", "slack:U5", "ann@example.com"), user="boss"))
        assert reply == "Unlinked slack:U5 from ann.\nann@example.com is not ann's email address through chat."

    def test_perms_link_is_audited(self):
        bot = _bot(store=InMemoryStateStore())
        _content(bot, _command("perms", ("link", "ann", "discord:7"), user="boss"))
        bot.audit.flush()
        entry = bot.audit.entries()[-1]
        assert (entry.action, entry.ref, entry.detail) == ("identity", "ann", "add discord:7")

    def test_identities_listing(self):
        bot = _bot(store=InMemoryStateStore(), identities={"tim": _identity(refs=["discord:7"])})
        _content(bot, _command("perms", ("link", "tim", "slack:U5"), user="boss"))
        assert "tim: discord:7 (config), slack:U5" in _content(bot, _command("perms", ("identities",), user="boss"))

    def test_links_persist(self, tmp_path):
        url = f"file://{tmp_path}/state"
        _content(_bot(store=FsspecStateStore(url)), _command("perms", ("link", "ann", "discord:7"), user="boss"))
        assert _bot(store=FsspecStateStore(url)).identities().identity_for("discord", "7").name == "ann"


class TestSelfServiceLinking:
    def _code(self, bot, **kwargs):
        reply = _content(bot, _command("link", direct=True, **kwargs))
        return reply.split("/link ")[1].split()[0]

    def test_code_links_two_accounts(self):
        bot = _bot(store=InMemoryStateStore())
        code = self._code(bot, user="U5")
        assert _content(bot, _command("link", (code,), user="77", backend="discord")) == "Linked slack:U5 and discord:77 as 77."
        assert bot.identities().identity_for("slack", "U5").name == "77"

    def test_code_is_issued_only_in_a_direct_message(self):
        assert "direct message" in _content(_bot(store=InMemoryStateStore()), _command("link", user="U5"))

    def test_code_works_once(self):
        bot = _bot(store=InMemoryStateStore())
        code = self._code(bot, user="U5")
        _content(bot, _command("link", (code,), user="77", backend="discord"))
        assert "unknown or has expired" in _content(bot, _command("link", (code,), user="88", backend="discord"))

    def test_joining_an_existing_identity_gains_its_permissions(self):
        bot = _bot(Permissions(admins=["tim"]), InMemoryStateStore(), identities={"tim": _identity(refs=["slack:U5"])})
        code = self._code(bot, user="U5")
        assert _content(bot, _command("link", (code,), user="77", backend="discord")) == "Linked slack:U5 and discord:77 as tim."
        assert bot.permissions().is_admin(bot.principals("discord", "77"))

    def test_accounts_of_different_identities_are_not_merged(self):
        bot = _bot(store=InMemoryStateStore(), identities={"a": _identity(refs=["slack:U5"]), "b": _identity(refs=["discord:77"])})
        code = self._code(bot, user="U5")
        assert "different identities" in _content(bot, _command("link", (code,), user="77", backend="discord"))

    def test_the_same_account_cannot_redeem_its_own_code(self):
        bot = _bot(store=InMemoryStateStore())
        code = self._code(bot, user="U5")
        assert _content(bot, _command("link", (code,), user="U5")) == "Send the code from your other account."

    def test_remove_unlinks_this_account(self):
        bot = _bot(store=InMemoryStateStore())
        code = self._code(bot, user="U5")
        _content(bot, _command("link", (code,), user="77", backend="discord"))
        assert _content(bot, _command("link", ("remove",), user="77", backend="discord")) == "Unlinked discord:77 from 77."
        assert bot.identities().identity_for("discord", "77") is None

    def test_configured_links_cannot_be_removed(self):
        bot = _bot(store=InMemoryStateStore(), identities={"tim": _identity(refs=["slack:U5"])})
        assert "through the bot's configuration" in _content(bot, _command("link", ("remove",), user="U5"))


def test_configured_state_store_is_used_at_startup():
    store = InMemoryStateStore()
    _content(_bot(store=store), _command("perms", ("admin", "add"), user="boss", targets=("deputy",)))
    bot = Bot(config=BotConfig(state_store=store))
    assert bot._state_store is store
    assert bot.permissions().is_admin({"slack:deputy"})


def test_permissions_identities_and_store_compose_from_config(tmp_path):
    config = instantiate(
        {
            "_target_": "csp_bot.BotConfig",
            "identities": {"tim": {"_target_": "chatom.LinkedIdentity", "refs": ["symphony:349", "discord:123"]}},
            "permissions": {
                "admins": ["tim", {"_target_": "chatom.Account", "backend": "slack", "id": "U1"}],
                "commands": {"jobs": {"denied": ["slack:intern"]}},
            },
            "state_store": {"_target_": "csp_bot.FsspecStateStore", "url": f"file://{tmp_path}/state"},
        }
    )
    assert isinstance(config.permissions.admins[1], Account)
    assert config.identities["tim"].name == "tim"
    assert config.permissions.is_admin({"slack:U1"})
    assert not config.permissions.may_run({"slack:intern"}, "jobs")
    assert isinstance(config.state_store, FsspecStateStore)


def test_permission_entries_that_name_nothing_are_logged(caplog):
    permissions = Permissions(
        admins=["tim", "slack:boss"],
        commands={"permissions": Permissions(denied=["slack:x"]), "nosuch": Permissions(), "echo": Permissions(allowed=["fans"])},
    )
    with caplog.at_level("WARNING", logger="csp_bot.bot"):
        _bot(permissions, identities={"tim": _identity(refs=["slack:T"])})
    warnings = "\n".join(record.getMessage() for record in caplog.records)
    assert "Permissions for /permissions are ignored: it is an alias of /perms" in warnings
    assert "Permissions for /nosuch are ignored: no command by that name is loaded" in warnings
    assert "'fans' names no identity" in warnings
    assert "'tim'" not in warnings and "slack:boss" not in warnings and "/echo" not in warnings
