# General-purpose k3s worker. This VM is not one of the imported, manually
# managed VMs in vms.tf; OpenTofu owns its power state and lifecycle.
#
# The MAC address is intentionally omitted so Proxmox generates one. The
# address is exported as k3s_worker_1_mac and the UniFi unit consumes that
# output for the DHCP reservation. Create this VM stopped first, apply the
# UniFi reservation, then set k3s_worker_started = true for the first boot.
resource "proxmox_virtual_environment_vm" "k3s_worker_1" {
  node_name = var.proxmox_primary_node_name
  vm_id     = 115
  name      = "k3s-worker-1"

  description = "k3s general-purpose worker managed by OpenTofu"

  started             = var.k3s_worker_started
  on_boot             = var.k3s_worker_started
  reboot_after_update = false
  stop_on_destroy     = true

  agent {
    enabled = true

    # qemu-guest-agent is installed after first boot. Do not make apply wait
    # for an agent that is not present yet.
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
    dedicated = 16384
  }

  disk {
    datastore_id = "local-zfs"
    import_from  = proxmox_download_file.debian_13_genericcloud.id
    interface    = "scsi0"
    iothread     = true
    discard      = "on"
    size         = 128
    ssd          = true
  }

  network_device {
    bridge   = "LAN1"
    model    = "virtio"
    firewall = true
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

    # Deferred: add the vm_ssh_public_key user_account before first boot. The
    # VM stays stopped until that key and the UniFi reservation are in place.
  }
}
