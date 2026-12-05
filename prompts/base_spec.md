# Serverless Image Processing Pipeline — Shared Specification

## 1. Objective & Architecture Context
You are implementing one stage of a five-stage serverless image processing pipeline deployed on AWS Lambda (Python 3.12 runtime) and orchestrated via AWS Step Functions. Each stage runs as an independent Lambda function instrumented with the Serverless Application Analytics Framework (SAAF).

<constraints>
- **Language & Runtime:** Python 3.12+ targeting AWS Lambda.
- **Allowed Imports ONLY:** `boto3`, `struct`, `math`, `array`, `json`, `os`, `io`, `typing`, and SAAF's `Inspector` (`from Inspector import *`).
- **Strictly Prohibited Libraries:** Do NOT import or use `PIL`/`Pillow`, `cv2` (OpenCV), `numpy`, `scipy`, `skimage`, `imageio`, `matplotlib`, or any third-party image, math, or compression package. All pixel parsing, filtering, and encoding must be implemented from scratch using pure Python and the allowed standard library modules above.
- **Deliverable Scope:** Output ONE complete, drop-in `handler.py` file inside a single ```python``` code block. Do NOT modify or rewrite `Inspector.py` or `lambda_function.py`.
- **Completeness:** Include all imports, helpers, and logic in full. Never use placeholders, ellipses (`...`), or `# TODO` comments.
- **Implementation Freedom:** You must strictly satisfy the mathematical, binary, and I/O contracts below, but you are free to choose your own internal data structures, helper decomposition, memory layout, and optimization techniques.
</constraints>

## 2. Uncompressed 24-bit BMP Binary Contract

<bmp_spec>
All image inputs (and all outputs for Stages 1 through 4) are uncompressed 24-bit Windows BMP files:
- **File Header (14 bytes, little-endian):**
  - Bytes `0..2`: Signature `b'BM'`
  - Bytes `2..6`: Total file size (`<I`)
  - Bytes `6..10`: Reserved `0` (`<I`)
  - Bytes `10..14`: Byte offset to start of pixel array (`<I`). Always read this offset dynamically on input (do not hardcode `54`, as input BMPs may contain extended DIB headers).
- **DIB Header (`BITMAPINFOHEADER`, starting at byte 14, little-endian):**
  - Bytes `18..22`: Image width in pixels (`<i`)
  - Bytes `22..26`: Image height in pixels (`<i`). If `height > 0`, pixel rows are stored **bottom-up** (row 0 in the file is the bottom scanline). If `height < 0`, rows are stored **top-down** and true height is `abs(height)`.
  - Bytes `28..30`: Bits per pixel (`<H`), guaranteed `24`.
  - Bytes `30..34`: Compression (`<I`), guaranteed `0` (`BI_RGB`, uncompressed).
- **Pixel & Row Layout:**
  - Each pixel is 3 bytes in **BGR** order (Blue, Green, Red), each an unsigned integer `0..255`.
  - Each scanline is zero-padded at the end to a 4-byte boundary: `row_stride = (width * 3 + 3) & ~3`.
- **Output BMP Standardization (Stages 1–4):**
  - Write a standard 54-byte header (`14-byte file header` + `40-byte BITMAPINFOHEADER`, `pixel_offset = 54`, positive `height` with bottom-up row storage, `BI_RGB = 0`, 24 bits per pixel, and valid 4-byte zero-padded rows).
  - For single-channel grayscale or edge-map outputs (Stages 2–4), write a valid 24-bit BMP where `B = G = R = Y` for every pixel. Do NOT switch to 8-bit paletted BMP.
</bmp_spec>

## 3. S3 & AWS Step Functions I/O Contract

<io_contract>
Every stage receives the following JSON event dictionary in `request`:
```json
{
  "bucket": "tcss462-project",
  "input_key": "input/kodak_001.bmp",
  "output_key": "stage1/kodak_001.bmp"
}
```

Required execution behavior inside `yourFunction(request, context)`:
1. Read `bucket`, `input_key`, and `output_key` from `request`.
2. Download the raw input bytes from Amazon S3 (`bucket`, `input_key`) using a module-level `boto3.client("s3")`.
3. Pass the raw bytes to the pure processing function `out_bytes = process_stage(raw_bytes)`.
4. Upload `out_bytes` to Amazon S3 (`bucket`, `output_key`).
5. Record the following attributes on `inspector`:
   - `inspector.addAttribute("stage", "<stage_id>")` (exact stage ID specified in the Stage Task below)
   - `inspector.addAttribute("bucket", bucket)`
   - `inspector.addAttribute("input_key", input_key)`
   - `inspector.addAttribute("output_key", output_key)`
   - `inspector.addAttribute("input_bytes", len(raw_bytes))`
   - `inspector.addAttribute("output_bytes", len(out_bytes))`
6. Return the raw Python `dict` from `inspector.finish()`. Never wrap the return value in `json.dumps()`.
</io_contract>

## 4. Required SAAF `handler.py` Skeleton

<saaf_skeleton>
Your output `handler.py` must follow this structural separation so `process_stage` can also be imported standalone without S3 calls:

```python
import boto3
from Inspector import *

s3_client = boto3.client("s3")


def process_stage(bmp_bytes: bytes) -> bytes:
    """Pure in-memory image processing function (no S3 or Lambda dependencies)."""
    ...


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

    inspector.addAttribute("stage", "<stage_id>")
    inspector.addAttribute("bucket", bucket)
    inspector.addAttribute("input_key", input_key)
    inspector.addAttribute("output_key", output_key)
    inspector.addAttribute("input_bytes", len(raw_bytes))
    inspector.addAttribute("output_bytes", len(out_bytes))

    inspector.inspectAllDeltas()
    return inspector.finish()
```
</saaf_skeleton>