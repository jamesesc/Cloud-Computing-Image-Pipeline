## 5. Stage Task — Stage 5: Compression (`stage5`)

<stage_task>
- **Stage ID:** `"stage5"`
- **Input:** Uncompressed 24-bit grayscale edge-map BMP (`1920x1080`, where `B = G = R = edge` from Stage 4).
- **Output:** Custom raw Run-Length Encoded (`.rle`) binary byte stream uploaded directly to S3 at `output_key`.

Implement `process_stage(bmp_bytes: bytes) -> bytes` to parse the input 24-bit BMP and apply Filter 11 from scratch:

1. **Filter 11 — Raw Byte-Level Run-Length Encoding (RLE):**
   - Extract the single luminance byte per pixel (`B` byte, since `B = G = R`) ordered **top-to-bottom, left-to-right** (respecting the input BMP's bottom-up vs. top-down sign of `height` and skipping scanline padding bytes).
   - Encode consecutive identical byte values into 2-byte pairs `[run_length, pixel_value]`:
     - `run_length` is an unsigned 8-bit integer (`1..255`).
     - If a run of identical pixels exceeds `255`, emit a `(255, pixel_value)` pair and continue counting the remainder in subsequent pairs.
   - Prepend a 12-byte little-endian binary header before the RLE payload:
     - Bytes `0..4`: ASCII magic bytes `b'RLE1'`
     - Bytes `4..8`: Image width (`<I`)
     - Bytes `8..12`: Image height (`<I`)
   - Return the complete binary `bytes` (`header + rle_payload`).

2. **Additional SAAF Metric:**
   - Inside `yourFunction(request, context)`, also record:
     - `inspector.addAttribute("compression_ratio", round(len(raw_bytes) / len(out_bytes), 4) if len(out_bytes) > 0 else 0.0)`

Output the complete `handler.py` for Stage 5 now.
</stage_task>