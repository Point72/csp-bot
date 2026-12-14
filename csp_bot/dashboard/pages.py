"""spaday trees for the dashboard's Messages, Approvals, Access, and Audit tabs.

The Approvals and Access trees bind to the per-viewer model the module publishes under `bot_approvals`
or `bot_access`. The Messages and Audit tables fetch their rows from the search routes, which filter
for the caller, and fetch again when a filter, the row limit, or the published `revision` changes.
Buttons call the `/api/v1/bot/...` and stage routes, which check the caller again, so a control that
is shown but not allowed is refused by the route.
"""

from typing import Any, get_args

from spaday import element
from spaday.actions import (
    CallEndpoint,
    If,
    Request,
    Sequence,
    SetField,
    SetProp,
    Toggle,
    all_,
    any_,
    arr,
    by_id,
    concat,
    cond,
    eq,
    event_prop,
    event_value,
    field,
    item,
    not_,
    obj,
    scope,
)
from spaday.components.shell import Column, Each, Row, Show
from spaday_codemirror import CodeMirror
from spaday_webawesome import WaBadge, WaButton, WaCallout, WaCopyButton, WaDialog, WaInput, WaOption, WaSelect, WaTab, WaTabGroup, WaTabPanel

from csp_bot.grants import BotVerb

__all__ = ("SEEDS", "access_page", "approvals_page", "audit_page", "backends_page", "messages_page")

# csp-gateway's page shows a "Request failed" toast for a failed call whose result lands here.
RESULT = "action_result"
KEY_RESULT = "bot_new_key"
KEY_DIALOG = "bot-key-dialog"
DELETE_DIALOG = "bot-delete-dialog"
GRANT_DIALOG = "bot-grant-dialog"
GRANT_ROOM = "bot-grant-room"

PAGE = 100
"""Rows a table shows at first. Load more asks the server for the next limit."""
_NO_ROWS = {"body": {"rows": [], "empty": False, "more": False, "next_limit": PAGE}}

SEEDS: dict[str, Any] = {
    "bot_messages_page": _NO_ROWS,
    "bot_messages_limit": PAGE,
    "bot_audit_page": _NO_ROWS,
    "bot_audit_limit": PAGE,
    "bot_detail": None,
    "bot_filter_text": "",
    "bot_selected": None,
    "bot_edit_doc": "",
    "bot_edit_content": "",
    "bot_preview": None,
    KEY_RESULT: None,
    "bot_filter_room": "",
    "bot_filter_owner": "",
    "bot_filter_source": "",
    "bot_audit_room": "",
    "bot_audit_principal": "",
    "bot_audit_action": "",
    "bot_new_principal_id": "",
    "bot_new_principal_name": "",
    "bot_grant_who": [],
    "bot_grant_other": "",
    "bot_grant_verbs": [],
    "bot_grant_backend": "",
    "bot_grant_room": "",
    "bot_grant_room_list": None,
    "bot_grant_room_lookup": None,
    "bot_grant_room_query": "",
    "bot_grant_adding": False,
    "bot_identity_name": "",
    "bot_identity_backend": "",
    "bot_identity_query": "",
    "bot_identity_lookup": None,
    "bot_identity_finding": False,
    "bot_access_by": "principal",
    "bot_backends": None,
    "bot_backends_refresh": 0,
    "bot_rooms": None,
    "bot_rooms_backend": "",
    "bot_rooms_pending": False,
    "bot_lookup_pending": False,
    "bot_lookup_backend": "",
    "bot_lookup_kind": "user",
    "bot_lookup_query": "",
    "bot_lookup_user": None,
    "bot_lookup_room": None,
}

VERB_HELP: dict[str, str] = {
    "read": "see messages",
    "post": "send messages",
    "stage": "send for approval",
    "approve": "release or reject staged messages",
    "edit:own": "edit your own messages",
    "delete:own": "delete your own messages",
    "edit:any": "edit anyone's messages",
    "delete:any": "delete anyone's messages",
    "admin": "everything, and manage grants",
}

_POINTER = "cursor: pointer"
_CELL = {"padding": "0.2rem 0.6rem 0.2rem 0", "border_bottom": "1px solid var(--spa-border)", "vertical_align": "middle"}
# Tables of wrapped text line up on their first line; tables with buttons center on them
_TEXT_CELL = {**_CELL, "vertical_align": "top"}


def _text(tag: str, value: Any) -> Any:
    return element(tag).compute("textContent", value)


def _cell(value: Any) -> Any:
    return _text("td", value).style(**_CELL)


def _text_cell(value: Any) -> Any:
    return _text("td", value).style(**_TEXT_CELL)


def _table(headings: list[str], rows: Any) -> Any:
    head = element("thead", element("tr", *[element("th").text(h).style(text_align="left", opacity="0.7", **_CELL) for h in headings]))
    table = element("table", head, element("tbody", rows)).style(width="100%", border_collapse="collapse", font_size="0.85rem")
    return element("div", table).style(overflow_x="auto")


def _filter(label: str, store_field: str) -> Any:
    return WaInput(label=label, size="s").bind("value", store_field, mode="two-way", event="input").style(min_width="10rem")


