"""The dashboard's tabs load in a browser for a signed-in admin."""

import asyncio
import re
import socket
import threading
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from chatom import Channel, Message, User
from chatom.base.capabilities import BackendCapabilities, Capability
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant
from csp_bot.persistence import InMemoryStateStore

pytest.importorskip("spaday")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@contextmanager
def _browser(bot: Bot, store: PrincipalStore | None = None, token: str = "tim-key"):
    """A page signed in as tim, an admin of every room, against the gateway served on a local port."""
    playwright = pytest.importorskip("playwright.sync_api")
    import uvicorn

    store = store or PrincipalStore(principals=[Principal(id="tim")], api_keys=[ApiKey(principal_id="tim", token="tim-key")])
    port = _port()
    gateway = CspBotGateway(
        modules=[bot, MountRestRoutes(force_mount_all=True), MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer()), BotDashboard()],
        channels=GatewayChannels(),
        settings=GatewaySettings(PORT=port, UI=True),
    )
    gateway.start(rest=True, ui=True, _in_test=True)
    # Test mode builds the app without serving it; serve it here so the page's websocket connects too
    server = uvicorn.Server(uvicorn.Config(gateway.web_app.get_fastapi(), host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.05)
        with playwright.sync_playwright() as runtime:
            try:
                browser = runtime.chromium.launch(headless=True)
            except playwright.Error as failure:
                if "Executable doesn't exist" in str(failure):
                    pytest.skip("Chromium is not installed")
                raise
            page = browser.new_page(base_url=f"http://127.0.0.1:{port}")
            try:
                page.goto(f"/api/v1/auth/login?token={token}")
                yield page, playwright.expect
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(5)
        gateway.stop()


def _admin_bot() -> Bot:
    return Bot(config=BotConfig(grants=[Grant(subjects=["tim"], verbs=["admin"], rooms=["*"])]))


def test_dashboard_tabs_load():
    with _browser(_admin_bot()) as (page, expect):
        page.goto("/")
        expect(page.get_by_text("No messages match these filters.")).to_be_visible(timeout=15000)
        expect(page.get_by_text("No UI panels are configured.")).to_have_count(0)
        # Every tab is mounted; each shows its own content without repeating the tab's name as a heading
        expect(page.get_by_text("Nothing waiting for approval.", exact=True)).to_have_count(1)
        expect(page.get_by_role("tab", name="By room", include_hidden=True)).to_have_count(1)
        expect(page.get_by_role("columnheader", name="Action", include_hidden=True)).to_have_count(1)
        expect(page.get_by_role("heading", name="Messages", include_hidden=True)).to_have_count(0)


def test_messages_load_more_filter_and_open_unrecorded():
    bot = _admin_bot()
    channel = Channel(id="C1")
    # Recorded before the catalog kept content: only the platform has the full text
    bot._record_sent_message("slack", Message(channel=channel), Message(id="old", channel=channel, content="short"))
    for number in range(105):
        bot._record_sent_message("slack", Message(channel=channel, content=f"message {number}"), Message(id=f"m{number}", channel=channel))
    backend = MagicMock()
    backend.fetch_messages = AsyncMock(return_value=[Message(id="old", content="the whole original message")])
    loop = asyncio.new_event_loop()
    bot._connected_backends["slack"] = (backend, loop)
    try:
        with _browser(bot) as (page, expect):
            page.goto("/")
            # Every tab is mounted, so pick the table with a Message column
            rows = page.locator("table").filter(has=page.get_by_role("columnheader", name="Message", exact=True)).locator("tbody tr")
            expect(rows).to_have_count(100, timeout=15000)
            page.get_by_role("button", name="Load more").click()
            expect(rows).to_have_count(106)
            expect(page.get_by_role("button", name="Load more")).to_be_hidden()

            page.get_by_label("Text").fill("message 10")
            expect(rows).to_have_count(6)
            page.get_by_label("Text").fill("short")
            expect(rows).to_have_count(1)
            rows.first.click()
            expect(page.locator(".cm-content")).to_have_text("the whole original message")
            # The editor gets CodeMirror's own styles, so a long message scrolls inside it
            expect(page.locator(".cm-scroller")).to_have_css("overflow-y", "auto")
            expect(page.get_by_text("this is the copy slack returned", exact=False)).to_be_visible()
            # The editor opens beside the table, not below it, and Close hides it again
            table, editor = rows.first.bounding_box(), page.locator(".cm-content").bounding_box()
            assert editor["x"] > table["x"] + table["width"] / 2 and editor["y"] < table["y"] + 200
            page.get_by_role("button", name="Close").click()
            expect(page.locator(".cm-content")).to_have_count(0)

            page.get_by_label("Text").fill("fresh")
            expect(page.get_by_text("No messages match these filters.")).to_be_visible()
            # An empty result shows no table headings under the notice
            expect(page.get_by_role("columnheader", name="Message", exact=True)).to_be_hidden()
            bot._record_sent_message("slack", Message(channel=channel, content="fresh news"), Message(id="fresh", channel=channel))
            expect(rows).to_have_count(1, timeout=10000)
    finally:
        loop.close()


def test_editor_says_why_the_backend_rejected_a_save():
    bot = _admin_bot()
    channel = Channel(id="S1")
    bot._record_sent_message("symphony", Message(channel=channel, content="original"), Message(id="m1", channel=channel))
    reason = 'Symphony rejected the message: Failed to parse MessageML: The element type "removed" must be terminated'
    backend = MagicMock()
    backend.capabilities = BackendCapabilities(capabilities=frozenset({Capability.DELETING, Capability.EDITING}))
    backend.edit_message = AsyncMock(side_effect=ValueError(reason))
    loop = asyncio.new_event_loop()
    bot._connected_backends["symphony"] = (backend, loop)
    try:
        with _browser(bot) as (page, expect):
            page.goto("/")
            rows = page.locator("table").filter(has=page.get_by_role("columnheader", name="Message", exact=True)).locator("tbody tr")
            expect(rows).to_have_count(1, timeout=15000)
            rows.first.click()
            expect(page.locator(".cm-content")).to_have_text("original")
            page.locator(".cm-content").click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.type("<removed>")
            page.get_by_role("button", name="Save").click()
            expect(page.get_by_text(reason)).to_be_visible()
            assert backend.edit_message.await_args.kwargs["content"] == "<removed>"
            # Opening the message again clears the old failure
            rows.first.click()
            expect(page.get_by_text(reason)).to_have_count(0)
    finally:
        loop.close()


def test_previews_render_inline_with_theme():
    bot = Bot(config=BotConfig(allow_send_messages=True, grants=[Grant(subjects=["tim"], verbs=["admin"], rooms=["*"])]))
    with _browser(bot) as (page, expect):
        staged = page.request.post(
            "/api/v1/stage/messages_out?token=tim-key",
            data={"content": "*ship* it <@U1>\n> quoted", "channel": {"id": "C1"}, "backend": "slack"},
        )
        assert staged.ok, staged.text()
        page.emulate_media(color_scheme="dark")
        page.goto("/")
        preview = page.locator(".chatom-preview").filter(has=page.locator("strong", has_text="ship"))
        expect(preview).to_have_count(1, timeout=15000)
        expect(preview.locator(".chatom-mention")).to_have_text("@U1")
        expect(page.locator("iframe")).to_have_count(0)
        # Long messages scroll inside their approval card
        expect(preview).to_have_css("max-height", "320px")
        color, body_color, background = preview.evaluate(
            "el => [getComputedStyle(el).color, getComputedStyle(document.body).color, getComputedStyle(el).backgroundColor]"
        )
        assert color == body_color
        assert background != "rgb(255, 255, 255)"
        # Quotes use the dashboard font, not the browser's serif default
        quote_font, font = preview.evaluate("el => [getComputedStyle(el.querySelector('blockquote')).fontFamily, getComputedStyle(el).fontFamily]")
        assert quote_font == font


def test_session_end_shows_header_notice():
    store = PrincipalStore(principals=[Principal(id="tim")])
    key, token = store.create_key("tim", "dashboard")
    with _browser(_admin_bot(), store, token) as (page, expect):
        page.goto("/")
        expect(page.get_by_label("Text")).to_be_visible(timeout=15000)
        notice = page.get_by_text("Your session has ended.")
        expect(notice).to_be_hidden()
        store.revoke_key(key.key_id)
        # Any dashboard request now comes back refused, such as the one a filter change makes
        page.get_by_label("Text").fill("anything")
        expect(notice).to_be_visible(timeout=10000)
        # One notice, in the header above the tabs, not inside a page
        expect(notice).to_have_count(1)
        assert notice.bounding_box()["y"] < 70
        assert "/login?next=" in page.get_by_role("link", name="Sign in again").get_attribute("href")


def test_access_shows_grants_by_principal_and_by_room():
    bot = Bot(
        config=BotConfig(
            grants=[
                Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
                Grant(subjects=["group:ops"], verbs=["post", "stage"], rooms=["slack:ops"]),
            ]
        )
    )
    store = PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="deploy", kind="service", groups=["ops"]), Principal(id="idle", kind="service")],
        api_keys=[ApiKey(principal_id="tim", token="tim-key")],
    )
    with _browser(bot, store) as (page, expect):
        page.goto("/?tab=bot_access")
        expect(page.get_by_role("tab", name="By person or service")).to_have_attribute("active", "", timeout=15000)
        deploy = page.locator(".bot-principal").filter(has=page.get_by_text("deploy", exact=True))
        expect(deploy.get_by_role("cell", name="post, stage")).to_be_visible(timeout=15000)
        expect(deploy.get_by_role("cell", name="via group:ops")).to_be_visible()
        tim = page.locator(".bot-principal").filter(has=page.get_by_text("tim", exact=True))
        expect(tim.get_by_role("cell", name="directly")).to_be_visible()
        idle = page.locator(".bot-principal").filter(has=page.get_by_text("idle", exact=True))
        expect(idle.get_by_text("No grants")).to_be_visible()

        page.get_by_role("tab", name="By room").click()
        expect(deploy).to_be_hidden()
        ops = page.locator(".bot-room").filter(has=page.get_by_text("slack:ops", exact=True))
        expect(ops.get_by_role("cell", name="group:ops")).to_be_visible()
        expect(page.locator(".bot-room").first.get_by_text("Every room", exact=True)).to_be_visible()


