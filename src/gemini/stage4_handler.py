import struct
from typing import List, Tuple

import boto3
from Inspector import *

s3_client = boto3.client("s3")


def _build_sharp_clamp_lut() -> bytes:
    """Build LUT clamping 3x3 Laplacian sharpening outputs in [-1020, 1275] to [0, 255].

    Uses Python negative indexing wrap-around on a 2304-byte table:
      - indices [0, 255]     -> 0..255
      - indices [256, 1279]  -> 255 (covers [256, 1275])
      - indices [1280, 2303] -> 0   (negative indices [-1024, -1] cover [-1020, -1])
    """
    return bytes(range(256)) + (b"\xff" * 1024) + (b"\x00" * 1024)


def _build_square_lut() -> Tuple[int, ...]:
    """Build LUT mapping signed Sobel component d in [-1020, 1020] to d * d.

    Uses Python negative indexing wrap-around on a 2048-element tuple:
      - indices [0, 1020]    -> d * d
      - indices [1028, 2047] -> (2048 - i)^2 (negative indices [-1020, -1])
    """
    table = [0] * 2048
    for d in range(1, 1021):
        sq = d * d
        table[d] = sq
        table[2048 - d] = sq
    return tuple(table)


def _build_mag_lut() -> bytes:
    """Build exact LUT mapping s = gx^2 + gy^2 to edge in [0, 255].

    Exact equivalence to:
      mag = int(round(math.sqrt(s)))
      edge = 0 if mag < 32 else min(255, mag)

    Because (m +/- 0.5)^2 = m^2 +/- m + 0.25 is never an integer,
    round(sqrt(s)) == m if and only if m^2 - m + 1 <= s <= m^2 + m (count = 2*m).
    """
    max_sq_sum = 2 * (1020 * 1020)  # 2,080,800
    parts = [b"\x00" * 993]  # s in [0, 992] -> mag <= 31 -> edge = 0
    for m in range(32, 255):
        parts.append(bytes((m,)) * (2 * m))
    # Cumulative length after m = 254 is 993 + sum(2*m for m=32..254) = 64,771.
    # For all s >= 64,771, round(sqrt(s)) >= 255 -> edge = 255.
    parts.append(b"\xff" * (max_sq_sum + 1 - 64771))
    return b"".join(parts)


_SHARP_CLAMP_LUT: bytes = _build_sharp_clamp_lut()
_SQUARE_LUT: Tuple[int, ...] = _build_square_lut()
_MAG_LUT: bytes = _build_mag_lut()
_GRAY_TO_BGR: Tuple[bytes, ...] = tuple(bytes((v, v, v)) for v in range(256))


def _parse_grayscale_bmp(bmp_bytes: bytes) -> Tuple[int, int, List[bytes]]:
    """Parse an uncompressed 24-bit grayscale BMP into top-to-bottom Y rows."""
    if len(bmp_bytes) < 54 or bmp_bytes[0:2] != b"BM":
        raise ValueError("Invalid BMP file header")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
    bpp = struct.unpack_from("<H", bmp_bytes, 28)[0]
    compression = struct.unpack_from("<I", bmp_bytes, 30)[0]

    if width <= 0 or raw_height == 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{raw_height}")
    if bpp != 24:
        raise ValueError(f"Unsupported BMP bit depth: {bpp} (expected 24)")
    if compression != 0:
        raise ValueError(f"Unsupported BMP compression: {compression} (expected 0)")

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height
    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3

    if pixel_offset + row_stride * height > len(bmp_bytes):
        raise ValueError("Truncated BMP pixel array")

    # Input is 24-bit grayscale (B = G = R = Y), so every 3rd byte extracts Y.
    if top_down:
        rows = [
            bmp_bytes[
                pixel_offset + i * row_stride : pixel_offset + i * row_stride + row_bytes : 3
            ]
            for i in range(height)
        ]
    else:
        rows = [
            bmp_bytes[
                pixel_offset + i * row_stride : pixel_offset + i * row_stride + row_bytes : 3
            ]
            for i in range(height - 1, -1, -1)
        ]

    return width, height, rows


