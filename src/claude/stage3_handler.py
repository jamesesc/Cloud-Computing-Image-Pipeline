"""
handler.py - Stage 3: Clean & Prep (stage3)

Serverless Image Processing Pipeline (AWS Lambda, Python 3.12, SAAF-instrumented).

Input  : uncompressed 24-bit grayscale BMP (B = G = R = Y from Stage 2)
Output : uncompressed 24-bit grayscale BMP (B = G = R = Y), same dimensions

Processing (applied sequentially to the luminance channel Y):
  Filter 7 - 3x3 median filter (edge clamping)
  Filter 8 - 5x5 Gaussian blur, kernel [1 4 6 4 1]^T x [1 4 6 4 1] / 256
             (edge clamping), divide by 256.0, round to nearest, clamp [0,255]

Implementation notes:
  * Pure Python only. No third-party image or math libraries.
  * Median: exact 9-element median via the column-sort method.
      1. Sort each vertical 3-pixel column into (lo, mid, hi).
      2. median9 = med3( max(lo of 3 columns),
                         med3(mid of 3 columns),
                         min(hi of 3 columns) ).
    The inner loops run as C-level map(min/max) passes over whole rows.
  * Gaussian: the 5x5 kernel is the outer product of [1,4,6,4,1] with
    itself, so the convolution is done as an exact separable integer
    convolution. The horizontal pass is followed by a vertical pass over a
    rolling 5-row window. The integer weighted sum equals the full 2D sum
    exactly. Division and rounding then use a lookup table built with
    round(total / 256.0).
  * Rounding convention: Python's round() rounds halves to even, which
    matches numpy.rint and a straightforward Python reference.
"""

import struct

import boto3
from Inspector import *

s3_client = boto3.client("s3")

STAGE_ID = "stage3"

# Maximum possible weighted sum: 255 * 256 = 65280.
# Python's round() is half-to-even; t / 256.0 is exact in floating point.
_GAUSS_LUT = bytes(
    min(255, max(0, int(round(t / 256.0)))) for t in range(255 * 256 + 1)
)


# ---------------------------------------------------------------------------
# BMP parsing
# ---------------------------------------------------------------------------
def _parse_bmp_luminance(data: bytes):
    """
    Parse an uncompressed 24-bit BMP and return (width, height, rows).

    `rows` is a list of `bytes` objects in top-down order. Each holds the
    `width` luminance values for one scanline. The green channel is used as
    Y, since the input is guaranteed to satisfy B = G = R = Y.
    """
    if len(data) < 54:
        raise ValueError("Input too small to be a valid BMP file")
    if data[0:2] != b"BM":
        raise ValueError("Invalid BMP signature (expected b'BM')")

    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < 40:
        raise ValueError("Unsupported DIB header size: %d" % dib_size)

    width, raw_height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]

    if bpp != 24:
        raise ValueError("Unsupported bits per pixel: %d (expected 24)" % bpp)
    if compression != 0:
        raise ValueError("Unsupported compression: %d (expected BI_RGB=0)" % compression)
    if width <= 0 or raw_height == 0:
        raise ValueError("Invalid BMP dimensions: %d x %d" % (width, raw_height))

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height

    row_bytes = width * 3
    stride = (row_bytes + 3) & ~3

    # The last row's padding may be omitted by some writers; require only
    # the pixel bytes that are actually needed.
    needed = pixel_offset + stride * (height - 1) + row_bytes
    if len(data) < needed:
        raise ValueError(
            "Truncated BMP pixel data: have %d bytes, need %d" % (len(data), needed)
        )

    rows = [None] * height
    for file_row in range(height):
        row_start = pixel_offset + file_row * stride
        # Green channel: offsets 1, 4, 7, ... within the scanline.
        y_vals = data[row_start + 1:row_start + row_bytes:3]
        if top_down:
            rows[file_row] = y_vals
        else:
            rows[height - 1 - file_row] = y_vals

    return width, height, rows


