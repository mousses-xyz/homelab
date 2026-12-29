# UniFi UDR7 (Terragrunt unit)

Manages UniFi Network configuration on the UDR7 through the
[BadgerOps/unifi](https://registry.terraform.io/providers/BadgerOps/unifi/latest/docs)
provider and Ubiquiti's Integration API.

## One-time UDR7 setup

1. Open the UniFi Network UI on the UDR7.
2. Go to **Settings -> Control Plane -> Integrations**.
3. Enable the Integration API and create an API key.
4. Note the UDR7's LAN address, for example `https://192.168.1.1`.

## Configure credentials

```bash
cp ../modules/unifi/auto.tfvars.example ../modules/unifi/auto.tfvars
$EDITOR ../modules/unifi/auto.tfvars
```

`auto.tfvars` is gitignored. Set `unifi_api_url` to the UDR7's Integration API
base, for example `https://192.168.1.1/proxy/network/integration` (the
`/proxy/network` path is required for local consoles), and `unifi_api_key` to
the key created above.

## Run

From this directory:

```bash
terragrunt init
terragrunt plan
```

## Managed resources

The unit currently manages:

- 3 user-defined networks: `IoT`, `Guest`, `AI`
- 4 WiFi broadcasts
- 8 user-defined firewall policies and 2 orderings
- 48 DNS policies (A/AAAA records for static-IPv4 and manually-defined names)
- 3 traffic matching lists
- 21 DHCP reservations (MAC → fixed IP)

The `k3s-worker-1`, `gh-runner-1`, and `coding-1` reservations consume MAC
addresses exported by the `proxmox` unit. Apply the Proxmox unit first with
each VM stopped; the UniFi unit reads the generated MACs from that output.
Because the provider's legacy DHCP reservation API only updates clients that
already exist in the controller database, boot a new VM once on its VLAN until
its MAC appears as a UniFi client, apply the reservation and DNS, then reboot
the VM to acquire the fixed IP. `gh-runner-1` lives on the Guest VLAN (VLAN 3)
at `10.9.18.16`; `coding-1` lives on the Guest VLAN at `10.9.18.17`. The
`gh-runner-1 SSH` and `coding-1 SSH` policies allow LAN clients to reach each
VM on TCP 22 while the `Isolated Networks` policy continues to block
Guest-initiated connections to the LAN.

The default `LAN` network and all six built-in firewall zones are referenced
through data sources instead of being managed. `LAN` is system-defined and the
provider cannot round-trip its `dhcp_guarding` field, which otherwise causes a
perpetual diff that cascades into firewall policies referencing it. Built-in
firewall zones are locked by UniFi and must not be managed as resources.

The `Bluesky` port forward is intentionally unmanaged: it uses
`pfwd_interface = "all"`, which this provider version cannot represent (it
accepts only `wan`, `wan2`, or `both`). It is the only public PDS ingress and
must be:

- **Enabled:** true
- **WAN interface:** all
- **Protocol:** TCP 443 (add UDP 443 only if HTTP/3 is required)
- **Destination port:** 443
- **Forward IP:** `10.9.20.14` (Traefik)
- **Forward port:** 443

Do not point it at the retired PDS VM `10.9.20.12`; that VM is powered off.
The Minecraft Java and Bedrock forwards were removed, leaving the Bluesky rule
as the only WAN port forward.

The PDS no longer uses the Cloudflare Tunnel. Public DNS for `bluesky` and
`*.bluesky` is DNS-only (`proxied = false`) and points at the WAN address;
Traefik terminates TLS with the `pds-tls` certificate. Because the public
record is A-only, resolvers no longer return Cloudflare AAAA for the PDS.

## LAN IPv6

The `BadgerOps/unifi` provider does not expose LAN IPv6 settings, so the
default `LAN` network is configured once in the UniFi UI (or through the
legacy Network API):

- **Interface Type:** Prefix Delegation
- **Prefix Delegation Interface:** WAN
- **Prefix ID:** `1`
- **Additional IPs:** `fd00:beef:cafe:1::1/64` (keeps the ULA prefix alive)
- **Client Address Assignment:** SLAAC
- **Router Advertisement:** enabled, priority high

The delegated prefix is dynamic. The PDS runs in k3s behind Traefik and is
published directly through the WAN IPv4 `A` record and the manual 443 forward;
its public and local AAAA records were removed during that migration.
Minecraft's public AAAA records were also removed, but its local AAAA records
remain for LAN IPv6 clients. The legacy `Bluesky IPv6` firewall policy and its
External → Internal ordering were removed.

Local AAAA records for the remaining manually-defined names use the VLAN ULA
prefix with the IPv4 address encoded in the interface identifier, for example
`router.mousses.xyz` resolves to `10.9.20.1` and
`fd00:beef:cafe:1:10:9:20:1`. `omv.mousses.xyz` keeps an explicit A/AAAA pair;
its AAAA uses the same encoded convention (`fd00:beef:cafe:1:10:9:20:14`).

The `minecraft.mousses.xyz` and `*.minecraft.mousses.xyz` local A records point
at the dedicated Minecraft VM (`10.9.20.11`), not OMV. Its AAAA records use the
VM NIC's stable MAC-derived SLAAC ULA (`BC:24:11:6D:EC:17` →
`fd00:beef:cafe:1:be24:11ff:fe6d:ec17`) instead of the IPv4-encoded convention.
The Cloudflare Tunnel `map.mousses.xyz` origin (`http://minecraft.mousses.xyz:8080`)
therefore reaches the VM's BlueMap listener.

