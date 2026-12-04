"""Swiss-army CLI to create, edit, convert, and locally vectorize (SVG) images."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import click
import requests
import vtracer
from dotenv import load_dotenv
from PIL import Image
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openai/gpt-image-2.6-sunburst"
DEFAULT_API = "images"
DEFAULT_QUALITY = "high"
DEFAULT_COMPLEXITY = "high"
DEFAULT_OUTPUT_FORMAT = "png"
DEFAULT_TIMEOUT = 300
DEFAULT_JOBS = 4

DEFAULT_COLORMODE = "color"
DEFAULT_SPECKLE = 4
DEFAULT_COLOR_PRECISION = 6
DEFAULT_TRACE_MODE = "spline"

QUALITY_CHOICES = ("auto", "low", "medium", "high", "xhigh", "max")
COMPLEXITY_CHOICES = ("low", "medium", "high")
OUTPUT_FORMAT_CHOICES = ("png", "jpeg", "webp", "gif", "svg")
BACKGROUND_CHOICES = ("auto", "transparent", "opaque")
API_CHOICES = ("images", "chat")
COLORMODE_CHOICES = ("color", "binary")
TRACE_MODE_CHOICES = ("spline", "polygon", "pixel")

MIME_TO_EXTENSION = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}
FORMAT_TO_EXTENSION = {
    "png": ".png",
    "jpeg": ".jpg",
    "webp": ".webp",
    "gif": ".gif",
    "svg": ".svg",
}
FORMAT_TO_PILLOW = {
    "png": "PNG",
    "jpeg": "JPEG",
    "webp": "WEBP",
    "gif": "GIF",
}
PASSTHROUGH_MIME_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
HEIF_EXTENSIONS = {".heic", ".heif"}
KNOWN_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
    ".bmp",
    ".tif",
    ".tiff",
    ".avif",
    ".svg",
}


@dataclass(frozen=True)
class TraceOptions:
    colormode: str = DEFAULT_COLORMODE
    filter_speckle: int = DEFAULT_SPECKLE
    color_precision: int = DEFAULT_COLOR_PRECISION
    mode: str = DEFAULT_TRACE_MODE


@dataclass
class ImageJobResult:
    label: str
    saved_path: Path
    dimensions: tuple[int, int] | None
    cost: float | None
    assistant_text: str


def _open_raster_image(path: Path) -> Image.Image:
    """Load a raster image with Pillow, falling back to macOS sips for HEIC/HEIF."""
    try:
        with Image.open(path) as img:
            img.load()
            return img.copy()
    except Exception as pillow_error:
        if path.suffix.lower() in HEIF_EXTENSIONS and shutil.which("sips"):
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            try:
                result = subprocess.run(
                    ["sips", "-s", "format", "png", str(path), "--out", str(tmp_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0 and tmp_path.exists():
                    with Image.open(tmp_path) as converted:
                        converted.load()
                        return converted.copy()
            finally:
                tmp_path.unlink(missing_ok=True)
        raise click.ClickException(f"Could not read image '{path}': {pillow_error}") from pillow_error


def _convert_to_png_bytes(path: Path) -> bytes:
    """Convert any supported raster image file on disk to PNG bytes."""
    img = _open_raster_image(path)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _convert_raster_bytes(image_bytes: bytes, target_format: str) -> bytes:
    """Convert in-memory raster bytes to target_format (png, jpeg, webp, gif)."""
    pil_format = FORMAT_TO_PILLOW[target_format]
    with Image.open(BytesIO(image_bytes)) as img:
        if target_format == "jpeg" and img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            out_img = Image.alpha_composite(white, rgba).convert("RGB")
        else:
            out_img = img.copy()
        buf = BytesIO()
        save_kwargs: dict[str, Any] = {"format": pil_format}
        if target_format == "jpeg":
            save_kwargs["quality"] = 95
        out_img.save(buf, **save_kwargs)
        return buf.getvalue()


def _trace_raster_bytes_to_svg(
    image_bytes: bytes,
    trace: TraceOptions,
) -> tuple[bytes, tuple[int, int]]:
    """Vectorize in-memory raster image bytes into clean SVG bytes via vtracer."""
    with Image.open(BytesIO(image_bytes)) as img:
        rgba = img.convert("RGBA")
        dimensions = rgba.size

    if trace.colormode == "binary":
        alpha = rgba.getchannel("A")
        min_alpha, max_alpha = alpha.getextrema()
        white = Image.new("RGBA", dimensions, (255, 255, 255, 255))
        composited = Image.alpha_composite(white, rgba).convert("L")
        # If a light/white icon sits on a transparent background, compositing onto white
        # would erase it; fall back to tracing the alpha silhouette instead.
        if min_alpha < 250 and max_alpha > 5 and composited.getextrema()[0] > 240:
            prepared: Image.Image = Image.eval(alpha, lambda a: 0 if a >= 128 else 255).convert("RGB")
        else:
            prepared = composited.convert("RGB")
    else:
        prepared = rgba

    png_buf = BytesIO()
    prepared.save(png_buf, format="PNG")

    svg_text = vtracer.convert_raw_image_to_svg(
        png_buf.getvalue(),
        img_format="png",
        colormode=trace.colormode,
        hierarchical="stacked",
        mode=trace.mode,
        filter_speckle=trace.filter_speckle,
        color_precision=trace.color_precision,
        layer_difference=16,
        path_precision=2,
    )
    svg_text = re.sub(
        r'(<svg\b[^>]*?\bwidth="(\d+)"\s+height="(\d+)")(?![^>]*\bviewBox=)',
        r'\1 viewBox="0 0 \2 \3"',
        svg_text,
        count=1,
    )
    return svg_text.encode("utf-8"), dimensions


def _encode_image_data_url(path: Path) -> str:
    """Read an image file and return a base64 data URL suitable for OpenRouter."""
    mime, _ = mimetypes.guess_type(path.name)
    if mime in PASSTHROUGH_MIME_TYPES:
        raw = path.read_bytes()
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    png_bytes = _convert_to_png_bytes(path)
    encoded = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _downloads_dir() -> Path:
    directory = Path.home() / "Downloads"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _slugify_prompt(prompt: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", prompt.lower()).strip("_")
    if not slug:
        return "generated"
    if len(slug) <= max_len:
        return slug
    trimmed = slug[:max_len].rsplit("_", 1)[0]
    return trimmed or slug[:max_len]


def _reserve_unique_path(directory: Path, stem: str, extension: str) -> Path:
    """Atomically reserve a non-colliding output file path in directory."""
    index = 0
    while True:
        suffix = f"_{index}" if index else ""
        candidate = directory / f"{stem}{suffix}{extension}"
        try:
            with candidate.open("xb"):
                pass
            return candidate
        except FileExistsError:
            index += 1


def _reserve_unique_dir(parent: Path, base_name: str) -> Path:
    """Atomically reserve a non-colliding subfolder inside parent."""
    parent.mkdir(parents=True, exist_ok=True)
    index = 0
    while True:
        suffix = f"_{index}" if index else ""
        candidate = parent / f"{base_name}{suffix}"
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            index += 1


def _write_output_bytes(
    data: bytes,
    stem: str,
    extension: str,
    *,
    output_dir: Path,
    explicit_file: Path | None = None,
) -> Path:
    """Write output bytes to explicit_file or a unique file in output_dir."""
    if explicit_file is not None:
        target = explicit_file
        if target.suffix.lower() != extension:
            target = target.with_suffix(extension)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.flush()
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        tmp_path.replace(target)
        return target

    output_dir.mkdir(parents=True, exist_ok=True)
    target = _reserve_unique_path(output_dir, stem, extension)
    try:
        target.write_bytes(data)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _looks_like_missing_image_arg(raw: str) -> bool:
    """Detect typos like `img missing.png "prompt"` so they don't become prompts."""
    if not raw or any(ch.isspace() for ch in raw):
        return False
    return Path(raw).suffix.lower() in KNOWN_IMAGE_EXTENSIONS


