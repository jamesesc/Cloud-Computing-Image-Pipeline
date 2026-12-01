

# Creating specifcially IAM role for lambdas (needed for the lambda fucntion)
resource "aws_iam_role" "lambda_role_iam_permission" {
  name = "lambda-execution-role"

  # The IAM policy in itself
  assume_role_policy = jsonencode({
    version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = "sts:AssumeRole"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]

  })
}


# Adding lambda role to have logs permission (used for lambda to wiwrite logs to cloudwatch)
resource "aws_iam_role_policy_attachment" "lambda_logs" {
  role       = aws_iam_role.lambda_role_iam_permission.id
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}




# Adding lambda role ot have S3 read/write permissions
resource "aws_iam_role_policy" "lambda_s3_access" {
  name = "lambda-read-write-to-s3-bucket"
  role = aws_iam_role.lambda_role_iam_permission.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:ListBucket"
        ]
        Resource = [
          aws_s3_bucket.my_s3_bucket.arn,
          "${aws_s3_bucket.my_s3_bucket.arn}/*"
        ]
      }
    ]
  })
}