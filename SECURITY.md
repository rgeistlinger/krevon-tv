# Security

Krevon is built for a home network. This page says what it protects, what it
assumes, and how to reach it from outside safely.

## What is protected

| Thing | Who can get it |
|---|---|
| Portal admin pages and every change to stations, schedules, users, keys | A signed-in user with the right capability |
| The schedule database, station configs and the media-library key | A **paired** TV, or a signed-in admin |
| Video files (`/media/stream`) | A caller holding the media-library key |
| First admin account | Created in the setup wizard; otherwise needs the claim code printed in the server log |
| Adult / Studio PINs | Chosen by you. First-time setup needs an admin or one of your paired TVs |
| Restoring a backup | A signed-in user with the backups capability, who re-enters their password |

**Pairing.** A new TV asks the server to pair and shows a 4-digit code. An admin
approves it on the server's *Clients* page after checking the code matches. The
TV then holds a long random token; *Unpair* on the same page revokes it.

**Browsers.** Only Krevon's own pages may call the API: pages served by the
server itself, by a TV on the home network, or at a host name the server trusts.
Requests sent to a host name the server doesn't know are refused (this is what
stops DNS-rebinding attacks). A tunnel or reverse-proxy name becomes trusted
when an admin signs in at it, when a paired TV uses it, or when you list it in
`main_config.json` → `"trusted_hosts"`.

## What is assumed

- **Devices on your home network can control the TVs.** Channel changes, volume,
  the web remote and the on-screen guide have no login, the same as a physical
  remote. Don't run Krevon on a network you share with people you don't trust.
- **Reading what's on** (guide data, the library's titles and artwork) is open
  on the home network.
- Secrets are stored in `runtime/secrets.json`, readable only by the server's
  account (mode 0600). They are not encrypted; protect the disk and backups.

## Reaching Krevon from outside your home

Do **not** forward the server's port on your router.

Use one of:
- a mesh VPN such as Tailscale or WireGuard (simplest — nothing is public), or
- a tunnel / reverse proxy that requires its own login (Cloudflare Access,
  an authenticating nginx or Caddy) in front of the server.

Krevon treats anything arriving through a proxy as remote: it never gets the
"this is the TV itself" or "this is my home network" shortcuts.

## If something leaks

- A TV is lost or sold: *Clients → Unpair*.
- The media-library key: `POST /system/credentials/media/rotate` as an admin
  (TVs fetch the new one at their next sync).
- A password: change it on the *Users* page; that signs the user out everywhere.

## Reporting a problem

Please report security problems privately by email to
**rgeistlinger@gmail.com**, not in a public issue. Say which version you run
(the portal's *About* page shows it) and how to reproduce the problem. You'll
get a reply within a few days, and a fix is released before the details are
made public.