def _assert_bottoms_line_up(button, field):
    """A button beside labeled fields sits level with the fields' boxes, not with their labels."""
    box, input_box = button.bounding_box(), field.bounding_box()
    assert abs((box["y"] + box["height"]) - (input_box["y"] + input_box["height"])) < 4, (box, input_box)


def _assert_tops_line_up(button, field):
    """A button beside a field is the field's height, so their tops line up as well as their bottoms."""
    box, input_box = button.bounding_box(), field.bounding_box()
    assert abs(box["y"] - input_box["y"]) < 2, (box, input_box)


class _FakeSlack:
    connected = True

    async def list_channels(self):
        return [Channel(id="C1", name="general"), Channel(id="D1", name="")]

    async def fetch_user(self, identifier=None, **kwargs):
        return User(id="U1", name="Alice") if kwargs.get("name") == "Alice" else None

    async def fetch_channel(self, identifier=None, *, id=None, name=None):
        return Channel(id="C1", name="general") if "C1" in (id, identifier) or name == "general" else None


def test_backends_tab_shows_bot_and_rooms_and_looks_up():
    bot = _admin_bot()
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        with _browser(bot) as (page, expect):
            bot._adapters["slack"] = object()
            bot._connected_backends["slack"] = (_FakeSlack(), loop)
            bot._bot_user_ids["slack"], bot._bot_names["slack"] = "U0BOT", "chatombot"
            bot._bot_handles["slack"] = "chatombot"
            bot._adapters["zulip"] = object()
            page.goto("/?tab=bot_backends")
            zulip = page.locator(".bot-backend").filter(has=page.get_by_text("zulip", exact=True))
            expect(zulip.get_by_text("not connected")).to_be_visible(timeout=15000)
            expect(zulip.get_by_role("button", name="Rooms")).to_have_count(0)
            card = page.locator(".bot-backend").filter(has=page.get_by_text("slack", exact=True))
            expect(card.get_by_text("U0BOT")).to_be_visible(timeout=15000)
            expect(card.get_by_text("(@chatombot)")).to_be_visible()
            card.get_by_role("button", name="Rooms").click()
            expect(card.get_by_role("cell", name="general")).to_be_visible()
            expect(card.get_by_role("cell", name="C1")).to_be_visible()
            page.get_by_label("Query").fill("Alice")
            expect(page.get_by_role("button", name="Look up")).to_be_disabled()
            _assert_bottoms_line_up(page.get_by_role("button", name="Look up"), page.get_by_label("Query"))
            page.get_by_role("combobox", name="Backend").click()
            # Only connected backends can be searched
            expect(page.get_by_role("option", name="zulip")).to_have_count(0)
            page.get_by_role("option", name="slack").click()
            page.get_by_role("button", name="Look up").click()
            expect(page.locator(".bot-lookup").get_by_role("cell", name="U1")).to_be_visible()
            page.get_by_label("Query").fill("Nobody")
            page.get_by_role("button", name="Look up").click()
            expect(page.locator(".bot-lookup").get_by_text("No user matches Nobody on slack")).to_be_visible()
            page.get_by_role("combobox", name="Kind").click()
            page.get_by_role("option", name="Room").click()
            page.get_by_label("Query").fill("C1")
            page.get_by_role("button", name="Look up").click()
            expect(page.locator(".bot-lookup").get_by_text("tim: admin")).to_be_visible()
    finally:
        loop.call_soon_threadsafe(loop.stop)


