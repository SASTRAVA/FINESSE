variable "domain" {
  description = "DNS name that points at this instance; used by Caddy for TLS."
  type        = string
}

variable "admin_cidr" {
  description = "Only this CIDR may reach SSH. Use your own public IP."
  type        = string
}

variable "instance_type" {
  description = "t3.large for CPU, g4dn.xlarge for an NVIDIA GPU on the server."
  type        = string
  default     = "t3.large"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "ceo_email" {
  description = "Bootstrap administrator email."
  type        = string
  default     = "ceo@example.com"
}

variable "key_name" {
  description = "Existing EC2 key-pair name for SSH access."
  type        = string
}

variable "repo_url" {
  description = "FINESSE repository to deploy when no local checkout exists on the VM."
  type        = string
  default     = "https://github.com/SASTRAVA/FINESSE.git"
}

variable "branch" {
  description = "Branch of repo_url to deploy. Use a fork/branch containing the stack fixes."
  type        = string
  default     = "main"
}

variable "setup_script_url" {
  description = "Raw URL for setup.sh. Point at the same fork/branch as repo_url when used."
  type        = string
  default     = "https://raw.githubusercontent.com/SASTRAVA/FINESSE/main/deploy/virtual_server/setup.sh"
}
