# Snapshot-resettable coding VM on the Guest VLAN (VLAN 3).
#
# OpenTofu owns the VM definition, disk, cloud-init, and NIC. The host-side
# coding-vm controller on kitty owns the power state: start/stop preserve the
# current disk, while an explicit reset rolls back to the clean snapshot. The
# `clean` snapshot is captured once provisioning/finalization is verified and
# includes OpenCode, OpenRouter, phone remote config, App-bot git identity, and
# guest credential helpers. `started` is ignored so controller lifecycle
# actions never produce drift.
resource "proxmox_virtual_environment_vm" "coding_1" {
  node_name = var.proxmox_primary_node_name
  vm_id     = 117
  name      = "coding-1"

  description = "Snapshot-resettable coding VM managed by OpenTofu"

  started             = false
  on_boot             = false
  reboot_after_update = false
  stop_on_destroy     = true

  agent {
    enabled = true

    # qemu-guest-agent is installed by the Ansible provisioning playbook after
    # first boot. Do not make apply wait for an agent that is not present yet.
    wait_for_ip {
      disabled = true
    }
  }

  boot_order    = ["scsi0"]
  scsi_hardware = "virtio-scsi-single"

  cpu {
    cores   = 6
    sockets = 1
    type    = "x86-64-v2-AES"
  }

  memory {
    dedicated = 12288
  }

  disk {
    datastore_id = "local-zfs"
    import_from  = proxmox_download_file.debian_13_genericcloud.id
    interface    = "scsi0"
    iothread     = true
    discard      = "on"
    size         = 96
    ssd          = true
  }

  network_device {
    bridge   = "LAN1"
    model    = "virtio"
    firewall = true
    # Guest VLAN (VLAN 3, 10.9.18.0/24). No MAC is hard-coded; Proxmox
    # generates it and the UniFi unit consumes the exported MAC.
    vlan_id = 3
  }

  operating_system {
    type = "l26"
  }

  serial_device {}

  initialization {
    # The provider default is local-lvm, which is not present on this cluster.
    # Proxmox derives the cloud-init hostname from the VM name.
    datastore_id = "local-zfs"

    ip_config {
      ipv4 {
        address = "dhcp"
      }
    }

    dynamic "user_account" {
      for_each = trimspace(var.coding_vm_ssh_public_key) != "" ? [1] : []
      content {
        username = "peter"
        keys     = [trimspace(var.coding_vm_ssh_public_key)]
      }
    }
  }

  lifecycle {
    ignore_changes = [started]

    precondition {
      condition     = trimspace(var.coding_vm_ssh_public_key) != ""
      error_message = "Set coding_vm_ssh_public_key in the gitignored auto.tfvars before applying the coding-1 VM."
    }
  }
}
