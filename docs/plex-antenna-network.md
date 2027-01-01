# Plex antenna: its own LAN address

The second Plex server (`plex-antenna`, the HDHomeRun antenna DVR) runs on a Docker
**macvlan** network with its own address on the home LAN, `PLEX_ANTENNA_IP`
(192.168.86.3), listening on the normal port 32400.

## Why not host networking or a published port

- **Host networking:** Plex always listens on 32400 (the port can't be changed) and the
  main server already holds it on the host, along with the discovery ports 32410-32414.
- **Bridge + `32402:32400` (the old setup):** the server reported its Docker address
  (172.17.x) to plex.tv as its *local* address. TVs couldn't reach that, fell back to the
  first remote URL (the VPS, `orange-monkey-live`), so a living-room stream went out to the
  internet and back, counted as WAN, and the app's remote-quality limit forced a software
  transcode of 1080i MPEG-2 that ran below real time (0.7x): laggy live TV.
- **Merging into the main server:** doesn't work; Plex can't mix the antenna's local
  listings and Tunarr's XMLTV guide on one server.

With macvlan the server reports 192.168.86.3:32400 as local, LAN discovery works, and
clients at home connect directly like they do to the main server.

## Pieces

| What | Where |
|---|---|
| Network `lan` (macvlan on `eno1`, only .3 handed out, .4 reserved for the shim) | `docker-compose.yml` |
| `PLEX_ANTENNA_IP`, `LAN_SHIM_IP`, `PLEX_ANTENNA_URL` | `.env` |
| Host shim `mvshim` (192.168.86.4/32, route to .3) | systemd-networkd, below |
| Custom server access URL: `https://orange-monkey-live.schaeferfamily.name` only | Plex settings → Network |
| LAN networks `192.168.86.0/24`; hardware transcoding off | Plex settings |
| VPS Caddy `orange-monkey-live` → `192.168.86.3:32400` (via media's Tailscale subnet route) | `/etc/caddy/Caddyfile` on the VPS |

## The host shim

A macvlan container can't talk to its own host through the parent interface, so media
gets a second macvlan interface. Without it, media (busy_guard's viewer check, and the
VPS traffic media forwards from Tailscale) can't reach 192.168.86.3. Other LAN devices
don't need it.

Made persistent with systemd-networkd (media uses netplan + networkd, not NetworkManager):

```
/etc/systemd/network/25-mvshim.netdev      [NetDev] Name=mvshim Kind=macvlan / [MACVLAN] Mode=bridge
/etc/systemd/network/25-mvshim.network     [Match] Name=mvshim / [Network] Address=192.168.86.4/32 / [Route] Destination=192.168.86.3/32
/etc/systemd/network/10-netplan-eno1.network.d/mvshim.conf   [Network] MACVLAN=mvshim
```

By hand (until the next reboot):

```
sudo ip link add mvshim link eno1 type macvlan mode bridge
sudo ip addr add 192.168.86.4/32 dev mvshim
sudo ip link set mvshim up
sudo ip route add 192.168.86.3/32 dev mvshim
```

## Checking it

- plex.tv lists `https://192-168-86-3.<hash>.plex.direct:32400` as **local** for
  "HD Homerun LiveTV".
- A home session on the antenna server comes from a 192.168.86.x address marked LAN
  (Plex log: `(LAN)`, not `(WAN)` from 100.101.214.14), and plays direct or transcodes at
  1.0x or faster.
