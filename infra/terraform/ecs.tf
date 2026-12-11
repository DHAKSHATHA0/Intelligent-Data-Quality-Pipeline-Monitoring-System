resource "aws_ecs_cluster" "main" {
  name = "${local.name_prefix}-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "streamlit" {
  family                   = "${local.name_prefix}-streamlit"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = tostring(var.streamlit_cpu)
  memory                   = tostring(var.streamlit_memory)
  execution_role_arn       = aws_iam_role.ecs_task_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "streamlit"
      image     = "${aws_ecr_repository.app.repository_url}:${var.app_image_tag}"
      essential = true
      portMappings = [{
        containerPort = 8501
        hostPort      = 8501
        protocol      = "tcp"
      }]
      environment = [
        { name = "APP_ENV", value = "production" },
        { name = "SERVICE_NAME", value = "${local.name_prefix}-streamlit" },
        { name = "LOG_LEVEL", value = "INFO" },
        { name = "STORAGE_BACKEND", value = "s3" },
        { name = "AWS_REGION", value = var.aws_region },
        { name = "S3_BUCKET_NAME", value = aws_s3_bucket.storage.id },
        { name = "S3_DATASET_PREFIX", value = local.dataset_prefix },
        { name = "S3_REPORT_PREFIX", value = local.report_prefix },
        { name = "S3_KMS_KEY_ID", value = var.s3_kms_key_arn },
        { name = "ALLOW_REGISTRATION", value = "false" },
      ]
      secrets = [
        { name = "SECRET_KEY", valueFrom = aws_secretsmanager_secret.app_secret_key.arn },
        { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AIRFLOW_PASSWORD", valueFrom = aws_secretsmanager_secret.airflow_password.arn },
        { name = "OPENAI_API_KEY", valueFrom = aws_secretsmanager_secret.openai_api_key.arn },
      ]
      healthCheck = {
        command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health')"]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 45
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.streamlit.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "ecs"
        }
      }
    }
  ])
}

resource "aws_ecs_service" "streamlit" {
  name            = "${local.name_prefix}-streamlit"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.streamlit.arn
  desired_count   = var.streamlit_desired_count
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private_app[*].id
    security_groups  = [aws_security_group.ecs.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.streamlit.arn
    container_name   = "streamlit"
    container_port   = 8501
  }

  depends_on = [aws_db_instance.postgres]
}

resource "aws_ecs_task_definition" "metrics_exporter" {
  family                   = "${local.name_prefix}-metrics-exporter"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = aws_iam_role.ecs_task_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "metrics-exporter"
      image     = "${aws_ecr_repository.app.repository_url}:${var.app_image_tag}"
      essential = true
      command   = ["python", "-m", "backend.monitoring.exporter"]
      portMappings = [{
        containerPort = 9108
        hostPort      = 9108
        protocol      = "tcp"
      }]
      environment = [
        { name = "APP_ENV", value = "production" },
        { name = "SERVICE_NAME", value = "${local.name_prefix}-metrics-exporter" },
        { name = "STORAGE_BACKEND", value = "s3" },
        { name = "AWS_REGION", value = var.aws_region },
        { name = "S3_BUCKET_NAME", value = aws_s3_bucket.storage.id },
        { name = "METRICS_EXPORTER_PORT", value = "9108" },
      ]
      secrets = [
        { name = "SECRET_KEY", valueFrom = aws_secretsmanager_secret.app_secret_key.arn },
        { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AIRFLOW_PASSWORD", valueFrom = aws_secretsmanager_secret.airflow_password.arn },
      ]
      healthCheck = {
        command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9108/ready')"]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 20
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.metrics_exporter.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "ecs"
        }
      }
    }
  ])
}

resource "aws_ecs_service" "metrics_exporter" {
  name            = "${local.name_prefix}-metrics-exporter"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.metrics_exporter.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private_app[*].id
    security_groups  = [aws_security_group.ecs.id]
    assign_public_ip = false
  }
}