def _searched(name: str, url: str, filters: dict[str, str], headings: list[str], row: Any, empty: str) -> Any:
    """A table of the rows `url` returns for the filters, fetched again when a filter, the limit, or the model's revision changes.

    ``filters`` maps each search field to the store field its input binds. Rows land in ``<name>_page``
    and the limit in ``<name>_limit``; Load more raises the limit to the one the server returns.
    """
    result, limit = f"{name}_page", f"{name}_limit"
    body = obj({**{key: field(value) for key, value in filters.items()}, "limit": field(limit)})
    search = CallEndpoint("POST", url, body, result=result, request=Request(result))
    table = (
        _table(headings, Each(row, field=f"{result}.body.rows", key="id"))
        .effect("search", search, watch=[*filters.values(), limit, name], initial=True)
        .compute("hidden", field(f"{result}.body.empty"))
    )
    more = WaButton(size="s", appearance="filled-outlined").text("Load more").on("click", SetField(limit, field(f"{result}.body.next_limit")))
    return Column(
        Show(WaCallout().text(empty), when=field(f"{result}.body.empty")),
        table,
        Show(more, when=field(f"{result}.body.more")),
        gap="0.5rem",
    )


def _preview(html: Any, css_class: str = "chatom-preview") -> Any:
    # The routes build `html` with chatom's safe HTML renderer and check it again with nh3,
    # so it has only formatting tags; csp_bot/assets/preview.css styles it in the dashboard theme.
    return element("div").attr("class", css_class).compute("innerHTML", html)


def _page(*children: Any) -> Any:
    # The tab already names the page, so it has no heading of its own
    return Column(*children, gap="0.75rem").style(padding="0.75rem", box_sizing="border-box", height="100%", overflow="auto")


def messages_page(api: str) -> Any:
    def preview(content: Any) -> Any:
        body = obj({"backend": field("bot_selected.backend"), "content": content})
        return CallEndpoint("POST", f"{api}/bot/preview", body, result="bot_preview", request=Request("bot-preview"))

    # Rows carry no content; the editor gets the whole message from its own route
    select = Sequence(
        SetField("bot_selected", item()),
        SetField("bot_detail", None),
        SetField(RESULT, None),
        CallEndpoint("GET", item("url"), result="bot_detail", request=Request("bot-detail")),
        SetField("bot_edit_doc", field("bot_detail.body.content")),
        SetField("bot_edit_content", field("bot_detail.body.content")),
        preview(field("bot_detail.body.content")),
    )
    row = (
        element(
            "tr",
            _text_cell(item("time")).style(white_space="nowrap"),
            _text_cell(item("backend")),
            _text_cell(item("room")),
            _text_cell(item("owner")),
            _text_cell(item("source")),
            _text_cell(cond(item("deleted"), concat("[deleted] ", item("text")), item("text"))),
        )
        .compute("style", cond(eq(item("id"), field("bot_selected.id")), f"{_POINTER}; background: var(--wa-color-brand-fill-quiet)", _POINTER))
        .on("click", select)
    )
    table = _searched(
        "bot_messages",
        f"{api}/bot/messages/search",
        {"room": "bot_filter_room", "owner": "bot_filter_owner", "source": "bot_filter_source", "text": "bot_filter_text"},
        ["Time (UTC)", "Backend", "Room", "Owner", "Source", "Message"],
        row,
        "No messages match these filters.",
    )

    editor = (
        CodeMirror(language="plain", line_numbers=False)
        .bind("doc", "bot_edit_doc")
        .on("editor-change", Sequence(SetField("bot_edit_content", event_value("doc")), preview(field("bot_edit_content"))))
        .style(flex="1", min_height="8rem", border="1px solid var(--spa-border)")
    )
    save = (
        WaButton(size="s", variant="brand")
        .text("Save")
        .compute("disabled", not_(field("bot_selected.can_edit")))
        .on("click", CallEndpoint("PATCH", field("bot_selected.url"), obj({"content": field("bot_edit_content")}), result=RESULT))
    )
    delete = (
        WaButton(size="s", variant="danger", appearance="outlined")
        .text("Delete")
        .compute("disabled", not_(field("bot_selected.can_delete")))
        .on("click", Toggle(by_id(DELETE_DIALOG), "open"))
    )
    confirm = (
        WaDialog(label="Delete message")
        .prop("id", DELETE_DIALOG)
        .child(element("p").text("Delete this message from the chat?"))
        .child(
            Row(
                WaButton(size="s", appearance="filled-outlined").text("Cancel").on("click", Toggle(by_id(DELETE_DIALOG), "open")),
                WaButton(size="s", variant="danger")
                .text("Delete")
                .on(
                    "click",
                    Sequence(
                        CallEndpoint("DELETE", field("bot_selected.url"), result=RESULT),
                        Toggle(by_id(DELETE_DIALOG), "open"),
                        If(field(f"{RESULT}.ok"), SetField("bot_selected", None)),
                    ),
                ),
                gap="0.5rem",
                justify="flex-end",
            )
        )
    )
    header = Row(
        Column(
            element("strong").text("Edit message"),
            _text("small", concat(field("bot_selected.backend"), " · ", field("bot_selected.room"), " · ", field("bot_selected.time"), " UTC")).style(
                opacity="0.7"
            ),
            Show(_text("small", concat("Owner ", field("bot_selected.owner"))).style(opacity="0.7"), when=field("bot_selected.owner")),
            gap="0.1rem",
        ).style(flex="1"),
        WaButton(size="s", appearance="filled-outlined").text("Close").on("click", SetField("bot_selected", None)),
        align="start",
    )
    panel = Column(
        header,
        Show(element("small").text("Loading message…").style(opacity="0.7"), when=not_(field("bot_detail"))),
        # Messages sent before the catalog kept content come from the backend's copy, if it has one
        Show(
            WaCallout(size="small").compute(
                "textContent",
                concat(
                    "The bot did not record the text it sent, so this is the copy ",
                    field("bot_selected.backend"),
                    " returned. Its markup may differ from what the bot sent. Saving replaces the message with what is in the editor.",
                ),
            ),
            when=eq(field("bot_detail.body.content_source"), "backend"),
        ),
        Show(
            WaCallout(variant="warning", size="small").compute(
                "textContent",
                concat(
                    "The original text of this message was not recorded, and ",
                    field("bot_selected.backend"),
                    " did not return it. Saving replaces it with what you type. Recorded preview: ",
                    field("bot_selected.preview"),
                ),
            ),
            when=all_(field("bot_detail.ok"), eq(field("bot_detail.body.content_source"), "")),
        ),
        editor,
        # The toast gives only the status, so say why the backend refused a save or delete here
        Show(WaCallout(variant="danger", size="small").compute("textContent", field(f"{RESULT}.body.detail")), when=_failed(RESULT)),
        element("small").text("Preview").style(opacity="0.7"),
        _preview(field("bot_preview.body.html")).style(flex="1", overflow="auto"),
        Row(
            _text("small", field("bot_selected.delete_reason")).style(opacity="0.7"),
            delete,
            _text("small", field("bot_selected.edit_reason")).style(opacity="0.7"),
            save,
            gap="0.5rem",
            justify="flex-end",
        ),
        confirm,
        gap="0.5rem",
    ).style(flex="0 0 45%", min_width="24rem", overflow="auto", border_left="1px solid var(--spa-border)", padding_left="0.75rem")

    filters = Row(
        _filter("Text", "bot_filter_text"),
        _filter("Room", "bot_filter_room"),
        _filter("Owner", "bot_filter_owner"),
        _filter("Source", "bot_filter_source"),
        gap="0.5rem",
    )
    # The editor opens beside the table, and each side scrolls on its own
    split = Row(
        Column(table).style(flex="1", min_width="0", overflow="auto"),
        Show(panel, when=field("bot_selected")),
        gap="0.75rem",
    ).style(flex="1", min_height="0", align_items="stretch")
    return _page(filters, split)


