include "root" {
  path = find_in_parent_folders("root.hcl")
}

# The worker MAC is assigned by Proxmox. Read it from the proxmox unit so the
# DHCP reservation and DNS record cannot drift from the VM's actual NIC.
dependency "proxmox" {
  config_path = "../proxmox"

  mock_outputs = {
    k3s_worker_1_mac = "00:00:00:00:00:00"
    gh_runner_1_mac  = "00:00:00:00:00:00"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

terraform {
  source = "../modules/unifi"

  extra_arguments "unifi_vars" {
    commands = get_terraform_commands_that_need_vars()

    optional_var_files = [
      "${get_parent_terragrunt_dir()}/modules/unifi/auto.tfvars"
    ]
  }
}

generate "provider" {
  path      = "provider.tf"
  if_exists = "overwrite_terragrunt"
  contents  = <<EOF
provider "unifi" {
  api_url                 = var.unifi_api_url
  api_key                 = var.unifi_api_key
  allow_insecure          = var.unifi_allow_insecure
  request_timeout_seconds = var.unifi_request_timeout_seconds
}
EOF
}

inputs = {
  k3s_worker_1_mac = dependency.proxmox.outputs.k3s_worker_1_mac
  gh_runner_1_mac  = dependency.proxmox.outputs.gh_runner_1_mac
}
