import io
import json
import math
import multiprocessing
import os
import sys
import tempfile
import textwrap
from PIL import Image, ImageDraw, ImageFont

# Tuned for a 1 GB RAM VM
MAX_PROCESS_BYTES = 10 * 1024 * 1024        # 10 MB max input for Pillow processing
MAX_PASSTHROUGH_BYTES = 25 * 1024 * 1024    # 25 MB max input for direct GIF -> R2 pass-through
MAX_DISCORD_FALLBACK_BYTES = 8 * 1024 * 1024  # Safe cap when falling back to Discord file attachment
MAX_IMAGE_PIXELS = 25_000_000               # Prevent decompression bombs (~5000x5000)
MAX_STATIC_DIMENSION = 1280                 # Max longest edge for static images
MAX_ANIMATED_DIMENSION = 480                # Max longest edge for animated GIFs
MAX_ANIMATED_FRAMES = 80                    # Cap decoded frames (frame-skipping preserves timing)
MAX_COMPRESSION_PASSES = 4                  # Max downscale iterations during compression
TARGET_COMPRESSED_BYTES = 500 * 1024        # 500 KB target size for processed outputs
WORKER_TIMEOUT_SECONDS = 25                 # Hard timeout per Pillow subprocess job
WORKER_MEMORY_LIMIT_MB = 384                # Virtual memory cap (Linux RLIMIT_AS) inside worker


class ImageLimitError(Exception):
    """User-facing error raised when an image exceeds safe server limits."""


def is_gif_bytes(data: bytes) -> bool:
    """Fast magic-byte check without decoding the image."""
    return len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a")


def _fit_dimensions(width: int, height: int, max_dim: int) -> tuple[int, int]:
    longest = max(width, height)
    if longest <= max_dim:
        return width, height
    scale = max_dim / longest
    return max(1, int(width * scale)), max(1, int(height * scale))


def _sample_frame_indices(n_frames: int, max_frames: int) -> tuple[list[int], int]:
    if n_frames <= max_frames:
        return list(range(n_frames)), 1
    step = math.ceil(n_frames / max_frames)
    return list(range(0, n_frames, step)), step


def _load_caption_font(font_size: int):
    candidates = [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, font_size)
            except IOError:
                continue
    return ImageFont.load_default()


def compress_image_bytes(
    out_bytes: io.BytesIO,
    filename: str,
    is_animated: bool,
    max_size: int = TARGET_COMPRESSED_BYTES,
) -> io.BytesIO:
    """Iteratively downscale an image up to MAX_COMPRESSION_PASSES times to stay under max_size."""
    for _ in range(MAX_COMPRESSION_PASSES):
        if len(out_bytes.getvalue()) <= max_size:
            break

        out_bytes.seek(0)
        with Image.open(out_bytes) as base_img:
            if base_img.width < 100 or base_img.height < 100:
                break

            new_w = max(1, int(base_img.width * 0.8))
            new_h = max(1, int(base_img.height * 0.8))
            compressed_bytes = io.BytesIO()

            if is_animated or filename.endswith(".gif"):
                n_frames = getattr(base_img, "n_frames", 1)
                if n_frames > 1:
                    indices, step = _sample_frame_indices(n_frames, MAX_ANIMATED_FRAMES)
                    frames = []
                    durations = []
                    for frame_idx in indices:
                        base_img.seek(frame_idx)
                        durations.append(base_img.info.get("duration", 100) * step)
                        frame_copy = base_img.convert("RGB").resize((new_w, new_h), Image.LANCZOS)
                        frames.append(frame_copy)
                    frames[0].save(
                        compressed_bytes,
                        format="GIF",
                        save_all=True,
                        append_images=frames[1:],
                        duration=durations,
                        loop=0,
                        optimize=True,
                    )
                    del frames
                else:
                    frame_copy = base_img.convert("RGB").resize((new_w, new_h), Image.LANCZOS)
                    frame_copy.save(compressed_bytes, format="GIF", optimize=True)
            else:
                resized = base_img.convert("RGBA").resize((new_w, new_h), Image.LANCZOS)
                resized.save(compressed_bytes, format="PNG", optimize=True)

        compressed_bytes.seek(0)
        out_bytes = compressed_bytes

    out_bytes.seek(0)
    return out_bytes


