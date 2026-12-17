"""Agent commands attach PNGs from an image model or from local renderers."""

import asyncio
import base64
import shutil
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from csp_bot.commands.agent import AgentCommand, AgentCommandModel
from csp_bot.commands.images import GraphvizRenderer, ImageConfig, ImageMagickRenderer, RendererConfig, SvgRenderer, build_renderers

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 10, 10)


class ImageAgentCommand(AgentCommand):
    def command(self):
        return "draw"

    def name(self):
        return "Draw"

    def help(self):
        return "Draw a picture."

    def build_agent(self, command):
        raise NotImplementedError

    def build_prompt(self, command):
        return ""


def _renderer(kind):
    renderers = build_renderers([RendererConfig(kind=kind)])
    if not renderers:
        pytest.skip(f"no {kind} program is installed")
    return renderers[0]


def _size(data):
    return struct.unpack(">II", data[16:24])


class TestConfig:
    def test_model_passes_image_config_to_the_command(self, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda program: f"/opt/bin/{program}")
        model = AgentCommandModel.model_validate(
            {
                "command": ImageAgentCommand,
                "image": {"model": {"name": "gpt-image-1"}, "renderers": [{"kind": "graphviz"}, {"kind": "svg", "timeout": 5}]},
            }
        )

        command = model.create_command()

        assert command.image.model is not None and command.image.model.name == "gpt-image-1"
        assert [renderer.name for renderer in command._image_renderers] == ["graphviz", "svg"]
        assert command._image_renderers[1].config.timeout == 5

    def test_no_image_config_means_no_image_tools(self):
        assert ImageAgentCommand().image_tool_options() == {}

    def test_a_renderer_whose_program_is_missing_is_left_out(self, monkeypatch, caplog):
        monkeypatch.setattr(shutil, "which", lambda program: "/opt/bin/rsvg-convert" if program == "rsvg-convert" else None)

        renderers = build_renderers(
            [RendererConfig(kind="graphviz"), RendererConfig(kind="svg"), RendererConfig(kind="imagemagick", executable="/missing/magick")]
        )

        assert [renderer.name for renderer in renderers] == ["svg"]
        assert "graphviz renderer: dot is not installed" in caplog.text and "/missing/magick" in caplog.text

    def test_imagemagick_falls_back_to_convert(self, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda program: "/usr/bin/convert" if program == "convert" else None)

        (renderer,) = build_renderers([RendererConfig(kind="imagemagick")])

        assert renderer.executable == "/usr/bin/convert"

    def test_options_hold_the_model_and_renderers(self, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda program: f"/opt/bin/{program}")
        command = ImageAgentCommand(image=ImageConfig.model_validate({"model": {"name": "m"}, "renderers": [{"kind": "graphviz"}]}))

        options = command.image_tool_options()

        assert options["image_generator"] == command.generate_image
        assert [renderer.name for renderer in options["image_renderers"]] == ["graphviz"]


def test_toolset_offers_and_runs_the_renderers(monkeypatch):
    from chatom.agent import BackendToolset
    from chatom.backend import BackendBase
    from chatom.base import Channel, Message

    renderer = _renderer("graphviz")
    command = ImageAgentCommand()
    command._image_renderers = [renderer]
    backend = MagicMock(spec=BackendBase)
    backend.name = "slack"
    backend.capabilities = None
    backend.fetch_channel = AsyncMock(return_value=Channel(id="C1", name="general"))
    backend.upload_file = AsyncMock(return_value=Message(id="m1"))
    toolset = BackendToolset(backend, **command.image_tool_options())

    assert "- graphviz: Graphviz DOT" in (toolset.tool_definitions()["render_image"].description or "")
    result = asyncio.run(toolset.call("render_image", {"channel": {"id": "C1"}, "renderer": "graphviz", "source": "digraph { start -> done }"}))

    assert result["ok"], result
    upload = backend.upload_file.await_args
    assert upload is not None
    assert upload.args[1].startswith(b"\x89PNG") and upload.kwargs["content_type"] == "image/png"


class TestGraphviz:
    def test_renders_a_flowchart(self):
        data = asyncio.run(_renderer("graphviz").render('digraph { rankdir=LR; start -> "valid?" -> done }'))

        assert data.startswith(b"\x89PNG") and _size(data)[0] > 100

    def test_a_syntax_error_names_the_problem_without_the_temporary_path(self):
        with pytest.raises(ValueError, match="syntax error in line 1") as raised:
            asyncio.run(_renderer("graphviz").render("digraph { a -> }"))

        assert "csp-bot-render-" not in str(raised.value)

    @pytest.mark.parametrize(
        "source",
        [
            'digraph { a [image="/etc/hosts"] }',
            'digraph { a ["im" + "age"="/etc/hosts"] }',
            'digraph { "a" [shapefile="/etc/hosts"] }',
            'digraph { imagepath="/etc"; a [label="x"] }',
            'digraph { a [label=<<TABLE><TR><TD><IMG SRC="/etc/hosts"/></TD></TR></TABLE>>] }',
            'digraph { a [fontname="/etc/hosts"] }',
        ],
        ids=["image", "concatenated", "shapefile", "imagepath", "html-img", "font-path"],
    )
    def test_graphs_that_read_files_are_refused(self, source):
        with pytest.raises(ValueError, match="not allowed"):
            asyncio.run(_renderer("graphviz").render(source))

    def test_a_slow_render_is_stopped(self):
        renderer = _renderer("graphviz")
        renderer.config = RendererConfig(kind="graphviz", timeout=0.05, max_source_chars=1_000_000)
        edges = "; ".join(f"n{i} -> n{(i * 7919) % 3000}" for i in range(3000))

        with pytest.raises(ValueError, match="longer than 0.05 seconds"):
            asyncio.run(renderer.render(f"digraph {{ {edges} }}"))

    def test_long_source_is_refused_before_running(self):
        renderer = GraphvizRenderer(RendererConfig(kind="graphviz", max_source_chars=10), "/missing/dot")

        with pytest.raises(ValueError, match="longer than 10 characters"):
            asyncio.run(renderer.render("digraph { a -> b }"))


