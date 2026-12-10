# Registration through Telegram and WhatsApp

Open **Settings → Registration through messages** from Home Assistant as an
administrator. Both channels start disabled. Only the registrar identifiers you
allow can submit forms; the public cannot enroll simply by finding the bot.

## Telegram

1. Create a dedicated bot with Telegram's BotFather and enter its token.
2. Add each authorized registrar's numeric Telegram user ID, one per line.
3. Enable the channel and save. The bot uses outbound polling; no public callback
   or inbound port is required. Use a dedicated bot without another polling client
   or an existing webhook, since Telegram does not support both delivery modes
   simultaneously. See the [official Bot API](https://core.telegram.org/bots/api#getupdates).
4. Send `/start` to the bot in a private conversation and follow the Hebrew form.

## WhatsApp

This channel uses the official WhatsApp Business Cloud API, not a personal-account
QR login. Enter the business phone-number ID, access token, app secret and your
chosen verify token. Add authorized full phone numbers without `+`, or the BSUID
identifiers received from Meta. The current application default is Graph v27.0;
the advanced API field allows an explicitly selected supported version.

Publish **only** the exact `GET` and `POST` path
`/api/bots/whatsapp/webhook` through an HTTPS reverse proxy to the optional add-on
HTTP port 8600. Preserve the request body and `X-Hub-Signature-256` header. Keep
other routes behind Home Assistant. An authenticated HA ingress URL is unsuitable
as Meta's public callback.

Enable and save the channel, configure that HTTPS callback and the same verify
token in Meta, and subscribe to message events. Incoming bodies must match the
app-secret signature before they enter the registration queue. See
[Meta's webhook setup](https://developers.facebook.com/docs/graph-api/webhooks/getting-started).

## Registration and permissions

The form collects a person or guest's name, contact details, company/notes, camera
selection and permission requests. Guests additionally have a validity window and
entry limit. Choose an existing HA account by name if interface access is needed.
One clear face is required per image: JPEG/PNG, up to 10 MiB and 20 megapixels.
Guests use one photo; permanent people can have up to five consistent photos.

Review the summary and send the confirmation before the identity is saved.
`/back` or `חזרה` returns to the previous field; `/cancel` removes the draft.
An existing person with the same name must be edited through People, rather than
silently replaced by a bot submission.

FaceID roles require an existing active HA login and explicitly enabled role
enforcement. A face photo does not create an HA account or password. Guest role
grants follow guest validity, revocation and entry limits; existing permanent
roles remain intact. Verified HA administrators retain administrator access.

Access1 entry requests are saved separately as **pending**. Actual external
user/door-permission provisioning is deferred for a later integration. The
registration history shows identity and both permission outcomes independently.

## Retention and troubleshooting

Drafts expire after 30 minutes; maintenance runs every minute and on startup.
Cancellation or provider authorization revocation removes staged photos. Confirmed
contacts and receipts remain with the identity. The recent history shows 100
registrations. Delivery deduplication records are bounded and retained for eight
days. Blank credential fields keep existing secrets; clearing is an explicit action.

If a channel reports a connection error, check its credentials and provider setup.
If a permission remains pending, inspect its reason instead of repeating enrollment.
The release tests use simulated providers; actual delivery needs a configured
Telegram/WhatsApp account and a site check.
