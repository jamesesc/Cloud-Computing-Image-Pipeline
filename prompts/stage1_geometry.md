## 5. Stage Task — Stage 1: Geometry (`stage1`)

<stage_task>
- **Stage ID:** `"stage1"`
- **Input:** Uncompressed 24-bit color BMP (arbitrary resolution).
- **Output:** Uncompressed 24-bit color BMP at exact resolution `1920x1080`.

Implement `process_stage(bmp_bytes: bytes) -> bytes` to parse the input 24-bit BMP and apply the following three spatial filters sequentially:

1. **Filter 1 — Horizontal Mirroring:**
   - Flip the image horizontally (left-to-right) across the vertical axis so pixel `(x, y)` moves to `(width - 1 - x, y)`.

2. **Filter 2 — Center-Crop (16:9 Aspect Ratio):**
   - Crop around the center of the horizontally mirrored image to extract the largest centered bounding box matching a `16:9` aspect ratio (`target_ratio = 16.0 / 9.0`):
     - If `width / height > 16.0 / 9.0`: set `crop_h = height` and `crop_w = min(width, int(round(height * 16.0 / 9.0)))`.
     - Otherwise: set `crop_w = width` and `crop_h = min(height, int(round(width * 9.0 / 16.0)))`.
   - Center offsets: `x0 = (width - crop_w) // 2`, `y0 = (height - crop_h) // 2`.

3. **Filter 3 — Bilinear Resize (1080p Target):**
   - Scale the cropped `crop_w x crop_h` image to `dst_w = 1920`, `dst_h = 1080` using bilinear interpolation independently on each color channel (B, G, R).
   - Map each destination pixel center `(dst_x, dst_y)` to source coordinates:
     - `src_x = (dst_x + 0.5) * (crop_w / 1920.0) - 0.5`
     - `src_y = (dst_y + 0.5) * (crop_h / 1080.0) - 0.5`
   - Clamp `src_x` to `[0.0, crop_w - 1]` and `src_y` to `[0.0, crop_h - 1]`, interpolate across the four surrounding neighbors `(x0, y0)`, `(x1, y0)`, `(x0, y1)`, `(x1, y1)`, round to the nearest integer, and clamp to `[0, 255]`.

Encode the resulting `1920x1080` pixel array as a valid uncompressed 24-bit BMP and return it as `bytes`. Output the complete `handler.py` for Stage 1 now.
</stage_task>