def _apply_laplacian_sharpen(rows: List[bytes], height: int) -> List[bytes]:
    """Filter 9: 3x3 Laplacian sharpening with edge-clamped borders."""
    clamp_lut = _SHARP_CLAMP_LUT
    sharpened: List[bytes] = []
    last_y = height - 1

    for y in range(height):
        up = rows[y - 1 if y > 0 else 0]
        mid = rows[y]
        down = rows[y + 1 if y < last_y else last_y]
        mid_l = mid[:1] + mid[:-1]
        mid_r = mid[1:] + mid[-1:]

        sharpened.append(
            bytes(
                [
                    clamp_lut[5 * m - l - r - u - d]
                    for m, l, r, u, d in zip(mid, mid_l, mid_r, up, down)
                ]
            )
        )

    return sharpened


def _horiz_smooth(row: bytes) -> List[int]:
    """Apply 1D horizontal [1, 2, 1] smoothing with edge clamping."""
    row_l = row[:1] + row[:-1]
    row_r = row[1:] + row[-1:]
    return [l + 2 * c + r for l, c, r in zip(row_l, row, row_r)]


def _apply_sobel_to_bgr_rows(
    sharp_rows: List[bytes], width: int, height: int
) -> List[bytes]:
    """Filter 10: Separable 3x3 Sobel edge detection encoded as padded 24-bit BGR rows.

    Uses exact separability of the Sobel kernels with edge-clamped boundaries:
      Gx = [-1, 0, 1] horizontally on vertical [1, 2, 1] sum
      Gy = [-1, 0, 1] vertically on horizontal [1, 2, 1] sum
    """
    sq_lut = _SQUARE_LUT
    mag_lut = _MAG_LUT
    gray_to_bgr = _GRAY_TO_BGR

    row_bytes = width * 3
    row_stride = (row_bytes + 3) & ~3
    pad_bytes = b"\x00" * (row_stride - row_bytes)

    last_y = height - 1
    hs_curr = _horiz_smooth(sharp_rows[0])
    hs_prev = hs_curr
    hs_next = _horiz_smooth(sharp_rows[1]) if height > 1 else hs_curr

    bgr_rows: List[bytes] = []

    for y in range(height):
        up = sharp_rows[y - 1 if y > 0 else 0]
        mid = sharp_rows[y]
        down = sharp_rows[y + 1 if y < last_y else last_y]

        vs = [u + 2 * m + d for u, m, d in zip(up, mid, down)]
        vs_l = [vs[0]] + vs[:-1]
        vs_r = vs[1:] + [vs[-1]]

        bgr_row = b"".join(
            [
                gray_to_bgr[mag_lut[sq_lut[vr - vl] + sq_lut[hd - hu]]]
                for vl, vr, hu, hd in zip(vs_l, vs_r, hs_prev, hs_next)
            ]
        )
        if pad_bytes:
            bgr_row += pad_bytes
        bgr_rows.append(bgr_row)

        hs_prev = hs_curr
        hs_curr = hs_next
        if y + 2 < height:
            hs_next = _horiz_smooth(sharp_rows[y + 2])

    return bgr_rows


def _encode_24bit_bmp(width: int, height: int, bgr_rows_top_down: List[bytes]) -> bytes:
    """Write a standard 54-byte header bottom-up 24-bit uncompressed BMP."""
    row_stride = (width * 3 + 3) & ~3
    image_size = row_stride * height
    file_size = 54 + image_size

    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack(
        "<IiiHHIIiiII",
        40,          # BITMAPINFOHEADER size
        width,       # Width in pixels
        height,      # Positive height -> bottom-up row order
        1,           # Color planes
        24,          # Bits per pixel
        0,           # Compression = BI_RGB
        image_size,  # Pixel array size including padding
        0,           # X pixels per meter
        0,           # Y pixels per meter
        0,           # Colors used
        0,           # Important colors
    )

    return b"".join([file_header, dib_header, *reversed(bgr_rows_top_down)])


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory Stage 4 edge extraction (Laplacian sharpen + Sobel edge map)."""
    width, height, y_rows = _parse_grayscale_bmp(bmp_bytes)
    sharp_rows = _apply_laplacian_sharpen(y_rows, height)
    bgr_rows = _apply_sobel_to_bgr_rows(sharp_rows, width, height)
    return _encode_24bit_bmp(width, height, bgr_rows)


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

    inspector.addAttribute("stage", "stage4")
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))

    inspector.inspectAllDeltas()
    return inspector.finish()