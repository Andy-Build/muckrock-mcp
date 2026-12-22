# Security

This server logs in to MuckRock as you and, unless `MUCKROCK_READ_ONLY=true`, can file public records requests in your name. Treat access to it like access to your MuckRock account:

- In HTTP mode, keep the port on localhost and put an authenticating proxy in front of it; consider `MCP_BEARER_TOKEN` as well.
- Keep `.env` out of version control.
- Filing always requires a preview token from `prepare_request`; tokens expire after 30 minutes and work once.

Please report vulnerabilities privately through GitHub's "Report a vulnerability" (Security tab) rather than a public issue.
