# Security

This application is designed for local or carefully controlled deployment. It can
require a bearer token with `FINANCE_API_TOKEN`, and it refuses a non-loopback
bind without a token unless `ALLOW_INSECURE_NETWORK=1` is explicitly set for a
trusted proxy setup.

Before using real financial records:

- Put the service behind HTTPS and an authenticated reverse proxy or identity provider.
- Set a long random `FINANCE_API_TOKEN` and store provider credentials in a secret manager.
- Connect only trusted MCP servers and A2A agents; read-only annotations are declarations, not enforcement.
- Back up and encrypt the SQLite database and restrict filesystem access.
- Review audit retention and data-protection requirements for your organisation.

Please report suspected vulnerabilities privately to the repository owner rather
than opening a public issue with exploit details or sensitive data.
