variable "proxmox_api_port" {
  type        = number
  sensitive   = false
  description = "Port to access Proxmox GUI/API."
}

variable "proxmox_primary_node_name" {
  type        = string
  sensitive   = false
  description = "Name of primary proxmox node (with router)."
}
variable "proxmox_primary_node_api_token" {
  type        = string
  sensitive   = true
  description = "The Proxmox API token for the primary node."
}
variable "proxmox_primary_node_ipv4_reserved_fourth_number" {
  type        = string
  sensitive   = true
  description = "Fourth number in IPv4 Address. For example Y when x.x.x.Y is the address."
}

variable "domain_name" {
  type        = string
  description = "Registered domain name to use for hosts, services, proxies, etc."
}

variable "lan_ipv4_prefix" {
  type        = string
  description = "Subnet in IPv4 space. X-es in X.X.X.y address space."
}

variable "k3s_worker_started" {
  type        = bool
  default     = false
  description = "Whether to start k3s-worker-1. Keep false until its UniFi DHCP reservation exists and SSH access has been configured."
}

variable "vm_ssh_public_key" {
  type        = string
  default     = ""
  description = "SSH public key installed for the peter user on OpenTofu-managed VMs. Required before k3s-worker-1 is started."
}

variable "gh_runner_ssh_public_key" {
  type        = string
  default     = ""
  description = "SSH public key installed for the peter user on the ephemeral gh-runner-1 VM. Required before the VM is applied."
}

variable "coding_vm_ssh_public_key" {
  type        = string
  default     = ""
  description = "SSH public key installed for the peter user on the snapshot-resettable coding-1 VM. Required before the VM is applied."
}
