"""The `BotDashboard` gateway module: REST routes and pages for csp-bot's messages, approvals, access, and audit."""

from logging import getLogger
from threading import Lock, Timer
from typing import Any

from csp_gateway import GatewayModule, MountPrincipalMiddleware
from csp_gateway.server.middleware.principals import PrincipalStore
from csp_gateway.utils.exceptions import NoProviderException
from pydantic import PrivateAttr

from csp_bot.authorizer import BotAuthorizer
from csp_bot.bot import Bot
from csp_bot.grants import GrantStore

from .backend_routes import add_backend_routes, add_identity_routes
from .routes import Snapshot, add_access_routes, add_approval_routes, add_audit_routes, add_message_routes
from .views import access_view, approvals_view, audit_view, messages_view

__all__ = ("BotDashboard",)

log = getLogger(__name__)

#: Pages republish at most this often, in seconds, however fast the data changes.
REPUBLISH_SECONDS = 1.0


class BotDashboard(GatewayModule):
    """Pages and `/api/v1/bot/...` routes for csp-bot.

    Needs the `Bot` and a `MountPrincipalMiddleware` whose `authorizer` is a `BotAuthorizer` among the
    gateway's modules; without them it mounts nothing.
    """

    _bot: Bot | None = PrivateAttr(default=None)
    _store: PrincipalStore | None = PrivateAttr(default=None)
    _grants: GrantStore | None = PrivateAttr(default=None)
    _channels: Any = PrivateAttr(default=None)
    _api_base: str = PrivateAttr(default="/api/v1")
    _handles: list[tuple[Any, Any]] = PrivateAttr(default_factory=list)
    _timer: Timer | None = PrivateAttr(default=None)
    _lock: Lock = PrivateAttr(default_factory=Lock)
    _revision: int = PrivateAttr(default=0)

    def connect(self, channels: Any) -> None:
        self._channels = channels

    def rest(self, app: Any) -> None:
        modules = app.gateway.modules
        bot = next((module for module in modules if isinstance(module, Bot)), None)
        middleware = next(
            (
                module
                for module in modules
                if isinstance(module, MountPrincipalMiddleware) and not module.disable and isinstance(module.authorizer, BotAuthorizer)
            ),
            None,
        )
        if bot is None or middleware is None:
            log.warning("BotDashboard needs the Bot and a MountPrincipalMiddleware with a BotAuthorizer; not mounting it")
            return
        self._bot, self._store, self._grants = bot, middleware.store, bot.grants
        router = app.get_router("api")
        add_message_routes(router, self)
        add_access_routes(router, self)
        add_approval_routes(router, self)
        add_audit_routes(router, self)
        add_backend_routes(router, self)
        add_identity_routes(router, self)

    def ui(self, app: Any) -> None:
        if self._bot is None:
            return
        import spaday_codemirror
        from csp_gateway.server.web.spaday_ui import Region

        from .pages import KEY_RESULT, RESULT, SEEDS, access_page, approvals_page, audit_page, backends_page, messages_page

        app.package(spaday_codemirror.package)
        app.seed_store(**SEEDS)
        self._api_base = api = app.api_url("")

        app.watch_session(
            RESULT,
            KEY_RESULT,
            "bot_messages_page",
            "bot_audit_page",
            "bot_detail",
            "bot_backends",
            "bot_rooms",
            "bot_lookup_user",
            "bot_lookup_room",
            "bot_grant_room_list",
            "bot_grant_room_lookup",
            "bot_identity_lookup",
        )
        pages = [
            ("bot_messages", "Messages", messages_view, messages_page(api)),
            ("bot_approvals", "Approvals", approvals_view, approvals_page()),
            ("bot_backends", "Backends", None, backends_page(api)),
            ("bot_access", "Access", access_view, access_page(api)),
            ("bot_audit", "Audit", audit_view, audit_page(api)),
        ]
        for order, (name, label, view, page) in enumerate(pages):
            # The Backends tab fetches its data from its routes, so it has no per-viewer model
            if view is not None:
                self._handles.append((app.model(name, type(view(self, None))), view))
            app.add(Region.MAIN, page, order=order, name=name, label=label)

        # Principal and key changes are audited, so the audit listener covers them too.
        self._bot._sent_messages.add_listener(self._changed)
        self._bot.audit.add_listener(self._changed)
        self._grants.add_listener(self._changed)
        try:
            self._channels.add_stage_listener("messages_out", self._changed)
        except NoProviderException:
            log.info("messages_out has no staging; the Approvals page updates on other changes only")
        self.republish()

    def _changed(self, *_: Any) -> None:
        """Schedule a republish, unless one is already waiting."""
        with self._lock:
            if self._timer is not None:
                return
            self._timer = Timer(REPUBLISH_SECONDS, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
        self.republish()

    def republish(self) -> None:
        """Send every page's view to each connected viewer, computed for that viewer from one read of the store."""
        data = Snapshot(self)
        self._revision += 1
        for handle, view in self._handles:
            handle.publish(lambda identity, view=view: view(self, identity, data))
