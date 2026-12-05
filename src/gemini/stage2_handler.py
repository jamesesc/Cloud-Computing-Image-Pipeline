import struct
import boto3
from Inspector import *

s3_client = boto3.client("s3")

# Precomputed LUT for Filter 4 (Brightness & Contrast: alpha=1.2, beta=10)
_BC_LUT: tuple[int, ...] = tuple(
    max(0, min(255, int(round(1.2 * (c - 128) + 128 + 10))))
    for c in range(256)
)

# Precomputed Rec. 601 luminance channel weights applied after Filter 4
_R_WEIGHTS: tuple[float, ...] = tuple(0.299 * c for c in _BC_LUT)
_G_WEIGHTS: tuple[float, ...] = tuple(0.587 * c for c in _BC_LUT)
_B_WEIGHTS: tuple[float, ...] = tuple(0.114 * c for c in _BC_LUT)


def _parse_bmp_channels(bmp_bytes: bytes) -> tuple[int, int, bytes, bytes, bytes]:
    """Parse an uncompressed 24-bit BMP into (width, height, B, G, R) bottom-up planes."""
    if len(bmp_bytes) < 54:
        raise ValueError("Input data too short to be a valid 24-bit BMP.")
    if bmp_bytes[0:2] != b"BM":
        raise ValueError("Invalid BMP signature (expected b'BM').")

    pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
    width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
    bpp, compression = struct.unpack_from("<HI", bmp_bytes, 28)

    if bpp != 24:
        raise ValueError(f"Unsupported BMP bit depth: {bpp} (expected 24).")
    if compression != 0:
        raise ValueError(f"Unsupported BMP compression: {compression} (expected 0).")
    if width <= 0 or raw_height == 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{raw_height}.")

    top_down = raw_height < 0
    height = -raw_height if top_down else raw_height
    row_bytes_len = width * 3
    row_stride = (row_bytes_len + 3) & ~3

    min_required = pixel_offset + (height - 1) * row_stride + row_bytes_len
    if len(bmp_bytes) < min_required:
        raise ValueError("Truncated BMP pixel array.")

    if not top_down and row_stride == row_bytes_len:
        pixel_end = pixel_offset + row_bytes_len * height
        b_plane = bmp_bytes[pixel_offset:pixel_end:3]
        g_plane = bmp_bytes[pixel_offset + 1 : pixel_end : 3]
        r_plane = bmp_bytes[pixel_offset + 2 : pixel_end : 3]
        return width, height, b_plane, g_plane, r_plane

    mv = memoryview(bmp_bytes)
    if top_down:
        row_starts = range(
            pixel_offset + (height - 1) * row_stride,
            pixel_offset - 1,
            -row_stride,
        )
    else:
        row_starts = range(
            pixel_offset,
            pixel_offset + height * row_stride,
            row_stride,
        )

    packed = b"".join(mv[start : start + row_bytes_len] for start in row_starts)
    b_plane = packed[0::3]
    g_plane = packed[1::3]
    r_plane = packed[2::3]
    return width, height, b_plane, g_plane, r_plane


def _apply_histogram_equalization(y_bytes: bytes, n_pixels: int) -> bytes:
    """Apply Filter 6 (Histogram Equalization) to an 8-bit luminance plane."""
    hist = [y_bytes.count(v) for v in range(256)]

    cdf = [0] * 256
    running = 0
    cdf_min = 0
    for v in range(256):
        running += hist[v]
        cdf[v] = running
        if cdf_min == 0 and running > 0:
            cdf_min = running

    if n_pixels == cdf_min:
        return y_bytes

    denom = n_pixels - cdf_min
    eq_lut = bytes(
        max(0, min(255, int(round(((cdf[v] - cdf_min) / denom) * 255.0))))
        for v in range(256)
    )
    return y_bytes.translate(eq_lut)


def _encode_grayscale_bmp(y_bytes: bytes, width: int, height: int) -> bytes:
    """Encode a bottom-up 8-bit luminance plane as a standard 24-bit BMP (B=G=R=Y)."""
    row_bytes_len = width * 3
    row_stride = (row_bytes_len + 3) & ~3
    pixel_array_size = row_stride * height
    file_size = 54 + pixel_array_size

    out = bytearray(file_size)
    struct.pack_into("<2sIHHI", out, 0, b"BM", file_size, 0, 0, 54)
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
        pixel_array_size,
        0,
        0,
        0,
        0,
    )

    if row_stride == row_bytes_len:
        out[54::3] = y_bytes
        out[55::3] = y_bytes
        out[56::3] = y_bytes
    else:
        bgr = bytearray(width * height * 3)
        bgr[0::3] = y_bytes
        bgr[1::3] = y_bytes
        bgr[2::3] = y_bytes
        mv_bgr = memoryview(bgr)
        src_off = 0
        dst_off = 54
        for _ in range(height):
            out[dst_off : dst_off + row_bytes_len] = mv_bgr[
                src_off : src_off + row_bytes_len
            ]
            src_off += row_bytes_len
            dst_off += row_stride

    return bytes(out)


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory Stage 2 processing: Brightness/Contrast -> Grayscale -> Histogram Equalization."""
    width, height, b_plane, g_plane, r_plane = _parse_bmp_channels(bmp_bytes)

    # Filters 4 & 5: Apply brightness/contrast LUT and compute Rec. 601 luminance
    r_vals = map(_R_WEIGHTS.__getitem__, r_plane)
    g_vals = map(_G_WEIGHTS.__getitem__, g_plane)
    b_vals = map(_B_WEIGHTS.__getitem__, b_plane)
    y_bytes = bytes(
        map(round, map(float.__add__, map(float.__add__, r_vals, g_vals), b_vals))
    )

    # Filter 6: Global histogram equalization
    y_eq = _apply_histogram_equalization(y_bytes, width * height)

    return _encode_grayscale_bmp(y_eq, width, height)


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

    inspector.addAttribute("stage", "stage2")
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))

    inspector.inspectAllDeltas()
    return inspector.finish()