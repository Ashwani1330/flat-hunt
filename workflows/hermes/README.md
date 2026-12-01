# Mobile property review and outreach

n8n continues to run discovery. FlatScout stores the listings, enrichment and inquiry history. Hermes uses the existing Telegram gateway and calls the local FlatScout CLI. Keep the gateway active and the checkout and virtual environment available on the laptop.

[Private Peenya group pilot](company-group.md)

Install `flatscout/SKILL.md` as `~/.hermes/skills/flatscout/SKILL.md`, replacing `{{FLATSCOUT_ROOT}}` with the absolute checkout path. If an existing Hermes Telegram session does not recognize `/flatscout`, send `/reload-skills` in that chat. Keep the bot's destination limited to the intended private chat. [Hermes skills](https://hermes-agent.nousresearch.com/docs/guides/work-with-skills)

## Review from your phone

Send natural language after `/flatscout`, replacing the example listing number with one from your shortlist:

- `/flatscout show my shortlisted Peenya rentals near a metro`
- `/flatscout show Peenya property 42`
- `/flatscout shortlist Peenya property 42`
- `/flatscout prepare an inquiry for Peenya property 42`
- `/flatscout add this rental link to my HSR campaign` with the link or supporting screenshot

Telegram cards use short links for the original listing and directions. The Peenya test card included a separate Telegram album fetched from the original photo URLs. Use albums for reviewed, publicly accessible photos when the source permits it. Telegram may be unable to fetch some source URLs. A locality-only map is labeled approximate. Supply `--destination 'Workplace or vendor address'` for directions. Confirmed coordinates also provide a Street View link. Source-reported amenities and AI photo observations have separate labels. [Google Maps URL parameters](https://developers.google.com/maps/documentation/urls/get-started)

To send a card to your own configured Telegram destination from the checkout:

```fish
.venv/bin/python -m flatscout card 42 --telegram | hermes send --to telegram --file -
```

This command sends the card text. The test album was sent separately through Telegram's `sendMediaGroup` using Hermes's existing bot. Scheduled album delivery is pending. [Telegram Bot API](https://core.telegram.org/bots/api#sendmediagroup)

## Approve, send and record a reply

Run `init` on existing databases once to add the outreach and enrichment tables.

1. Open the dedicated Peenya bot in a private chat and tap **Start**. Use `/outreach show 7` with the inquiry ID to see the recipient, channel, body and review code. Discovery queues new eligible Peenya listings for review.
2. After review, send `/outreach approve 7 REVIEW_CODE` with the actual inquiry ID and displayed code. Editing the draft, channel or recipient requires another approval.
3. Open the listing and use the portal's contact action. Tell Hermes the inquiry ID and confirmation after a successful send. `outreach record-send` stores that reference.
4. Share the reply with Hermes and confirm the proposed record changes. `outreach reply INQUIRY_ID FILE` imports the reviewed details with a stable message reference and updates the existing listing. It preserves the original observations. The tests demonstrate this path against a temporary database using synthetic replies.

For an advertised email address, use `outreach queue LISTING_ID --email ADDRESS`. Configure the campaign's authorized TLS SMTP sender using the variables in `.env.example`, then use `outreach send-email INQUIRY_ID` after approval. The CLI records SMTP acceptance, applies a daily attempt limit and blocks duplicate inquiries. Check the sender manually if acceptance is unclear. The Hermes skill leaves SMTP dispatch to the operator. Live SMTP delivery, automated reply monitoring and automatic follow-ups are pending.
