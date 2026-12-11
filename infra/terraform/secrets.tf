# Secret containers injected into ECS tasks at runtime via Secrets Manager.
# Actual secret strings are populated out-of-band and never stored in Terraform HCL.

resource "aws_secretsmanager_secret" "app_secret_key" {
  name        = "${local.name_prefix}/app/secret_key"
  description = "Application signing secret key (32+ chars)."
}

resource "aws_secretsmanager_secret" "database_url" {
  name        = "${local.name_prefix}/db/database_url"
  description = "Full SQLAlchemy PostgreSQL connection URI for idq_app."
}

resource "aws_secretsmanager_secret" "airflow_database_url" {
  name        = "${local.name_prefix}/airflow/database_url"
  description = "PostgreSQL connection URI for Airflow metadata database."
}

resource "aws_secretsmanager_secret" "airflow_fernet_key" {
  name        = "${local.name_prefix}/airflow/fernet_key"
  description = "Airflow 32-byte Fernet encryption key."
}

resource "aws_secretsmanager_secret" "airflow_password" {
  name        = "${local.name_prefix}/airflow/password"
  description = "Airflow API & UI service password."
}

resource "aws_secretsmanager_secret" "openai_api_key" {
  name        = "${local.name_prefix}/ai/openai_api_key"
  description = "Optional OpenAI API key for Phase 10 GenAI assistant."
}
