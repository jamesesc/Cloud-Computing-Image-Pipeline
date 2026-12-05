import struct
from typing import Tuple

import boto3
from Inspector import *

s3_client = boto3.client("s3")

RLE_MAGIC = b"RLE1"
MAX_RUN_LENGTH = 255


def _parse_bmp_metadata(bmp_bytes: bytes) -> Tuple[int, int, int, int, bool]:
    """Parse and validate a 24-bit uncompressed BMP header.

    Returns:
        Tuple of (width, height, pixel_offset, row_stride, is_bottom_up).
    """
    if len(bmp_bytes) < 54:
        raise ValueError("Input data is too short to be a valid 24-bit BMP file.")

    if bmp_bytes[0:2] != b"BM":
        raise ValueError("Invalid BMP signature; expected b'BM'.")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
    bpp, compression = struct.unpack_from("<HI", bmp_bytes, 28)

    if bpp != 24:
        raise ValueError(f"Unsupported BMP bit depth: {bpp} (expected 24).")
    if compression != 0:
        raise ValueError(f"Unsupported BMP compression: {compression} (expected 0 / BI_RGB).")
    if width < 0:
        raise ValueError(f"Invalid BMP width: {width}.")

    is_bottom_up = raw_height > 0
    height = abs(raw_height)
    row_stride = (width * 3 + 3) & ~3

    if height > 0 and width > 0:
        min_required_bytes = pixel_offset + (height - 1) * row_stride + width * 3
        if len(bmp_bytes) < min_required_bytes:
            raise ValueError(
                f"BMP data is truncated: expected at least {min_required_bytes} bytes, "
                f"got {len(bmp_bytes)} bytes."
            )

    return width, height, pixel_offset, row_stride, is_bottom_up


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory Stage 5 processing: extract single-channel edge pixels and RLE-encode."""
    if not isinstance(bmp_bytes, (bytes, bytearray)):
        bmp_bytes = bytes(bmp_bytes)

    width, height, pixel_offset, row_stride, is_bottom_up = _parse_bmp_metadata(bmp_bytes)

    header = struct.pack("<4sII", RLE_MAGIC, width, height)
    if width == 0 or height == 0:
        return header

    out = bytearray(header)
    append = out.append
    extend = out.extend

    row_pixel_bytes = width * 3
    zero_row = bytes(width)
    full_zero_pair = b"\xff\x00"

    if is_bottom_up:
        row_indices = range(height - 1, -1, -1)
        first_row_offset = pixel_offset + (height - 1) * row_stride
    else:
        row_indices = range(height)
        first_row_offset = pixel_offset

    prev = bmp_bytes[first_row_offset]
    run_len = 0

    for row_idx in row_indices:
        row_start = pixel_offset + row_idx * row_stride
        row = bmp_bytes[row_start : row_start + row_pixel_bytes : 3]

        if row == zero_row:
            if prev == 0:
                total = run_len + width
            else:
                append(run_len)
                append(prev)
                prev = 0
                total = width

            full_chunks, rem = divmod(total, MAX_RUN_LENGTH)
            if rem == 0:
                full_chunks -= 1
                rem = MAX_RUN_LENGTH
            if full_chunks > 0:
                extend(full_zero_pair * full_chunks)
            run_len = rem
            continue

        for b in row:
            if b == prev:
                if run_len == MAX_RUN_LENGTH:
                    append(MAX_RUN_LENGTH)
                    append(prev)
                    run_len = 1
                else:
                    run_len += 1
            else:
                append(run_len)
                append(prev)
                prev = b
                run_len = 1

    append(run_len)
    append(prev)

    return bytes(out)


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

    inspector.addAttribute("stage", "stage5")
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))
    inspector.addAttribute(
        "compression_ratio",
        round(len(raw_bytes) / len(out_bytes), 4) if len(out_bytes) > 0 else 0.0,
    )

    inspector.inspectAllDeltas()
    return inspector.finish()