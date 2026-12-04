data "aws_partition" "current" {}

locals {
  deployment_partition = data.aws_partition.current.partition
  deployment_account   = data.aws_caller_identity.current.account_id
  deployment_ec2       = "arn:${local.deployment_partition}:ec2:${var.aws_region}:${local.deployment_account}"
  release_asg          = "arn:${local.deployment_partition}:autoscaling:${var.aws_region}:${local.deployment_account}:autoScalingGroup:*:autoScalingGroupName/${module.ASG.petclinic_app_asg_name}"
  release_alarm        = "arn:${local.deployment_partition}:cloudwatch:${var.aws_region}:${local.deployment_account}:alarm:${module.cloudwatch.release_alarm_name}"
}

resource "aws_iam_role" "petclinic_jenkins" {
  count       = var.release_bucket_name == null ? 0 : 1
  name_prefix = "petclinic-jenkins-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_instance_profile" "petclinic_jenkins" {
  count       = var.release_bucket_name == null ? 0 : 1
  name_prefix = "petclinic-jenkins-"
  role        = aws_iam_role.petclinic_jenkins[0].name
}

resource "aws_iam_role_policy" "petclinic_jenkins" {
  count = var.release_bucket_name == null ? 0 : 1
  name  = "petclinic-blue-green"
  role  = aws_iam_role.petclinic_jenkins[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeInstanceRefreshes",
          "ec2:DescribeLaunchTemplateVersions",
          "elasticloadbalancing:DescribeTargetHealth"
        ]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "arn:${local.deployment_partition}:s3:::${var.release_bucket_name}/${trimsuffix(var.release_artifact_prefix, "/")}/releases/*"
      },
      {
        Effect   = "Allow"
        Action   = ["cloudwatch:DescribeAlarms"]
        Resource = local.release_alarm
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:CreateLaunchTemplateVersion"]
        Resource = module.ASG.launch_template_arn
      },
      {
        Effect   = "Allow"
        Action   = ["autoscaling:StartInstanceRefresh"]
        Resource = local.release_asg
      },
      {
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = concat([
          "arn:${local.deployment_partition}:ec2:${var.aws_region}::image/*",
          "${local.deployment_ec2}:instance/*",
          "${local.deployment_ec2}:network-interface/*",
          "${local.deployment_ec2}:volume/*",
          "${local.deployment_ec2}:security-group/${module.SG.petclinic_sg}",
          module.ASG.launch_template_arn
        ], [for subnet in module.vpc.private_subnet_ids : "${local.deployment_ec2}:subnet/${subnet}"])
        Condition = {
          ArnEquals = { "ec2:LaunchTemplate" = module.ASG.launch_template_arn }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = module.ASG.app_role_arn
        Condition = {
          StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      }
    ]
  })
}
