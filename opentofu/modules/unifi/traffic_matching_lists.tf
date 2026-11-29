# Reusable traffic matching lists.

# Traffic matching list: IoT trusted (IPV4_ADDRESSES) addresses ["10.12.10.3", "10.12.10.4", "10.12.10.5"].
resource "unifi_traffic_matching_list" "iot_trusted" {
  ipv4_addresses = ["10.12.10.3", "10.12.10.4", "10.12.10.5"]
  ipv6_addresses = null
  name           = "IoT trusted"
  ports          = null
  site_id        = data.unifi_site.main.id
  type           = "IPV4_ADDRESSES"
}

# Traffic matching list: HTTPS (PORTS) ports ["443"].
resource "unifi_traffic_matching_list" "https" {
  ipv4_addresses = null
  ipv6_addresses = null
  name           = "HTTPS"
  ports          = ["443"]
  site_id        = data.unifi_site.main.id
  type           = "PORTS"
}

# Traffic matching list: HTTP (PORTS) ports ["80"].
resource "unifi_traffic_matching_list" "http" {
  ipv4_addresses = null
  ipv6_addresses = null
  name           = "HTTP"
  ports          = ["80"]
  site_id        = data.unifi_site.main.id
  type           = "PORTS"
}