State is stored in S3 at
`s3://peter-mousses-homelab-tf-state/unifi/terraform.tfstate`.

## Notes

- WiFi passphrases are supplied from `auto.tfvars` via the
  `unifi_wifi_passphrase_*` variables. They are stored in OpenTofu state, so the
  S3 bucket is encrypted and access-controlled.
- `unifi_allow_insecure` defaults to `true` because the UDR7 presents a
  self-signed certificate on its LAN address.
- If the console stops answering during an apply, raise
  `unifi_request_timeout_seconds` (for example to `300`).
- The provider does not read `UNIFI_API_URL` / `UNIFI_API_KEY` from the
  environment; values must come from `auto.tfvars`.
- `pds.mousses.xyz` is now an explicit static record pointing at Traefik. Clear
  the old PDS client's built-in Local DNS Record before applying, or the
  controller rejects the explicit record as an overlap.
- `nas`, `switch`, `dns`, `kitty`, `dock`, `tower`, `ap`, `pi4gb`, `printer`,
  `homeassistant` and `omv` are being migrated from client-level Local DNS
  Records to explicit DNS policies. Clear each client-level record in the UI
  before applying. The `teslacam.mousses.xyx` and `mimecraft.mousses.xyz`
  records are typos; delete them instead of recreating them.
- The migrated client-level host records are A-only. LAN uses SLAAC, and these
  hosts either have no ULA or use a privacy/EUI-64 address that is not stable.
  The manually-defined names above have explicit AAAA records using the encoded
  convention, including `omv.mousses.xyz`, except the Minecraft VM names which
  use its MAC-derived SLAAC ULA.
- The local `bluesky`, `*.bluesky`, `pds`, and `*.pds` A records point at
  Traefik (`10.9.20.14`). The policies are site-wide, so clients on VLANs that
  cannot reach `10.9.20.14` (for example AI or Guest) will time out. Add a
  firewall allowance for those VLANs or scope the records if they need the PDS.
- LAN clients using DoH/Private DNS resolve the public WAN `A` instead of the
  UniFi record. Verify UDR7 NAT reflection/hairpin for
  `bluesky.mousses.xyz:443`; otherwise those clients cannot reach the PDS from
  inside the LAN.
- PDS probe/storage hardening is tracked separately in the `kubernetes`
  repository. This unit only manages ingress and DNS.
