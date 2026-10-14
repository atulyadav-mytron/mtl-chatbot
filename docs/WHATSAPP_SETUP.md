# WhatsApp Cloud API setup (Phase 4)

Code is done; these are the steps to get credentials and switch it on.

## 1. Meta side
1. developers.facebook.com -> **Create App** -> type **Business** -> add the **WhatsApp** product.
2. Use (or create) a **Meta Business portfolio**; complete **Business verification** (needed to go beyond test limits; takes days).
3. **Phone number**: add a number that is NOT currently registered on the WhatsApp app / WhatsApp Business app
   (or delete that account first). It must be able to receive an SMS/voice code. Note the **Phone number ID**.
4. **Permanent access token**: Business Settings -> Users -> **System users** -> create one (Admin) -> assign the app
   + WhatsApp account -> generate token with `whatsapp_business_messaging` and `whatsapp_business_management`.
   (The 24h token on the API Setup page is for testing only.)
5. **App secret**: App settings -> Basic -> App secret.

## 2. Fill `.env`
```
WHATSAPP_ACCESS_TOKEN=<system-user token>
WHATSAPP_PHONE_NUMBER_ID=<id from step 3>
WHATSAPP_APP_SECRET=<step 5>
WHATSAPP_VERIFY_TOKEN=<already generated; any string you choose>
```

## 3. Webhook (needs public HTTPS, e.g. `ngrok http 8000` while testing)
WhatsApp -> Configuration -> Webhook: callback URL `https://<host>/whatsapp/webhook`, verify token = `WHATSAPP_VERIFY_TOKEN`,
then **subscribe to the `messages` field**. Restart the server first so the verify token is loaded.

## 4. Message templates (for the 24h rule)
Free-form replies work only within 24h of the customer's last message. For anything later (e.g. staff answering next day)
create a template (Utility category) such as "Hi, we have an update on your MyTron Labs enquiry. Reply to this message to continue."
Once approved: `WHATSAPP_REENGAGE_TEMPLATE=<template name>`.

## 5. Test
Add your own number as a test recipient (API Setup page), message the business number, and check the log for
`whatsapp: replied (whatsapp:xxxx)`. Try "human" and reply from the admin inbox.

## Production notes
- Business-initiated conversations are billed per template category; user-initiated service conversations are free for 24h (check Meta's current pricing).
- Opt-in: only message people who contacted you or opted in. Respect STOP requests.
- Run a single server process per channel poller/webhook consumer (webhook is fine with several workers, but de-dupe is in memory).
