"""Images for agent commands: an image model for pictures, and local renderers for diagrams.

A renderer runs a program such as Graphviz ``dot`` on source text the model writes and returns
the PNG. Each run gets an empty temporary directory as its working and home directory, a
minimal environment, and checks or settings that stop the program from reading other files.
"""

import asyncio
import os
import re
import shutil
import struct
from logging import getLogger
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, Field

log = getLogger(__name__)

__all__ = (
    "CommandRenderer",
    "GraphvizRenderer",
    "ImageConfig",
    "ImageMagickRenderer",
    "ImageModelConfig",
    "RendererConfig",
    "SvgRenderer",
    "build_renderers",
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class ImageModelConfig(BaseModel):
    """An image model behind an OpenAI-compatible images endpoint."""

    name: str
    """Model or deployment name passed to the images endpoint."""

    size: str = "1024x1024"
    quality: str = "low"
    base_url_env: str = "OPENAI_BASE_URL"
    """Environment variable holding the endpoint's base URL; unset means OpenAI's own."""

    api_key_env: str = "OPENAI_API_KEY"
    """Environment variable holding the API key."""


class RendererConfig(BaseModel):
    """A local program that draws a PNG from source text."""

    kind: Literal["graphviz", "imagemagick", "svg"]
    executable: str | None = None
    """Path to the program. Unset means look it up on PATH (``dot``, ``magick`` or ``convert``, ``rsvg-convert``)."""

    timeout: float = Field(default=10.0, gt=0)
    """Seconds a render may take before it is stopped."""

    max_source_chars: int = Field(default=20_000, gt=0)
    max_pixels: int = Field(default=4096 * 4096, gt=0)
    """Largest image, as width times height."""

    max_output_bytes: int = Field(default=5_000_000, gt=0)


class ImageConfig(BaseModel):
    """How an agent command makes images. With neither set, the agent has no image tools."""

    model: ImageModelConfig | None = None
    """Image model for the ``generate_image`` tool."""

    renderers: list[RendererConfig] = Field(default_factory=list)
    """Renderers for the ``render_image`` tool, in the order the model sees them."""


class CommandRenderer:
    """Runs a program that reads source on stdin and writes a PNG to stdout."""

    name: str = ""
    description: str = ""
    programs: tuple[str, ...] = ()
    """Programs to look for on PATH, in order, when the config names none."""

    def __init__(self, config: RendererConfig, executable: str):
        self.config = config
        self.executable = executable

    @classmethod
    def find_executable(cls, config: RendererConfig) -> str | None:
        if config.executable:
            return config.executable if os.access(config.executable, os.X_OK) else None
        return next((path for program in cls.programs if (path := shutil.which(program))), None)

    def check(self, source: str) -> None:
        """Raise ValueError for source the program must not run, such as source that reads files."""

    def command(self, workdir: Path) -> tuple[list[str], dict[str, str]]:
        """Return the argv and the extra environment for a render in ``workdir``."""
        raise NotImplementedError

    async def prepare(self, source: str, workdir: Path, env: dict[str, str]) -> str:
        """Return the source to render; a renderer can check or rewrite it with its program first."""
        return source

    async def render(self, source: str) -> bytes:
        if len(source) > self.config.max_source_chars:
            raise ValueError(f"The source is longer than {self.config.max_source_chars} characters; simplify the figure.")
        self.check(source)
        with TemporaryDirectory(prefix="csp-bot-render-") as tmp:
            workdir = Path(tmp)
            env = {
                "PATH": os.pathsep.join(dict.fromkeys([str(Path(self.executable).parent), "/usr/bin", "/bin"])),
                "HOME": tmp,
                "TMPDIR": tmp,
                "LANG": "C.UTF-8",
            }
            source = await self.prepare(source, workdir, env)
            argv, extra_env = self.command(workdir)
            data = await self._run(argv, source, workdir, {**env, **extra_env})
        self._check_png(data)
        return data

    async def _run(self, argv: list[str], source: str, workdir: Path, env: dict[str, str]) -> bytes:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
            env=env,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(source.encode()), self.config.timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise ValueError(f"Rendering took longer than {self.config.timeout:g} seconds; simplify the figure.") from None
        if process.returncode != 0:
            # The model sees this, so it can fix its source; the temporary path means nothing to it
            detail = stderr.decode(errors="replace").replace(str(workdir), ".").strip()[-1000:]
            raise ValueError(f"{self.name} failed: {detail or f'exit status {process.returncode}'}")
        return stdout

    def _check_png(self, data: bytes) -> None:
        if not data.startswith(_PNG_MAGIC) or len(data) < 24:
            raise ValueError(f"{self.name} did not produce a PNG.")
        if len(data) > self.config.max_output_bytes:
            raise ValueError(f"The image is larger than {self.config.max_output_bytes} bytes; make it smaller.")
        width, height = struct.unpack(">II", data[16:24])
        if width * height > self.config.max_pixels:
            raise ValueError(f"The image is {width}x{height} pixels, more than {self.config.max_pixels} in total; make it smaller.")


class GraphvizRenderer(CommandRenderer):
    name = "graphviz"
    description = (
        "Graphviz DOT source (digraph or graph). Best for flowcharts, process and state diagrams, trees, "
        "org charts, and dependency graphs; the layout is automatic."
    )
    programs = ("dot",)
    # Attributes and HTML-label parts that make Graphviz read a file. Graphviz has no sandbox,
    # so the graph is checked after `dot -Tcanon` has resolved its quoting and concatenation.
    _FILE_ACCESS = re.compile(
        r"""(?<![\w"])"?(image|shapefile|imagepath|fontpath)"?\s*=|<\s*img\b|\b(fontname|face)\s*=\s*"?[^",\]>]*/""",
        re.IGNORECASE,
    )
    _REJECTED = "Images, shape files, and font paths are not allowed in the graph."

    def check(self, source: str) -> None:
        if self._FILE_ACCESS.search(source):
            raise ValueError(self._REJECTED)

    async def prepare(self, source: str, workdir: Path, env: dict[str, str]) -> str:
        # -Tcanon parses and rewrites the graph without laying it out, so it reads no images
        canonical = (await self._run([self.executable, "-Tcanon"], source, workdir, env)).decode(errors="replace")
        if self._FILE_ACCESS.search(canonical):
            raise ValueError(self._REJECTED)
        return canonical

    def command(self, workdir: Path) -> tuple[list[str], dict[str, str]]:
        return [self.executable, "-Tpng", "-Gdpi=144", "-Gbgcolor=white"], {}


class ImageMagickRenderer(CommandRenderer):
    name = "imagemagick"
    description = (
        "ImageMagick MVG drawing commands, such as viewbox, fill, stroke, stroke-width, font-size, rectangle, "
        "roundrectangle, circle, ellipse, line, polyline, polygon, and text. For simple custom drawings where you "
        "place every shape. Start with 'viewbox 0 0 W H' and 'fill white rectangle 0,0 W,H'."
    )
    programs = ("magick", "convert")
    # Primitives and syntax that read files or run programs: image composites, @file text,
    # url() patterns, and |command filenames.
    _FILE_ACCESS = re.compile(r"(^|[\s;])image\s|[\"'{]\s*@|url\s*\(|[\"'{]\s*\||\bfont\s+[\"']?[^\s\"']*/", re.IGNORECASE)
    _POLICY = """<policymap>
  <policy domain="resource" name="memory" value="256MiB"/>
  <policy domain="resource" name="map" value="512MiB"/>
  <policy domain="resource" name="disk" value="1GiB"/>
  <policy domain="resource" name="width" value="8KP"/>
  <policy domain="resource" name="height" value="8KP"/>
  <policy domain="resource" name="area" value="64MP"/>
  <policy domain="resource" name="time" value="{time}"/>
  <policy domain="delegate" rights="none" pattern="*"/>
  <policy domain="coder" rights="none" pattern="*"/>
  <policy domain="coder" rights="read" pattern="MVG"/>
  <policy domain="coder" rights="write" pattern="PNG"/>
  <policy domain="path" rights="none" pattern="@*"/>
</policymap>
"""

    def check(self, source: str) -> None:
        if self._FILE_ACCESS.search(source):
            raise ValueError("The image primitive, @file text, url() fills, |command names, and font paths are not allowed.")

    def command(self, workdir: Path) -> tuple[list[str], dict[str, str]]:
        config = workdir / "config"
        config.mkdir()
        (config / "policy.xml").write_text(self._POLICY.format(time=max(1, int(self.config.timeout))))
        return [self.executable, "mvg:-", "png:-"], {"MAGICK_CONFIGURE_PATH": str(config)}


class SvgRenderer(CommandRenderer):
    name = "svg"
    description = (
        "A complete SVG document with width and height set. For charts and free-form figures. External images, "
        "fonts, and stylesheets are not loaded; embed everything in the document."
    )
    programs = ("rsvg-convert",)
    # Entities and references to anything outside the document
    _EXTERNAL = re.compile(
        r"<!ENTITY|<!DOCTYPE[^>]*\b(SYSTEM|PUBLIC)\b|<xi:include|@import|(?<![\w-])href\s*=\s*[\"'](?!#|data:)|url\(\s*[\"']?(?!#)", re.IGNORECASE
    )

    def check(self, source: str) -> None:
        if self._EXTERNAL.search(source):
            raise ValueError("Entities and references to anything outside the document are not allowed; use only #ids and data: URLs.")

    def command(self, workdir: Path) -> tuple[list[str], dict[str, str]]:
        # Read from stdin, the document has no base location, so librsvg loads no other files
        return [self.executable, "--format=png", "--background-color=white"], {}


_RENDERERS: dict[str, type[CommandRenderer]] = {
    "graphviz": GraphvizRenderer,
    "imagemagick": ImageMagickRenderer,
    "svg": SvgRenderer,
}


def build_renderers(configs: list[RendererConfig]) -> list[CommandRenderer]:
    """Return a renderer for each config whose program is installed; log the others."""
    renderers = []
    for config in configs:
        renderer = _RENDERERS[config.kind]
        executable = renderer.find_executable(config)
        if executable is None:
            log.warning("Not offering the %s renderer: %s is not installed", config.kind, config.executable or " or ".join(renderer.programs))
            continue
        renderers.append(renderer(config, executable))
    return renderers
