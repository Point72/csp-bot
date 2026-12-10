"""Previews of message content as safe HTML, roughly as the target backend would show it."""

import html
import logging

from chatom import Message
from chatom.format import SAFE_HTML_CLASSES, SAFE_HTML_TAGS, message_to_safe_html

__all__ = ("message_preview_html", "preview_html")

log = logging.getLogger(__name__)


def message_preview_html(message: Message) -> str:
    """``message``'s content, attachments, and embeds as HTML with only formatting tags and safe links."""
    # Imported here so csp_bot imports without the `dashboard` extra
    import nh3

    # chatom already escapes everything it did not build; nh3 checks that again and
    # opens links in a new tab so following one does not leave the dashboard.
    try:
        rendered = message_to_safe_html(message)
    except Exception:
        # One message chatom can't render must not take down the page that lists it
        log.exception("Could not render a %s message preview", message.backend)
        rendered = html.escape(message.content or "").replace("\n", "<br>")
    return nh3.clean(
        rendered,
        tags=set(SAFE_HTML_TAGS),
        attributes={"a": {"href", "target"}},
        allowed_classes={"span": set(SAFE_HTML_CLASSES), "div": set(SAFE_HTML_CLASSES)},
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        set_tag_attribute_values={"a": {"target": "_blank"}},
    )


def preview_html(backend: str, content: str) -> str:
    """``content``, in ``backend``'s native markup, as HTML with only formatting tags and safe links."""
    return message_preview_html(Message(backend=backend, content=content))
