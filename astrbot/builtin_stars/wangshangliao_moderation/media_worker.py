"""One-image local QR/OCR worker; no network, retained files or recognized text."""

import csv
import hashlib
import io
import json
import re
import subprocess
import sys
import time
import unicodedata
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_DECODED_FRAMES = 12
MAX_DECODED_PIXELS = 32_000_000
MAX_SAMPLED_FRAMES = 3
RECOGNITION_SECONDS = 6


def _sample_frames(raw, width, height, deadline):
    """Decode a bounded prefix, retaining the first two and last changed frame.

    Args:
        raw: Bounded native image bytes, never a URL or filename.
        width: Native width, with zero denoting an absent value.
        height: Native height, with zero denoting an absent value.
        deadline: Shared monotonic recognition deadline.

    Returns:
        Owned RGB thumbnails and whether every decoded frame was sampled and
        the sequence ended within the decode budget.

    Raises:
        ValueError: If dimensions, bitmap bytes or the format are invalid.
        RuntimeError: If the recognition deadline has expired.
    """
    frames = []
    fingerprints = set()
    decoded_pixels = 0
    complete = False
    try:
        if (
            len(raw) > MAX_IMAGE_BYTES
            or not 0 <= width <= 16384
            or not 0 <= height <= 16384
            or width * height > MAX_IMAGE_PIXELS
        ):
            raise ValueError("media_image_limit")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as original:
                if original.format not in {"JPEG", "PNG", "WEBP", "GIF", "BMP"}:
                    raise ValueError("media_image_unsupported_format")
                # Loading pixels alone can overlook damaged later PNG chunks.
                # verify checks bounded compressed bytes, not animation frames.
                if original.format == "PNG":
                    with Image.open(io.BytesIO(raw)) as integrity:
                        integrity.verify()
                # Pillow tolerates a missing GIF trailer as a normal frame EOF.
                if original.format == "GIF" and not raw.endswith(b";"):
                    raise ValueError("media_image_decode_failed")
                for number in range(MAX_DECODED_FRAMES):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("media_recognizer_timeout")
                    if (
                        not 1 <= original.width <= 16384
                        or not 1 <= original.height <= 16384
                        or original.width * original.height > MAX_IMAGE_PIXELS
                    ):
                        raise ValueError("media_image_invalid")
                    if any(
                        expected and actual != expected
                        for actual, expected in zip(
                            original.size, (width, height), strict=True
                        )
                    ):
                        raise ValueError("media_image_dimensions_mismatch")
                    pixels = original.width * original.height
                    if decoded_pixels + pixels > MAX_DECODED_PIXELS:
                        break
                    decoded_pixels += pixels
                    with ImageOps.exif_transpose(original) as oriented:
                        if (
                            "A" in oriented.getbands()
                            or "transparency" in oriented.info
                        ):
                            with oriented.convert("RGBA") as rgba:
                                bitmap = Image.new("RGB", rgba.size, "white")
                                with rgba.getchannel("A") as alpha:
                                    bitmap.paste(rgba, mask=alpha)
                        else:
                            bitmap = oriented.convert("RGB")
                    try:
                        bitmap.thumbnail((2000, 2000))
                        digest = (
                            bitmap.size,
                            hashlib.sha256(bitmap.tobytes()).digest(),
                        )
                        if digest not in fingerprints:
                            fingerprints.add(digest)
                            if len(frames) == MAX_SAMPLED_FRAMES:
                                frames.pop().close()
                            frames.append(bitmap)
                            bitmap = None
                    finally:
                        if bitmap is not None:
                            bitmap.close()
                    # Never ask GIF n_frames: it scans an unbounded sequence.
                    # Forward seeks parse only the next header; pixels are
                    # checked again before loading that frame.
                    try:
                        original.seek(number + 1)
                    except EOFError:
                        complete = len(fingerprints) <= MAX_SAMPLED_FRAMES
                        break
        return frames, complete
    except (
        UnidentifiedImageError,
        OSError,
        EOFError,
        SyntaxError,
    ) as exc:
        for frame in frames:
            frame.close()
        raise ValueError("media_image_decode_failed") from exc
    except Exception:
        for frame in frames:
            frame.close()
        raise