def process_caption_image(img_bytes: bytes, text: str) -> tuple[io.BytesIO, str, bool]:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(img_bytes)) as base_img:
        n_frames = getattr(base_img, "n_frames", 1)
        is_animated = getattr(base_img, "is_animated", False) and n_frames > 1

        max_dim = MAX_ANIMATED_DIMENSION if is_animated else MAX_STATIC_DIMENSION
        width, height = _fit_dimensions(base_img.width, base_img.height, max_dim)

        font_size = max(15, min(100, int(width * 0.08)))
        font = _load_caption_font(font_size)

        avg_char_width = font_size * 0.6
        max_chars_per_line = max(1, int((width * 0.9) / avg_char_width))
        wrapped_text = textwrap.fill(text, width=max_chars_per_line)

        temp_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        bbox = temp_draw.multiline_textbbox((0, 0), wrapped_text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]

        padding = int(font_size * 0.5)
        bar_height = text_height + (padding * 2)
        x_pos = (width - text_width) / 2
        y_pos = padding

        out_bytes = io.BytesIO()

        if is_animated:
            indices, step = _sample_frame_indices(n_frames, MAX_ANIMATED_FRAMES)
            frames = []
            durations = []
            for frame_idx in indices:
                base_img.seek(frame_idx)
                durations.append(base_img.info.get("duration", 100) * step)

                frame_rgba = base_img.convert("RGBA")
                if frame_rgba.size != (width, height):
                    frame_rgba = frame_rgba.resize((width, height), Image.LANCZOS)

                final_img = Image.new("RGBA", (width, height + bar_height), "white")
                final_img.paste(frame_rgba, (0, bar_height), frame_rgba)

                draw = ImageDraw.Draw(final_img)
                draw.multiline_text((x_pos, y_pos), wrapped_text, fill="black", font=font, align="center")
                frames.append(final_img.convert("RGB"))

            frames[0].save(
                out_bytes,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=0,
                optimize=True,
            )
            del frames
            filename = "caption.gif"
        else:
            frame_rgba = base_img.convert("RGBA")
            if frame_rgba.size != (width, height):
                frame_rgba = frame_rgba.resize((width, height), Image.LANCZOS)

            final_img = Image.new("RGBA", (width, height + bar_height), "white")
            final_img.paste(frame_rgba, (0, bar_height), frame_rgba)

            draw = ImageDraw.Draw(final_img)
            draw.multiline_text((x_pos, y_pos), wrapped_text, fill="black", font=font, align="center")

            final_img.convert("RGB").save(out_bytes, format="PNG", optimize=True)
            filename = "caption.png"

    out_bytes.seek(0)
    out_bytes = compress_image_bytes(out_bytes, filename, is_animated)
    return out_bytes, filename, is_animated


