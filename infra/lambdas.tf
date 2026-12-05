# Local var to setup the naming for each lambda fucntion 
locals {
  # Our 2 models
  models = toset(["claude", "gemini"])

  # ALl possible stages we have
  stages = {
    stage1 = "stage1_handler.yourFunction"
    stage2 = "stage2_handler.yourFunction"
    stage3 = "stage3_handler.yourFunction"
    stage4 = "stage4_handler.yourFunction"
    stage5 = "stage5_handler.yourFunction"
  }

  # Merging the two seperate data together, so each claude has 5 stages 
  deployments = merge([
    for model in local.models : {
      for stage, handler in local.stages : "${model}-${stage}" => {
        model   = model
        stage   = stage
        handler = "${model}.${handler}"
      }
    }
  ]...)
}

# Zip the entire src directory once
data "archive_file" "package" {
  type        = "zip"
  source_dir  = "${path.module}/../src"
  output_path = "${path.module}/builds/lambdas.zip"
}


 # Will loop through our deployment list and create 10 Lambda functions (5 Claude + 5 Gemini)
resource "aws_lambda_function" "worker" {
  for_each = local.deployments

  function_name = "pipeline-${each.key}"
  role          = aws_iam_role.lambda_role_iam_permission.arn
  runtime       = "python3.12"
  handler       = each.value.handler

  architectures = ["x86_64"]
  memory_size   = 3008
  timeout       = 60

  filename         = data.archive_file.package.output_path
  source_code_hash = data.archive_file.package.output_base64sha256

  environment {
    variables = {
      STAGE_NAME  = each.value.stage
      MODEL_NAME  = each.value.model
      BUCKET_NAME = aws_s3_bucket.my_s3_bucket.bucket
      PYTHONPATH  = "/var/task/shared:/var/runtime"
    }
  }
}