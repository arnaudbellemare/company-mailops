# Maintenance Dispatch

Dispatch adds an operator review to MailOps cases classified as contractor or safety, and to cases assigned to the maintenance squad. The case drawer shows the source messages and a conservative next-step prompt based on the latest stored inbound preview. The preview may omit important facts. A signal is not a diagnosis, a full urgency assessment, an authorization or a completed task.

The operator can record a decision with its reason, source reference, system and optional building/unit, and later record an outcome against a selected decision from the same case, with a finding and evidence. Entering a ManagerSyndicat building UUID and a system in a decision allows the drawer to show other decisions with that exact building UUID and system; these are candidate context, not verified related incidents. An outcome is shown with the decision it is explicitly linked to; the link does not independently verify the outcome. No message is sent, supplier selected, price accepted or work order created by these controls. Continue to use existing approval and draft workflows.

ManagerSyndicat maintenance and emergency request details independently show work orders explicitly linked to that request and other requests for its unit, or building if the request has no unit. Those requests may be unrelated. Failed reads are displayed as failures rather than empty lists.

## Optional ManagerSyndicat context

A review may request building-scoped ManagerSyndicat records by entering an explicit building UUID, and optionally an equipment UUID. MailOps reads requests, work orders and equipment in pages of 25 using the existing gateway. An equipment UUID also retrieves its maintenance logs page by page. Results are read-only, are not automatically linked to the case, and can be incomplete. No MailOps message content is passed to the gateway.

Choose one integration for the MailOps process:

- `MANAGER_DISPATCH_LOCAL_PREVIEW`: absolute path to ManagerSyndicat's `scripts/rehearse-existing-login.mjs`. Each lookup creates one temporary, read-only copy of the stopped recovered Enticy source. It needs sufficient local disk space; the source remains unchanged.
- `MANAGER_DISPATCH_LOCAL_CLIENT`: absolute path to ManagerSyndicat's `scripts/persistent-enticy-client.mjs`. Its existing host must be running. This is the persistent **local test copy**, not live operating data; the panel labels it as such. The local host manages its own protected session.
- `MANAGER_DISPATCH_GATEWAY`: absolute path to ManagerSyndicat's `agent-gateway/cli.mjs`, with that gateway's existing access configuration supplied securely to the MailOps process. The gateway accepts a properly configured local API as well as a hosted endpoint; it does not automatically establish which data source is authoritative.

Optionally set `MANAGER_DISPATCH_DEFAULT_BUILDING` to a confirmed building UUID to prefill the lookup; the operator can choose a different one. It is not inferred from the case. The temporary preview takes precedence, followed by the local test-copy client, then the configured gateway. Do not put tokens into the command line or repository. A configured path alone does not establish that the host is running, that the account can access the selected building, or that the history is complete. An unavailable or unauthorized source returns an error; it is not treated as an empty history.

## Verification and rollout

The Dispatch tables are schema migration 20. Verify a backup and an isolated migration before updating a running database; do not infer live availability from the synthetic tests. The existing dashboard process needs to load the updated code and configured environment before the panel is available. Avoid restarting a shared operational service during an active session without coordinating the restart.

```sh
PYTHONPATH=. python3 -m unittest tests.test_maintenance_dispatch -v
node --check velora_mailops/web/app.js
```

This implementation does not ingest photos, weather, full message bodies or contractor availability, predict a fault, learn a policy, automatically send a reply, or establish a production integration with UpperBee/Zendesk. Those sources and workflows need explicit connection and validation before their outputs can be relied on.