def approvals_page() -> Any:
    approve = WaButton(size="s", variant="brand").text("Approve").on("click", CallEndpoint("PATCH", item("approve_url"), result=RESULT))
    reject = (
        WaButton(size="s", variant="danger", appearance="outlined")
        .text("Reject")
        .on("click", CallEndpoint("POST", item("reject_url"), result=RESULT))
    )
    card = Column(
        Row(
            Row(
                _text("strong", concat(item("backend"), " · ", cond(item("room_name"), item("room_name"), item("room")))),
                Show(_text("small", item("room")).style(opacity="0.7"), when=item("room_name")),
                gap="0.5rem",
                align="center",
            ),
            _text(
                "small",
                concat(
                    "from ",
                    cond(item("submitter"), item("submitter"), "unknown"),
                    cond(item("staged_time"), concat(" · staged ", item("staged_time"), " UTC"), ""),
                ),
            ).style(opacity="0.7"),
            justify="space-between",
            gap="0.5rem",
        ),
        _preview(item("preview"), "chatom-preview chatom-preview-card"),
        Show(Row(approve, reject, gap="0.4rem"), when=item("can_approve")),
        gap="0.4rem",
    ).style(border="1px solid var(--spa-border)", border_radius="6px", padding="0.5rem")
    return _page(
        Show(WaCallout().text("Nothing waiting for approval."), when=field("bot_approvals.empty")),
        Each(card, field="bot_approvals.rows", key="id"),
    )


def _key_dialog() -> Any:
    close = Sequence(SetField(KEY_RESULT, None), Toggle(by_id(KEY_DIALOG), "open"))
    secret = Column(
        element("p").text("Copy this key now. It will not be shown again."),
        Row(
            _text("code", field(f"{KEY_RESULT}.body.secret")).style(word_break="break-all"),
            WaCopyButton().compute("value", field(f"{KEY_RESULT}.body.secret")),
            gap="0.5rem",
            align="center",
        ),
        gap="0.5rem",
    )
    failed = WaCallout(variant="danger").compute("textContent", concat("Request failed: ", field(f"{KEY_RESULT}.body.detail")))
    return (
        WaDialog(label="API key")
        .prop("id", KEY_DIALOG)
        .child(Show(secret, when=field(f"{KEY_RESULT}.ok")))
        .child(Show(failed, when=all_(field(KEY_RESULT), not_(field(f"{KEY_RESULT}.ok")))))
        .child(Row(WaButton().text("Close").on("click", close), justify="flex-end"))
    )


def _new_key(url: Any) -> Any:
    return Sequence(CallEndpoint("POST", url, obj({"name": ""}), result=KEY_RESULT), Toggle(by_id(KEY_DIALOG), "open"))


