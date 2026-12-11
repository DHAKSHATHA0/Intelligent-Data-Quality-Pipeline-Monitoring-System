# AWS Production Deployment Guide

This guide documents the Terraform Infrastructure as Code in [infra/terraform/](../infra/terraform/) and operational procedures for deploying IDQ on AWS.

> **Important**: Infrastructure definitions have been formatted and validated locally (`terraform fmt` and `terraform validate`). No live AWS resources have been provisioned from this workspace.

## Architecture Mapping (Local Docker vs. AWS)

| Local Compose Component | AWS Managed / Fargate Counterpart | Notes |
| --- | --- | --- |
| `streamlit` + `metrics-exporter` | Amazon ECS Fargate (`idq-*-streamlit`, `idq-*-metrics-exporter`) | Behind Application Load Balancer (TLS 1.3 + HTTP->HTTPS redirect when ACM cert provided); logs streamed to CloudWatch (`awslogs`). |
| `airflow-webserver` + `airflow-scheduler` | Dedicated ECS Fargate service (`idq-*-airflow`) | Runs Airflow `LocalExecutor` connected to its own `airflow` database schema and shared private S3 bucket. |
| `postgres` (`pgvector/pgvector:pg16`) | Amazon RDS PostgreSQL `16.4` | Deployed in isolated private DB subnets (`publicly_accessible = false`), storage-encrypted, `rds.force_ssl = 1`, master password managed by AWS Secrets Manager. |
| `app_storage` Docker volume | Amazon S3 private bucket | Separate `datasets/` and `reports/` prefixes, Public Access Block enabled, SSE encryption (`AES256` or KMS), TLS-only bucket policy, lifecycle expiration for old reports. |
| `.env` local secrets | AWS Secrets Manager | Injected into ECS containers via `secrets` references (`SECRET_KEY`, `DATABASE_URL`, `AIRFLOW_DATABASE_URL`, `AIRFLOW_FERNET_KEY`, `AIRFLOW_PASSWORD`, optional `OPENAI_API_KEY`). |
| Container stdout JSON logs | Amazon CloudWatch Logs + Alarms | Structured JSON log groups with credential redaction (`backend/core/logging.py`), plus ALB & RDS CloudWatch metric alarms. |

## Prerequisites

1. AWS CLI v2 authenticated to the target AWS account (`aws sts get-caller-identity`).
2. Terraform `>= 1.6.0` (or `hashicorp/terraform:1.9.8` Docker image).
3. Docker / Buildx for building and pushing ECR images.
4. Optional: An AWS ACM TLS certificate ARN for HTTPS (`443`) on the ALB and an OpenAI API key if live LLM synthesis is desired.

## AWS Configuration & Terraform Validation

1. Review [infra/terraform/terraform.tfvars.example](../infra/terraform/terraform.tfvars.example) and create a non-committed `terraform.tfvars` with environment overrides (`allowed_alb_ingress_cidrs`, `acm_certificate_arn`, `aws_region`, etc.).
2. Initialize and validate:
   ```bash
   cd infra/terraform
   terraform fmt -check -recursive
   terraform init
   terraform validate
   terraform plan -out=tfplan
   ```

## Deployment Procedure

1. **Apply Infrastructure** (only after reviewing `terraform plan`):
   ```bash
   terraform apply tfplan
   ```
2. **Initialize Databases (`idq_app` and `airflow`) & Enable `pgvector`**:
   - Connect from a bastion / ECS one-off task inside the VPC to RDS (`rds_endpoint`), create the `airflow` database (`CREATE DATABASE airflow;`) and ensure `CREATE EXTENSION IF NOT EXISTS vector;` in `idq_app` (also executed idempotently by Alembic migration `4f5ed1b779f5`).
3. **Populate Secrets Manager Values** (using outputs from `terraform output -json secret_arns`, out-of-band — never stored in git):
   ```bash
   aws secretsmanager put-secret-value --secret-id <app_secret_key_arn> --secret-string "<64-char-random-secret>"
   aws secretsmanager put-secret-value --secret-id <database_url_arn> --secret-string "postgresql+psycopg://idq_admin:<rds_pass>@<rds_endpoint>/idq_app?sslmode=require"
   aws secretsmanager put-secret-value --secret-id <airflow_database_url_arn> --secret-string "postgresql+psycopg2://idq_admin:<rds_pass>@<rds_endpoint>/airflow?sslmode=require"
   aws secretsmanager put-secret-value --secret-id <airflow_fernet_key_arn> --secret-string "<fernet-key>"
   aws secretsmanager put-secret-value --secret-id <airflow_password_arn> --secret-string "<strong-airflow-password>"
   aws secretsmanager put-secret-value --secret-id <openai_api_key_arn> --secret-string ""
   ```
4. **Build and Push Hardened Container Images to ECR**:
   ```bash
   aws ecr get-login-password --region <region> | docker login --username AWS --password-stdin <account>.dkr.ecr.<region>.amazonaws.com
   docker build -f docker/streamlit/Dockerfile -t <ecr_app_repository_url>:<app_image_tag> .
   docker push <ecr_app_repository_url>:<app_image_tag>
   docker build -f docker/airflow/Dockerfile -t <ecr_airflow_repository_url>:<airflow_image_tag> .
   docker push <ecr_airflow_repository_url>:<airflow_image_tag>
   ```
5. **Run Migrations & Force New ECS Deployment**:
   - In production (`APP_ENV=production`), `scripts/migrate.py` automatically skips local database creation / `idq_test` and applies Alembic migrations directly to `DATABASE_URL`.
   - Create initial administrator account cleanly via ECS RunTask:
     `python scripts/create_admin.py --email admin@company.com --username admin --full-name "IDQ Admin"`

## Database Migration & Rollback Procedure

- **Forward Migration**: Run `python scripts/migrate.py` inside a one-off ECS task (with `APP_ENV=production`) before routing traffic to a new image tag.
- **Schema Rollback**: Use `alembic downgrade <prior_revision>` from an administrative ECS task pointing at `DATABASE_URL` before rolling back ECS service task definition revisions via `aws ecs update-service --force-new-deployment`.
- **Application Rollback**: Update `app_image_tag` / `airflow_image_tag` to the previous immutable ECR tag and re-apply or select the prior ECS task definition revision.

## Resource Cleanup

To destroy a staging/demo stack cleanly (note `s3_force_destroy = false` and `db_deletion_protection = true` protect production data by default):
```bash
cd infra/terraform
terraform destroy
```

## Cost Considerations

- **Defaults Chosen for Cost Control**: Single NAT gateway (`enable_nat_gateway = true`), `db.t4g.micro` RDS (`20 GiB gp3`), `Fargate 0.5 vCPU / 1 GiB` for Streamlit, `0.25 vCPU / 0.5 GiB` for `metrics-exporter`, and S3 Gateway VPC endpoint (eliminates S3 NAT data-processing charges).
- **Disable Airflow Fargate Task When Idle**: Set `enable_airflow_service = false` if scheduling is paused in a low-cost demo environment.
- **Turn Off NAT Gateway Only When All Integrations Are VPC-Local**: Keep `enable_nat_gateway = true` if tasks pull ECR public/external OpenAI endpoints unless using Interface VPC endpoints.
