output "public_ip" {
  description = "Attach the DNS A record for var.domain to this address."
  value       = aws_instance.finesse.public_ip
}

output "workspace_url" {
  value = "https://${var.domain}/workspace/"
}

output "ssh_user" {
  value = "ubuntu"
}

output "setup_log" {
  value = "ssh ubuntu@${aws_instance.finesse.public_ip} 'sudo tail -f /var/log/finesse-setup.log'"
}
