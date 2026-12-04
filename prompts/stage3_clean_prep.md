## 5. Stage Task — Stage 3: Clean & Prep (`stage3`)

<stage_task>
- **Stage ID:** `"stage3"`
- **Input:** Uncompressed 24-bit grayscale BMP (`1920x1080`, where `B = G = R = Y` from Stage 2).
- **Output:** Uncompressed 24-bit grayscale BMP (`1920x1080`, stored with `B = G = R = Y`).
- **Boundary Policy (Both Filters):** Use **edge clamping (replicate border pixels)** so out-of-bounds neighbor indices clamp to `[0, width - 1]` and `[0, height - 1]`. Output dimensions must remain identical to input dimensions.

Implement `process_stage(bmp_bytes: bytes) -> bytes` to extract the single luminance channel `Y` and apply the following two spatial smoothing filters sequentially:

1. **Filter 7 — 3x3 Median Filter:**
   - For every pixel `(x, y)`, gather the 9 luminance values in the 3x3 neighborhood `[x-1..x+1] x [y-1..y+1]` (using edge clamping), sort them, and replace `(x, y)` with the 5th value (index `4`).

2. **Filter 8 — 5x5 Gaussian Blur:**
   - Convolve the output of Filter 7 with the following normalized 5x5 discrete Gaussian kernel (sum of weights = `256`):
     ```text
     1   4   6   4   1
     4  16  24  16   4
     6  24  36  24   6
     4  16  24  16   4
     1   4   6   4   1
     ```
   - For each pixel `(x, y)`, compute the weighted sum over `[x-2..x+2] x [y-2..y+2]` (using edge clamping), divide by `256.0`, round to the nearest integer, and clamp to `[0, 255]`.

Write the resulting `width x height` luminance grid as a valid uncompressed 24-bit BMP with `B = G = R = Y` for every pixel. Output the complete `handler.py` for Stage 3 now.
</stage_task>