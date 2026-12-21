output "k3s_worker_1_mac" {
  description = "MAC address Proxmox assigned to k3s-worker-1. The UniFi unit uses this for the DHCP reservation."
  value       = one(proxmox_virtual_environment_vm.k3s_worker_1.network_device).mac_address
}

output "gh_runner_1_mac" {
  description = "MAC address Proxmox assigned to gh-runner-1. The UniFi unit uses this for the DHCP reservation."
  value       = one(proxmox_virtual_environment_vm.gh_runner_1.network_device).mac_address
}

output "coding_1_mac" {
  description = "MAC address Proxmox assigned to coding-1. The UniFi unit uses this for the DHCP reservation."
  value       = one(proxmox_virtual_environment_vm.coding_1.network_device).mac_address
}