def access_page(api: str) -> Any:
    admin = field("bot_access.global_admin")

    key_row = element(
        "tr",
        _cell(item("key_id")),
        _cell(item("name")),
        _cell(item("created")),
        _cell(item("expires")),
        _cell(item("last_used")),
        _cell(cond(item("revoked"), "revoked", "active")),
        element(
            "td",
            Show(
                Row(
                    WaButton(size="s", appearance="filled-outlined").text("Rotate").on("click", _new_key(item("rotate_url"))),
                    WaButton(size="s", variant="danger", appearance="outlined")
                    .text("Revoke")
                    .on("click", CallEndpoint("DELETE", item("revoke_url"), result=RESULT)),
                    gap="0.3rem",
                ),
                when=all_(scope("principal.can_manage_keys"), not_(item("revoked"))),
            ),
        ).style(**_CELL),
    )
    groups = Show(
        WaInput(label="Groups (comma-separated)", size="s")
        .compute("value", item("groups"))
        .on("change", CallEndpoint("PUT", item("groups_url"), obj({"groups": event_value()}), result=RESULT)),
        when=admin,
    )
    remove_grant = element(
        "td",
        Show(
            WaButton(size="s", variant="danger", appearance="outlined")
            .text("Remove")
            .on("click", CallEndpoint("DELETE", item("url"), result=RESULT)),
            when=not_(item("configured")),
        ),
    ).style(**_CELL)
    from_config = cond(item("configured"), " · from config", "")
    access_row = element(
        "tr",
        _cell(item("verbs")),
        _cell(item("rooms_label")),
        _cell(concat(cond(item("via"), concat("via ", item("via")), "directly"), from_config)),
        remove_grant,
    )
    identity = Row(
        WaSelect(label="Chat identity", size="s", placeholder="None")
        .child(Each(WaOption().compute("value", item("name")).compute("textContent", item("name")), field="bot_access.identities", key="name"))
        .compute("value", item("identity"))
        .on("change", CallEndpoint("PUT", item("link_url"), obj({"identity": event_value()}), result=RESULT)),
        Show(
            WaButton(size="s", appearance="filled-outlined").text("Unlink").on("click", CallEndpoint("DELETE", item("link_url"), result=RESULT)),
            when=item("identity"),
        ),
        gap="0.4rem",
        align="end",
    )
    principal = (
        Column(
            Row(
                _text("strong", item("id")),
                _text("small", cond(item("name"), concat(item("name"), " · ", item("kind")), item("kind"))).style(opacity="0.7"),
                Show(_text("small", concat("created by ", item("created_by"))).style(opacity="0.7"), when=item("created_by")),
                Show(_text("small", concat("groups: ", item("groups"))), when=not_(admin)),
                Show(
                    _text(
                        "small",
                        concat(
                            "chat identity: ", item("identity"), cond(item("identity_accounts"), concat(" (", item("identity_accounts"), ")"), "")
                        ),
                    ),
                    when=all_(not_(admin), item("identity")),
                ),
                gap="0.5rem",
                align="center",
            ),
            Show(Row(identity, groups, gap="0.75rem", align="end"), when=admin),
            Row(
                element("small").text("Access").style(font_weight="600"),
                WaButton(size="s", appearance="filled-outlined").text("New grant").on("click", _open_grant(api, who=arr(item("id")))),
                gap="0.5rem",
                align="center",
            ),
            Show(
                _table(["Verbs", "Rooms", "How", ""], Each(access_row, items=item("access"), key="id")),
                when=item("access.0"),
            ),
            Show(
                element("small").text("No grants. It can sign in, but cannot read or post in any room.").style(opacity="0.7"),
                when=not_(item("access.0")),
            ),
            element("small").text("Keys").style(font_weight="600"),
            _table(["Key", "Name", "Created (UTC)", "Expires", "Last used", "State", ""], Each(key_row, items=item("keys"), key="key_id")),
            Row(
                Show(WaButton(size="s", variant="brand").text("New key").on("click", _new_key(item("keys_url"))), when=item("can_manage_keys")),
                Show(
                    WaButton(size="s", variant="danger", appearance="outlined")
                    .text("Remove principal")
                    .on("click", CallEndpoint("DELETE", item("url"), result=RESULT)),
                    when=admin,
                ),
                gap="0.4rem",
            ),
            gap="0.4rem",
        )
        .style(border="1px solid var(--spa-border)", border_radius="6px", padding="0.5rem")
        .attr("class", "bot-principal")
    )
    create = Show(
        Row(
            WaInput(label="New service principal id", size="s").bind("value", "bot_new_principal_id", mode="two-way", event="input"),
            WaInput(label="Name", size="s").bind("value", "bot_new_principal_name", mode="two-way", event="input"),
            WaButton(size="s", variant="brand")
            .text("Create")
            .on(
                "click",
                CallEndpoint(
                    "POST",
                    f"{api}/bot/principals",
                    obj({"id": field("bot_new_principal_id"), "name": field("bot_new_principal_name")}),
                    result=RESULT,
                ),
            ),
            gap="0.5rem",
            align="end",
        ),
        when=field("bot_access.can_create"),
    )

    room_row = element("tr", _cell(item("subjects")), _cell(concat(item("verbs"), from_config)), remove_grant)
    room = (
        Column(
            Row(
                _text("strong", cond(eq(item("room"), "*"), "Every room", item("room"))),
                Show(_text("small", item("name")).style(opacity="0.7"), when=all_(item("name"), not_(eq(item("room"), "*")))),
                WaButton(size="s", appearance="filled-outlined")
                .text("New grant")
                .on("click", _open_grant(api, backend=item("backend"), room=item("room"))),
                gap="0.5rem",
                align="center",
            ),
            _table(["Who", "Verbs", ""], Each(room_row, items=item("grants"), key="id")),
            gap="0.4rem",
        )
        .style(border="1px solid var(--spa-border)", border_radius="6px", padding="0.5rem")
        .attr("class", "bot-room")
    )

    def tab(label: str, name: str) -> Any:
        return WaTab(panel=name).text(label).attr("slot", "nav").style(font_size="var(--wa-font-size-s)")

    # A Show around a tab would take it out of the nav slot, so the identities tab is hidden instead
    tabs = (
        WaTabGroup()
        .child(
            tab("By person or service", "principal"),
            tab("By room", "room"),
            tab("Chat identities", "identity").compute("hidden", not_(admin)),
            WaTabPanel(name="principal").child(
                Column(create, Each(principal, field="bot_access.principals", key="id", scope="principal"), gap="0.75rem")
            ),
            WaTabPanel(name="room").child(Column(Each(room, field="bot_access.rooms", key="room"), gap="0.75rem")),
            WaTabPanel(name="identity").child(_identities_view(api)).compute("hidden", not_(admin)),
        )
        .on("wa-tab-show", SetField("bot_access_by", event_prop("detail.name")))
    )

    return _page(
        Row(
            element("small")
            .text(
                "Principals are the people and services that sign in or call the API. Grants give them verbs in rooms, "
                "directly, through a group, or through their chat identity.",
            )
            .style(opacity="0.8", flex="1", text_align="left"),
            # Grants are added from the principal and room views; chat identities have their own form
            Show(
                WaButton(size="s", variant="brand").text("New grant").on("click", _open_grant(api)),
                when=not_(eq(field("bot_access_by"), "identity")),
            ),
            gap="0.75rem",
            align="center",
        ),
        tabs,
        _grant_dialog(api),
        _key_dialog(),
    )


