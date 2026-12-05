"""
Stage 2 (Color) handler for the serverless image processing pipeline.

Pipeline position:
    Stage 1 output (24-bit color BMP) -> [Stage 2] -> 24-bit grayscale BMP (B = G = R)

Filters, applied in order:
    4. Brightness & Contrast: c' = clamp(int(round(1.2 * (c - 128) + 128 + 10)), 0, 255)
    5. Rec. 601 Luminance:     Y  = clamp(int(round(0.299*R + 0.587*G + 0.114*B)), 0, 255)
    6. Histogram Equalization: v' = clamp(int(round(((cdf[v] - cdf_min) / (N - cdf_min)) * 255.0)), 0, 255)

Implementation notes:
    - Filter 4 only depends on a single 0..255 channel value, so it is folded into
      256-entry lookup tables.
    - Filter 5 is evaluated per pixel using precomputed float products. The sum is
      evaluated as (0.299*R + 0.587*G) + 0.114*B, the same left-to-right order as the
      reference formula, so the result is bit-identical. The first partial sum is
      precomputed for every (R, G) pair in a 65,536-entry table, so each pixel needs
      only one float add and one round().
    - Filter 6 builds its histogram with C-level bytes.count(). It then applies the
      mapping with C-level bytes.translate().
"""

import array
import struct

import boto3
from Inspector import *

STAGE_ID = "stage2"

s3_client = boto3.client("s3")

# ---------------------------------------------------------------------------
# Filter constants
# ---------------------------------------------------------------------------
CONTRAST_ALPHA = 1.2
BRIGHTNESS_BETA = 10
MID_GRAY = 128

LUMA_R = 0.299
LUMA_G = 0.587
LUMA_B = 0.114

BMP_HEADER_SIZE = 54
DIB_HEADER_SIZE = 40
PIXELS_PER_METER = 2835  # ~72 DPI


def _clamp_u8(value: int) -> int:
    """Clamp an integer to the unsigned 8-bit range [0, 255]."""
    if value < 0:
        return 0
    if value > 255:
        return 255
    return value


# ---------------------------------------------------------------------------
# Precomputed lookup tables (built once per Lambda container, reused on warm starts)
# ---------------------------------------------------------------------------
def _build_adjust_lut() -> list:
    """Filter 4 lookup: raw channel value -> brightness/contrast adjusted value."""
    return [
        _clamp_u8(int(round(CONTRAST_ALPHA * (c - MID_GRAY) + MID_GRAY + BRIGHTNESS_BETA)))
        for c in range(256)
    ]


_ADJUST_LUT = _build_adjust_lut()

# Weighted (float) contributions of each adjusted channel, indexed by the RAW byte value.
# Each product is computed exactly as the reference formula computes it.
_WEIGHT_R = [LUMA_R * _ADJUST_LUT[c] for c in range(256)]
_WEIGHT_G = [LUMA_G * _ADJUST_LUT[c] for c in range(256)]
_WEIGHT_B = [LUMA_B * _ADJUST_LUT[c] for c in range(256)]

# Partial sum (0.299*R' + 0.587*G') for every raw (r, g) pair, indexed by (r << 8) | g.
# This keeps the reference evaluation order: (R term + G term) + B term.
_WEIGHT_RG = [_WEIGHT_R[r] + _WEIGHT_G[g] for r in range(256) for g in range(256)]

# The weight tables are monotonically non-decreasing, so this is the largest reachable sum.
# If rounding it never exceeds 255, the per-pixel clamp can be skipped safely.
_MAX_LUMA = round(_WEIGHT_RG[(255 << 8) | 255] + _WEIGHT_B[255])
_LUMA_NEEDS_CLAMP = _MAX_LUMA > 255

# Native byte order probe for building 16-bit (r, g) indices via array('H').
_NATIVE_LITTLE_ENDIAN = array.array("H", b"\x01\x00")[0] == 1


# ---------------------------------------------------------------------------
# BMP parsing / writing
# ---------------------------------------------------------------------------
def _parse_bmp_24(data: bytes):
    """
    Parse an uncompressed 24-bit BMP.

    Returns (width, height, packed) where `packed` is a bytes object of
    width * height * 3 BGR bytes, without row padding. The rows are ordered
    BOTTOM-UP, which is the same row order used by the output file.
    """
    if len(data) < BMP_HEADER_SIZE:
        raise ValueError("Input too small to be a valid BMP file")
    if data[0:2] != b"BM":
        raise ValueError("Invalid BMP signature (expected b'BM')")

    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < DIB_HEADER_SIZE:
        raise ValueError("Unsupported DIB header size: %d" % dib_size)

    width, height_raw = struct.unpack_from("<ii", data, 18)
    bits_per_pixel = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]

    if bits_per_pixel != 24:
        raise ValueError("Unsupported bits per pixel: %d (expected 24)" % bits_per_pixel)
    if compression != 0:
        raise ValueError("Unsupported compression: %d (expected BI_RGB = 0)" % compression)
    if width <= 0 or height_raw == 0:
        raise ValueError("Invalid image dimensions: %d x %d" % (width, height_raw))

    bottom_up = height_raw > 0
    height = abs(height_raw)
    row_bytes = width * 3
    stride = (row_bytes + 3) & ~3

    required = pixel_offset + stride * (height - 1) + row_bytes
    if len(data) < required:
        raise ValueError(
            "Truncated pixel data: need %d bytes, got %d" % (required, len(data))
        )

    view = memoryview(data)

    if bottom_up and stride == row_bytes:
        # Fast path: rows are contiguous, unpadded, and already in bottom-up order.
        packed = bytes(view[pixel_offset:pixel_offset + row_bytes * height])
    else:
        parts = []
        for out_row in range(height):
            # The output is bottom-up, so out_row 0 is the bottom scanline.
            file_row = out_row if bottom_up else (height - 1 - out_row)
            start = pixel_offset + file_row * stride
            parts.append(view[start:start + row_bytes])
        packed = b"".join(parts)

    return width, height, packed


