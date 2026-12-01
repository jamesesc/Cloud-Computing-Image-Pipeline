# This is all the configuration for the project S3
resource "aws_s3_bucket" "my_s3_bucket" {
  # Setting the bucket naem 
  bucket = var.bucket_name

  # Setting to allow us to destory the bucket even if there is stuff inside in it
  force_destroy = true
}