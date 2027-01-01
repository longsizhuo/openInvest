# openInvest

The Hermes plugin uses the Python SDK in Hermes 1.1.0 and later. The separate
MCP connection keeps its existing settings when you update the plugin.

Keep an existing openInvest connection. For a new connection, the recommended option is the official remote MCP:

```yaml
mcp_servers:
  openinvest:
    url: https://openinvest.involutionhell.com/mcp
    auth: oauth
    trust: untrusted
```

Check `hermes mcp list` first. Do not overwrite a configured local/private server or create a second ledger automatically. Follow https://openinvest.involutionhell.com/docs/hosted-mcp for OAuth, then ask your Agent to set up openInvest with your chosen base currency. The same skills operate on the selected connection. Hosted setup does not install a local backend or create scheduled jobs.

For an explicitly chosen local deployment, see `skills/invest-setup/references/local-onboarding.md` for Windows and POSIX setup. Keep the existing launcher, data and backup settings. To enable the local ledger digest, choose `plugins.entries.openinvest.settings.connection_mode: local`. Set `inject_digest: false` to disable it. A remote or unselected connection never invokes the local digest command. Digests may be visible to other people in a shared Agent conversation.

Local Hermes scheduled jobs (`openinvest-daily` and `openinvest-sentinel`) are optional.
Neither installation nor onboarding schedules anything without your explicit approval after seeing
each job's schedule, time zone, estimated model cost, provider/data, and private delivery destination.