def main():
    """Inspect bounded bitmap bytes and emit booleans, never QR/OCR content.

    Raises:
        ValueError: If native dimensions or the bitmap format are invalid.
        RuntimeError: If the required local recognizer is unavailable.
    """
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    raw = sys.stdin.buffer.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("media_image_limit")
    deadline = time.monotonic() + RECOGNITION_SECONDS
    frames, complete = _sample_frames(raw, int(sys.argv[1]), int(sys.argv[2]), deadline)
    try:
        # Check all retained QR views before OCR can consume the shared budget.
        if sys.argv[3] == "1":
            detector = cv2.QRCodeDetector()
            for bitmap in frames:
                if time.monotonic() >= deadline:
                    raise RuntimeError("media_recognizer_timeout")
                gray = cv2.cvtColor(np.asarray(bitmap), cv2.COLOR_RGB2GRAY)
                decoded, _, _ = detector.detectAndDecode(gray)
                if decoded:
                    print(json.dumps({"qr": True, "digits": False}))
                    return
        # Full English recognition avoids a digit-only whitelist turning
        # letters into numbers. Preserve the original confidence threshold.
        timed_out = False
        if sys.argv[4] == "1":
            for binary in (False, True):
                for number, bitmap in enumerate(frames):
                    with io.BytesIO() as buffer:
                        if binary:
                            gray = cv2.cvtColor(np.asarray(bitmap), cv2.COLOR_RGB2GRAY)
                            _, threshold = cv2.threshold(
                                gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
                            )
                            with Image.fromarray(threshold) as view:
                                view.save(buffer, "PNG")
                        else:
                            bitmap.save(buffer, "PNG")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        try:
                            result = subprocess.run(
                                [
                                    "tesseract",
                                    "stdin",
                                    "stdout",
                                    "-l",
                                    "eng",
                                    "--psm",
                                    "11",
                                    "tsv",
                                ],
                                input=buffer.getvalue(),
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                timeout=min(3, remaining / (len(frames) - number)),
                                check=True,
                            )
                        except subprocess.TimeoutExpired:
                            timed_out = True
                            continue
                    if len(result.stdout) > 1024 * 1024:
                        raise ValueError("media_ocr_limit")
                    digits = any(
                        float(row.get("conf", "-1")) >= 80
                        and re.search(
                            r"[0-9]", unicodedata.normalize("NFKC", row.get("text", ""))
                        )
                        for row in csv.DictReader(
                            io.StringIO(result.stdout.decode("utf-8")), delimiter="\t"
                        )
                    )
                    if digits:
                        print(json.dumps({"qr": False, "digits": True}))
                        return
        if timed_out:
            raise RuntimeError("media_ocr_timeout")
        if time.monotonic() >= deadline:
            raise RuntimeError("media_recognizer_timeout")
        if not complete:
            raise ValueError("media_image_animation_partial")
        print(json.dumps({"qr": False, "digits": False}))
    finally:
        for bitmap in frames:
            bitmap.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = str(exc)
        if reason not in {
            "media_image_invalid",
            "media_image_dimensions_mismatch",
            "media_image_decode_failed",
            "media_image_limit",
            "media_image_unsupported_format",
            "media_image_unsupported_animation",
            "media_image_animation_partial",
            "media_recognizer_timeout",
            "media_ocr_limit",
            "media_ocr_timeout",
        }:
            reason = (
                "media_recognizer_unavailable"
                if isinstance(exc, (ImportError, FileNotFoundError))
                else "media_ocr_failed"
                if isinstance(exc, subprocess.CalledProcessError)
                else "media_recognizer_failed"
            )
        print(json.dumps({"error": reason}))
        sys.exit(1)
