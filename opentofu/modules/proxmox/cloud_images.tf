# Debian 13 (Trixie) genericcloud image for OpenTofu-managed workers.
#
# The image URL is pinned to a dated Debian release and the SHA-512 comes from
# that release's SHA512SUMS. Proxmox downloads to a temporary file, verifies
# the checksum and image format, and only then renames it into the import
# datastore. A checksum failure deletes the temporary file and the download
# task fails, so the VM resource that references it is never created.
resource "proxmox_download_file" "debian_13_genericcloud" {
  content_type = "import"
  datastore_id = "local"
  node_name    = var.proxmox_primary_node_name

  url       = "https://cloud.debian.org/images/cloud/trixie/20261209-2687/debian-13-genericcloud-amd64-20261209-2687.qcow2"
  file_name = "debian-13-genericcloud-amd64-20261209-2687.qcow2"

  checksum           = "5edd7292735159fc16780bd3a4316e35a3efd1cfd0bf4f8696ebb59142c764d793a4b274bbae704c7cf63b8de8dc8bff03ac8ec2c4f6e1d5e7bd0d13607afb9b"
  checksum_algorithm = "sha512"

  # The dated URL is immutable. Do not replace the file based on upstream size
  # checks, and do not delete a file that was created outside OpenTofu.
  overwrite           = false
  overwrite_unmanaged = false
  upload_timeout      = 1200
}
