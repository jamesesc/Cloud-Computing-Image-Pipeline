## 5. Stage Task — Stage 2: Color (`stage2`)

<stage_task>
- **Stage ID:** `"stage2"`
- **Input:** Uncompressed 24-bit color BMP (`1920x1080` from Stage 1).
- **Output:** Uncompressed 24-bit grayscale BMP (`1920x1080`, stored with `B = G = R = Y`).

Implement `process_stage(bmp_bytes: bytes) -> bytes` to parse the input 24-bit BMP and apply the following three tonal filters sequentially:

1. **Filter 4 — Brightness & Contrast Adjustment:**
   - Apply a fixed linear contrast gain (`alpha = 1.2`) centered at mid-gray `128` and brightness shift (`beta = 10`) to each R, G, and B channel independently:
     - `c_out = clamp(int(round(1.2 * (c - 128) + 128 + 10)), 0, 255)`

2. **Filter 5 — Luminance Grayscale:**
   - Convert each adjusted `(R, G, B)` pixel to a single integer luminance value `Y` using Rec. 601 perception weights (remember BMP stores pixels in BGR order):
     - `Y = clamp(int(round(0.299 * R + 0.587 * G + 0.114 * B)), 0, 255)`

3. **Filter 6 — Histogram Equalization:**
   - Build a 256-bin histogram of `Y` across all `N = width * height` pixels.
   - Compute the cumulative distribution function `cdf[0..255]` and locate `cdf_min` (the first non-zero value in `cdf`).
   - If `N == cdf_min` (uniform flat image), leave all pixel values unchanged. Otherwise, map every pixel value `v` using:
     - `v_eq = clamp(int(round(((cdf[v] - cdf_min) / (N - cdf_min)) * 255.0)), 0, 255)`

Write the equalized `width x height` image as a valid uncompressed 24-bit BMP with `B = G = R = v_eq` for every pixel. Output the complete `handler.py` for Stage 2 now.
</stage_task>