def _backend_options() -> Any:
    """An option for each connected backend; looking up on a disconnected one could only fail."""
    option = WaOption().compute("value", item("name")).compute("textContent", item("name"))
    return Each(Show(option, when=item("connected")), field="bot_backends.body", key="name")


def _load_backends(api: str) -> Any:
    return CallEndpoint("GET", f"{api}/bot/backends", result="bot_backends", request=Request("bot_backends"))


def _failed(result: str) -> Any:
    return all_(field(result), not_(field(f"{result}.ok")))


def _found(result: str) -> Any:
    """A "✓ name (id)" line for a successful lookup, or a warning saying why it failed."""
    return Column(
        Show(_text("small", concat("✓ ", field(f"{result}.body.name"), " (", field(f"{result}.body.id"), ")")), when=field(f"{result}.ok")),
        Show(WaCallout(variant="warning", size="small").compute("textContent", field(f"{result}.body.detail")), when=_failed(result)),
    )


def _load_grant_rooms(api: str) -> Any:
    """List the chosen backend's rooms, then show the chosen room in the Room picker, which keeps a stale choice otherwise."""
    return Sequence(
        CallEndpoint(
            "GET",
            concat(f"{api}/bot/backends/", field("bot_grant_backend"), "/rooms"),
            result="bot_grant_room_list",
            request=Request("bot_grant_room_list"),
        ),
        SetProp(by_id(GRANT_ROOM), "value", field("bot_grant_room")),
    )


def _open_grant(api: str, who: Any = None, backend: Any = None, room: Any = None) -> Any:
    """Open the New grant dialog, cleared, or starting on a principal or a room."""
    steps = [
        SetField("bot_grant_who", [] if who is None else who),
        SetField("bot_grant_other", ""),
        SetField("bot_grant_verbs", []),
        SetField("bot_grant_backend", "" if backend is None else backend),
        SetField("bot_grant_room", "" if room is None else room),
        SetField("bot_grant_room_list", None),
        SetField("bot_grant_room_lookup", None),
        SetField("bot_grant_room_query", ""),
        SetProp(by_id(GRANT_DIALOG), "open", True),
    ]
    if backend is not None:
        steps.append(If(all_(backend, not_(eq(backend, "*"))), _load_grant_rooms(api)))
    return Sequence(*steps)


