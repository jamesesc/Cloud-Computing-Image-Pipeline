import struct

import boto3
from Inspector import *

s3_client = boto3.client("s3")

STAGE_ID = "stage5"
RLE_MAGIC = b"RLE1"
MAX_RUN = 255


def _parse_bmp_luminance(bmp_bytes: bytes):
    """
    Parse an uncompressed 24-bit BMP and extract one luminance byte per pixel
    (the B channel, since B = G = R for Stage 4 edge maps).

    Returns (width, height, luminance_bytearray), where pixels are ordered
    top-to-bottom, left-to-right, with all scanline padding removed.
    """
    if len(bmp_bytes) < 54:
        raise ValueError("Input too small to be a valid BMP file")
    if bmp_bytes[0:2] != b"BM":
        raise ValueError("Invalid BMP signature (expected b'BM')")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width = struct.unpack_from("<i", bmp_bytes, 18)[0]
    raw_height = struct.unpack_from("<i", bmp_bytes, 22)[0]
    bits_per_pixel = struct.unpack_from("<H", bmp_bytes, 28)[0]
    compression = struct.unpack_from("<I", bmp_bytes, 30)[0]

    if bits_per_pixel != 24:
        raise ValueError("Unsupported BMP bit depth: %d (expected 24)" % bits_per_pixel)
    if compression != 0:
        raise ValueError("Unsupported BMP compression: %d (expected BI_RGB = 0)" % compression)
    if width <= 0:
        raise ValueError("Invalid BMP width: %d" % width)
    if raw_height == 0:
        raise ValueError("Invalid BMP height: 0")

    bottom_up = raw_height > 0
    height = raw_height if bottom_up else -raw_height

    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3

    required = pixel_offset + row_stride * (height - 1) + row_bytes
    if len(bmp_bytes) < required:
        raise ValueError(
            "BMP pixel data truncated: need %d bytes, have %d" % (required, len(bmp_bytes))
        )

    luminance = bytearray(width * height)
    dst = 0
    for y in range(height):
        # y is the top-to-bottom output row; map to the stored file row.
        file_row = (height - 1 - y) if bottom_up else y
        start = pixel_offset + file_row * row_stride
        # Take every 3rd byte starting at the B channel; padding is excluded
        # because the slice ends at start + width * 3.
        luminance[dst:dst + width] = bmp_bytes[start:start + row_bytes:3]
        dst += width

    return width, height, luminance


def _rle_encode(data) -> bytearray:
    """
    Raw byte-level run-length encoding into [run_length, value] pairs.
    Runs longer than 255 are split into multiple pairs.
    """
    out = bytearray()
    n = len(data)
    if n == 0:
        return out

    append = out.append
    view = memoryview(data)

    prev = view[0]
    count = 1
    for b in view[1:]:
        if b == prev and count < MAX_RUN:
            count += 1
        else:
            append(count)
            append(prev)
            prev = b
            count = 1

    append(count)
    append(prev)
    view.release()
    return out


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    width, height, luminance = _parse_bmp_luminance(bmp_bytes)

    header = RLE_MAGIC + struct.pack("<II", width, height)
    payload = _rle_encode(luminance)

    return header + bytes(payload)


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
    inspector.addAttribute(
        "compression_ratio",
        round(len(raw_bytes) / len(out_bytes), 4) if len(out_bytes) > 0 else 0.0,
    )

    inspector.inspectAllDeltas()
    return inspector.finish()