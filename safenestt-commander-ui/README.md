# SafeNestT Commander

The dashboard listens on loopback port 4392 behind its authenticated Cloudflare
Access application. Use Node.js 24 or later.

Copy `usage-controls/access-config.example.json` to the ignored
`usage-controls/access-config.json`. Set the public HTTPS origin, the Access
issuer and audience, and the SHA-256 digest of the lowercase, trimmed email
address for each Commander owner. The browser authenticates through Access,
and the usage API verifies the signed assertion before showing or resetting
usage.

Start the dashboard with `node usage-server.cjs`. Launch the dedicated
SafeNestT tunnel's existing Desktop Commander entrypoint through the relay:

```sh
node /path/to/safenestt-commander-ui/usage-controls/commander-mcp.cjs /path/to/desktop-commander/dist/index.js
```

Both processes must run under the same local account and point to the same
SQLite file. The default is
`~/.local/state/safenestt-commander/usage.sqlite`. An alternate path can be set
on both processes with `SAFENESTT_COMMANDER_USAGE_DB`. Use a dedicated path for
local testing.

Usage covers UTC-day tool calls through this relay. The usage read itself does
not change the counter. A reset records a cutoff and the verified owner's
subject, keeping previous records and active calls. This counter is separate
from the vendor's lifetime telemetry. The dashboard shows policy values as
configuration, and the relay does not enforce those values.

Run the regression suite from this directory:

```sh
node --test usage-controls/commander-usage.test.cjs
```
