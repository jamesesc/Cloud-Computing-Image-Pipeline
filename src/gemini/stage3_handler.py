import struct
import boto3
from Inspector import *

s3_client = boto3.client("s3")

# Precomputed lookup table mapping exact 5x5 Gaussian integer sums (0..65280)
# to round(sum / 256.0) clamped to [0, 255].
_GAUSS_LUT: bytes = bytes(min(255, max(0, round(v / 256.0))) for v in range(65281))


def _parse_grayscale_bmp(bmp_bytes: bytes) -> tuple[int, int, list[bytes]]:
    """Parse an uncompressed 24-bit grayscale BMP into top-down single-channel rows."""
    if len(bmp_bytes) < 54 or bmp_bytes[:2] != b"BM":
        raise ValueError("Invalid BMP file header")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
    bpp, compression = struct.unpack_from("<HI", bmp_bytes, 28)

    if bpp != 24 or compression != 0:
        raise ValueError(
            f"Unsupported BMP format: bpp={bpp}, compression={compression}"
        )

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height

    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{height}")

    row_stride = (width * 3 + 3) & ~3
    row_bytes_len = width * 3

    if pixel_offset + (height - 1) * row_stride + row_bytes_len > len(bmp_bytes):
        raise ValueError("BMP pixel data is truncated")

    # Input is grayscale (B = G = R = Y); slicing with step 3 extracts Y directly.
    rows: list[bytes] = []
    if top_down:
        for y in range(height):
            start = pixel_offset + y * row_stride
            rows.append(bmp_bytes[start : start + row_bytes_len : 3])
    else:
        for y in range(height - 1, -1, -1):
            start = pixel_offset + y * row_stride
            rows.append(bmp_bytes[start : start + row_bytes_len : 3])

    return width, height, rows


def _encode_grayscale_bmp(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode top-down single-channel rows into a standard 54-byte-header 24-bit BMP."""
    row_stride = (width * 3 + 3) & ~3
    image_size = row_stride * height
    file_size = 54 + image_size

    out = bytearray(file_size)

    # 14-byte BITMAPFILEHEADER
    struct.pack_into("<2sIHHI", out, 0, b"BM", file_size, 0, 0, 54)
    # 40-byte BITMAPINFOHEADER (positive height -> bottom-up scanlines, BI_RGB = 0)
    struct.pack_into(
        "<IiiHHIIiiII",
        out,
        14,
        40,
        width,
        height,
        1,
        24,
        0,
        image_size,
        0,
        0,
        0,
        0,
    )

    row_bytes_len = width * 3
    for y in range(height):
        row = rows[y]
        base = 54 + (height - 1 - y) * row_stride
        end = base + row_bytes_len
        out[base:end:3] = row
        out[base + 1 : end : 3] = row
        out[base + 2 : end : 3] = row

    return bytes(out)


def _median_filter_3x3(rows: list[bytes], width: int, height: int) -> list[bytes]:
    """Apply an exact 3x3 median filter with edge-clamped boundaries.

    Uses the exact 3x3 column-sorted median identity:
        med9 = med3(max(col_mins), med3(col_meds), min(col_maxs))
    executed via C-level map(min/max, ...) over padded byte rows.
    """
    padded_rows = [r[:1] + r + r[-1:] for r in rows]
    padded = [padded_rows[0]] + padded_rows + [padded_rows[-1]]

    out_rows: list[bytes] = []
    pair_min = b""
    pair_max = b""

    for y in range(height):
        if (y & 1) == 0:
            r_mid = padded[y + 1]
            r_bot = padded[y + 2]
            pair_min = bytes(map(min, r_mid, r_bot))
            pair_max = bytes(map(max, r_mid, r_bot))
            r_other = padded[y]
        else:
            r_other = padded[y + 2]

        # Column-wise min, median, max across the 3 rows for every x in [0..width+1]
        col_min = bytes(map(min, pair_min, r_other))
        col_med = bytes(map(min, pair_max, map(max, pair_min, r_other)))
        col_max = bytes(map(max, pair_max, r_other))

        # Horizontal reduction across the 3 adjacent columns for every x in [0..width-1]
        a = bytes(map(max, col_min[:-2], col_min[1:-1], col_min[2:]))
        c = bytes(map(min, col_max[:-2], col_max[1:-1], col_max[2:]))

        m0 = col_med[:-2]
        m1 = col_med[1:-1]
        m2 = col_med[2:]
        b = bytes(map(min, map(max, m0, m1), map(max, map(min, m0, m1), m2)))

        # Final median of (a, b, c)
        out_rows.append(
            bytes(map(min, map(max, a, b), map(max, map(min, a, b), c)))
        )

    return out_rows


def _gaussian_horiz_row(row: bytes) -> list[int]:
    """Compute exact 1D [1, 4, 6, 4, 1] horizontal weighted sums with edge clamping."""
    pr = row[:1] * 2 + row + row[-1:] * 2
    return [
        a + e + ((b + d) << 2) + c * 6
        for a, b, c, d, e in zip(pr, pr[1:], pr[2:], pr[3:], pr[4:])
    ]


def _gaussian_blur_5x5(rows: list[bytes], width: int, height: int) -> list[bytes]:
    """Apply an exact separable 5x5 discrete Gaussian blur (kernel sum = 256) with edge clamping."""
    h_first = _gaussian_horiz_row(rows[0])
    h_r0 = h_first
    h_r1 = h_first
    h_r2 = h_first
    h_r3 = _gaussian_horiz_row(rows[1]) if height > 1 else h_first
    h_r4 = _gaussian_horiz_row(rows[2]) if height > 2 else h_r3

    lut = _GAUSS_LUT
    out_rows: list[bytes] = []

    for y in range(height):
        out_rows.append(
            bytes(
                [
                    lut[a + e + ((b + d) << 2) + c * 6]
                    for a, b, c, d, e in zip(h_r0, h_r1, h_r2, h_r3, h_r4)
                ]
            )
        )
        next_idx = y + 3
        h_next = _gaussian_horiz_row(rows[next_idx]) if next_idx < height else h_r4
        h_r0, h_r1, h_r2, h_r3, h_r4 = h_r1, h_r2, h_r3, h_r4, h_next

    return out_rows


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    width, height, rows = _parse_grayscale_bmp(bmp_bytes)
    median_rows = _median_filter_3x3(rows, width, height)
    blurred_rows = _gaussian_blur_5x5(median_rows, width, height)
    return _encode_grayscale_bmp(width, height, blurred_rows)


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

    inspector.addAttribute("stage", "stage3")
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))

    inspector.inspectAllDeltas()
    return inspector.finish()