class TestImageMagick:
    def test_renders_a_drawing(self):
        data = asyncio.run(_renderer("imagemagick").render("viewbox 0 0 200 100\nfill white rectangle 0,0 200,100\nfill blue circle 50,50 50,20"))

        assert _size(data) == (200, 100)

    @pytest.mark.parametrize(
        "source",
        [
            "viewbox 0 0 10 10 image over 0,0 0,0 '/etc/hosts'",
            "viewbox 0 0 10 10\ntext 0,5 '@/etc/hosts'",
            "viewbox 0 0 10 10\nfill url(/etc/hosts) rectangle 0,0 5,5",
            "viewbox 0 0 10 10\nfont '/etc/hosts' text 0,5 'x'",
        ],
        ids=["image", "at-file", "url", "font-path"],
    )
    def test_drawings_that_read_files_are_refused(self, source):
        with pytest.raises(ValueError, match="not allowed"):
            asyncio.run(ImageMagickRenderer(RendererConfig(kind="imagemagick"), "/missing/magick").render(source))

    def test_the_policy_blocks_reading_images_even_past_the_check(self, tmp_path):
        renderer = _renderer("imagemagick")
        image = tmp_path / "local.png"
        image.write_bytes(asyncio.run(_renderer("graphviz").render("digraph { a }")) if shutil.which("dot") else PNG)
        renderer.check = lambda source: None

        with pytest.raises(ValueError, match="security policy"):
            asyncio.run(renderer.render(f"viewbox 0 0 10 10 image over 0,0 0,0 '{image}'"))


class TestSvg:
    def test_renders_a_document(self):
        data = asyncio.run(
            _renderer("svg").render(
                '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="60"><rect width="120" height="60" fill="#cde"/></svg>'
            )
        )

        assert _size(data) == (120, 60)

    @pytest.mark.parametrize(
        "source",
        [
            '<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/hosts"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="/etc/hosts"/></svg>',
            '<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/hosts">]><svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><style>@import "/etc/hosts";</style></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(/etc/hosts#a)"/></svg>',
        ],
        ids=["href", "xlink-href", "entity", "import", "url"],
    )
    def test_documents_that_load_other_files_are_refused(self, source):
        with pytest.raises(ValueError, match="not allowed"):
            asyncio.run(SvgRenderer(RendererConfig(kind="svg"), "/missing/rsvg-convert").render(source))

    def test_internal_references_are_allowed(self):
        source = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><defs><linearGradient id="g"><stop offset="0" stop-color="red"/>'
            '</linearGradient></defs><rect width="40" height="40" fill="url(#g)"/><use href="#g"/></svg>'
        )

        assert (asyncio.run(_renderer("svg").render(source))).startswith(b"\x89PNG")

    def test_an_image_over_the_pixel_limit_is_refused(self):
        renderer = _renderer("svg")
        renderer.config = RendererConfig(kind="svg", max_pixels=100 * 100)

        with pytest.raises(ValueError, match="200x200 pixels"):
            asyncio.run(renderer.render('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200"/>'))


class TestImageModel:
    def test_returns_the_model_png(self, monkeypatch):
        monkeypatch.setenv("IMAGES_KEY", "k")
        command = ImageAgentCommand(image={"model": {"name": "gpt-image-1", "api_key_env": "IMAGES_KEY", "base_url_env": "IMAGES_URL"}})
        client = MagicMock()
        client.images.generate = AsyncMock(return_value=MagicMock(data=[MagicMock(b64_json=base64.b64encode(PNG).decode())]))
        client.close = AsyncMock()

        with patch("openai.AsyncOpenAI", return_value=client) as factory:
            assert asyncio.run(command.generate_image("a blue square")) == PNG

        assert factory.call_args.kwargs == {"api_key": "k", "base_url": None}
        generated = client.images.generate.await_args
        assert generated is not None and generated.kwargs["model"] == "gpt-image-1"
        client.close.assert_awaited_once()

    def test_an_unavailable_model_is_a_reason_for_the_agent(self):
        from openai import APIStatusError

        command = ImageAgentCommand(image={"model": {"name": "gpt-image-1"}})
        client = MagicMock()
        client.images.generate = AsyncMock(side_effect=APIStatusError("not found", response=MagicMock(status_code=404), body=None))
        client.close = AsyncMock()

        with patch("openai.AsyncOpenAI", return_value=client), pytest.raises(ValueError, match="returned HTTP 404"):
            asyncio.run(command.generate_image("a blue square"))