def _grant_dialog(api: str) -> Any:
    """Pickers for who, verbs, and room, which post a grant with rooms as `backend:<id>`, `backend:*`, or `*`."""
    backend, room = field("bot_grant_backend"), field("bot_grant_room")
    who = Each(WaOption().compute("value", item("subject")).compute("textContent", item("subject")), field="bot_access.who", key="subject")
    # The label is the verb alone, so a chosen verb's tag is short; the help sits in the option's end slot
    verbs = [
        WaOption(value=verb).prop("label", verb).text(verb).child(element("small").attr("slot", "end").text(VERB_HELP[verb]).style(opacity="0.7"))
        for verb in get_args(BotVerb)
    ]
    pick_backend = Sequence(
        SetField("bot_grant_backend", event_value()),
        SetField("bot_grant_room_lookup", None),
        SetField("bot_grant_room_query", ""),
        If(
            eq(event_value(), "*"),
            Sequence(SetField("bot_grant_room", "*"), SetField("bot_grant_room_list", None)),
            Sequence(SetField("bot_grant_room", ""), _load_grant_rooms(api)),
        ),
    )
    room_option = (
        WaOption()
        .compute("value", concat(backend, ":", item("id")))
        .compute("textContent", cond(all_(item("name"), not_(eq(item("name"), item("id")))), concat(item("name"), " (", item("id"), ")"), item("id")))
    )
    pick_room = Sequence(SetField("bot_grant_room", event_value()), SetField("bot_grant_room_lookup", None), SetField("bot_grant_room_query", ""))
    look_up_room = Sequence(
        CallEndpoint(
            "POST",
            concat(f"{api}/bot/backends/", backend, "/rooms/lookup"),
            obj({"q": field("bot_grant_room_query")}),
            result="bot_grant_room_lookup",
        ),
        If(
            field("bot_grant_room_lookup.ok"),
            SetField("bot_grant_room", concat(backend, ":", field("bot_grant_room_lookup.body.id"))),
            SetField("bot_grant_room", ""),
        ),
    )
    one_backend = all_(backend, not_(eq(backend, "*")))
    # A multiple select's value is a list, and an empty list is truthy, so test its first entry
    chosen_who, chosen_verbs = field("bot_grant_who.0"), field("bot_grant_verbs.0")
    ready = all_(room, chosen_verbs, any_(chosen_who, field("bot_grant_other")))
    add = Sequence(
        CallEndpoint(
            "POST",
            f"{api}/bot/grants",
            # The route splits the subjects on commas again
            obj({"subjects": concat(field("bot_grant_who"), ",", field("bot_grant_other")), "verbs": field("bot_grant_verbs"), "rooms": room}),
            result=RESULT,
            request=Request("bot-grant-add", pending="bot_grant_adding"),
        ),
        If(field(f"{RESULT}.ok"), SetProp(by_id(GRANT_DIALOG), "open", False)),
    )
    summary = Column(
        Show(element("small").text("Grant on every room of every backend"), when=eq(room, "*")),
        Show(_text("small", concat("Grant on every ", backend, " room")), when=all_(one_backend, eq(room, concat(backend, ":*")))),
        Each(
            Show(_text("small", concat("Grant on ", item("name"), " (", room, ")")), when=eq(concat(backend, ":", item("id")), room)),
            field="bot_grant_room_list.body.rooms",
            key="id",
        ),
    )
    form = Column(
        Row(
            WaSelect(label="Who", size="s", multiple=True, placeholder="Choose who")
            .child(who)
            .bind("value", "bot_grant_who", mode="two-way", event="change")
            .style(flex="1"),
            WaInput(label="Group or identity", size="s", placeholder="group:ops or identity:alice")
            .bind("value", "bot_grant_other", mode="two-way", event="input")
            .style(flex="1"),
            gap="0.5rem",
            align="start",
        ),
        WaSelect(label="Verbs", size="s", multiple=True, placeholder="Choose verbs")
        .child(*verbs)
        .bind("value", "bot_grant_verbs", mode="two-way", event="change"),
        Row(
            WaSelect(label="Backend", size="s", placeholder="Choose a backend")
            .child(WaOption(value="*").text("Every backend"), _backend_options())
            .compute("value", backend)
            .on("change", pick_backend)
            .style(flex="1"),
            Show(
                WaSelect(label="Room", size="s", placeholder="Choose a room")
                .prop("id", GRANT_ROOM)
                .child(
                    WaOption().compute("value", concat(backend, ":*")).text("Every room"),
                    Each(room_option, field="bot_grant_room_list.body.rooms", key="id"),
                )
                .compute("value", room)
                .on("change", pick_room)
                .style(flex="1"),
                when=one_backend,
            ),
            gap="0.5rem",
            align="start",
        ),
        Show(
            Column(
                WaInput(label="Room by name", size="s", placeholder="Or type a room's name or id")
                .bind("value", "bot_grant_room_query", mode="two-way", event="input")
                .on("change", look_up_room)
                .on("keydown", If(eq(event_prop("key"), "Enter"), look_up_room)),
                _found("bot_grant_room_lookup"),
                gap="0.3rem",
            ),
            when=one_backend,
        ),
        Show(
            WaCallout(variant="warning", size="small").compute("textContent", field("bot_grant_room_list.body.error")),
            when=field("bot_grant_room_list.body.error"),
        ),
        summary,
        Row(
            Show(element("small").text("Choose who.").style(opacity="0.7"), when=not_(any_(chosen_who, field("bot_grant_other")))),
            Show(element("small").text("Choose verbs.").style(opacity="0.7"), when=not_(chosen_verbs)),
            Show(element("small").text("Choose a room.").style(opacity="0.7"), when=not_(room)),
            WaButton(size="s", appearance="filled-outlined").text("Cancel").on("click", SetProp(by_id(GRANT_DIALOG), "open", False)),
            WaButton(size="s", variant="brand")
            .text("Add grant")
            .compute("disabled", not_(ready))
            .compute("loading", field("bot_grant_adding"))
            .on("click", add),
            gap="0.5rem",
            justify="flex-end",
            align="center",
        ),
        gap="0.6rem",
    ).effect("grant-backends", _load_backends(api), watch=["bot_backends_refresh"], initial=True)
    return WaDialog(label="New grant").prop("id", GRANT_DIALOG).style(**{"--width": "44rem"}).child(form)


