locals {
  name_prefix    = "${var.project_name}-${var.environment}"
  dataset_prefix = "datasets"
  report_prefix  = "reports"

  common_tags = {
    Project     = var.project_name
    Environment = var.environment
    ManagedBy   = "Terraform"
    System      = "intelligent-data-quality"
  }
}
