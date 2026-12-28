"""Model-invoked local image inspection following Codex's detail and cache rules."""
from __future__ import annotations

from io import BytesIO
import math
import struct

from .. import images
from ..tool_errors import ToolError, tool_failure

# Codex-aligned image limits:
# - Raw file guard: 20 MiB (common API upload ceiling).
# - Decoded pixel guard: 10,240,000 pixels (10,000 patches of 32x32).
# - high detail: max edge 2048 px, max 2,500 patches (~2.56M px).
# - original detail: max edge 6000 px, max 10,000 patches (~10.24M px).
MAX_VIEW_BYTES = 20 * 1024 * 1024
PATCH_SIZE = 32
MAX_DECODED_PIXELS = 10_240_000
DETAIL_LIMITS = {
    "high": (2048, 2500),
    "original": (6000, 10_000),
}


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return (width, height) if width > 0 and height > 0 else None


_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})
_JPEG_STANDALONE = frozenset({0x01, 0xD8, 0xD9, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7})


def _next_jpeg_marker(data: bytes, index: int) -> tuple[int, int] | None:
    size = len(data)
    while index < size and data[index] == 0xFF:
        index += 1
    if index >= size:
        return None
    return data[index], index + 1


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return None
    index, size = 2, len(data)
    while index + 1 < size:
        found = _next_jpeg_marker(data, index)
        if found is None:
            return None
        marker, index = found
        if marker in _JPEG_STANDALONE:
            continue
        if index + 2 > size:
            return None
        length = struct.unpack(">H", data[index:index + 2])[0]
        if length < 2 or index + length > size:
            return None
        if marker in _JPEG_SOF_MARKERS and length >= 7:
            height, width = struct.unpack(">HH", data[index + 3:index + 7])
            return (width, height) if width > 0 and height > 0 else None
        index += length
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return (width, height) if width > 0 and height > 0 else None
    return None


def parse_dimensions(data: bytes, media_type: str) -> tuple[int, int] | None:
    if media_type == "image/png":
        return _png_dimensions(data)
    if media_type == "image/jpeg":
        return _jpeg_dimensions(data)
    if media_type == "image/webp":
        return _webp_dimensions(data)
    return None


def patch_tokens(width: int | None, height: int | None) -> int:
    if not width or not height:
        return images.TOKENS_PER_IMAGE
    patches = math.ceil(width / PATCH_SIZE) * math.ceil(height / PATCH_SIZE)
    return max(256, min(10_000, patches))


def _target_dimensions(width: int, height: int, detail: str) -> tuple[int, int] | None:
    max_edge, max_patches = DETAIL_LIMITS[detail]
    scale = 1.0
    longest = max(width, height)
    if longest > max_edge:
        scale = min(scale, max_edge / longest)
    patches = math.ceil((width * scale) / PATCH_SIZE) * math.ceil((height * scale) / PATCH_SIZE)
    if patches > max_patches:
        scale *= math.sqrt(max_patches / patches)
    if scale >= 1.0:
        return None
    new_w = max(1, int(width * scale))
    new_h = max(1, int(height * scale))
    while math.ceil(new_w / PATCH_SIZE) * math.ceil(new_h / PATCH_SIZE) > max_patches and (new_w > 1 or new_h > 1):
        new_w = max(1, int(new_w * 0.95))
        new_h = max(1, int(new_h * 0.95))
    return new_w, new_h


def _resize_with_pillow(data: bytes, media_type: str, target: tuple[int, int]) -> tuple[bytes, str] | None:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    with Image.open(BytesIO(data)) as loaded:
        img = ImageOps.exif_transpose(loaded) if media_type == "image/jpeg" else loaded
        resized = img.resize(target, Image.Resampling.LANCZOS)
        out = BytesIO()
        if media_type == "image/png":
            resized.save(out, format="PNG", optimize=True)
            return out.getvalue(), "image/png"
        if resized.mode not in ("RGB", "L"):
            resized = resized.convert("RGB")
        resized.save(out, format="JPEG", quality=90)
        return out.getvalue(), "image/jpeg"


