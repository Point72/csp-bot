import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from chatom import Channel, Message, User
from chatom.base.capabilities import BackendCapabilities, Capability

from csp_bot import Bot, BotCommand, BotConfig, Permissions
from csp_bot.bot_config import ManagementConfig
from csp_bot.commands.management import MessagesCommandModel
from csp_bot.message_actions import MessageChangeError, change_message, fetch_content

MESSAGEML = '<messageML>Deploy <b>done</b> <mention uid="123"/></messageML>'


@pytest.fixture
def bot():
    config = BotConfig(permissions=Permissions(admins=["symphony:admin"]), management=ManagementConfig(message_channels={"symphony": {"control"}}))
    instance = Bot(config=config)
    instance.load_commands([MessagesCommandModel()])
    return instance


@pytest.fixture
def backend(bot):
    backend = MagicMock()
    backend.capabilities = BackendCapabilities(capabilities=frozenset({Capability.DELETING, Capability.EDITING}))
    backend.delete_message = AsyncMock()
    backend.edit_message = AsyncMock(return_value=Message(id="edited"))
    loop = asyncio.new_event_loop()
    bot._connected_backends["symphony"] = (backend, loop)
    yield backend
    loop.close()


@pytest.fixture
def record(bot):
    room = Channel(id="room")
    bot._record_sent_message("symphony", Message(channel=room, content="original"), Message(id="native", channel=room, content="original"))
    return bot._sent_messages.records()[0]


def _audited(bot):
    bot.audit.flush()
    return [(entry.action, entry.principal, entry.room, entry.ref, entry.allowed) for entry in bot.audit.entries()]


def test_edit_sends_content_unchanged(bot, backend, record):
    updated = change_message(bot, record, "edit", "tim", MESSAGEML)
    backend.edit_message.assert_awaited_once_with(message="native", content=MESSAGEML, channel=Channel(id="room"))
    assert updated.content == MESSAGEML
    assert updated.native_id == "edited"
    assert bot._sent_messages.get(record.id, "symphony").content == MESSAGEML


def test_delete_marks_deleted(bot, backend, record):
    assert change_message(bot, record, "delete", "tim").deleted
    backend.delete_message.assert_awaited_once_with(message="native", channel=Channel(id="room"))
    assert bot._sent_messages.get(record.id, "symphony").deleted


@pytest.mark.parametrize("action", ["edit", "delete"])
def test_unsupported_capability_is_409(bot, backend, record, action):
    backend.capabilities = BackendCapabilities(capabilities=frozenset())
    with pytest.raises(MessageChangeError) as error:
        change_message(bot, record, action, "tim", "text")
    assert error.value.status == 409


def test_disconnected_backend_is_503_and_catalog_unchanged(bot, record):
    with pytest.raises(MessageChangeError) as error:
        change_message(bot, record, "edit", "tim", "text")
    assert error.value.status == 503
    assert bot._sent_messages.get(record.id, "symphony") == record


def test_backend_error_is_502_and_catalog_unchanged(bot, backend, record):
    backend.edit_message.side_effect = RuntimeError("boom")
    with pytest.raises(MessageChangeError) as error:
        change_message(bot, record, "edit", "tim", "text")
    assert error.value.status == 502
    assert bot._sent_messages.get(record.id, "symphony") == record


def test_change_is_audited(bot, backend, record):
    change_message(bot, record, "edit", "tim", "text")
    backend.capabilities = BackendCapabilities(capabilities=frozenset())
    with pytest.raises(MessageChangeError):
        change_message(bot, record, "delete", "svc")
    assert ("edit", "tim", "symphony:room", record.id, True) in _audited(bot)
    assert ("delete", "svc", "symphony:room", record.id, False) in _audited(bot)


def test_chat_edit_is_audited_with_chat_user(bot, backend, record):
    command = BotCommand.model_validate(
        {
            "command": "messages",
            "args": ("edit", record.id, "new", "text"),
            "backend": "symphony",
            "channel_id": "control",
            "channel_name": "control",
            "source": User(id="admin"),
            "targets": (),
            "message": Message(content="/messages", channel=Channel(id="control"), author=User(id="admin")),
        }
    )
    assert "Edited" in bot._execute_command(command)[0].content
    assert ("edit", "symphony:admin", "symphony:room", record.id, True) in _audited(bot)


def test_fetch_content_finds_message_by_native_id_near_post_time(bot, backend, record):
    backend.fetch_messages = AsyncMock(return_value=[Message(id="later", content="other"), Message(id="native", content="full text from platform")])
    assert fetch_content(bot, record) == "full text from platform"
    kwargs = backend.fetch_messages.await_args.kwargs
    assert kwargs["channel"] == "room"
    assert kwargs["after"] < record.posted_at < kwargs["before"]


def test_fetch_content_is_empty_when_message_is_not_found(bot, backend, record):
    backend.fetch_messages = AsyncMock(return_value=[Message(id="later", content="other")])
    assert fetch_content(bot, record) == ""


def test_fetch_content_is_empty_when_backend_fails(bot, backend, record):
    backend.fetch_messages = AsyncMock(side_effect=NotImplementedError)
    assert fetch_content(bot, record) == ""


def test_fetch_content_is_empty_when_backend_is_disconnected(bot, record):
    assert fetch_content(bot, record) == ""