def _identities_view(api: str) -> Any:
    """Each chat identity with its accounts, and a form that adds an account found by a user lookup."""
    name, backend, query = field("bot_identity_name"), field("bot_identity_backend"), field("bot_identity_query")
    remove = obj({"name": scope("identity.name"), "backend": item("backend"), "user_id": item("user_id")})
    account_row = element(
        "tr",
        _cell(cond(item("name"), item("name"), "—")),
        _cell(concat(item("account"), cond(item("configured"), " · from config", ""))),
        element(
            "td",
            Show(
                WaButton(size="s", variant="danger", appearance="outlined")
                .text("Remove")
                .on("click", CallEndpoint("DELETE", f"{api}/bot/identities/accounts", remove, result=RESULT)),
                when=not_(item("configured")),
            ),
        ).style(**_CELL),
    )
    card = (
        Column(
            Row(
                _text("strong", item("name")),
                Show(_text("small", item("email")).style(opacity="0.7"), when=item("email")),
                Show(_text("small", concat("principal: ", item("principal"))).style(opacity="0.7"), when=item("principal")),
                gap="0.5rem",
                align="center",
            ),
            _table(["Name", "Account", ""], Each(account_row, items=item("accounts"), key="account")),
            gap="0.4rem",
        )
        .style(border="1px solid var(--spa-border)", border_radius="6px", padding="0.5rem")
        .attr("class", "bot-identity")
    )
    find = CallEndpoint(
        "POST",
        concat(f"{api}/bot/backends/", backend, "/users/lookup"),
        obj({"q": query}),
        result="bot_identity_lookup",
        request=Request("bot-identity-find", pending="bot_identity_finding"),
    )
    add = CallEndpoint(
        "POST",
        f"{api}/bot/identities/accounts",
        obj({"name": name, "backend": backend, "user_id": field("bot_identity_lookup.body.id")}),
        result=RESULT,
    )
    form = Column(
        element("h4").text("Add an account").style(margin="0"),
        Row(
            WaInput(label="Identity", size="s", placeholder="Existing or new name").bind("value", "bot_identity_name", mode="two-way", event="input"),
            WaSelect(label="Account backend", size="s", placeholder="Choose a backend")
            .child(_backend_options())
            .bind("value", "bot_identity_backend", mode="two-way", event="change"),
            WaInput(label="User", size="s", placeholder="Id, name, or email")
            .bind("value", "bot_identity_query", mode="two-way", event="input")
            .style(min_width="14rem"),
            WaButton(size="s", appearance="filled-outlined")
            .text("Find user")
            .compute("disabled", not_(all_(backend, query)))
            .compute("loading", field("bot_identity_finding"))
            .on("click", find),
            WaButton(size="s", variant="brand")
            .text("Add account")
            .compute("disabled", not_(all_(name, field("bot_identity_lookup.ok"))))
            .on("click", add),
            gap="0.5rem",
            align="end",
        ),
        _found("bot_identity_lookup"),
        gap="0.5rem",
    )
    return Column(
        element("small")
        .text("A chat identity joins one person's accounts on each backend. Link it to a principal on that principal's card.")
        .style(opacity="0.8"),
        Each(card, field="bot_access.identities", key="name", scope="identity"),
        form,
        gap="0.75rem",
    )


def _fields(rows: list[tuple[str, Any]]) -> Any:
    """A two-column table of labels and values, as wide as its content, with "—" for an empty value."""
    body = element(
        "tbody",
        *[
            element("tr", element("th").text(label).style(text_align="left", opacity="0.7", **_CELL), _cell(cond(value, value, "—")))
            for label, value in rows
        ],
    )
    return element("table", body).style(border_collapse="collapse", font_size="0.85rem", width="max-content", max_width="100%")


