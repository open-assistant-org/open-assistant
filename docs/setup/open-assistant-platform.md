# Use your assistant on the Open Assistant Platform

A self-hosted assistant can appear on the [Open Assistant Platform](https://platform.open-assistant.org)
next to your team's managed ones: web chat, group threads, #team, boards and MCP access. Your model,
keys and database stay on your own server. It is a paid feature, per connected assistant.

## Connect

1. On the platform, open **Team** and choose **Connect your own**. You get a code that works once,
   for 30 minutes.
2. Open your own assistant and go to **Settings, Advanced, Platform**.
3. Paste the code and choose **Connect**.

## What stays yours to run

- **Model, updates and backups.** The platform does not meter, update or back up your assistant.
- **Keys.** Bring your own for web search, transcription, OCR and Google. The platform's are never
  sent to your server.
- **Artifacts** open on your own network only, not on the platform.
- **Restart** is done on your server.

## Network

Your assistant only dials out. No inbound rule, public IP, DNS record or certificate is needed.

| Outbound to | Port | For |
|---|---|---|
| `connect.open-assistant.org` | 443 | The connection the platform's requests travel through |
| `platform.open-assistant.org` | 443 | #team and task boards |

`HTTPS_PROXY` is honoured. A proxy that inspects TLS needs its CA certificate added to Open Assistant.

## What the platform can reach

Only your assistant's `/api`. The assistant itself refuses, whatever the platform asks:

- the `/managed` endpoints, backup export and import, the WhatsApp webhook;
- this connection's own settings;
- every change to the model settings (provider, model, address, key).

Each request from the platform is written to the assistant's log.

**Anyone in your team who can chat with the assistant can make it do what its tools allow.** The
connection cannot prevent that; tool permissions on your assistant do. Messages opened on the
platform pass through its servers.

## Disconnect

**Settings, Advanced, Platform, Disconnect** ends the connection here. It does not stop the
subscription: choose **Disconnect** on the Team page of the platform for that.

## Troubleshooting

- *This code has expired or was already used*: create a new one on the Team page.
- *No Platform card on the Advanced tab*: update Open Assistant; the card is also hidden on
  assistants the platform runs.
- *Offline on the platform, fine at home*: check this card says **Connected**. If it does not, look
  for "platform" in the log.
- *Can't reach connect.open-assistant.org*: allow outbound 443 in your firewall or proxy.
- *Paused*: there is a payment problem in the team. Everything keeps working locally.
- *Another copy is connected*: a restored backup is running somewhere else. Disconnect one.
- *Update needed*: update Open Assistant.

Do not set `MANAGED_API_KEY`: that turns your assistant into a platform-run one and hides your own
settings. If your assistant listens on another port than 8080 inside its container, set
`PLATFORM_LOCAL_PORT`.