def process_gif_image(img_bytes: bytes) -> tuple[io.BytesIO, str, bool]:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(img_bytes)) as base_img:
        n_frames = getattr(base_img, "n_frames", 1)
        is_animated = getattr(base_img, "is_animated", False) and n_frames > 1

        max_dim = MAX_ANIMATED_DIMENSION if is_animated else MAX_STATIC_DIMENSION
        width, height = _fit_dimensions(base_img.width, base_img.height, max_dim)

        out_bytes = io.BytesIO()
        if is_animated:
            indices, step = _sample_frame_indices(n_frames, MAX_ANIMATED_FRAMES)
            frames = []
            durations = []
            for frame_idx in indices:
                base_img.seek(frame_idx)
                durations.append(base_img.info.get("duration", 100) * step)
                frame_rgb = base_img.convert("RGB")
                if frame_rgb.size != (width, height):
                    frame_rgb = frame_rgb.resize((width, height), Image.LANCZOS)
                frames.append(frame_rgb)
            frames[0].save(
                out_bytes,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=0,
                optimize=True,
            )
            del frames
        else:
            frame_rgb = base_img.convert("RGB")
            if frame_rgb.size != (width, height):
                frame_rgb = frame_rgb.resize((width, height), Image.LANCZOS)
            frame_rgb.save(out_bytes, format="GIF", optimize=True)

    out_bytes.seek(0)
    out_bytes = compress_image_bytes(out_bytes, "image.gif", is_animated)
    return out_bytes, "image.gif", True


def _apply_memory_limit(limit_mb: int) -> None:
    """Enforce a virtual-memory cap inside the worker subprocess on Linux."""
    try:
        import resource

        limit_bytes = limit_mb * 1024 * 1024
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit_bytes = min(limit_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
    except (ImportError, ValueError, OSError):
        pass


def _worker_main(task: str, in_path: str, out_path: str, meta_path: str, text: str | None) -> None:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    _apply_memory_limit(WORKER_MEMORY_LIMIT_MB)

    try:
        with open(in_path, "rb") as f:
            img_bytes = f.read()

        if task == "caption":
            out_buf, filename, is_animated = process_caption_image(img_bytes, text or "")
        elif task == "gif":
            out_buf, filename, is_animated = process_gif_image(img_bytes)
        else:
            raise ValueError(f"Unknown image task: {task}")

        with open(out_path, "wb") as f:
            f.write(out_buf.getvalue())

        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"ok": True, "filename": filename, "is_animated": is_animated}, f)
    except MemoryError:
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"ok": False, "error": "Image required too much memory to process safely."}, f)
        sys.exit(2)
    except Image.DecompressionBombError:
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"ok": False, "error": "Image resolution is too large to process safely."}, f)
        sys.exit(2)
    except Exception as exc:
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"ok": False, "error": str(exc)}, f)
        sys.exit(1)


def run_image_task_isolated(
    task: str,
    img_bytes: bytes,
    text: str | None = None,
    timeout: int = WORKER_TIMEOUT_SECONDS,
) -> tuple[io.BytesIO, str, bool]:
    """Run Pillow work in a short-lived spawned subprocess with memory and timeout caps.

    Using a spawned subprocess guarantees:
      1. If Pillow hangs or runs out of memory, only the worker dies — the bot stays online.
      2. All decoded-frame RAM is returned immediately to the OS when the worker exits.
    """
    with tempfile.TemporaryDirectory(prefix="chai_img_") as tmpdir:
        in_path = os.path.join(tmpdir, "in.bin")
        out_path = os.path.join(tmpdir, "out.bin")
        meta_path = os.path.join(tmpdir, "meta.json")

        with open(in_path, "wb") as f:
            f.write(img_bytes)

        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_worker_main,
            args=(task, in_path, out_path, meta_path, text),
        )
        proc.start()
        proc.join(timeout=timeout)

        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2)
            if proc.is_alive():
                proc.kill()
                proc.join()
            raise ImageLimitError(
                f"Image processing timed out after {timeout}s — the file is too complex for this server."
            )

        meta = {}
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}

        if proc.exitcode == 0 and meta.get("ok") and os.path.exists(out_path):
            with open(out_path, "rb") as f:
                result_bytes = f.read()
            return io.BytesIO(result_bytes), meta["filename"], bool(meta["is_animated"])

        if meta.get("error"):
            raise ImageLimitError(meta["error"])

        if proc.exitcode is not None and proc.exitcode < 0:
            raise ImageLimitError("Image required too much memory to process safely.")

        raise ImageLimitError("Failed to process image safely.")
