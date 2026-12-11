variable "project_name" {
  description = "Short project identifier used for naming and tagging."
  type        = string
  default     = "idq"
}

variable "environment" {
  description = "Target deployment environment (staging or production)."
  type        = string
  default     = "production"

  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "aws_region" {
  description = "AWS region for all provisioned resources."
  type        = string
  default     = "us-east-1"
}

variable "vpc_cidr" {
  description = "CIDR block for the dedicated IDQ VPC."
  type        = string
  default     = "10.40.0.0/16"
}

variable "availability_zones" {
  description = "Two availability zones used for ALB, ECS, and RDS subnets."
  type        = list(string)
  default     = ["us-east-1a", "us-east-1b"]
}

variable "enable_nat_gateway" {
  description = "Provision a single NAT gateway for private ECS/Airflow outbound access (OpenAI API / ECR)."
  type        = bool
  default     = true
}

variable "allowed_alb_ingress_cidrs" {
  description = "CIDR blocks permitted to access the Application Load Balancer."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "acm_certificate_arn" {
  description = "Optional ACM certificate ARN to enable HTTPS (port 443) on the ALB."
  type        = string
  default     = ""
}

variable "db_instance_class" {
  description = "Cost-conscious RDS PostgreSQL instance class."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_allocated_storage" {
  description = "Initial RDS storage in GiB."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage" {
  description = "Autoscaling ceiling for RDS storage in GiB."
  type        = number
  default     = 100
}

variable "db_multi_az" {
  description = "Enable Multi-AZ standby for RDS PostgreSQL."
  type        = bool
  default     = false
}

variable "db_deletion_protection" {
  description = "Prevent accidental deletion of RDS in production."
  type        = bool
  default     = true
}

variable "s3_force_destroy" {
  description = "Must remain false in production to protect datasets and reports."
  type        = bool
  default     = false
}

variable "s3_kms_key_arn" {
  description = "Optional KMS key ARN for S3 SSE-KMS; uses AES256 SSE-S3 when empty."
  type        = string
  default     = ""
}

variable "report_retention_days" {
  description = "Days before generated PDF/CSV artifacts under reports/ expire in S3."
  type        = number
  default     = 90
}

variable "app_image_tag" {
  description = "Container image tag deployed from ECR for Streamlit and metrics-exporter."
  type        = string
  default     = "latest"
}

variable "airflow_image_tag" {
  description = "Container image tag deployed from ECR for Apache Airflow."
  type        = string
  default     = "2.10.5"
}

variable "streamlit_cpu" {
  description = "Fargate CPU units for the Streamlit service."
  type        = number
  default     = 512
}

variable "streamlit_memory" {
  description = "Fargate memory (MiB) for the Streamlit service."
  type        = number
  default     = 1024
}

variable "streamlit_desired_count" {
  description = "Number of running Streamlit tasks."
  type        = number
  default     = 1
}

variable "enable_airflow_service" {
  description = "Deploy Airflow webserver and scheduler ECS Fargate services."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = "CloudWatch log retention window in days."
  type        = number
  default     = 30
}
