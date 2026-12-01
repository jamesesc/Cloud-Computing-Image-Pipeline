# This declares and configure the infrastructure resources we need 

# Project Level Settings
terraform {

  # Terraform Version
  required_version = ">= 1.5.0"

  # Which external provider we need and such version
  required_providers {
    # Getting the AWS Plugins Source and its version 
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Configure the AWS Provider (from we just download from hasicorp/aws)
provider "aws" {
  region = "us-east-2"
}