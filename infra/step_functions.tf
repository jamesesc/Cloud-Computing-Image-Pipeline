# Giving our Step function IAM Role
resource "aws_iam_role" "step_function_role" {
  name = "step-function-pipeline-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "states.amazonaws.com"
        }
      }
    ]
  })
}

# Allowing our step fucntion to invoke all 10 lambdas we have
resource "aws_iam_role_policy" "step_function_invok_lambda" {
  name = "step-fucntion-lambda-policy"
  role = aws_iam_role.step_function_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = [for fn in aws_lambda_function.worker : fn.arn]
      }
    ]
  })
}

# Our Step Function pipelines (creates both claude and gemini)
resource "aws_sfn_state_machine" "image_pipeline" {
  # Looping through for each model we have
  for_each = local.models

  name     = "${each.key}-image-processing-pipeline"
  role_arn = aws_iam_role.step_function_role.arn

  # The pipeline itself
  definition = jsonencode({
    Comment = "${each.key} 5 Stage Image Lambda Pipeline"
    StartAt = "Stage1"
    States = {
      Stage1 = {
        Type     = "Task"
        Resource = aws_lambda_function.worker["${each.key}-stage1"].arn
        Parameters = {
          "bucket.$"     = "$$.Execution.Input.bucket"
          "input_key.$"  = "States.Format('input/{}.bmp', $$.Execution.Input.image_name)"
          "output_key.$" = "States.Format('${each.key}/stage1/{}.bmp', $$.Execution.Input.image_name)"
        }
        ResultPath = "$.stage1"
        Next       = "Stage2"
      }

      Stage2 = {
        Type     = "Task"
        Resource = aws_lambda_function.worker["${each.key}-stage2"].arn
        Parameters = {
          "bucket.$"     = "$$.Execution.Input.bucket"
          "input_key.$"  = "States.Format('${each.key}/stage1/{}.bmp', $$.Execution.Input.image_name)"
          "output_key.$" = "States.Format('${each.key}/stage2/{}.bmp', $$.Execution.Input.image_name)"
        }
        ResultPath = "$.stage2"
        Next       = "Stage3"
      }

      Stage3 = {
        Type     = "Task"
        Resource = aws_lambda_function.worker["${each.key}-stage3"].arn
        Parameters = {
          "bucket.$"     = "$$.Execution.Input.bucket"
          "input_key.$"  = "States.Format('${each.key}/stage2/{}.bmp', $$.Execution.Input.image_name)"
          "output_key.$" = "States.Format('${each.key}/stage3/{}.bmp', $$.Execution.Input.image_name)"
        }
        ResultPath = "$.stage3"
        Next       = "Stage4"
      }

      Stage4 = {
        Type     = "Task"
        Resource = aws_lambda_function.worker["${each.key}-stage4"].arn
        Parameters = {
          "bucket.$"     = "$$.Execution.Input.bucket"
          "input_key.$"  = "States.Format('${each.key}/stage3/{}.bmp', $$.Execution.Input.image_name)"
          "output_key.$" = "States.Format('${each.key}/stage4/{}.bmp', $$.Execution.Input.image_name)"
        }
        ResultPath = "$.stage4"
        Next       = "Stage5"
      }

      Stage5 = {
        Type     = "Task"
        Resource = aws_lambda_function.worker["${each.key}-stage5"].arn
        Parameters = {
          "bucket.$"     = "$$.Execution.Input.bucket"
          "input_key.$"  = "States.Format('${each.key}/stage4/{}.bmp', $$.Execution.Input.image_name)"
          "output_key.$" = "States.Format('${each.key}/stage5/{}.rle', $$.Execution.Input.image_name)"
        }
        ResultPath = "$.stage5"
        End        = true
      }
    }
  })
}


