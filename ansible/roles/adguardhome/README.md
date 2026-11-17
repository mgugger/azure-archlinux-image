# AdGuard Home

Installs Arch's `adguardhome` package using `community.general.pacman` (no AUR,
container, or upstream binary download). Requires `networking-hardening` and a
connected NetBird client first. Included after `netbird-client` in `local.yml`.

## Traffic and security

- DNS: loopback and the server's NetBird IPv4 address, TCP/UDP **5354**. Port 53
  remains owned by NetBird's embedded resolver. Never expose this as a public
  recursive resolver.
- Upstreams: `https://9.9.9.9/dns-query` and
  `https://149.112.112.112/dns-query`. TLS certificates are verified, literal IPs
  avoid bootstrap DNS, and plaintext bootstrap/fallback/private PTR resolvers
  are disabled. No direct DNS traffic to Quad9 port 53 or 853 is permitted.
- Firewall: persistent `adguardhome-{input,output}.nft` snippets. Only the
  `adguardhome` service UID may make the extra direct connections, only to those
  two IPs on TCP 443. The role checks and applies the managed base table without
  flushing NetBird/Podman tables. It never grants general outbound HTTPS.
- Filter updates: AdGuard's native `http_proxy` setting points to
  `http://127.0.0.1:8888`; the filter host is added to tinyproxy's allowlist.
  The blocking filter updates every 24 hours. This setting applies to AdGuard's
  internal HTTP client, not its separate DoH transport. No proxy environment
  variables are installed on the service; inherited variables are unset.
- DoH does **not** pass through tinyproxy. No DNS startup dependency loop is
  introduced, and no insecure certificate verification is enabled.
- UI backend: **127.0.0.1:3001 only**, with Caddy publishing
  `https://dns.YOUR_DOMAIN` on private listeners using its internal CA. A random
  Caddy Basic Auth password is generated once and saved with username `admin`
  in `/etc/adguardhome/ui-credentials.json` (root-only, 0600). No password is
  committed, printed by Ansible, or exposed on public listeners. Add the chosen
  hostname to your NetBird custom DNS zone (CNAME to the server's peer name or A
  record to its NetBird IP). `adguardhome_domain` controls the hostname. Local
  backend health checks remain unauthenticated; local processes can also access
  the backend. The Caddy site lives in `/etc/caddy/sites/internal/adguardhome.caddy`.

AdGuard owns its runtime config under `/var/lib/adguardhome`. The role merges
only its managed keys while the service is stopped; generated defaults, user
credentials and unrelated settings survive. New configs use schema 34, matching
Arch's packaged 0.107.79. State and settings are registered for restic if its
files list exists. Update the package through pacman, not AdGuard's self-updater.

## NetBird registration

The role does not edit NetBird's database or attempt to obtain administrator
credentials. Create an administrator Personal Access Token in NetBird, then
save it on the server to `/etc/adguardhome/netbird-api-token`, root:root, mode
0600. Never commit the token or pass it on a command line.

Example **external private host vars**, not repository defaults:

```yaml
adguardhome_netbird_ip: 100.64.0.10
adguardhome_domain: dns.example.com
adguardhome_netbird_group_names: [Users]
```

Apply from the repository's `ansible` directory:

```sh
LANG=C.UTF-8 LC_ALL=C.UTF-8 ansible-playbook -i 'SERVER,' -u operator \
  local.yml --tags adguardhome -e @/path/to/private-host-vars.yml
```

The token is read only by the server-local helper and sent to the loopback API
with proxies disabled. No token is printed or returned to Ansible. After DNS
resolution and blocklist checks pass, it creates/updates **AdGuard Home**, an
enabled primary nameserver for **Users**, pointing to `SERVER_NETBIRD_IP:5354`.
The existing **Quad9 DNS** group is migrated in place if present. Unrelated
nameserver groups and internal DNS zones/records are preserved. Unknown groups,
ambiguous nameserver matches and competing enabled primaries fail closed.
Existing NetBird access policies must permit clients to reach the DNS server;
the role does not broaden NetBird access-control policies.

Without a token, installation completes but the DNS registration task fails with
instructions; no NetBird settings are changed. For explicitly staging AdGuard
alone, use `-e adguardhome_manage_netbird=false`, then rerun after provisioning
the token. A revoked/expired token causes API registration to fail, not fall back
to database edits.

Verify on a client with `netbird status -d`, and query the advertised nameserver
on port 5354. NetBird still handles its internal peer names and custom zones
before forwarding ordinary DNS to AdGuard.
