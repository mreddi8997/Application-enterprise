output "target_group_arn" {
  value      = aws_lb_target_group.petclinic_alb_target_group.arn
  depends_on = [aws_lb_listener.petclinic_alb_listener, aws_lb_listener.petclinic_https_listener]
}

output "url" {
  value = "http://${aws_lb.petclinic_alb.dns_name}"
}

output "dns_name" {
  description = "DNS name of the Petclinic ALB."
  value       = aws_lb.petclinic_alb.dns_name
}

output "zone_id" {
  description = "Canonical hosted zone ID of the Petclinic ALB."
  value       = aws_lb.petclinic_alb.zone_id
}

output "release_rule_arn" {
  value = aws_lb_listener_rule.petclinic_alb_listener_rule.arn
}

output "load_balancer_arn_suffix" {
  value = aws_lb.petclinic_alb.arn_suffix
}

output "target_group_arn_suffix" {
  value = aws_lb_target_group.petclinic_alb_target_group.arn_suffix
}
