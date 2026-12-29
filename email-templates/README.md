# Email image assets

Images referenced by the HTML emails in `WeightApp-backend/email-templates/`, published at
`https://liftthebull.io/email-assets/...` by the website deploy.

**After the domain moves to the Next.js web app**, the same URLs are served by the web stack's
`/email-assets/*` CloudFront behaviour from a copy in `weights-app-web-frontend/email-assets/`.
This folder stays the source of truth: after adding a version here, also run
`make sync-email-assets` in the web repo, commit, and deploy the web app, or the new images will
404 once the domain points there.

## Layout: `email-assets/<template>/<version>/<file>`

- `<template>` is the email template's file name without `.html` (`welcome` for `welcome.html`).
- `<version>` is `v1`, `v2`, and so on.

## Rules

1. **A template references only its own folder.** `welcome.html` uses only
   `email-assets/welcome/...`, so two emails can never overwrite each other's images, however
   their files are named.
2. **A published version folder is never edited and never deleted.** Emails already sitting in
   inboxes load their images from it, indefinitely. To change the design, add a new `v2/` folder
   and point the template at it; leave `v1/` alone.
3. **They are served from production for every environment.** The staging site sits behind an
   IP allowlist, which blocks the image proxies Gmail and Apple Mail use. So staging emails load
   their images from `liftthebull.io` as well, and new assets need a
   `make deploy-website-production` before a staging test will show them.

`make deploy-website-*` syncs with `--delete`, which is safe here because these files live in
the repo. It would only remove a folder someone deleted from the repo, which rule 2 forbids.

## Checked automatically

`services/email/tests/unit/test_template_assets.py` fails if a template:
- points outside its own folder
- references a file that isn't here
- has an image without width, height or alt text
- is 100 KB or larger, the size at which Gmail clips the email

Design references (target screenshots) are kept in `email-templates/reference/` and are not
published.

## Templates and the emails that use them

| Template | Email type | When |
|---|---|---|
| `welcome` | `welcome` | Sign-up + 5 min, accounts whose first app version is before 1.2.2 ($59.99) |
| `welcome-4999` | `welcome` | Sign-up + 5 min, first app version 1.2.2 or later and past the paywall ($49.99) |
| `welcome-free` | `tier-nudge` | Hand-loaded with `scripts/schedule_no_subscription_email.py`: started on 1.2.0+, free, tier not unlocked, at least a day old. Subject "No subscription needed" |
| `welcome-free` | `welcome` | Sign-up + 5 min, first app version 1.2.3 or later and not yet on the Lift tab (`firstLiftTabSeenAt` absent). No price; subject "You’re in. No subscription needed." |
| `last-call` | `last-call` | Sign-up + 48 h, 1.2.2 or later and still free |
| `welcome-premium` | `welcome-premium` | Once, when a user's first entitlement is created (`SEND_ONCE`) |
| `meet-the-new` | `meet-the-new` | Hand-loaded with `scripts/schedule_meet_the_new.py`. No price: asks existing users to update. Sent only while the user is before 1.2.0 (checked at send time). Assets `v2/`; `v1/` is the retired offer design, kept hosted |
| `early-member-price` | `early-member-price` | Hand-loaded with `scripts/schedule_early_member_price.py`, after `meet-the-new`. The $49.99 offer ending Jan 5; skips Premium. Sent 2026-12-28 |
| `early-member-last-call` | `early-member-last-call` | Hand-loaded with `scripts/schedule_early_member_price.py --type early-member-last-call`, after New Year and before Jan 5. Same audience and offer; the Last call design. Skips Premium. Subject "Last call for your early member price" |

One email type can use more than one template: `EmailType.template_for` in
`services/email/lambda/utils/email_types.py` picks it at send time, and the log row and SES
`template` tag record which one went out.

`welcome-premium` builds its member-card URL from `{{MEMBER_SINCE_YEAR}}`, so there is one card per
year (2026-2028). Adding a year means a new card here, widening `MEMBER_CARD_YEARS`, and widening
`URL_VARIABLES` in the asset test.

