"""Disposable WebP previews of verified revision cards."""

from collections.abc import Callable
import hashlib
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Lock
from typing import Literal

from PIL import Image, ImageOps


PreviewWidth = Literal["96", "480", "640"]
_ENCODER_VERSION = "webp-v2"
_ENCODE_SLOTS = BoundedSemaphore(2)
_CACHE_LOCKS = tuple(Lock() for _ in range(64))


class CardPreviewCache:
    def __init__(self, output_root: Path):
        self.root = output_root / ".card-previews"

    def get(self, run_id: str, revision_id: str, order: int, digest: str, checksum: str,
            width: PreviewWidth, read_verified_image: Callable[[], bytes]) -> bytes:
        identity = "\0".join((_ENCODER_VERSION, run_id, revision_id, str(order), digest, checksum, width))
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        path = self.root / key[:2] / f"{key}.webp"
        cached = self._read(path)
        if cached is not None:
            return cached
        with _CACHE_LOCKS[int(key[:2], 16) % len(_CACHE_LOCKS)]:
            cached = self._read(path)
            if cached is not None:
                return cached
            with _ENCODE_SLOTS:
                preview = _encode_webp(read_verified_image(), int(width))
            self._write(path, preview)
            return preview

    @staticmethod
    def _read(path: Path) -> bytes | None:
        try:
            if path.resolve() != path:
                return None
            raw = path.read_bytes()
            if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" and int.from_bytes(raw[4:8], "little") == len(raw) - 8:
                return raw
        except (OSError, RuntimeError):
            pass
        return None

    def _write(self, path: Path, preview: bytes) -> None:
        try:
            if path.resolve() != path:
                return
            self.root.mkdir(exist_ok=True)
            if self.root.resolve() != self.root:
                return
            path.parent.mkdir(exist_ok=True)
            if path.resolve() != path:
                return
            temporary = None
            try:
                with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as output:
                    temporary = Path(output.name)
                    output.write(preview)
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            # A read-only or out-of-space cache does not make the preview unavailable.
            pass


def _encode_webp(raw: bytes, width: int) -> bytes:
    with Image.open(BytesIO(raw)) as source:
        image = ImageOps.exif_transpose(source)
        # Tall narrow sources can exceed WebP's height limit even at small widths.
        image.thumbnail((width, 4096), Image.Resampling.LANCZOS)
        mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
        with BytesIO() as target:
            image.convert(mode).save(target, "WEBP", quality=82, method=2)
            return target.getvalue()
