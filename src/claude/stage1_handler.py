import struct
from typing import List, Tuple

import boto3
from Inspector import *

s3_client = boto3.client("s3")

STAGE_ID = "stage1"
DST_W = 1920
DST_H = 1080


# ---------------------------------------------------------------------------
# BMP parsing / encoding helpers
# ---------------------------------------------------------------------------

def _parse_bmp_header(data: bytes) -> Tuple[int, int, bool, int, int]:
    """Validate a 24-bit uncompressed BMP and return its layout.

    Returns (width, height, top_down, pixel_offset, row_stride).
    """
    if len(data) < 54:
        raise ValueError("Input too small to be a valid BMP file")
    if data[0:2] != b"BM":
        raise ValueError("Invalid BMP signature")

    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    width = struct.unpack_from("<i", data, 18)[0]
    raw_height = struct.unpack_from("<i", data, 22)[0]
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]

    if bpp != 24:
        raise ValueError("Unsupported bits per pixel: %d (expected 24)" % bpp)
    if compression != 0:
        raise ValueError("Unsupported compression: %d (expected BI_RGB)" % compression)
    if width <= 0 or raw_height == 0:
        raise ValueError("Invalid BMP dimensions")

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height
    row_stride = (width * 3 + 3) & ~3

    required = pixel_offset + (height - 1) * row_stride + width * 3
    if len(data) < required:
        raise ValueError("BMP pixel data is truncated")

    return width, height, top_down, pixel_offset, row_stride


def _encode_bmp(rows_top_down: List[bytes], width: int, height: int) -> bytes:
    """Encode top-down rows of packed BGR bytes as a bottom-up 24-bit BMP."""
    row_stride = (width * 3 + 3) & ~3
    pad = b"\x00" * (row_stride - width * 3)
    image_size = row_stride * height
    file_size = 54 + image_size

    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack(
        "<IiiHHIIiiII",
        40,          # header size
        width,       # width
        height,      # positive height => bottom-up
        1,           # planes
        24,          # bits per pixel
        0,           # BI_RGB
        image_size,  # image size
        2835,        # x pixels per meter (~72 DPI)
        2835,        # y pixels per meter
        0,           # colors used
        0,           # important colors
    )

    parts = [file_header, dib_header]
    if pad:
        for i in range(height - 1, -1, -1):
            parts.append(rows_top_down[i])
            parts.append(pad)
    else:
        for i in range(height - 1, -1, -1):
            parts.append(rows_top_down[i])
    return b"".join(parts)


# ---------------------------------------------------------------------------
# Core processing
# ---------------------------------------------------------------------------

def _compute_crop(width: int, height: int) -> Tuple[int, int, int, int]:
    """Largest centered 16:9 crop box: returns (x0, y0, crop_w, crop_h)."""
    target_ratio = 16.0 / 9.0
    if width / height > target_ratio:
        crop_h = height
        crop_w = min(width, int(round(height * 16.0 / 9.0)))
    else:
        crop_w = width
        crop_h = min(height, int(round(width * 9.0 / 16.0)))
    crop_w = max(1, crop_w)
    crop_h = max(1, crop_h)
    x0 = (width - crop_w) // 2
    y0 = (height - crop_h) // 2
    return x0, y0, crop_w, crop_h


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies).

    Applies: horizontal mirror -> centered 16:9 crop -> bilinear resize to 1920x1080.
    Mirroring and cropping are fused into the source-index mapping so no
    intermediate image buffers are materialized.
    """
    data = bmp_bytes if isinstance(bmp_bytes, bytes) else bytes(bmp_bytes)
    width, height, top_down, pixel_offset, row_stride = _parse_bmp_header(data)

    # Filter 2 geometry (computed on the mirrored image, whose size equals the original).
    crop_x0, crop_y0, crop_w, crop_h = _compute_crop(width, height)

    # ------------------------------------------------------------------
    # Precompute horizontal sampling tables (per output byte: dst_x*3 + c).
    # Cropped column cx -> mirrored column (crop_x0 + cx)
    #                   -> original column (width - 1 - (crop_x0 + cx)).
    # ------------------------------------------------------------------
    scale_x = crop_w / float(DST_W)
    max_sx = float(crop_w - 1)
    idx_a: List[int] = []
    idx_b: List[int] = []
    wgt_a: List[float] = []
    wgt_b: List[float] = []
    for dx in range(DST_W):
        sx = (dx + 0.5) * scale_x - 0.5
        if sx < 0.0:
            sx = 0.0
        elif sx > max_sx:
            sx = max_sx
        ix0 = int(sx)  # floor, since sx >= 0
        ix1 = ix0 + 1
        if ix1 > crop_w - 1:
            ix1 = crop_w - 1
        fx = sx - ix0
        inv_fx = 1.0 - fx
        off_a = (width - 1 - (crop_x0 + ix0)) * 3
        off_b = (width - 1 - (crop_x0 + ix1)) * 3
        for c in range(3):
            idx_a.append(off_a + c)
            idx_b.append(off_b + c)
            wgt_a.append(inv_fx)
            wgt_b.append(fx)

    # ------------------------------------------------------------------
    # Precompute vertical sampling tables.
    # ------------------------------------------------------------------
    scale_y = crop_h / float(DST_H)
    max_sy = float(crop_h - 1)
    y_table: List[Tuple[int, int, float, float]] = []
    for dy in range(DST_H):
        sy = (dy + 0.5) * scale_y - 0.5
        if sy < 0.0:
            sy = 0.0
        elif sy > max_sy:
            sy = max_sy
        iy0 = int(sy)
        iy1 = iy0 + 1
        if iy1 > crop_h - 1:
            iy1 = crop_h - 1
        fy = sy - iy0
        y_table.append((iy0, iy1, 1.0 - fy, fy))

    row_bytes = width * 3

    def horizontal_row(cy: int) -> List[float]:
        """Horizontally interpolated cropped/mirrored row cy (BGR interleaved floats)."""
        ty = crop_y0 + cy  # top-down row index in original image
        file_row = ty if top_down else (height - 1 - ty)
        start = pixel_offset + file_row * row_stride
        src = data[start:start + row_bytes]
        return [src[a] * p + src[b] * q
                for a, b, p, q in zip(idx_a, idx_b, wgt_a, wgt_b)]

    # Rolling cache of horizontally-resampled source rows (source rows are
    # visited monotonically, so only a couple of rows are alive at a time).
    cache = {}
    out_rows: List[bytes] = []

    for iy0, iy1, w_top, w_bot in y_table:
        top = cache.get(iy0)
        if top is None:
            top = horizontal_row(iy0)
            cache[iy0] = top
        bot = cache.get(iy1)
        if bot is None:
            bot = horizontal_row(iy1)
            cache[iy1] = bot

        # Evict rows that will never be needed again.
        if len(cache) > 2:
            for key in [k for k in cache if k < iy0]:
                del cache[key]

        # Convex combination of values in [0, 255] keeps results in range;
        # round() of any tiny float overshoot still yields 0..255, which
        # satisfies the [0, 255] clamp requirement.
        if w_bot == 0.0:
            out = [round(t) for t in top]
        else:
            out = [round(t * w_top + b * w_bot) for t, b in zip(top, bot)]
        out_rows.append(bytes(out))

    return _encode_bmp(out_rows, DST_W, DST_H)


# ---------------------------------------------------------------------------
# Lambda entry point (SAAF)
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