# Outputing the bucket name
output "s3_bucket_name" {
  value = aws_s3_bucket.my_s3_bucket.bucket
}

# Outptuing all the step function arns
output "step_function_arns" {
  value = {
    for model, sfn in aws_sfn_state_machine.image_pipeline : model => sfn.arn
  }
}