def prepare_view_image(data: bytes, detail: str) -> tuple[bytes, str, dict]:
    if detail not in DETAIL_LIMITS:
        raise ToolError("detail must be 'high' or 'original'.")
    try:
        media_type = images.mime(data, max_bytes=MAX_VIEW_BYTES)
    except ValueError as error:
        raise ToolError(str(error), "UNSUPPORTED_FILE") from error
    if not media_type.startswith("image/"):
        raise ToolError("view_image only supports PNG, JPEG, or WebP image files.", "UNSUPPORTED_FILE")
    dims = parse_dimensions(data, media_type)
    if dims is not None and dims[0] * dims[1] > MAX_DECODED_PIXELS:
        raise ToolError("Image exceeds the 10.24M pixel limit.", "MEDIA_TOO_LARGE")
    source_w, source_h = dims or (None, None)
    width, height = source_w, source_h
    resized = False
    final_data, final_mime = data, media_type
    if dims is not None and (target := _target_dimensions(dims[0], dims[1], detail)) is not None:
        if encoded := _resize_with_pillow(data, media_type, target):
            final_data, final_mime = encoded
            width, height = target
            resized = True
    meta = {
        "mime": final_mime, "bytes": len(final_data), "detail": detail,
        "width": width, "height": height, "resized": resized,
        "estimated_tokens": patch_tokens(width, height),
    }
    if resized and source_w and source_h:
        meta["source_width"] = source_w
        meta["source_height"] = source_h
    return final_data, final_mime, meta


def _image_failure(message, code):
    if code == 'MEDIA_TOO_LARGE':
        return tool_failure(code, message, max_bytes=MAX_VIEW_BYTES, max_pixels=MAX_DECODED_PIXELS,
                            next_action='Choose a smaller image (at most 20 MiB and 10.24M pixels).')
    return tool_failure(code, message, next_action='Select a regular PNG, JPEG or WebP image.')


class VisionTools:
    vision_config = None
    vision_mode = "auto"

    @property
    def vision_enabled(self) -> bool:
        if self.vision_config is None:
            return False
        return images.supported(self.vision_config, self.vision_mode)

    def bind_vision(self, config, mode: str = "auto") -> None:
        self.vision_config = config
        self.vision_mode = mode

    def _view_image(self, path: str, detail: str = "high") -> dict:
        if not self.vision_enabled:
            raise ToolError("Image viewing is unavailable for the current model or vision setting.", "PERMISSION_DENIED")
        if self.session is None or self.vision_config is None:
            raise ToolError("No active session for image viewing.", "EXECUTION_FAILED")
        target = self._path(path, read_only=True)
        if not target.exists():
            raise ToolError("Image file does not exist.", "NOT_FOUND")
        if not target.is_file() or target.is_symlink():
            return _image_failure("Image path must be a regular file.", "UNSUPPORTED_FILE")
        with target.open("rb") as stream:
            raw = stream.read(MAX_VIEW_BYTES + 1)
        if len(raw) > MAX_VIEW_BYTES:
            return _image_failure("Image exceeds the 20 MiB size limit.", "MEDIA_TOO_LARGE")
        try:
            final_data, final_mime, meta = prepare_view_image(raw, detail)
        except ToolError as error:
            return _image_failure(str(error), error.code)
        ref = images.snapshot_one(self.session, self.vision_config, final_data, max_bytes=MAX_VIEW_BYTES)
        rel = self._relative(target)
        tool_image = {
            **ref, "mime": final_mime, "detail": detail, "path": rel,
            "width": meta["width"], "height": meta["height"],
            "bytes": meta["bytes"], "estimated_tokens": meta["estimated_tokens"],
        }
        return {"ok": True, "path": rel, **meta, "tool_image": tool_image}
