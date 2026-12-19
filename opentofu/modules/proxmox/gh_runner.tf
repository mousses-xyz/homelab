# Ephemeral GitHub Actions runner VM on the Guest VLAN (VLAN 3).
#
# OpenTofu owns the VM definition, disk, cloud-init, and NIC. The host-side
# controller on kitty owns the power state: it rolls the VM back to the clean
# Proxmox snapshot, starts it, injects a one-job JIT runner config, and lets
# the guest power itself off after the job. `started` is ignored so controller
# stop/start cycles never produce drift.
resource "proxmox_virtual_environment_vm" "gh_runner_1" {
  node_name = var.proxmox_primary_node_name
  vm_id     = 116
  name      = "gh-runner-1"

  description = "Ephemeral GitHub Actions runner managed by OpenTofu"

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
    cores   = 4
    sockets = 1
    type    = "x86-64-v2-AES"
  }

  memory {
    dedicated = 8192
  }

  disk {
    datastore_id = "local-zfs"
    import_from  = proxmox_download_file.debian_13_genericcloud.id
    interface    = "scsi0"
    iothread     = true
    discard      = "on"
    size         = 64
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
      for_each = trimspace(var.gh_runner_ssh_public_key) != "" ? [1] : []
      content {
        username = "peter"
        keys     = [trimspace(var.gh_runner_ssh_public_key)]
      }
    }
  }

  lifecycle {
    ignore_changes = [started]

    precondition {
      condition     = trimspace(var.gh_runner_ssh_public_key) != ""
      error_message = "Set gh_runner_ssh_public_key in the gitignored auto.tfvars before applying the gh-runner-1 VM."
    }
  }
}
