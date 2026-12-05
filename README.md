# Image Pipeline - AWS Terraform Setup

## Project Info
This repo is for our **TCSS-462 Cloud Computing** term project. We're building a serverless 5-stage image processing pipeline on AWS with **1 S3 Bucket**, **10 AWS Lambda Functions**, and **2 AWS Step Functions**. From there, we use **SAAF** to benchmark **Claude**-generated vs. **Gemini**-generated Python code.


## Project Directory Setup

```text
Image-Pipeline/
├── infra/       # Terraform setup for S3, IAM, Lambdas, and Step Functions
│   └── builds/  # Auto-generated Lambda zip packages (gitignored)
├── prompts/     # Base spec and stage-by-stage LLM prompts
├── src/         # Python Lambda code zipped and deployed by Terraform
│   ├── claude/  # Claude-generated stage handlers (stages 1–5)
│   ├── gemini/  # Gemini-generated stage handlers (stages 1–5)
│   └── shared/  # Shared SAAF telemetry code (Inspector.py)
└── saaf/        # SAAF benchmark script and saved CSV results
```


## Getting Started Setup

### 1. AWS CLI
Make sure the AWS CLI is installed and configured:
```powershell
aws --version                  # Should print something like aws-cli/2.x.x
```

### 2. Terraform CLI
We're using Terraform `>= 1.5.0`. If you don't already have it:
- **Windows (winget):** `winget install Hashicorp.Terraform`
- **macOS (Homebrew):** `brew tap hashicorp/tap && brew install hashicorp/tap/terraform`
- **Manual download:** [developer.hashicorp.com/terraform/install](https://developer.hashicorp.com/terraform/install)

Restart your terminal after installing, then check that it works:
```powershell
terraform version              # Output should show Terraform v1.x.x
```

### 3. SAAF
We're also using SAAF via `Inspector.py` (in `src/shared/Inspector.py`). Each stage function calls `Inspector().inspectAll()` / `inspector.finish()` and returns the SAAF metrics dictionary back to Step Functions.


## How to Use

### Step 1: Configure `terraform.tfvars`
In `Image-Pipeline/infra/`, copy `terraform.tfvars.example` to `terraform.tfvars` and pick a **globally unique** S3 bucket name:
```hcl
bucket_name = "your-unique-bucket-name"
```

### Step 2: Initialize & Deploy with Terraform
Run these commands inside `Image-Pipeline/infra/`:
```powershell
terraform init      # Download AWS & archive provider plugins (first time only)
terraform validate  # Check syntax & resource references
terraform plan      # Preview what will be created/updated
terraform apply     # Create/update AWS resources (type "yes" to confirm)
```

### Step 3: Upload Images to S3
Upload your standardized uncompressed 24-bit `.bmp` images folder to `input/` in your S3 bucket:
```powershell
aws s3 sync ./path-to-bmp-images s3://<your-bucket-name>/input/
```

### Step 4: Run the SAAF Benchmark
From the `Image-Pipeline/` root directory, run the benchmark script:
```powershell
python saaf/run_benchmark.py
```

### Step 5: Tear Down AWS Resources
When you're done testing, run this inside `Image-Pipeline/infra/` to clean up your AWS resources (note: `s3.tf` has `force_destroy = true`, so this also deletes everything in the bucket):
```powershell
terraform destroy
```


## Pipeline Structure
Both models (`claude` and `gemini`) have their own Step Function (`<model>-image-processing-pipeline`) that runs all 5 stages in order and saves each stage's output under the model's S3 folder:

| Stage | Lambda Name | S3 Input Key | S3 Output Key |
| :--- | :--- | :--- | :--- |
| Stage 1 (Geometry) | `pipeline-<model>-stage1` | `input/<image_name>.bmp` | `<model>/stage1/<image_name>.bmp` |
| Stage 2 (Color) | `pipeline-<model>-stage2` | `<model>/stage1/<image_name>.bmp` | `<model>/stage2/<image_name>.bmp` |
| Stage 3 (Clean & Prep) | `pipeline-<model>-stage3` | `<model>/stage2/<image_name>.bmp` | `<model>/stage3/<image_name>.bmp` |
| Stage 4 (Edge Extraction) | `pipeline-<model>-stage4` | `<model>/stage3/<image_name>.bmp` | `<model>/stage4/<image_name>.bmp` |
| Stage 5 (Compression) | `pipeline-<model>-stage5` | `<model>/stage4/<image_name>.bmp` | `<model>/stage5/<image_name>.rle` |

Each stage's SAAF metrics are saved in the Step Functions execution output under `$.stage1` through `$.stage5`.


## Helpful Notes

* **Print Terraform outputs** (S3 bucket name and Step Function ARNs) anytime from `Image-Pipeline/infra/`:
  ```powershell
  terraform output
  terraform output -json
  ```