# ---------------------------------------------------------------------------
# Filter 7: 3x3 median (edge clamping)
# ---------------------------------------------------------------------------
def _median3x3(rows, width: int, height: int):
    """
    Exact 3x3 median filter with replicate-border clamping.

    Input/output: list of `bytes` rows (top-down), each of length `width`.
    """
    # Horizontally pad each row by one replicated pixel on each side.
    padded = [r[:1] + r + r[-1:] for r in rows]
    last = height - 1
    out_rows = []

    for y in range(height):
        a = padded[y - 1] if y > 0 else padded[0]
        b = padded[y]
        c = padded[y + 1] if y < last else padded[last]

        # Sort each vertical triple (a, b, c) into lo / mid / hi.
        mn_ab = list(map(min, a, b))
        mx_ab = list(map(max, a, b))
        lo = list(map(min, mn_ab, c))
        hi = list(map(max, mx_ab, c))
        mid = list(map(max, mn_ab, map(min, mx_ab, c)))

        # Each output x uses columns x-1, x, x+1 in the padded coordinates.
        lo0, lo1, lo2 = lo[:-2], lo[1:-1], lo[2:]
        hi0, hi1, hi2 = hi[:-2], hi[1:-1], hi[2:]
        m0, m1, m2 = mid[:-2], mid[1:-1], mid[2:]

        max_lo = list(map(max, lo0, lo1, lo2))
        min_hi = list(map(min, hi0, hi1, hi2))

        # med3(m0, m1, m2) = max(min(m0,m1), min(max(m0,m1), m2))
        mn01 = list(map(min, m0, m1))
        med_mid = list(map(max, mn01, map(min, map(max, m0, m1), m2)))

        # Final: med3(max_lo, med_mid, min_hi)
        mn_ab2 = list(map(min, max_lo, med_mid))
        result = map(max, mn_ab2, map(min, map(max, max_lo, med_mid), min_hi))

        out_rows.append(bytes(result))

    return out_rows


# ---------------------------------------------------------------------------
# Filter 8: 5x5 Gaussian blur (separable, edge clamping)
# ---------------------------------------------------------------------------
def _hpass_15641(row: bytes):
    """Horizontal [1,4,6,4,1] pass with replicate clamping. Returns list of ints."""
    first = row[:1]
    last = row[-1:]
    p = first + first + row + last + last
    return [
        a + e + 4 * (b + d) + 6 * c
        for a, b, c, d, e in zip(p, p[1:], p[2:], p[3:], p[4:])
    ]


def _gaussian5x5(rows, width: int, height: int):
    """
    5x5 Gaussian blur (kernel sum 256) with replicate-border clamping.

    Input/output: list of `bytes` rows (top-down), each of length `width`.
    """
    last = height - 1
    lut = _GAUSS_LUT

    def clamp_row(i: int) -> int:
        if i < 0:
            return 0
        if i > last:
            return last
        return i

    # Small cache so clamped duplicate rows at the borders are computed once.
    cache = {}

    def hrow(i: int):
        idx = clamp_row(i)
        r = cache.get(idx)
        if r is None:
            r = _hpass_15641(rows[idx])
            cache[idx] = r
        return r

    window = [hrow(k) for k in range(-2, 3)]
    out_rows = []

    for y in range(height):
        r0, r1, r2, r3, r4 = window
        out_rows.append(bytes([
            lut[a + e + 4 * (b + d) + 6 * c]
            for a, b, c, d, e in zip(r0, r1, r2, r3, r4)
        ]))

        if y < last:
            # Drop horizontal rows that are no longer needed.
            stale = clamp_row(y - 2)
            if stale != clamp_row(y - 1) and stale in cache:
                del cache[stale]
            window.pop(0)
            window.append(hrow(y + 3))

    return out_rows


# ---------------------------------------------------------------------------
# BMP writing
# ---------------------------------------------------------------------------
def _write_gray_bmp(rows, width: int, height: int) -> bytes:
    """
    Write a standard 54-byte-header, bottom-up, uncompressed 24-bit BMP with
    B = G = R = Y for every pixel. `rows` are top-down luminance rows.
    """
    row_bytes = width * 3
    stride = (row_bytes + 3) & ~3
    image_size = stride * height
    file_size = 54 + image_size

    out = bytearray(file_size)

    # BITMAPFILEHEADER (14 bytes)
    struct.pack_into("<2sIHHI", out, 0, b"BM", file_size, 0, 0, 54)
    # BITMAPINFOHEADER (40 bytes)
    struct.pack_into(
        "<IiiHHIIiiII",
        out,
        14,
        40,           # header size
        width,        # width
        height,       # positive height => bottom-up
        1,            # planes
        24,           # bits per pixel
        0,            # BI_RGB
        image_size,   # image size
        2835,         # x pixels per meter (~72 DPI)
        2835,         # y pixels per meter
        0,            # colors used
        0,            # important colors
    )

    # Pixel array, bottom-up. Padding bytes are already zero.
    for file_row in range(height):
        y_vals = rows[height - 1 - file_row]
        base = 54 + file_row * stride
        end = base + row_bytes
        out[base:end:3] = y_vals          # B
        out[base + 1:end:3] = y_vals      # G
        out[base + 2:end:3] = y_vals      # R

    return bytes(out)


# ---------------------------------------------------------------------------
# Pure processing entry point
# ---------------------------------------------------------------------------
def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    if not isinstance(bmp_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("process_stage expects a bytes-like object")
    data = bytes(bmp_bytes)

    width, height, y_rows = _parse_bmp_luminance(data)

    # Filter 7: 3x3 median
    median_rows = _median3x3(y_rows, width, height)
    del y_rows

    # Filter 8: 5x5 Gaussian blur
    blurred_rows = _gaussian5x5(median_rows, width, height)
    del median_rows

    return _write_gray_bmp(blurred_rows, width, height)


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