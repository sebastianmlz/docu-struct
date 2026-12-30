"""Image processing utilities for vision multimodal pipelines."""

import base64
import io
from contextlib import ExitStack

from PIL import Image


def optimize_image_for_vision(
    image: Image.Image,
    max_dimension: int = 2048,
) -> Image.Image:
    """Convert to RGB and fit within the model's image size limit."""
    original = image
    if image.mode in ("RGBA", "LA", "P"):
        with ExitStack() as temporary:
            if image.mode == "P":
                image = image.convert("RGBA")
                temporary.callback(image.close)
            mask = None
            if image.mode == "RGBA":
                mask = image.getchannel("A")
                temporary.callback(mask.close)
            background = Image.new("RGB", image.size, (255, 255, 255))
            try:
                background.paste(image, mask=mask)
            except BaseException:
                background.close()
                raise
            image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")

    width, height = image.size
    if max(width, height) > max_dimension:
        if width > height:
            new_width = max_dimension
            new_height = int(height * (max_dimension / width))
        else:
            new_height = max_dimension
            new_width = int(width * (max_dimension / height))
        try:
            return image.resize((new_width, new_height), Image.Resampling.LANCZOS)
        finally:
            if image is not original:
                image.close()

    return image


def pil_to_base64_data_uri(
    image: Image.Image,
    image_format: str = "JPEG",
    quality: int = 85,
) -> str:
    """Encode an image in memory without closing the caller's image."""
    with io.BytesIO() as buffer:
        optimized = optimize_image_for_vision(image)
        try:
            optimized.save(buffer, format=image_format, quality=quality, optimize=True)
        finally:
            if optimized is not image:
                optimized.close()
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    mime_type = "image/jpeg" if image_format.upper() in ("JPEG", "JPG") else f"image/{image_format.lower()}"
    return f"data:{mime_type};base64,{encoded}"


def base64_data_uri_to_pil(data_uri: str) -> Image.Image:
    """Decode a base64 data URI into a PIL image."""
    if "," in data_uri:
        _, encoded = data_uri.split(",", 1)
    else:
        encoded = data_uri

    image_bytes = base64.b64decode(encoded)
    return Image.open(io.BytesIO(image_bytes))