def backends_page(api: str) -> Any:
    load = _load_backends(api)

    backend, kind, query = field("bot_lookup_backend"), field("bot_lookup_kind"), field("bot_lookup_query")
    pending = Request("bot-lookup", pending="bot_lookup_pending")
    look_up = If(
        eq(kind, "user"),
        Sequence(
            SetField("bot_lookup_room", None),
            CallEndpoint(
                "POST", concat(f"{api}/bot/backends/", backend, "/users/lookup"), obj({"q": query}), result="bot_lookup_user", request=pending
            ),
        ),
        Sequence(
            SetField("bot_lookup_user", None),
            CallEndpoint(
                "POST", concat(f"{api}/bot/backends/", backend, "/rooms/lookup"), obj({"q": query}), result="bot_lookup_room", request=pending
            ),
        ),
    )

    lookup = Column(
        element("h4").text("Look up").style(margin="0"),
        Row(
            WaSelect(label="Backend", size="s", placeholder="Choose a backend")
            .child(_backend_options())
            .bind("value", "bot_lookup_backend", mode="two-way", event="change"),
            WaSelect(label="Kind", size="s")
            .child(WaOption(value="user").text("User"), WaOption(value="room").text("Room"))
            .bind("value", "bot_lookup_kind", mode="two-way", event="change"),
            WaInput(label="Query", size="s", placeholder="Id, name, email, or handle")
            .bind("value", "bot_lookup_query", mode="two-way", event="input")
            .on("keydown", If(all_(eq(event_prop("key"), "Enter"), backend, query), look_up))
            .style(min_width="16rem"),
            WaButton(size="s", variant="brand")
            .text("Look up")
            .compute("disabled", not_(all_(backend, query)))
            .compute("loading", field("bot_lookup_pending"))
            .on("click", look_up),
            gap="0.5rem",
            align="end",
        ),
        Show(
            _fields(
                [
                    ("Id", field("bot_lookup_user.body.id")),
                    ("Name", field("bot_lookup_user.body.name")),
                    ("Handle", field("bot_lookup_user.body.handle")),
                    ("Email", field("bot_lookup_user.body.email")),
                    ("Identity", cond(field("bot_lookup_user.body.identity"), field("bot_lookup_user.body.identity"), "none")),
                    ("Principal", cond(field("bot_lookup_user.body.principal"), field("bot_lookup_user.body.principal"), "none")),
                ]
            ),
            when=field("bot_lookup_user.ok"),
        ),
        Show(
            element("small").text("This backend only knows users the bot has seen.").style(opacity="0.7"),
            when=field("bot_lookup_user.body.seen_only"),
        ),
        Show(
            _fields(
                [
                    ("Id", field("bot_lookup_room.body.id")),
                    ("Name", field("bot_lookup_room.body.name")),
                    ("Kind", field("bot_lookup_room.body.kind")),
                    ("Topic", field("bot_lookup_room.body.topic")),
                ]
            ),
            when=field("bot_lookup_room.ok"),
        ),
        Show(
            Column(
                element("small").text("Grants on this room").style(font_weight="600"),
                Each(_text("small", concat(item("subjects"), ": ", item("verbs"))), field="bot_lookup_room.body.grants", key="id"),
                # field() paths cannot index arrays, so test the list by its text: "" when empty
                Show(element("small").text("None").style(opacity="0.7"), when=not_(concat(field("bot_lookup_room.body.grants"), ""))),
                gap="0.2rem",
            ),
            when=field("bot_lookup_room.ok"),
        ),
        Show(
            WaCallout(variant="warning", size="small").compute("textContent", field("bot_lookup_user.body.detail")), when=_failed("bot_lookup_user")
        ),
        Show(
            WaCallout(variant="warning", size="small").compute("textContent", field("bot_lookup_room.body.detail")), when=_failed("bot_lookup_room")
        ),
        gap="0.5rem",
    ).attr("class", "bot-lookup")

    open_rooms = Sequence(
        SetField("bot_rooms_backend", item("name")),
        SetField("bot_rooms", None),
        CallEndpoint(
            "GET",
            concat(f"{api}/bot/backends/", item("name"), "/rooms"),
            result="bot_rooms",
            request=Request("bot_rooms", pending="bot_rooms_pending"),
        ),
    )
    grant_line = _text("div", concat(item("subjects"), ": ", item("verbs")))
    room_row = element(
        "tr",
        _cell(item("name")),
        _cell(item("id")),
        _cell(item("kind")),
        element("td", Each(grant_line, items=item("grants"), key="id")).style(**_CELL),
    )
    showing = eq(field("bot_rooms_backend"), item("name"))
    rooms = Show(
        Column(
            Show(
                element("small").text("This backend can't list rooms; showing rooms the bot has used.").style(opacity="0.7"),
                when=eq(field("bot_rooms.body.listed"), False),
            ),
            Show(element("small").text("Showing the first 1000 rooms.").style(opacity="0.7"), when=field("bot_rooms.body.truncated")),
            Show(
                WaCallout(variant="warning", size="small").compute("textContent", field("bot_rooms.body.error")), when=field("bot_rooms.body.error")
            ),
            _table(["Room", "Id", "Kind", "Grants"], Each(room_row, field="bot_rooms.body.rooms", key="id")),
            gap="0.4rem",
        ),
        when=all_(showing, field("bot_rooms")),
    )

    def when(label: str, value: Any) -> Any:
        return _text("small", concat(label, " ", cond(value, concat(value, " UTC"), "never")))

    activity = Show(
        Column(
            when("Last received", item("received_time")),
            when("Last sent", item("sent_time")),
            _text("small", concat(item("sent"), " sent messages recorded, ", item("staged"), " staged for approval")),
            gap="0.15rem",
        ),
        when=not_(eq(item("sent"), None)),
    )
    card = (
        Column(
            Row(
                _text("strong", item("name")),
                WaBadge()
                .compute("variant", cond(item("connected"), "success", "danger"))
                .compute("textContent", cond(item("connected"), "connected", "not connected")),
                gap="0.5rem",
                align="center",
            ),
            Column(
                _text(
                    "small",
                    concat(
                        "Bot: ",
                        item("bot_name"),
                        " ",
                        cond(item("handle_label"), concat("(", item("handle_label"), ") "), ""),
                        "· id ",
                        item("bot_id"),
                    ),
                ),
                _text("small", concat("Connected since ", cond(item("since_time"), concat(item("since_time"), " UTC"), "not yet"))),
                activity,
                gap="0.15rem",
            ),
            Show(
                Row(
                    WaButton(size="s", appearance="filled-outlined")
                    .text("Rooms")
                    .compute("loading", all_(showing, field("bot_rooms_pending")))
                    .on("click", open_rooms)
                ),
                when=item("connected"),
            ),
            rooms,
            gap="0.5rem",
        )
        .style(border="1px solid var(--spa-border)", border_radius="6px", padding="0.5rem")
        .attr("class", "bot-backend")
    )
    return _page(
        lookup,
        Row(
            element("h4").text("Backends").style(margin="0"),
            WaButton(size="s", appearance="filled-outlined").text("Refresh").on("click", load),
            gap="0.75rem",
            align="center",
        ),
        Column(Each(card, field="bot_backends.body", key="name"), gap="0.75rem").effect(
            "backends", load, watch=["bot_backends_refresh"], initial=True
        ),
    )


def audit_page(api: str) -> Any:
    row = element(
        "tr",
        _text_cell(item("time")).style(white_space="nowrap"),
        _text_cell(item("principal")),
        _text_cell(item("action")),
        _text_cell(item("room_label")),
        _text_cell(cond(item("allowed"), "allowed", "refused")),
        _text_cell(item("ref")),
        _text_cell(item("detail")),
    )
    filters = Row(_filter("Room", "bot_audit_room"), _filter("Principal", "bot_audit_principal"), _filter("Action", "bot_audit_action"), gap="0.5rem")
    table = _searched(
        "bot_audit",
        f"{api}/bot/audit/search",
        {"room": "bot_audit_room", "principal": "bot_audit_principal", "action": "bot_audit_action"},
        ["Time (UTC)", "Principal", "Action", "Room", "Result", "Ref", "Detail"],
        row,
        "No audit entries match these filters.",
    )
    return _page(filters, table)
