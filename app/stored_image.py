"""Shared decoder for PNGs stored in clipboard history."""
import io

from app import config


def load_stored_png(data, max_size=None):
    """Validate before pixel decoding. The caller owns the returned image."""
    if not data or len(data) > config.MAX_IMAGE_BYTES:
        raise ValueError("Invalid stored image size")

    from PIL import Image

    with io.BytesIO(data) as source:
        image = Image.open(source, formats=("PNG",))
        try:
            if image.width * image.height > config.MAX_IMAGE_PIXELS:
                raise ValueError("Stored image exceeds pixel limit")
            if max_size is not None:
                image.thumbnail(max_size, Image.Resampling.LANCZOS)
            image.load()
            return image
        except Exception:
            image.close()
            raise