def _parse_images_and_prompt(
    args: tuple[str, ...],
    prompt_option: str | None,
) -> tuple[list[Path], str | None]:
    """Split positional arguments into (image_paths, optional prompt_text)."""
    if prompt_option is not None:
        prompt_text = prompt_option.strip()
        if not prompt_text:
            raise click.ClickException("Prompt cannot be empty.")
        images: list[Path] = []
        for raw in args:
            candidate = Path(raw)
            if candidate.is_dir():
                raise click.ClickException(f"Expected an image file, got a directory: '{raw}'")
            if not candidate.is_file():
                raise click.ClickException(f"Image file not found: '{raw}'")
            images.append(candidate)
        return images, prompt_text

    if not args:
        raise click.ClickException(
            "Pass a prompt to create an image, or image path(s) to edit/vectorize."
        )

    images = []
    prompt_index = 0
    for index, raw in enumerate(args):
        candidate = Path(raw)
        if candidate.is_dir():
            raise click.ClickException(f"Expected an image file, got a directory: '{raw}'")
        if candidate.is_file():
            images.append(candidate)
            prompt_index = index + 1
        elif _looks_like_missing_image_arg(raw):
            raise click.ClickException(f"Image file not found: '{raw}'")
        else:
            break

    trailing = " ".join(args[prompt_index:]).strip()
    return images, (trailing if trailing else None)


