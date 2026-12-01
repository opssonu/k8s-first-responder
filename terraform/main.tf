terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

variable "aws_region" {
  description = "AWS region for the incident reports S3 bucket."
  type        = string
  default     = "us-east-1"
}

variable "bucket_name" {
  description = "Globally unique S3 bucket name for storing incident triage bundles."
  type        = string
}

variable "s3_prefix" {
  description = "Key prefix under which the operator writes incident reports."
  type        = string
  default     = "incidents"
}

variable "retention_days" {
  description = "Number of days to retain incident reports before automatic expiration."
  type        = number
  default     = 30
}

resource "aws_s3_bucket" "incidents" {
  bucket = var.bucket_name

  tags = {
    Project   = "k8s-first-responder"
    ManagedBy = "terraform"
  }
}

resource "aws_s3_bucket_public_access_block" "incidents" {
  bucket = aws_s3_bucket.incidents.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "incidents" {
  bucket = aws_s3_bucket.incidents.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "incidents" {
  bucket = aws_s3_bucket.incidents.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "incidents" {
  bucket     = aws_s3_bucket.incidents.id
  depends_on = [aws_s3_bucket_versioning.incidents]

  rule {
    id     = "expire-incident-reports"
    status = "Enabled"

    filter {
      prefix = "${var.s3_prefix}/"
    }

    expiration {
      days = var.retention_days
    }

    noncurrent_version_expiration {
      noncurrent_days = var.retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "enforce_tls" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    resources = [
      aws_s3_bucket.incidents.arn,
      "${aws_s3_bucket.incidents.arn}/*",
    ]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "enforce_tls" {
  bucket = aws_s3_bucket.incidents.id
  policy = data.aws_iam_policy_document.enforce_tls.json
}

# Least-privilege PutObject-only policy scoped to the incident prefix.
# Attach this policy to an EKS IRSA / Pod Identity IAM Role in production,
# or to a dedicated IAM user for local Minikube testing.
data "aws_iam_policy_document" "operator_put_only" {
  statement {
    sid       = "AllowPutIncidentReportsOnly"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.incidents.arn}/${var.s3_prefix}/*"]
  }
}

resource "aws_iam_policy" "operator_put_only" {
  name        = "k8s-first-responder-s3-put-only"
  description = "Allows k8s-first-responder to upload incident bundles to S3 without read/delete permissions."
  policy      = data.aws_iam_policy_document.operator_put_only.json
}

output "bucket_name" {
  description = "Name of the created incident reports S3 bucket."
  value       = aws_s3_bucket.incidents.id
}

output "bucket_arn" {
  description = "ARN of the created incident reports S3 bucket."
  value       = aws_s3_bucket.incidents.arn
}

output "iam_policy_arn" {
  description = "ARN of the PutObject-only IAM policy for the operator."
  value       = aws_iam_policy.operator_put_only.arn
}