def _build_bmp_header(width: int, height: int, image_size: int) -> bytes:
    """Build a standard 54-byte BMP header (BITMAPFILEHEADER + BITMAPINFOHEADER)."""
    file_size = BMP_HEADER_SIZE + image_size
    return struct.pack(
        "<2sIII" "IiiHHIIiiII",
        b"BM",               # signature
        file_size,           # total file size
        0,                   # reserved (2 x WORD = 0)
        BMP_HEADER_SIZE,     # pixel array offset
        DIB_HEADER_SIZE,     # BITMAPINFOHEADER size
        width,               # width
        height,              # positive height => bottom-up rows
        1,                   # color planes
        24,                  # bits per pixel
        0,                   # BI_RGB (uncompressed)
        image_size,          # raw pixel data size, including padding
        PIXELS_PER_METER,    # horizontal resolution
        PIXELS_PER_METER,    # vertical resolution
        0,                   # colors in palette
        0,                   # important colors
    )


def _write_gray_bmp_24(width: int, height: int, gray: bytes) -> bytes:
    """
    Write a 24-bit BMP with B = G = R = gray for every pixel.

    `gray` holds width * height bytes in bottom-up row order.
    """
    pixel_count = width * height
    row_bytes = width * 3
    stride = (row_bytes + 3) & ~3
    pad = stride - row_bytes

    # Expand each gray value into a BGR triplet using C-level strided slice assignment.
    bgr = bytearray(pixel_count * 3)
    bgr[0::3] = gray
    bgr[1::3] = gray
    bgr[2::3] = gray

    if pad == 0:
        body = bytes(bgr)
    else:
        padding = bytes(pad)
        bgr_view = memoryview(bgr)
        parts = []
        for row in range(height):
            start = row * row_bytes
            parts.append(bgr_view[start:start + row_bytes])
            parts.append(padding)
        body = b"".join(parts)

    header = _build_bmp_header(width, height, stride * height)
    return header + body


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def _adjust_and_luminance(packed: bytes, pixel_count: int) -> bytes:
    """
    Filters 4 + 5: apply brightness/contrast to each channel, then compute Rec. 601 luma.

    Returns pixel_count bytes of Y values, in the same order as `packed`.
    """
    blue = packed[0::3]
    green = packed[1::3]
    red = packed[2::3]

    # Build 16-bit indices (r << 8) | g in native byte order, so array('H') decodes
    # them without a Python-level loop.
    rg_bytes = bytearray(pixel_count * 2)
    if _NATIVE_LITTLE_ENDIAN:
        rg_bytes[0::2] = green  # low byte
        rg_bytes[1::2] = red    # high byte
    else:
        rg_bytes[0::2] = red    # high byte
        rg_bytes[1::2] = green  # low byte

    rg_index = array.array("H")
    rg_index.frombytes(rg_bytes)
    del rg_bytes, green, red

    w_rg = _WEIGHT_RG
    w_b = _WEIGHT_B

    if _LUMA_NEEDS_CLAMP:
        luma = bytes([
            _clamp_u8(round(w_rg[i] + w_b[b])) for i, b in zip(rg_index, blue)
        ])
    else:
        # The sum is always >= 0 and its rounded maximum is <= 255,
        # so the clamp is mathematically a no-op here.
        luma = bytes([round(w_rg[i] + w_b[b]) for i, b in zip(rg_index, blue)])

    return luma


def _histogram_equalize(luma: bytes, pixel_count: int) -> bytes:
    """Filter 6: global histogram equalization over all pixels."""
    histogram = [luma.count(v) for v in range(256)]

    cdf = [0] * 256
    running = 0
    for v in range(256):
        running += histogram[v]
        cdf[v] = running

    cdf_min = 0
    for v in range(256):
        if cdf[v] != 0:
            cdf_min = cdf[v]
            break

    if pixel_count == cdf_min:
        # The image is uniform and flat, so the values are left unchanged.
        return luma

    denominator = pixel_count - cdf_min
    mapping = bytes(
        _clamp_u8(int(round(((cdf[v] - cdf_min) / denominator) * 255.0)))
        for v in range(256)
    )
    return luma.translate(mapping)


# ---------------------------------------------------------------------------
# Pure processing entry point
# ---------------------------------------------------------------------------
def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    if not isinstance(bmp_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("process_stage expects a bytes-like object")
    data = bytes(bmp_bytes)

    width, height, packed = _parse_bmp_24(data)
    pixel_count = width * height

    # Filters 4 + 5: brightness/contrast, then Rec. 601 luminance.
    luma = _adjust_and_luminance(packed, pixel_count)
    del packed

    # Filter 6: histogram equalization.
    equalized = _histogram_equalize(luma, pixel_count)
    del luma

    # Output: standard 54-byte header, bottom-up rows, B = G = R.
    return _write_gray_bmp_24(width, height, equalized)


# ---------------------------------------------------------------------------
# Lambda / SAAF entry point
# ---------------------------------------------------------------------------
def yourFunction(request, context):
    inspector = Inspector()
    inspector.inspectAll()

    bucket = request["bucket"]
    input_key = request["input_key"]
    output_key = request["output_key"]

    obj = s3_client.get_object(Bucket=bucket, Key=input_key)
    raw_bytes = obj["Body"].read()

    out_bytes = process_stage(raw_bytes)

    s3_client.put_object(Bucket=bucket, Key=output_key, Body=out_bytes)

    inspector.addAttribute("stage", STAGE_ID)
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))

    inspector.inspectAllDeltas()
    return inspector.finish()