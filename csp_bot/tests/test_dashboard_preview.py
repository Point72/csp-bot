"""Message previews never run script or load remote content."""

from html.parser import HTMLParser

from chatom import Message

from csp_bot.dashboard.preview import message_preview_html, preview_html


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, list]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, attrs))


def test_preview_drops_script_handlers_and_remote_images():
    for backend in ("symphony", "telegram", "matrix", "slack", "discord", "zulip", "irc"):
        html = preview_html(backend, '<b onclick="steal()">hi</b><script>alert(1)</script><img src="http://evil.example/x.png">')
        parser = _Tags()
        parser.feed(html)
        assert not [tag for tag, _ in parser.tags if tag in ("script", "img", "iframe", "style")], (backend, html)
        assert not [name for _, attrs in parser.tags for name, _ in attrs if name.startswith("on") or name == "src"], (backend, html)


def test_preview_keeps_safe_links_only():
    html = preview_html("matrix", '<a href="https://example.com" title="x">ok</a><a href="javascript:alert(1)">bad</a>')
    assert 'href="https://example.com"' in html
    assert "javascript:" not in html
    assert "title=" not in html


def test_preview_renders_messageml_formatting():
    html = preview_html("symphony", '<messageML>Deploy <b>done</b> for <mention uid="123"/> <hash tag="ops"/></messageML>')
    assert "<strong>done</strong>" in html
    assert "messageML" not in html
    assert '<span class="chatom-mention">@123</span>' in html
    assert "#ops" in html


def test_preview_renders_slack_markdown():
    html = preview_html("slack", "deploy `v1.2` see <https://example.com|notes> and [docs](https://example.com/docs)")
    assert "<code>v1.2</code>" in html
    assert 'href="https://example.com"' in html
    # mrkdwn has no [text](url) links, so Slack shows them as typed
    assert "[docs](https://example.com/docs)" in html


def test_preview_escapes_plain_text():
    assert preview_html("irc", "<b>not bold</b>") == "&lt;b&gt;not bold&lt;/b&gt;"


def test_preview_keeps_chatom_classes():
    assert '<span class="chatom-mention">@U1</span>' in preview_html("slack", "<@U1>")


def test_preview_renders_slack_mrkdwn():
    assert "<strong>b</strong>" in preview_html("slack", "*b*")


def test_preview_links_open_in_new_tab():
    html = preview_html("slack", "<https://e.com|x>")
    assert 'target="_blank"' in html and 'rel="noopener noreferrer"' in html


def test_message_preview_ignores_formatted_content():
    msg = Message(backend="slack", content="real", formatted_content="other")
    assert message_preview_html(msg) == "real"


def test_preview_falls_back_to_escaped_text(monkeypatch):
    def broken(message):
        raise RecursionError("too deep")

    monkeypatch.setattr("csp_bot.dashboard.preview.message_to_safe_html", broken)
    assert preview_html("slack", "<b>a</b>\nb") == "&lt;b&gt;a&lt;/b&gt;<br>b"