def _build_image_part(path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    return {
        "type": "image_url",
        "image_url": {"url": f"<image:{path}>" if dry_run else _encode_image_data_url(path)},
    }


def _build_payload(
    *,
    api: str,
    model: str,
    prompt: str,
    source_image: Path | None,
    reference_paths: tuple[Path, ...],
    quality: str | None,
    complexity: str | None,
    api_output_format: str,
    aspect_ratio: str | None,
    background: str | None,
    dry_run: bool = False,
    preencoded_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    image_parts: list[dict[str, Any]] = []
    if source_image is not None:
        image_parts.append(_build_image_part(source_image, dry_run=dry_run))
    if preencoded_refs is not None:
        image_parts.extend(preencoded_refs)
    else:
        image_parts.extend(_build_image_part(p, dry_run=dry_run) for p in reference_paths)

    if api == "images":
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "output_format": api_output_format,
        }
        if image_parts:
            payload["input_references"] = image_parts
        if quality:
            payload["quality"] = quality
        if complexity:
            payload["complexity"] = complexity
        if aspect_ratio:
            payload["aspect_ratio"] = aspect_ratio
        if background:
            payload["background"] = background
        return payload

    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}, *image_parts]
    payload = {
        "model": model,
        "modalities": ["image", "text"],
        "messages": [{"role": "user", "content": content}],
    }
    if complexity:
        payload["reasoning"] = {"effort": complexity}
    if aspect_ratio:
        payload["image_config"] = {"aspect_ratio": aspect_ratio}
    return payload


def _extract_image_from_response(api: str, reply: dict[str, Any]) -> tuple[bytes, str, str]:
    """Return (image_bytes, mime_type, assistant_text) from an OpenRouter response."""
    if "error" in reply:
        raise click.ClickException(f"OpenRouter error: {json.dumps(reply['error'])[:2000]}")

    if api == "images":
        items = reply.get("data") or []
        if not items:
            raise click.ClickException("OpenRouter Images API returned no images.")
        first = items[0]
        b64_data = first.get("b64_json")
        if not b64_data:
            image_url = first.get("url")
            if image_url:
                resp = requests.get(image_url, timeout=60)
                resp.raise_for_status()
                mime = resp.headers.get("Content-Type", "image/png").split(";")[0].strip()
                return resp.content, mime, ""
            raise click.ClickException("OpenRouter Images API returned neither b64_json nor url.")
        mime = first.get("media_type") or "image/png"
        return base64.b64decode(b64_data), mime, ""

    choices = reply.get("choices") or []
    if not choices:
        raise click.ClickException("OpenRouter returned no choices.")
    message = choices[0].get("message") or {}
    text = message.get("content") or ""
    images = message.get("images") or []
    if not images:
        raise click.ClickException(f"Model returned no image. Text reply: {str(text)[:1000]}")
    url = images[0]["image_url"]["url"]
    header, _, b64_data = url.partition(",")
    if not b64_data:
        raise click.ClickException("Model returned an unexpected image URL format.")
    mime = header[5:].split(";")[0] if header.startswith("data:") else "image/png"
    return base64.b64decode(b64_data), mime, str(text)


