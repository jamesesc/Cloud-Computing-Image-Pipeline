## 5. Stage Task — Stage 4: Edge Extraction (`stage4`)

<stage_task>
- **Stage ID:** `"stage4"`
- **Input:** Uncompressed 24-bit grayscale BMP (`1920x1080`, where `B = G = R = Y` from Stage 3).
- **Output:** Uncompressed 24-bit grayscale edge-map BMP (`1920x1080`, stored with `B = G = R = edge`).
- **Boundary Policy (Both Filters):** Use **edge clamping (replicate border pixels)** so out-of-bounds neighbor indices clamp to `[0, width - 1]` and `[0, height - 1]`. Output dimensions must remain identical to input dimensions.

Implement `process_stage(bmp_bytes: bytes) -> bytes` to extract the single luminance channel `Y` and apply the following two convolution filters sequentially:

1. **Filter 9 — Image Sharpening (3x3 Laplacian Kernel):**
   - Convolve the input luminance grid with this exact 3x3 sharpening kernel:
     ```text
      0  -1   0
     -1   5  -1
      0  -1   0
     ```
   - Clamp each sharpened pixel to `[0, 255]`.

2. **Filter 10 — Sobel Edge Detection:**
   - Convolve the sharpened grid from Filter 9 with the horizontal (`Gx`) and vertical (`Gy`) 3x3 Sobel kernels:
     ```text
     Gx:               Gy:
     -1   0   1        -1  -2  -1
     -2   0   2         0   0   0
     -1   0   1         1   2   1
     ```
   - Compute the gradient magnitude: `mag = int(round(math.sqrt(gx * gx + gy * gy)))`.
   - Apply a noise-floor cutoff to produce a clean high-contrast edge map suitable for downstream RLE compression:
     - `edge = 0 if mag < 32 else min(255, mag)`

Write the resulting `width x height` edge map as a valid uncompressed 24-bit BMP with `B = G = R = edge` for every pixel. Output the complete `handler.py` for Stage 4 now.
</stage_task>