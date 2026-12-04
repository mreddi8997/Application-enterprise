data "aws_ami" "petclinic_lab" {
  most_recent = true
  owners      = [var.aws_account_id]

  filter {
    name   = "name"
    values = [var.petclinic_ami_name]
  }
}

locals {
  cloud_config = {
    write_files = [
      {
        path        = "/etc/petclinic/database.json"
        permissions = "0600"
        content = jsonencode({
          region     = var.aws_region
          secret_arn = var.database_secret_arn
          jdbc_url   = var.database_jdbc_url
        })
      },
      {
        path        = "/usr/local/lib/petclinic-db-env.py"
        permissions = "0644"
        content     = file("${path.module}/petclinic-db-env.py")
      },
      {
        path        = "/usr/local/lib/petclinic-bootstrap.sh"
        permissions = "0755"
        content     = file("${path.module}/petclinic-bootstrap.sh")
      },
      {
        path        = "/etc/petclinic/release.json"
        permissions = "0644"
        content = jsonencode({
          bucket          = var.release_bucket_name
          prefix          = var.release_artifact_prefix
          region          = var.aws_region
          artifact_key    = null
          artifact_sha256 = null
        })
      },
      {
        path        = "/etc/systemd/system/petclinic.service.d/50-database.conf"
        permissions = "0644"
        content     = <<-EOT
          [Service]
          EnvironmentFile=-/run/petclinic-db/database.env
          ExecStartPre=+/usr/bin/python3 /usr/local/lib/petclinic-db-env.py
          Restart=on-failure
          RestartSec=15s
        EOT
      }
    ]
    runcmd = [
      ["/usr/local/lib/petclinic-bootstrap.sh"]
    ]
  }
}

resource "aws_launch_template" "petclinic_app" {
  name_prefix            = "petclinic-app-"
  image_id               = data.aws_ami.petclinic_lab.id
  instance_type          = var.instance_type
  vpc_security_group_ids = [var.petclinic_sg]
  user_data              = base64encode("#cloud-config\n${jsonencode(local.cloud_config)}")
  update_default_version = true

  iam_instance_profile {
    name = aws_iam_instance_profile.petclinic.name
  }

  metadata_options {
    http_endpoint          = "enabled"
    http_tokens            = "required"
    instance_metadata_tags = "enabled"
  }
}

resource "aws_autoscaling_group" "petclinic_app_asg" {
  name                      = "petclinic_app_asg"
  desired_capacity          = var.desired_capacity
  max_size                  = var.max_size
  min_size                  = var.min_size
  vpc_zone_identifier       = var.subnet_ids
  target_group_arns         = var.target_group_arns
  health_check_type         = "ELB"
  health_check_grace_period = 300

  launch_template {
    id      = aws_launch_template.petclinic_app.id
    version = aws_launch_template.petclinic_app.default_version
  }

  lifecycle {
    # Instance Refresh owns the ASG's active release version after creation.
    ignore_changes = [launch_template[0].version]
  }

  tag {
    key                 = "Name"
    value               = "petclinic_app_instance"
    propagate_at_launch = true
  }

  depends_on = [
    aws_iam_role_policy.petclinic,
    aws_iam_role_policy_attachment.ssm
  ]
}

output "petclinic_app_asg_name" {
  value = aws_autoscaling_group.petclinic_app_asg.name
}

output "launch_template_arn" {
  value = aws_launch_template.petclinic_app.arn
}

output "app_role_arn" {
  value = aws_iam_role.petclinic.arn
}
