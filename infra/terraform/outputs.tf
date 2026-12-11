output "alb_dns_name" {
  description = "Public DNS name of the Application Load Balancer."
  value       = aws_lb.main.dns_name
}

output "s3_bucket_name" {
  description = "Private S3 bucket name for dataset and report objects."
  value       = aws_s3_bucket.storage.id
}

output "rds_endpoint" {
  description = "Private RDS PostgreSQL 16 endpoint."
  value       = aws_db_instance.postgres.endpoint
}

output "ecr_app_repository_url" {
  description = "ECR URL for the Streamlit & metrics-exporter container image."
  value       = aws_ecr_repository.app.repository_url
}

output "ecr_airflow_repository_url" {
  description = "ECR URL for the Apache Airflow container image."
  value       = aws_ecr_repository.airflow.repository_url
}

output "ecs_cluster_name" {
  description = "ECS Fargate cluster name."
  value       = aws_ecs_cluster.main.name
}

output "secret_arns" {
  description = "Secrets Manager ARNs requiring out-of-band secret values prior to ECS service start."
  value = {
    app_secret_key       = aws_secretsmanager_secret.app_secret_key.arn
    database_url         = aws_secretsmanager_secret.database_url.arn
    airflow_database_url = aws_secretsmanager_secret.airflow_database_url.arn
    airflow_fernet_key   = aws_secretsmanager_secret.airflow_fernet_key.arn
    airflow_password     = aws_secretsmanager_secret.airflow_password.arn
    openai_api_key       = aws_secretsmanager_secret.openai_api_key.arn
  }
}