@contextmanager
def _with_fake_slack(bot: Bot, *others: str):
    """A fake slack backend, and the same fake under each name in `others`."""
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        for name in ("slack", *others):
            bot._adapters[name] = object()
            bot._connected_backends[name] = (_FakeSlack(), loop)
        yield
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_add_grant_with_pickers():
    bot = _admin_bot()
    store = PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="svc", kind="service")], api_keys=[ApiKey(principal_id="tim", token="tim-key")]
    )
    with _browser(bot, store) as (page, expect), _with_fake_slack(bot, "discord"):
        page.goto("/?tab=bot_access")
        page.get_by_role("button", name="New grant").first.click()
        dialog = page.locator("#bot-grant-dialog")
        add = dialog.get_by_role("button", name="Add grant")
        expect(add).to_be_disabled()
        dialog.get_by_role("combobox", name="Backend").click()
        page.get_by_role("option", name="Every backend").click()
        expect(dialog.get_by_text("Grant on every room of every backend")).to_be_visible()
        # A room alone is not a grant: it needs who and verbs too
        expect(add).to_be_disabled()
        dialog.get_by_role("combobox", name="Who").click()
        page.get_by_role("option", name="svc", exact=True).click()
        page.keyboard.press("Escape")
        expect(add).to_be_disabled()
        dialog.get_by_role("combobox", name="Verbs").click()
        page.get_by_role("option", name=re.compile(r"^post\b")).click()
        page.keyboard.press("Escape")
        expect(add).to_be_enabled()

        dialog.get_by_role("combobox", name="Backend").click()
        page.get_by_role("option", name="discord").click()
        expect(add).to_be_disabled()
        dialog.get_by_role("combobox", name="Room", exact=True).click()
        page.get_by_role("option", name="Every room", exact=True).click()
        expect(dialog.get_by_text("Grant on every discord room")).to_be_visible()
        # Another backend clears the room picked on the last one
        dialog.get_by_role("combobox", name="Backend").click()
        page.get_by_role("option", name="slack").click()
        expect(add).to_be_disabled()
        expect(dialog.get_by_text("Grant on every discord room")).to_be_hidden()
        expect(dialog.get_by_role("combobox", name="Room", exact=True)).not_to_contain_text("Every room")
        dialog.get_by_role("combobox", name="Room", exact=True).click()
        # A room without a name, such as a Slack DM, is shown by its id
        expect(page.get_by_role("option", name="D1", exact=True)).to_be_visible()
        page.get_by_role("option", name="general (C1)").click()
        expect(dialog.get_by_text("Grant on general (slack:C1)")).to_be_visible()
        add.click()
        expect(dialog).to_be_hidden()

        page.get_by_role("tab", name="By room").click()
        room = page.locator(".bot-room").filter(has=page.get_by_text("slack:C1", exact=True))
        expect(room.get_by_role("cell", name="svc")).to_be_visible(timeout=10000)
        expect(room.get_by_text("general")).to_be_visible()

        # A room's own New grant starts on that room
        room.get_by_role("button", name="New grant").click()
        expect(dialog.get_by_text("Grant on general (slack:C1)")).to_be_visible()
        expect(dialog.get_by_role("button", name="Add grant")).to_be_disabled()
        # A room typed by name is checked against the backend
        dialog.get_by_label("Room by name").fill("general")
        dialog.get_by_label("Room by name").press("Enter")
        expect(dialog.get_by_text("✓ general (C1)")).to_be_visible()
        dialog.get_by_label("Room by name").fill("nowhere")
        dialog.get_by_label("Room by name").press("Tab")
        expect(dialog.get_by_text("No room named nowhere on slack")).to_be_visible()
        # A name that matches nothing clears the room, so the grant is not wider than meant
        expect(dialog.get_by_text("Grant on general (slack:C1)")).to_be_hidden()
        # Picking from the list clears the typed name and its result
        dialog.get_by_role("combobox", name="Room", exact=True).click()
        page.get_by_role("option", name="general (C1)").click()
        expect(dialog.get_by_text("No room named nowhere on slack")).to_be_hidden()
        expect(dialog.get_by_label("Room by name")).to_have_value("")