resource "aws_ecs_task_definition" "airflow" {
  count                    = var.enable_airflow_service ? 1 : 0
  family                   = "${local.name_prefix}-airflow"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "1024"
  memory                   = "2048"
  execution_role_arn       = aws_iam_role.ecs_task_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  container_definitions = jsonencode([
    {
      name      = "airflow-webserver"
      image     = "${aws_ecr_repository.airflow.repository_url}:${var.airflow_image_tag}"
      essential = true
      command   = ["webserver"]
      portMappings = [{
        containerPort = 8080
        hostPort      = 8080
        protocol      = "tcp"
      }]
      environment = [
        { name = "APP_ENV", value = "production" },
        { name = "SERVICE_NAME", value = "${local.name_prefix}-airflow" },
        { name = "AIRFLOW__CORE__EXECUTOR", value = "LocalExecutor" },
        { name = "AIRFLOW__CORE__LOAD_EXAMPLES", value = "false" },
        { name = "STORAGE_BACKEND", value = "s3" },
        { name = "AWS_REGION", value = var.aws_region },
        { name = "S3_BUCKET_NAME", value = aws_s3_bucket.storage.id },
        { name = "S3_DATASET_PREFIX", value = local.dataset_prefix },
        { name = "S3_REPORT_PREFIX", value = local.report_prefix },
      ]
      secrets = [
        { name = "SECRET_KEY", valueFrom = aws_secretsmanager_secret.app_secret_key.arn },
        { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", valueFrom = aws_secretsmanager_secret.airflow_database_url.arn },
        { name = "AIRFLOW__CORE__FERNET_KEY", valueFrom = aws_secretsmanager_secret.airflow_fernet_key.arn },
        { name = "AIRFLOW__WEBSERVER__SECRET_KEY", valueFrom = aws_secretsmanager_secret.app_secret_key.arn },
        { name = "AIRFLOW_PASSWORD", valueFrom = aws_secretsmanager_secret.airflow_password.arn },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.airflow.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "webserver"
        }
      }
    },
    {
      name      = "airflow-scheduler"
      image     = "${aws_ecr_repository.airflow.repository_url}:${var.airflow_image_tag}"
      essential = true
      command   = ["scheduler"]
      environment = [
        { name = "APP_ENV", value = "production" },
        { name = "SERVICE_NAME", value = "${local.name_prefix}-airflow" },
        { name = "AIRFLOW__CORE__EXECUTOR", value = "LocalExecutor" },
        { name = "AIRFLOW__CORE__LOAD_EXAMPLES", value = "false" },
        { name = "STORAGE_BACKEND", value = "s3" },
        { name = "AWS_REGION", value = var.aws_region },
        { name = "S3_BUCKET_NAME", value = aws_s3_bucket.storage.id },
        { name = "S3_DATASET_PREFIX", value = local.dataset_prefix },
        { name = "S3_REPORT_PREFIX", value = local.report_prefix },
      ]
      secrets = [
        { name = "SECRET_KEY", valueFrom = aws_secretsmanager_secret.app_secret_key.arn },
        { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", valueFrom = aws_secretsmanager_secret.airflow_database_url.arn },
        { name = "AIRFLOW__CORE__FERNET_KEY", valueFrom = aws_secretsmanager_secret.airflow_fernet_key.arn },
        { name = "AIRFLOW_PASSWORD", valueFrom = aws_secretsmanager_secret.airflow_password.arn },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.airflow.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "scheduler"
        }
      }
    }
  ])
}

resource "aws_ecs_service" "airflow" {
  count           = var.enable_airflow_service ? 1 : 0
  name            = "${local.name_prefix}-airflow"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.airflow[0].arn
  desired_count   = 1
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private_app[*].id
    security_groups  = [aws_security_group.ecs.id]
    assign_public_ip = false
  }
}