def _image_dimensions(image_bytes: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            return img.size
    except Exception:
        return None


def _run_openrouter_job(
    *,
    label: str,
    output_stem: str,
    source_image: Path | None,
    references: tuple[Path, ...],
    preencoded_refs: list[dict[str, Any]],
    endpoint: str,
    api_key: str,
    api: str,
    model: str,
    prompt: str,
    quality: str | None,
    complexity: str | None,
    target_format: str,
    trace: TraceOptions,
    aspect_ratio: str | None,
    background: str | None,
    timeout: int,
    output_dir: Path,
    explicit_file: Path | None = None,
) -> ImageJobResult:
    api_output_format = "png" if target_format == "svg" else target_format
    payload = _build_payload(
        api=api,
        model=model,
        prompt=prompt,
        source_image=source_image,
        reference_paths=references,
        quality=quality,
        complexity=complexity,
        api_output_format=api_output_format,
        aspect_ratio=aspect_ratio,
        background=background,
        preencoded_refs=preencoded_refs,
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        response = requests.post(endpoint, headers=headers, json=payload, timeout=timeout)
    except requests.Timeout as exc:
        raise click.ClickException(
            f"OpenRouter request timed out after {timeout}s. Retry with a larger --timeout."
        ) from exc
    except requests.RequestException as exc:
        raise click.ClickException(f"OpenRouter request failed: {exc}") from exc

    if not response.ok:
        detail = response.text[:2000].strip()
        raise click.ClickException(f"OpenRouter HTTP {response.status_code}: {detail}")

    try:
        reply = response.json()
    except ValueError as exc:
        raise click.ClickException(
            f"OpenRouter returned non-JSON response: {response.text[:500]}"
        ) from exc

    image_bytes, mime, assistant_text = _extract_image_from_response(api, reply)

    if target_format == "svg":
        out_bytes, dimensions = _trace_raster_bytes_to_svg(image_bytes, trace)
        extension = ".svg"
    else:
        extension = MIME_TO_EXTENSION.get(mime)
        if extension is None:
            raise click.ClickException(f"Unsupported output image MIME type: {mime}")
        # Chat API models typically return PNG regardless of --format; convert locally if needed.
        desired_ext = FORMAT_TO_EXTENSION[target_format]
        if extension != desired_ext:
            out_bytes = _convert_raster_bytes(image_bytes, target_format)
            extension = desired_ext
        else:
            out_bytes = image_bytes
        dimensions = _image_dimensions(out_bytes)

    saved_path = _write_output_bytes(
        out_bytes,
        output_stem,
        extension,
        output_dir=output_dir,
        explicit_file=explicit_file,
    )
    return ImageJobResult(
        label=label,
        saved_path=saved_path,
        dimensions=dimensions,
        cost=(reply.get("usage") or {}).get("cost"),
        assistant_text=assistant_text,
    )


def _run_local_convert_job(
    *,
    source: Path,
    target_format: str,
    trace: TraceOptions,
    output_dir: Path,
    explicit_file: Path | None = None,
) -> ImageJobResult:
    if source.suffix.lower() == ".svg":
        raise click.ClickException(
            f"'{source.name}' is already an SVG. Pass a raster image to trace or a prompt to create/edit."
        )
    png_bytes = _convert_to_png_bytes(source)
    if target_format == "svg":
        out_bytes, dimensions = _trace_raster_bytes_to_svg(png_bytes, trace)
        extension = ".svg"
    else:
        out_bytes = (
            png_bytes
            if target_format == "png"
            else _convert_raster_bytes(png_bytes, target_format)
        )
        dimensions = _image_dimensions(out_bytes)
        extension = FORMAT_TO_EXTENSION[target_format]

    saved_path = _write_output_bytes(
        out_bytes,
        source.stem,
        extension,
        output_dir=output_dir,
        explicit_file=explicit_file,
    )
    return ImageJobResult(
        label=source.name,
        saved_path=saved_path,
        dimensions=dimensions,
        cost=None,
        assistant_text="",
    )


def _resolve_batch_output_dir(output: Path | None, prefix: str) -> tuple[Path, bool]:
    if output is not None:
        if output.exists() and not output.is_dir():
            raise click.ClickException(
                f"When saving multiple outputs, --output must be a directory: '{output}'"
            )
        output.mkdir(parents=True, exist_ok=True)
        return output, False
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return _reserve_unique_dir(_downloads_dir(), f"{prefix}_{stamp}"), True


def _resolve_single_output(output: Path | None) -> tuple[Path, Path | None]:
    if output is not None and output.is_dir():
        return output, None
    if output is not None:
        return output.parent, output
    return _downloads_dir(), None


@click.command()
@click.argument("args", nargs=-1, required=False, metavar="[IMAGES...] [PROMPT]")
@click.option(
    "--prompt",
    "-p",
    "prompt_option",
    default=None,
    help="Create/edit prompt (optional; otherwise taken from trailing positional args).",
)
@click.option(
    "--ref",
    "-r",
    "references",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    help="Reference image(s) included with OpenRouter create/edit requests.",
)
@click.option(
    "--model",
    "-m",
    default=DEFAULT_MODEL,
    show_default=True,
    help="OpenRouter image model ID.",
)
@click.option(
    "--api",
    type=click.Choice(API_CHOICES, case_sensitive=False),
    default=DEFAULT_API,
    show_default=True,
    help="OpenRouter endpoint: 'images' (/api/v1/images) or 'chat' (/api/v1/chat/completions).",
)
@click.option(
    "--quality",
    "-q",
    type=click.Choice(QUALITY_CHOICES, case_sensitive=False),
    default=DEFAULT_QUALITY,
    show_default=True,
    help="Rendering quality tier (for the Images API).",
)
@click.option(
    "--complexity",
    type=click.Choice(COMPLEXITY_CHOICES, case_sensitive=False),
    default=DEFAULT_COMPLEXITY,
    show_default=True,
    help="Pre-render planning/thinking level ('complexity' for Images API, reasoning effort for Chat API).",
)
@click.option(
    "--format",
    "-f",
    "output_format",
    type=click.Choice(OUTPUT_FORMAT_CHOICES, case_sensitive=False),
    default=None,
    help="Output format: png, jpeg, webp, gif, or svg (defaults to png for create/edit).",
)
@click.option(
    "--svg",
    "svg_flag",
    is_flag=True,
    help="Shorthand for --format svg (traces raster output locally into an SVG via vtracer).",
)
@click.option(
    "--aspect-ratio",
    "-a",
    default=None,
    help="Optional aspect ratio (e.g. 1:1, 16:9, 4:5, auto).",
)
@click.option(
    "--background",
    type=click.Choice(BACKGROUND_CHOICES, case_sensitive=False),
    default=None,
    help="Optional background mode for the Images API (auto, transparent, opaque).",
)
@click.option(
    "--count",
    "-n",
    type=click.IntRange(1, 32),
    default=1,
    show_default=True,
    help="Number of images to generate when creating from a prompt.",
)
@click.option(
    "--colormode",
    type=click.Choice(COLORMODE_CHOICES, case_sensitive=False),
    default=DEFAULT_COLORMODE,
    show_default=True,
    help="Local SVG tracer palette mode ('color' or 'binary' silhouette).",
)
@click.option(
    "--speckle",
    type=click.IntRange(0, 128),
    default=DEFAULT_SPECKLE,
    show_default=True,
    help="Local SVG tracer speckle filter threshold (higher drops smaller artifacts).",
)
@click.option(
    "--colors",
    "color_precision",
    type=click.IntRange(1, 8),
    default=DEFAULT_COLOR_PRECISION,
    show_default=True,
    help="Local SVG tracer color precision (1-8 significant bits per channel).",
)
@click.option(
    "--trace-mode",
    type=click.Choice(TRACE_MODE_CHOICES, case_sensitive=False),
    default=DEFAULT_TRACE_MODE,
    show_default=True,
    help="Local SVG curve fitting mode.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    default=None,
    help="Output file path (single result) or output folder (batch). Defaults to ~/Downloads.",
)
@click.option(
    "--jobs",
    "-j",
    type=click.IntRange(1, 32),
    default=DEFAULT_JOBS,
    show_default=True,
    help="Maximum parallel workers for batch operations.",
)
@click.option(
    "--timeout",
    type=int,
    default=DEFAULT_TIMEOUT,
    show_default=True,
    help="HTTP request timeout in seconds per OpenRouter call.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the planned operation / OpenRouter payload and exit.",
)
def main(
    args: tuple[str, ...],
    prompt_option: str | None,
    references: tuple[Path, ...],
    model: str,
    api: str,
    quality: str,
    complexity: str,
    output_format: str | None,
    svg_flag: bool,
    aspect_ratio: str | None,
    background: str | None,
    count: int,
    colormode: str,
    speckle: int,
    color_precision: int,
    trace_mode: str,
    output: Path | None,
    jobs: int,
    timeout: int,
    dry_run: bool,
) -> None:
    """Create, edit, convert, or locally vectorize (SVG) images.

    \b
    Modes:
      1. Create (prompt, no input images): generates via OpenRouter -> ~/Downloads/<slug>.<ext>
      2. Edit   (image(s) + prompt):       edits via OpenRouter     -> ~/Downloads/<stem>_edited.<ext>
      3. Trace  (image(s) + --svg, no prompt): local vtracer SVG    -> ~/Downloads/<stem>.svg (no API call)

    Add --svg (or -f svg) to any create or edit command to generate/edit with the raster
    model (leaving your prompt untouched) and trace the result locally into a clean SVG.

    \b
    Examples:
      img "Minimalist flat orange rocket icon on white background"
      img "Minimalist flat orange rocket icon" --svg --background transparent
      img logo.png --svg
      img photo.png "Make the sky a dramatic golden sunset"
      img *.jpg -p "Remove the background" --background transparent -j 6
    """
    load_dotenv()

    if svg_flag and output_format is not None and output_format.lower() != "svg":
        raise click.ClickException(
            f"Conflicting format options: --svg cannot be combined with --format {output_format}."
        )

    explicit_format = "svg" if svg_flag else (output_format.lower() if output_format else None)
    # Infer format from explicit single-file --output suffix (e.g. -o icon.svg) if not otherwise set.
    if explicit_format is None and output is not None and not output.is_dir():
        ext_map = {v: k for k, v in FORMAT_TO_EXTENSION.items()}
        inferred = ext_map.get(output.suffix.lower())
        if inferred is not None:
            explicit_format = inferred

    images, prompt_text = _parse_images_and_prompt(args, prompt_option)

    if images and count > 1:
        raise click.ClickException(
            "--count / -n is only supported when creating new images without input files."
        )

    trace = TraceOptions(
        colormode=colormode.lower(),
        filter_speckle=speckle,
        color_precision=color_precision,
        mode=trace_mode.lower(),
    )
    console = Console()

    # Mode 3: Local vectorize / format conversion (input image(s), no prompt).
    if prompt_text is None:
        if not images:
            raise click.ClickException(
                "Pass a prompt to create an image, or image path(s) to edit/vectorize."
            )
        if references:
            raise click.ClickException("--ref requires a prompt for OpenRouter create/edit.")
        if explicit_format is None:
            raise click.ClickException(
                f"Missing prompt. Pass a prompt to edit '{images[0].name}', "
                "or pass --svg / --format <fmt> to convert locally."
            )

        target_format = explicit_format
        is_batch = len(images) > 1
        action_word = "Vectorizing" if target_format == "svg" else f"Converting to {target_format}"

        if dry_run:
            target_hint = (
                str(output)
                if output is not None
                else ("~/Downloads/img_<timestamp>/" if is_batch else "~/Downloads/")
            )
            console.print(
                f"[cyan]Local {target_format.upper()} ({len(images)} image(s)) -> {target_hint}[/cyan]"
            )
            if target_format == "svg":
                console.print(
                    f"[dim]vtracer: colormode={trace.colormode} | mode={trace.mode} | "
                    f"speckle={trace.filter_speckle} | colors={trace.color_precision}[/dim]"
                )
            for idx, img_path in enumerate(images, start=1):
                console.print(f"  {idx}. {img_path}")
            return

        if not is_batch:
            output_dir, explicit_file = _resolve_single_output(output)
            with console.status(f"[bold cyan]{action_word} {images[0].name}...[/bold cyan]"):
                result = _run_local_convert_job(
                    source=images[0],
                    target_format=target_format,
                    trace=trace,
                    output_dir=output_dir,
                    explicit_file=explicit_file,
                )
            console.print(f"[bold green]Saved:[/bold green] {result.saved_path}")
            if result.dimensions:
                console.print(
                    f"[dim]local {target_format} | size={result.dimensions[0]}x{result.dimensions[1]}[/dim]"
                )
            return

        output_dir, created_subfolder = _resolve_batch_output_dir(output, "img")
        workers = min(jobs, len(images))
        console.print(
            f"[cyan]{action_word} {len(images)} images ({workers} parallel) -> {output_dir}[/cyan]"
        )
        _execute_batch(
            console=console,
            task_label=action_word,
            items=images,
            workers=workers,
            output_dir=output_dir,
            created_subfolder=created_subfolder,
            submit_fn=lambda executor, src: executor.submit(
                _run_local_convert_job,
                source=src,
                target_format=target_format,
                trace=trace,
                output_dir=output_dir,
            ),
            item_name=lambda src: src.name,
        )
        return

    # Mode 1 (Create) & Mode 2 (Edit): OpenRouter generation/editing (+ optional local SVG trace).
    target_format = explicit_format or DEFAULT_OUTPUT_FORMAT
    api = api.lower()
    quality_val = quality.lower() if quality else None
    complexity_val = complexity.lower() if complexity else None
    background_val = background.lower() if background else None
    endpoint = f"{BASE_URL}/{'images' if api == 'images' else 'chat/completions'}"
    is_create = len(images) == 0
    total_jobs = count if is_create else len(images)
    is_batch = total_jobs > 1

    if dry_run:
        console.print(f"[cyan]POST {endpoint}[/cyan]")
        mode_desc = f"create (count={count})" if is_create else f"edit ({len(images)} image(s))"
        trace_desc = (
            f" + local vtracer -> SVG (colormode={trace.colormode}, mode={trace.mode}, "
            f"speckle={trace.filter_speckle}, colors={trace.color_precision})"
            if target_format == "svg"
            else ""
        )
        target_hint = (
            str(output)
            if output is not None
            else ("~/Downloads/img_<timestamp>/" if is_batch else "~/Downloads/")
        )
        console.print(f"[dim]Mode: {mode_desc}{trace_desc} | output={target_hint}[/dim]")
        for idx, img_path in enumerate(images, start=1):
            console.print(f"  {idx}. {img_path}")
        sample_payload = _build_payload(
            api=api,
            model=model,
            prompt=prompt_text,
            source_image=None if is_create else images[0],
            reference_paths=references,
            quality=quality_val,
            complexity=complexity_val,
            api_output_format="png" if target_format == "svg" else target_format,
            aspect_ratio=aspect_ratio,
            background=background_val,
            dry_run=True,
        )
        console.print_json(data=sample_payload)
        return

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise click.ClickException("Set OPENROUTER_API_KEY in your environment.")

    preencoded_refs = [_build_image_part(ref) for ref in references]
    trace_note = " + tracing SVG" if target_format == "svg" else ""

    if not is_batch:
        output_dir, explicit_file = _resolve_single_output(output)
        source_image = None if is_create else images[0]
        output_stem = (
            _slugify_prompt(prompt_text) if is_create else f"{images[0].stem}_edited"
        )
        action = "Creating" if is_create else "Editing"
        with console.status(f"[bold cyan]{action} image with {model}{trace_note}...[/bold cyan]"):
            result = _run_openrouter_job(
                label=output_stem if is_create else images[0].name,
                output_stem=output_stem,
                source_image=source_image,
                references=references,
                preencoded_refs=preencoded_refs,
                endpoint=endpoint,
                api_key=api_key,
                api=api,
                model=model,
                prompt=prompt_text,
                quality=quality_val,
                complexity=complexity_val,
                target_format=target_format,
                trace=trace,
                aspect_ratio=aspect_ratio,
                background=background_val,
                timeout=timeout,
                output_dir=output_dir,
                explicit_file=explicit_file,
            )

        console.print(f"[bold green]Saved:[/bold green] {result.saved_path}")
        details = [f"model={model}"]
        if target_format == "svg":
            details.append("traced=vtracer")
        if result.dimensions:
            details.append(f"size={result.dimensions[0]}x{result.dimensions[1]}")
        if result.cost is not None:
            details.append(f"cost=${result.cost:.4f}")
        console.print(f"[dim]{' | '.join(details)}[/dim]")
        if result.assistant_text.strip():
            console.print(result.assistant_text.strip())
        return

    output_dir, created_subfolder = _resolve_batch_output_dir(output, "img")
    workers = min(jobs, total_jobs)

    if is_create:
        slug = _slugify_prompt(prompt_text)
        indices = list(range(1, count + 1))
        console.print(
            f"[cyan]Creating {count} images with {model}{trace_note} "
            f"({workers} parallel) -> {output_dir}[/cyan]"
        )
        _execute_batch(
            console=console,
            task_label="Creating images",
            items=indices,
            workers=workers,
            output_dir=output_dir,
            created_subfolder=created_subfolder,
            submit_fn=lambda executor, idx: executor.submit(
                _run_openrouter_job,
                label=f"#{idx}",
                output_stem=f"{slug}_{idx}",
                source_image=None,
                references=references,
                preencoded_refs=preencoded_refs,
                endpoint=endpoint,
                api_key=api_key,
                api=api,
                model=model,
                prompt=prompt_text,
                quality=quality_val,
                complexity=complexity_val,
                target_format=target_format,
                trace=trace,
                aspect_ratio=aspect_ratio,
                background=background_val,
                timeout=timeout,
                output_dir=output_dir,
            ),
            item_name=lambda idx: f"#{idx}",
        )
        return

    console.print(
        f"[cyan]Editing {len(images)} images with {model}{trace_note} "
        f"({workers} parallel) -> {output_dir}[/cyan]"
    )
    _execute_batch(
        console=console,
        task_label="Editing images",
        items=images,
        workers=workers,
        output_dir=output_dir,
        created_subfolder=created_subfolder,
        submit_fn=lambda executor, src: executor.submit(
            _run_openrouter_job,
            label=src.name,
            output_stem=f"{src.stem}_edited",
            source_image=src,
            references=references,
            preencoded_refs=preencoded_refs,
            endpoint=endpoint,
            api_key=api_key,
            api=api,
            model=model,
            prompt=prompt_text,
            quality=quality_val,
            complexity=complexity_val,
            target_format=target_format,
            trace=trace,
            aspect_ratio=aspect_ratio,
            background=background_val,
            timeout=timeout,
            output_dir=output_dir,
        ),
        item_name=lambda src: src.name,
    )


def _execute_batch(
    *,
    console: Console,
    task_label: str,
    items: list[Any],
    workers: int,
    output_dir: Path,
    created_subfolder: bool,
    submit_fn: Any,
    item_name: Any,
) -> None:
    succeeded: list[ImageJobResult] = []
    failed: list[tuple[str, str]] = []

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(task_label, total=len(items))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_item = {submit_fn(executor, item): item for item in items}
            for future in as_completed(future_to_item):
                item = future_to_item[future]
                name = item_name(item)
                try:
                    result = future.result()
                except Exception as exc:
                    message = (
                        exc.format_message()
                        if isinstance(exc, click.ClickException)
                        else str(exc)
                    )
                    failed.append((name, message))
                    progress.console.print(f"[red]✗[/red] {name}: {message}")
                else:
                    succeeded.append(result)
                    meta = []
                    if result.dimensions:
                        meta.append(f"{result.dimensions[0]}x{result.dimensions[1]}")
                    if result.cost is not None:
                        meta.append(f"${result.cost:.4f}")
                    suffix = f" [dim]({', '.join(meta)})[/dim]" if meta else ""
                    progress.console.print(
                        f"[green]✓[/green] {name} -> {result.saved_path.name}{suffix}"
                    )
                progress.advance(task_id)

    if not succeeded and created_subfolder:
        try:
            output_dir.rmdir()
        except OSError:
            pass

    total_cost = sum(r.cost for r in succeeded if r.cost is not None)
    has_cost = any(r.cost is not None for r in succeeded)
    summary_parts = [f"{len(succeeded)}/{len(items)} succeeded"]
    if has_cost:
        summary_parts.append(f"total cost=${total_cost:.4f}")
    if succeeded:
        summary_parts.append(f"folder={output_dir}")
    console.print(f"[bold]{' | '.join(summary_parts)}[/bold]")

    if failed:
        raise click.ClickException(f"{len(failed)} of {len(items)} job(s) failed.")


if __name__ == "__main__":
    main()
