import struct
import boto3
from Inspector import *

TARGET_WIDTH = 1920
TARGET_HEIGHT = 1080
TARGET_ASPECT_RATIO = 16.0 / 9.0
STAGE_ID = "stage1"

s3_client = boto3.client("s3")


def _parse_bmp_24(bmp_bytes: bytes) -> tuple[int, int, list[bytes]]:
    """Parse an uncompressed 24-bit BMP into (width, height, top_down_bgr_rows)."""
    if len(bmp_bytes) < 54:
        raise ValueError("Input buffer is too small to be a valid BMP file.")

    if bmp_bytes[0:2] != b"BM":
        raise ValueError("Invalid BMP signature; expected b'BM'.")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
    bpp = struct.unpack_from("<H", bmp_bytes, 28)[0]
    compression = struct.unpack_from("<I", bmp_bytes, 30)[0]

    if width <= 0 or raw_height == 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{raw_height}.")
    if bpp != 24:
        raise ValueError(f"Unsupported BMP bit depth: {bpp} (expected 24).")
    if compression != 0:
        raise ValueError(f"Unsupported BMP compression: {compression} (expected 0 / BI_RGB).")

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height

    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3

    min_required = pixel_offset + (height - 1) * row_stride + row_bytes
    if min_required > len(bmp_bytes):
        raise ValueError("Truncated BMP pixel array.")

    if top_down:
        rows = [
            bmp_bytes[pixel_offset + y * row_stride : pixel_offset + y * row_stride + row_bytes]
            for y in range(height)
        ]
    else:
        rows = [
            bmp_bytes[
                pixel_offset + (height - 1 - y) * row_stride :
                pixel_offset + (height - 1 - y) * row_stride + row_bytes
            ]
            for y in range(height)
        ]

    return width, height, rows


def _encode_bmp_24(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode top-down 24-bit BGR rows as a standard 54-byte-header bottom-up BMP."""
    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3
    padding = b"\x00" * (row_stride - row_bytes)

    pixel_offset = 54
    pixel_data_size = row_stride * height
    file_size = pixel_offset + pixel_data_size

    file_header = struct.pack("<2sIII", b"BM", file_size, 0, pixel_offset)
    dib_header = struct.pack(
        "<IiiHHIIiiII",
        40,               # BITMAPINFOHEADER size
        width,            # Image width
        height,           # Positive height -> bottom-up row storage
        1,                # Color planes
        24,               # Bits per pixel
        0,                # BI_RGB (uncompressed)
        pixel_data_size,  # Raw pixel array size including row padding
        2835,             # Horizontal resolution (72 DPI)
        2835,             # Vertical resolution (72 DPI)
        0,                # Colors in palette
        0,                # Important colors
    )

    chunks = [file_header, dib_header]
    if padding:
        for row in reversed(rows):
            chunks.append(row)
            chunks.append(padding)
    else:
        chunks.extend(reversed(rows))

    return b"".join(chunks)


def _mirror_horizontal(rows: list[bytes], width: int) -> list[bytes]:
    """Filter 1: Flip the image horizontally across the vertical axis."""
    row_len = width * 3
    mirrored_rows: list[bytes] = []
    for row in rows:
        dst = bytearray(row_len)
        dst[0::3] = row[-3::-3]
        dst[1::3] = row[-2::-3]
        dst[2::3] = row[-1::-3]
        mirrored_rows.append(bytes(dst))
    return mirrored_rows


def _center_crop_16_9(rows: list[bytes], width: int, height: int) -> tuple[int, int, list[bytes]]:
    """Filter 2: Center-crop to the largest centered 16:9 bounding box."""
    if width / height > TARGET_ASPECT_RATIO:
        crop_h = height
        crop_w = min(width, int(round(height * 16.0 / 9.0)))
    else:
        crop_w = width
        crop_h = min(height, int(round(width * 9.0 / 16.0)))

    crop_w = max(1, crop_w)
    crop_h = max(1, crop_h)

    x0 = (width - crop_w) // 2
    y0 = (height - crop_h) // 2

    byte_start = x0 * 3
    byte_end = (x0 + crop_w) * 3
    cropped_rows = [rows[y][byte_start:byte_end] for y in range(y0, y0 + crop_h)]

    return crop_w, crop_h, cropped_rows


def _bilinear_resize(
    rows: list[bytes],
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> list[bytes]:
    """Filter 3: Resize using separable per-channel bilinear interpolation."""
    h_identity = src_w == dst_w
    h_map: list[tuple[int, int, float]] = []

    if not h_identity:
        scale_x = src_w / float(dst_w)
        max_x = src_w - 1
        for dx in range(dst_w):
            src_x = (dx + 0.5) * scale_x - 0.5
            if src_x <= 0.0:
                x0 = 0
                x1 = 0
                wx = 0.0
            elif src_x >= max_x:
                x0 = max_x
                x1 = max_x
                wx = 0.0
            else:
                x0 = int(src_x)
                x1 = x0 + 1
                wx = src_x - x0

            o0 = x0 * 3
            o1 = x1 * 3
            h_map.append((o0, o1, wx))
            h_map.append((o0 + 1, o1 + 1, wx))
            h_map.append((o0 + 2, o1 + 2, wx))

    scale_y = src_h / float(dst_h)
    max_y = src_h - 1

    _round = round
    _zip = zip

    out_rows: list[bytes] = []
    h_cache: dict[int, list[float] | bytes] = {}

    for dy in range(dst_h):
        src_y = (dy + 0.5) * scale_y - 0.5
        if src_y <= 0.0:
            y0 = 0
            y1 = 0
            wy = 0.0
        elif src_y >= max_y:
            y0 = max_y
            y1 = max_y
            wy = 0.0
        else:
            y0 = int(src_y)
            y1 = y0 + 1
            wy = src_y - y0

        h_row0 = h_cache.get(y0)
        if h_row0 is None:
            src_row = rows[y0]
            h_row0 = (
                src_row
                if h_identity
                else [src_row[i0] + w * (src_row[i1] - src_row[i0]) for i0, i1, w in h_map]
            )

        if y1 == y0:
            h_row1 = h_row0
        else:
            h_row1 = h_cache.get(y1)
            if h_row1 is None:
                src_row = rows[y1]
                h_row1 = (
                    src_row
                    if h_identity
                    else [src_row[i0] + w * (src_row[i1] - src_row[i0]) for i0, i1, w in h_map]
                )

        h_cache = {y0: h_row0, y1: h_row1}

        if wy == 0.0:
            if h_identity:
                out_rows.append(bytes(h_row0))
            else:
                out_rows.append(bytes(map(_round, h_row0)))
        else:
            out_rows.append(
                bytes([_round(a + wy * (b - a)) for a, b in _zip(h_row0, h_row1)])
            )

    return out_rows


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    width, height, rows = _parse_bmp_24(bmp_bytes)
    mirrored_rows = _mirror_horizontal(rows, width)
    crop_w, crop_h, cropped_rows = _center_crop_16_9(mirrored_rows, width, height)
    resized_rows = _bilinear_resize(
        cropped_rows,
        crop_w,
        crop_h,
        TARGET_WIDTH,
        TARGET_HEIGHT,
    )
    return _encode_bmp_24(TARGET_WIDTH, TARGET_HEIGHT, resized_rows)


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