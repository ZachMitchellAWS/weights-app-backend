# Replying to in-app feedback

> *More → Send Feedback* writes a row to `liftthebull-<env>-feedback`, keyed `userId` /
> `createdDatetime`, holding nothing but `message`.

Replies are sent **by hand**. There is no inbox, no ticketing, and no notification that feedback
arrived — the only way to find it is to look. `scripts/read_user_feedback.py` is that look.

---

## BLOCKER: most users' emails are Apple private relay

Sign in with Apple hands us an address like `z4myn6ksjn@privaterelay.appleid.com`. Those forward
to the real person **only if the sending address is on a domain registered and verified with
Apple**. Mail from anywhere else is dropped by Apple, silently — no bounce, no error, and the
reply simply never arrives.

**DONE for `liftthebull.io` as of 2026-12-01.** Registered with Apple and SPF verified. What
was in place already: SES domain identity verified, Easy DKIM signing, SES production access
(not sandboxed). What had to be added: an apex SPF TXT record, which did not exist at all —

    v=spf1 include:amazonses.com include:_spf.google.com ~all

merged into the existing apex TXT record set beside the Google site-verification string, because
a domain may only carry one `v=spf1`. Two of the ten permitted DNS lookups; both includes are
flat ip4/ip6 lists with no nesting.

Both senders are authorised deliberately: Google because the MX is `SMTP.GOOGLE.COM` and a
hand-written reply leaves via Workspace, SES because the app's own mail does.

**Still open — send from an address on the registered domain.** Apple checks the From domain, so
a reply typed in Gmail while signed in as a personal account is dropped no matter how the domain
is configured. `support@liftthebull.io` has to exist in Workspace and be selected as the From.

**Not needed for a hand-written reply:** a custom SES MAIL FROM. Required only if the app sends
user mail through SES, since the default envelope sender is `us-west-1.amazonses.com`, a domain
that cannot be registered with Apple. Setting it would mean a `mail.liftthebull.io` subdomain
with its own MX and SPF, added to Apple's domain list too.

To re-register from scratch: Apple Developer → Certificates, Identifiers & Profiles →
**Services** → **Sign in with Apple for Email Communication** → Configure.

**Check which kind of address you have before drafting.** A real address (`@gmail.com` and
friends) can be replied to today from anything. A `privaterelay.appleid.com` address cannot.

---

## Finding the feedback

```bash
# by user id, or by email — both work
~/.virtualenvs/liftthebull-backend/bin/python scripts/read_user_feedback.py <userId|email>
~/.virtualenvs/liftthebull-backend/bin/python scripts/read_user_feedback.py --all --env production
```

Read-only. Prints the address, whether it is a private relay, and every submission oldest-first,
which is the order they have to be read in — people correct and extend themselves across
submissions, and the last one is usually the real request.

---

## PENDING — Steve Burnett

- **User:** `3453c38d-d7e9-4b43-a078-e641226d7680` (production, joined 2026-09-27)
- **Address:** `z4myn6ksjn@privaterelay.appleid.com` — **private relay, blocked on the above**
- **Submissions:** 5, between 2026-09-28 and 2026-10-08
- **Drafted:** 2026-12-01

### What he asked for

| ask | status in the app |
|---|---|
| **"Club" totals** — combined i1RM for DL+SQ+BP, and for all five | does not exist; no `club` anywhere in the codebase. `TrendsCalculator` already holds every e1RM it needs, so this is presentation, not new math |
| Water tracking (oz or glasses) | does not exist; would be a fourth `metricType` beside `steps`/`protein`/`bodyweight` in `AccessoriesView` |
| Drop steps — watches already do it, no measurable strength link | steps is always shown; the goal is optional but the tile cannot be hidden |
| Show the **actual** tested max next to the implied one | no representation at all today; the largest of the three |
| Training video should be more thorough | — |

**He asked for the club totals twice**, the second time emphatically ("love, love, love"). That is
the only repeated request and should be read as the headline one.

He also supplied the best validation story the app has had: a 330 lb deadlift produced a 354 lb
i1RM, and he then tested 355 — after chasing 345 since April. And he adopted the five-lift
argument after two years of the big three only.

### Draft

**Subject:** Re: your Lift the Bull feedback — club totals, water, and that 355

> Steve,
>
> Thanks for five rounds of genuinely useful feedback — most people send none, and yours has been
> specific enough to act on.
>
> First, congratulations on the 355. Going from chasing 345 since April to putting up 355 is the
> part that matters, and I'll admit I enjoyed hearing the implied 1RM called it at 354 off a 330
> lift. That's the formula doing its job, but you're the one who did the work. Also glad the
> five-lift argument landed — adding rows and overhead press after two years of the big three is
> exactly the shift the app is trying to make.
>
> On your requests:
>
> **Club totals** — you asked twice, which told me something. A combined total for
> deadlift/squat/bench, plus one for all five, is now the top request on my list. The app already
> computes every number it needs for this, so it's a presentation problem rather than a new
> feature, which is the good kind of problem. I'm not going to promise a date, but it's being
> worked on seriously.
>
> **Water** — fair, and it belongs right next to protein. Noted properly.
>
> **Steps** — you're not wrong. The case for it was "general activity nudge" rather than anything
> with a measurable line to strength, and your point about every watch and phone already tracking
> it is the stronger argument. Nothing in the app requires you to use it, and I'm rethinking
> whether it earns its place.
>
> **Actual max vs implied** — good distinction, and your own week is the argument for it. Showing
> a true tested max alongside the estimate is on the list.
>
> **The training video** — accepted. "I keep finding features I thought weren't there" is a nice
> thing to hear and also a problem statement. Discoverability is on me, not on you for not
> exploring enough.
>
> Thanks again. And I'm glad to hear Clipboard Guy has retired.
>
> — Zach
> Lift the Bull

### Before sending

- Private relay registered and verified, or the reply goes nowhere
- Nothing above commits to a date. Keep it that way unless a date is real.

---

## Why manual

Feedback volume is low enough that a human reply is both feasible and the point — these are
specific, considered messages from people who train, and a templated acknowledgement would waste
them. The thing worth automating is NOTICING that feedback arrived, not answering it; there is no
alert today, which is why `--all` exists.
