"""
Stage 4: Edge Extraction (stage4)

Pipeline position: receives the 24-bit grayscale BMP from Stage 3 (B = G = R = Y)
and produces a 24-bit grayscale edge-map BMP (B = G = R = edge).

Processing (both filters use edge clamping / replicate-border boundary policy):
  1. Filter 9  - 3x3 Laplacian sharpening kernel [0 -1 0; -1 5 -1; 0 -1 0],
                 each result clamped to [0, 255].
  2. Filter 10 - 3x3 Sobel Gx / Gy on the sharpened grid,
                 mag = int(round(math.sqrt(gx*gx + gy*gy))),
                 edge = 0 if mag < 32 else min(255, mag).

Implementation notes:
  - Pure Python, no third-party libraries.
  - The luminance channel is pulled out of each scanline with a single extended
    slice (row[0:3*w:3]), which reads the Blue byte (B = G = R = Y on input).
  - The Sobel operator is evaluated separably. This is mathematically identical to
    the full 3x3 kernels, including under per-axis edge clamping:
        S  = up + 2*cur + down           (vertical smoothing)
        Gx = S[x+1] - S[x-1]
        D  = down - up                   (vertical difference)
        Gy = D[x-1] + 2*D[x] + D[x+1]
  - Clamping (Filter 9) and the magnitude / noise-floor mapping (Filter 10) are
    precomputed into byte lookup tables. The edge table is built with exactly the
    specified formula for every reachable gx^2 + gy^2 value, so its results match
    the formula exactly.
"""

import math
import struct

import boto3
from Inspector import *

s3_client = boto3.client("s3")

STAGE_ID = "stage4"

# ---------------------------------------------------------------------------
# Precomputed lookup tables
# ---------------------------------------------------------------------------

# Filter 9 output range before clamping: 5*c - (u + d + l + r)
#   minimum = 5*0   - 4*255 = -1020
#   maximum = 5*255 - 4*0   =  1275
_SHARPEN_OFFSET = 4 * 255
_SHARPEN_TABLE = bytes(
    min(255, max(0, v - _SHARPEN_OFFSET))
    for v in range(_SHARPEN_OFFSET + 5 * 255 + 1)
)

# Filter 10 gradient bounds on a [0, 255] grid:
#   |Gx| <= 4*255 = 1020, |Gy| <= 4*255 = 1020
#   gx^2 + gy^2 <= 2 * 1020^2 = 2,080,800
_MAX_ABS_GRAD = 4 * 255
_MAX_SQ = 2 * _MAX_ABS_GRAD * _MAX_ABS_GRAD


def _build_edge_table() -> bytes:
    """
    Map q = gx*gx + gy*gy to the final edge value using the exact spec formula:
        mag  = int(round(math.sqrt(q)))
        edge = 0 if mag < 32 else min(255, mag)

    For q >= 256*256 we have sqrt(q) >= 256, so mag >= 256 and edge == 255.
    Those entries are filled directly with 0xFF.
    """
    exact_limit = 256 * 256
    small = bytearray(exact_limit)
    for q in range(exact_limit):
        mag = int(round(math.sqrt(q)))
        small[q] = 0 if mag < 32 else min(255, mag)
    return bytes(small) + b"\xff" * (_MAX_SQ + 1 - exact_limit)


_EDGE_TABLE = _build_edge_table()


# ---------------------------------------------------------------------------
# BMP parsing
# ---------------------------------------------------------------------------

def _read_luma_rows(bmp: bytes):
    """
    Parse an uncompressed 24-bit BMP.

    Returns (width, height, rows), where rows[y] is a bytes object of length
    `width` holding the luminance of logical row y (y = 0 is the TOP scanline).
    """
    n = len(bmp)
    if n < 54:
        raise ValueError("Input too small to be a valid BMP file")
    if bmp[0:2] != b"BM":
        raise ValueError("Invalid BMP signature")

    pixel_offset = struct.unpack_from("<I", bmp, 10)[0]
    dib_size = struct.unpack_from("<I", bmp, 14)[0]
    if dib_size < 40:
        raise ValueError("Unsupported DIB header (BITMAPINFOHEADER or larger required)")

    width, raw_height = struct.unpack_from("<ii", bmp, 18)
    bpp = struct.unpack_from("<H", bmp, 28)[0]
    compression = struct.unpack_from("<I", bmp, 30)[0]

    if bpp != 24:
        raise ValueError("Unsupported bits per pixel: %d (expected 24)" % bpp)
    if compression != 0:
        raise ValueError("Unsupported compression: %d (expected BI_RGB = 0)" % compression)

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height
    if width <= 0 or height <= 0:
        raise ValueError("Invalid BMP dimensions: %d x %d" % (width, raw_height))

    stride = (width * 3 + 3) & ~3
    span = width * 3
    needed = pixel_offset + stride * (height - 1) + span
    if n < needed:
        raise ValueError("BMP pixel data truncated: need %d bytes, have %d" % (needed, n))

    rows = [b""] * height
    last = height - 1
    for file_row in range(height):
        start = pixel_offset + file_row * stride
        y = file_row if top_down else last - file_row
        # B = G = R = Y on input; take the Blue byte of every pixel.
        rows[y] = bmp[start:start + span:3]

    return width, height, rows


