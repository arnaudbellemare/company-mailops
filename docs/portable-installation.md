# Portable Company MailOps installation

Company MailOps ships one tenant-isolated local runtime and one MCP server used by
both Codex and Claude. The installer supports macOS, Windows, and Linux without
embedding a company name, mailbox, OAuth client, filesystem path, or credential.

## One command

From a published release endpoint, the bootstrap scripts work when piped directly;
they install the published `velora-mailops` package into an isolated runtime and
start onboarding:

```bash
curl -fsSL <release-url>/install.sh | sh
```

```powershell
irm <release-url>/install.ps1 | iex
```

Until a package/release URL is published, use the source-bundle commands below or
set `MAILOPS_PACKAGE` to a wheel, package index spec, or repository URL. The
repository intentionally does not pretend that a public download endpoint exists.

From an extracted release:

macOS and Linux:

```bash
./install.sh
```

Windows PowerShell:

```powershell
.\install.ps1
```

The platform-neutral form is:

```bash
python3 install.py
```

The command creates an isolated virtual environment, installs the package, starts
the onboarding wizard, initializes a per-company database, installs the shared
skills, registers `company-mailops-sales` in Codex and Claude, and installs the
appropriate user service:

- macOS: per-tenant user LaunchAgent;
- Linux: per-tenant systemd user service;
- Windows: per-tenant logon Scheduled Task.

The service binds only to loopback. Each company receives a separate directory under
the platform data home:

- macOS: `~/Library/Application Support/CompanyMailOps/tenants/<company-id>`;
- Linux: `${XDG_DATA_HOME:-~/.local/share}/company-mailops/tenants/<company-id>`;
- Windows: `%LOCALAPPDATA%\CompanyMailOps\tenants\<company-id>`.

Use `MAILOPS_HOME` or `--home` only when an administrator deliberately selects a
different isolated root.

## Non-interactive installation

Automation can provide all non-secret identifiers. Secret flags are accepted for
bootstrap automation but are immediately moved to Keychain, Windows DPAPI, Linux
Secret Service, or the mode-0600 fallback store; they are never written to config.

```bash
python3 install.py --non-interactive \
  --company-name "North Star Realty" \
  --company-id north-star-realty \
  --mailbox agent@example.com \
  --email-provider gmail \
  --calendar-provider google \
  --google-client-id "$GOOGLE_CLIENT_ID" \
  --phone-provider twilio \
  --twilio-account-sid "$TWILIO_ACCOUNT_SID" \
  --twilio-from-number "+15145550123" \
  --twilio-auth-token "$TWILIO_AUTH_TOKEN"
```

Use `--no-codex` or `--no-claude` only when that client should not be registered.
Claude registration uses `claude mcp add --scope user` when Claude Code is present
and otherwise safely updates Claude Desktop's `mcpServers` JSON. Codex receives one
marked, idempotently replaceable block in `~/.codex/config.toml`. Both launch
exactly the same config-aware MCP executable and fixed tenant config.

## OAuth connection

The local runtime does not and cannot inherit a token from a Codex or Claude hosted
connector. Provider credentials remain isolated by design. Register an installed or
desktop OAuth application with the provider, enter its client ID during onboarding,
then authorize locally:

```bash
company-mailops connect google
company-mailops connect microsoft
```

Google scopes cover Gmail read/write-draft/labels and Calendar. Microsoft scopes
cover Outlook Mail and Calendar using delegated Graph access. The browser returns to
a random loopback `http://localhost:<port>/callback`; access and refresh tokens are
stored only through the platform secret store.

Gmail synchronization reads Inbox and Sent, maps threads into canonical
correspondence, enumerates attachments, and can create reply drafts. Outlook uses the
same canonical message contract. Provider sends, calendar invitations, calls, and
SMS never become silent actions.

## Correct Codex and Claude usage

The bundled plugin contains both `.codex-plugin/plugin.json` and
`.claude-plugin/plugin.json`, the same `.mcp.json`, and the same `company-mailops`
and `company-field-sales` skills. The MCP adds:

- `connector_health_get`;
- `calendar_events_list`;
- `connector_action_propose`;
- `sales_approval_decide`;
- `connector_approved_execute`.

Calendar creation, Twilio calls, and SMS follow exact propose → approve → execute.
Changing the recipient, time, location, message, or provider arguments requires a
new approval.

## Health and setup verification

Configuration-only verification performs no provider calls:

```bash
company-mailops health --configured-only
```

After OAuth and phone credentials are connected, run bounded live probes:

```bash
company-mailops health
```

It checks database integrity, tenant isolation, Codex registration, Claude
availability, Inbox/Sent email access, calendar identity, CRM manifest shape, and
Twilio account status. It never creates an event, sends a message, or starts a call.

## Backups, upgrades, and uninstall

```bash
company-mailops backup
company-mailops upgrade --package /path/to/new-release
company-mailops uninstall
```

Upgrade creates a consistent SQLite/config backup before installing the new package.
Uninstall removes only the managed user service, MCP registrations, and installed
skills; company data remains in place and the command reports its backup path.

Permanent removal is deliberately harder:

```bash
company-mailops uninstall --purge-data --confirm-company north-star-realty
```

The exact company ID is required. A pre-uninstall backup is created first.

## Release verification

```bash
python3 -m unittest tests.test_portable_install -v
python3 -m unittest discover -s tests
python3 /path/to/plugin-creator/scripts/validate_plugin.py velora_mailops/agent_package/company-mailops
claude plugin validate velora_mailops/agent_package/company-mailops
```
