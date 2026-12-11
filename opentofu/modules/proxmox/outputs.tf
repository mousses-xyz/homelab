output "k3s_worker_1_mac" {
  description = "MAC address Proxmox assigned to k3s-worker-1. The UniFi unit uses this for the DHCP reservation."
  value       = one(proxmox_virtual_environment_vm.k3s_worker_1.network_device).mac_address
}