# ---------------------------------------------------------------------------
# Filter 9: 3x3 Laplacian sharpening (edge clamped)
# ---------------------------------------------------------------------------

def _sharpen(rows, width: int, height: int):
    """
    Kernel:
         0  -1   0
        -1   5  -1
         0  -1   0
    Out-of-bounds neighbors replicate the nearest border pixel. Each result is
    clamped to [0, 255]. Returns a list of `height` bytes rows of length `width`.
    """
    table = _SHARPEN_TABLE
    off = _SHARPEN_OFFSET
    last = height - 1
    out = [b""] * height

    for y in range(height):
        cur = rows[y]
        up = rows[y - 1] if y > 0 else cur
        down = rows[y + 1] if y < last else cur
        # Horizontal neighbors with replicate-border clamping.
        # These also work for width == 1 (left == right == cur).
        left = cur[:1] + cur[:-1]
        right = cur[1:] + cur[-1:]
        out[y] = bytes([
            table[5 * c + off - u - d - l - r]
            for c, u, d, l, r in zip(cur, up, down, left, right)
        ])

    return out


# ---------------------------------------------------------------------------
# Filter 10: Sobel edge detection (edge clamped), written into output BMP
# ---------------------------------------------------------------------------

def _sobel_to_bmp(sharp, width: int, height: int) -> bytes:
    """
    Apply Sobel Gx / Gy to the sharpened grid. Compute
        mag = int(round(sqrt(gx^2 + gy^2)))
    and apply the noise-floor cutoff. The edge map is written directly into a
    standard 54-byte-header, bottom-up, 24-bit BMP with B = G = R = edge.
    """
    stride = (width * 3 + 3) & ~3
    span = width * 3
    image_size = stride * height
    file_size = 54 + image_size

    out = bytearray(file_size)  # zero-initialized, so row padding is already 0

    # BITMAPFILEHEADER (14 bytes)
    struct.pack_into("<2sIHHI", out, 0, b"BM", file_size, 0, 0, 54)
    # BITMAPINFOHEADER (40 bytes)
    struct.pack_into(
        "<IiiHHIIiiII", out, 14,
        40,          # biSize
        width,       # biWidth
        height,      # biHeight (positive => bottom-up)
        1,           # biPlanes
        24,          # biBitCount
        0,           # biCompression = BI_RGB
        image_size,  # biSizeImage
        2835,        # biXPelsPerMeter (~72 DPI)
        2835,        # biYPelsPerMeter
        0,           # biClrUsed
        0,           # biClrImportant
    )

    table = _EDGE_TABLE
    last = height - 1

    for y in range(height):
        cur = sharp[y]
        up = sharp[y - 1] if y > 0 else cur
        down = sharp[y + 1] if y < last else cur

        # Vertical smoothing [1, 2, 1] and vertical difference [-1, 0, 1].
        s = [u + c + c + d for u, c, d in zip(up, cur, down)]
        dv = [d - u for u, d in zip(up, down)]

        # Horizontal neighbors with replicate-border clamping.
        s_left = s[:1] + s[:-1]
        s_right = s[1:] + s[-1:]
        d_left = dv[:1] + dv[:-1]
        d_right = dv[1:] + dv[-1:]

        # Gx = S[x+1] - S[x-1];  Gy = D[x-1] + 2*D[x] + D[x+1]
        gx_row = [a - b for a, b in zip(s_right, s_left)]
        gy_row = [l + c + c + r for l, c, r in zip(d_left, dv, d_right)]

        edge = bytes([table[gx * gx + gy * gy] for gx, gy in zip(gx_row, gy_row)])

        # Logical row y (top-down) goes to file row (height - 1 - y) (bottom-up).
        pos = 54 + (last - y) * stride
        end = pos + span
        out[pos:end:3] = edge          # B
        out[pos + 1:end:3] = edge      # G
        out[pos + 2:end:3] = edge      # R

    return bytes(out)


# ---------------------------------------------------------------------------
# Public pure processing entry point
# ---------------------------------------------------------------------------

def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    if not isinstance(bmp_bytes, bytes):
        bmp_bytes = bytes(bmp_bytes)

    width, height, luma_rows = _read_luma_rows(bmp_bytes)

    # Filter 9: Laplacian sharpening, clamped to [0, 255]
    sharp_rows = _sharpen(luma_rows, width, height)
    del luma_rows

    # Filter 10: Sobel magnitude + noise floor, encoded as a 24-bit BMP
    return _sobel_to_bmp(sharp_rows, width, height)


# ---------------------------------------------------------------------------
# SAAF Lambda handler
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