terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }
}

provider "aws" {
  region = var.region
}

data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd/ubuntu-noble-24.04-amd64-server-*"]
  }
}

resource "aws_security_group" "finesse" {
  name        = "finesse-${replace(var.domain, ".", "-")}"
  description = "FINESSE virtual server: TLS web + restricted SSH"

  ingress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "HTTP (Caddy challenge/redirect)"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "SSH"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.admin_cidr]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "finesse-${var.domain}"
  }
}

resource "aws_instance" "finesse" {
  ami           = data.aws_ami.ubuntu.id
  instance_type = var.instance_type
  key_name      = var.key_name
  vpc_security_group_ids = [aws_security_group.finesse.id]

  user_data = templatefile("${path.module}/cloud-init.tpl", {
    domain    = var.domain
    ceo_email = var.ceo_email
    repo_url        = var.repo_url
    branch          = var.branch
    setup_script_url = var.setup_script_url
  })

  root_block_device {
    volume_size = 80
    volume_type = "gp3"
    encrypted   = true
  }

  tags = {
    Name = "finesse-${var.domain}"
  }
}
