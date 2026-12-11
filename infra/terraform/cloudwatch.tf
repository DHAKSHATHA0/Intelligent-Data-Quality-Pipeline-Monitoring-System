resource "aws_cloudwatch_log_group" "streamlit" {
  name              = "/ecs/${local.name_prefix}/streamlit"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "metrics_exporter" {
  name              = "/ecs/${local.name_prefix}/metrics-exporter"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "airflow" {
  name              = "/ecs/${local.name_prefix}/airflow"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_metric_alarm" "alb_unhealthy_hosts" {
  alarm_name          = "${local.name_prefix}-alb-unhealthy-targets"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  metric_name         = "UnHealthyHostCount"
  namespace           = "AWS/ApplicationELB"
  period              = 60
  statistic           = "Maximum"
  threshold           = 1
  alarm_description   = "Triggers when one or more IDQ Streamlit targets fail ALB health checks."

  dimensions = {
    TargetGroup  = aws_lb_target_group.streamlit.arn_suffix
    LoadBalancer = aws_lb.main.arn_suffix
  }
}

resource "aws_cloudwatch_metric_alarm" "rds_high_cpu" {
  alarm_name          = "${local.name_prefix}-rds-high-cpu"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  metric_name         = "CPUUtilization"
  namespace           = "AWS/RDS"
  period              = 300
  statistic           = "Average"
  threshold           = 80
  alarm_description   = "Triggers when PostgreSQL RDS CPU exceeds 80% for 15 minutes."

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.postgres.id
  }
}