def test_identities_view_adds_account():
    bot = _admin_bot()
    bot.set_state_store(InMemoryStateStore())
    with _browser(bot) as (page, expect), _with_fake_slack(bot):
        page.goto("/?tab=bot_access")
        page.get_by_role("tab", name="Chat identities").click()
        page.get_by_label("Identity", exact=True).fill("alice")
        page.get_by_role("combobox", name="Account backend").click()
        page.get_by_role("option", name="slack").click()
        page.get_by_label("User", exact=True).fill("Alice")
        _assert_bottoms_line_up(page.get_by_role("button", name="Find user"), page.get_by_label("User", exact=True))
        page.get_by_role("button", name="Find user").click()
        expect(page.get_by_text("✓ Alice (U1)")).to_be_visible()
        _assert_tops_line_up(page.get_by_role("button", name="Find user"), page.get_by_label("User", exact=True))
        page.get_by_role("button", name="Add account").click()
        alice = page.locator(".bot-identity").filter(has=page.get_by_text("alice", exact=True))
        expect(alice.get_by_role("cell", name="slack:U1")).to_be_visible(timeout=10000)
        # Grants are added from the other views
        expect(page.get_by_role("button", name="New grant").first).to_be_hidden()
        alice.get_by_role("button", name="Remove").click()
        expect(alice).to_have_count(0, timeout=10000)
