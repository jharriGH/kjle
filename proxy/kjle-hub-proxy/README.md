# kjle-hub-proxy (Cloudflare Worker)

Server-side proxy between the Lead Finder (browser) and kjle-api. The browser never holds a KJLE key.

- Forwards `/kjle/v1/*` to `UPSTREAM` (https://kjle-api.onrender.com).
- Strips every browser header (x-api-key, Authorization, cookies); injects `LEAD_FINDER_READ_KEY` for allow-listed GETs
  and `LEAD_FINDER_WRITE_KEY` (scopes write, dnc:write, contacts:write; NOT admin) for `PATCH /leads/{id}` (the only write a scoped key can reach today).
- Default-deny: everything else (all master/admin routes) returns 403. See `src/routes.js` (`BLOCKED_KNOWN`).
- Fails closed: requires a valid Cloudflare Access JWT (`ACCESS_TEAM_DOMAIN` + `ACCESS_AUD`); `DEV_ALLOW_NO_ACCESS=true` is for local tests only.
- CORS: exact origins in `ALLOWED_ORIGINS`, credentials allowed.

Deploy (needs a Cloudflare API token with Workers Scripts:Edit [+ Access: Apps and Policies:Edit, Zone/Workers Routes for the custom domain]):

    npm test
    wrangler secret put LEAD_FINDER_READ_KEY    # from vault kjle/LEAD_FINDER_READ_KEY
    wrangler secret put LEAD_FINDER_WRITE_KEY   # from vault kjle/LEAD_FINDER_WRITE_KEY
    # create Access app (self-hosted) on the worker hostname with an "owner-only" policy, then set
    # ACCESS_TEAM_DOMAIN / ACCESS_AUD in wrangler.toml [vars]
    wrangler deploy

Use a hostname same-site with the Lead Finder (e.g. api.kjleadzempire.com) so the Access cookie is sent with `credentials: "include"`.
