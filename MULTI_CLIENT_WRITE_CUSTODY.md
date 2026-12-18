# Single-writer custody: stop iOS and the web portal diverging

> **STATUS: SHELVED 2026-11-19.** Designed and agreed, not started. Nothing in the codebase has been
> changed for it. Resume when the web portal approaches production — that is the deadline, because
> the day a second writer goes live the divergence starts and is silent.
>
> **Re-verify before resuming**, in this order:
> 1. **Is the web portal in production yet?** That decides urgency. It was in development on
>    2026-11-19 and writing to `/checkin/lift-sets`, `/checkin/estimated-1rm` and `/user/properties`.
> 2. **Has Phase 0a been fixed independently?** The dead estimated-1RM retry queue is a live bug on
>    its own merits and worth doing even if the rest of this never happens. Re-run the orphan query
>    in that section — it was 26 sets across 11 users on 2026-11-19, and it grows.
> 3. **Line numbers will have moved.** Every file:line reference below was accurate on 2026-11-19
>    and should be treated as a pointer to the right function, not a literal address. `SyncService`
>    and `CheckInView` in particular are large and actively edited.
>
> **The one-paragraph version, if you read nothing else:** two clients writing the same user's data
> do not collide at the row level — every table is keyed by a client-generated UUID. They collide at
> the *derived* level, because the client computes e1RM as a running max against its own local cache
> and the backend only stores what it is handed. So the fix is not per-record versioning; it is one
> writer at a time. The backend keeps a token per user naming who wrote last and when; a write from
> anyone else is rejected; the rejected client resyncs, recomputes its queue, replays, and thereby
> becomes the writer. No prompt, no lease, no heartbeat.


## Context

**A second writer exists and is in development.** `weights-app-web-frontend/` is a Next.js portal
that logs in with `clientType: "web"` and writes to the same tables as iOS: `POST`/`DELETE
/checkin/lift-sets`, `POST`/`DELETE /checkin/estimated-1rm`, and `POST /user/properties`
(`web/src/lib/lift/server.ts:223-269`). It is **not in production**, so nothing is diverging today —
which is precisely why this is the right moment to build the mechanism, and why the rollout carries
no regression risk. The web side adopts it separately.

**Why that matters more than it looks.** Every mutable table is keyed by a client-generated UUID
sort key, so two devices writing produce different rows and never collide. The problem is one layer
up: **the client computes the derived state.** `OneRMCalculator` is Swift (the web portal has its
own copy); the backend's `create_estimated_1rm` only stores what it is handed. And e1RM is a
*running max* — `CheckInView.swift:5896` writes `max(before, newEstimate)`, where `before` is this
client's local cache. Two clients logging from different views of history don't collide, they
produce **two different truths about the same lift**, and progression, tier unlock and session
generation all read that number.

Compounding it: iOS is offline-first with seven retry queues, so a phone can hold pending writes
composed against a world-view the web has since changed. That hazard already exists single-platform;
single-writer has been hiding it.

**The mechanism.** The backend records which client type last wrote. A write from a different one is
rejected. The rejected client pulls fresh history, recomputes everything still queued, replays it —
and thereby becomes the last writer. Subsequent writes from it are unimpeded until the other client
writes again. No prompt, no lease timeout, no heartbeat.

## Decisions locked in

- **Custody is a compound token, `{clientType}-{epochMillis}`** — e.g. `ios-1763500123456`. Not a
  bare client type. The timestamp is server-generated (client clocks lie) and in milliseconds, not
  seconds: two different clients writing within the same second would otherwise produce an identical
  token and a compare-and-swap would wrongly pass.
- **Every write carries the token the client last saw, and the response returns the new one.** That
  makes each write a compare-and-swap rather than a read-then-write, so the handoff itself is
  race-free and two clients can never both believe they claimed custody. An absent token means a
  first-ever write and claims unconditionally. This is simpler than supplying it only after a
  rejection — the invariant becomes "the client always holds the current token".
- **Client type is deliberately coarse** — two iPhones are one writer. Accepted cost: an iPhone +
  iPad user gets no protection. Finer identity is a change to one string, not a redesign.
- **iOS and backend now; the web portal follows**, and the gate is inert for anyone not sending a
  token. With web not in production this is a convenience rather than a safety mechanism, but it
  keeps the two sides independently deployable.
- **The two prerequisites are in scope.** Without them "recompute and replay" is a no-op.
- **No explicit takeover prompt.** The write itself is the claim; rejection is silent and recovers.
- **The token is not a fencing token in the classic sense, and does not need to be.** The only route
  to reacquiring custody is *through* a rejection, and the rejection is what triggers the recompute,
  so a client can never hold custody while carrying a payload composed before the last handoff. What
  the token adds beyond that is a guarantee across the resync→replay window specifically: nothing
  changed while the client was recomputing.
- **Rejection retries are capped at 3 with exponential backoff.** Two clients writing concurrently
  and sustained would otherwise cycle — reject, resync, replay, reject — each round costing a full
  history pull. On hitting the cap, stop and leave the work queued for the next launch rather than
  spinning, and report to Sentry: repeatedly hitting it is a real signal, not noise.

---

## Phase 0 — Prerequisites (iOS). The plan is a no-op without these

### 0a. The estimated-1RM retry queue is dead code

`SyncService.syncEstimated1RM` (`:964-971`) catches the failure, logs it, and **enqueues nothing**.
`processEstimated1RMRetryQueue` (`:981-984`) is an empty body with a comment claiming e1RM retries
ride the lift-set queue — they do not; `processLiftSetRetryQueue` only ever calls
`createLiftSet`/`deleteLiftSet`. A failed e1RM POST is **lost permanently, with no Sentry capture**
(unlike lift sets at `:834`/`:852`).

The queue type already exists and is fully written — `PendingEstimated1RMOperation`
(`SyncRetryQueue.swift:55-69`) plus `addPendingEstimated1RMCreate`, `addPendingEstimated1RMDelete`,
`getPendingEstimated1RMOperations`, `incrementEstimated1RMRetryCount` — all with **zero callers**.
So this is wiring, not new code: call the enqueue on failure, and give
`processEstimated1RMRetryQueue` the same body shape as `processLiftSetRetryQueue` (`:889-918`).

**MEASURED IN PRODUCTION — this is ongoing, not theoretical.** e1RM rows are keyed by the
`liftSetId` they belong to, so a set with no matching row is one whose e1RM POST never arrived:

```
lift sets (not deleted):   7,233
sets with NO e1RM row:        26   (0.4%)
users affected:               11   of 161  (7%)
of the 26, weight > 0:        26   ← every one should have had an e1RM
most recent:          2026-11-05   w=175 r=3
```

The lift set lands (separate call) and the e1RM does not, so the server disagrees with the phone
about that lift's history — and because there is no Sentry on the path, it has been invisible.
Add the Sentry capture alongside the queue wiring; without it the fix is unverifiable.

### 0b. `performInitialSync` does not converge

`SyncService.performInitialSync` (`:110-232`) is substantial reuse for "pull fresh history", but two
gaps mean it cannot be the recovery path as written:

- **No deletion reconciliation** for lift sets, e1RMs or accessory check-ins. Import is upsert-by-id
  (`:636-662`, `:920-955`), and `LiftSetDTO`/`Estimated1RMDTO` carry **no `deleted` field at all**.
  A row the other client deleted survives locally forever. (Set plans and groups *do* honour a
  `deleted` flag — `:1092-1097` — so the pattern exists to copy.)
- **No re-push of local-only rows.** Plans and groups push local-only records back (`:1002-1016`,
  `:1150-1166`); lift sets and e1RMs do not. A set the server never received is not recovered.

Both must be added. Note `performInitialSync` is also gated by a persisted `SyncState` and returns
immediately when complete (`:119-122`) — the recovery path needs `forceResync()`-like semantics
(`:243-247`) rather than the once-ever path.

### 0c. Persist the calibration effort fraction

Baseline sets apply a user-chosen effort via `applyCalibration` (`CheckInView.swift:6222-6271`), and
**only the product survives** — `estimated.value = calibratedValue`. Recompute would have to
back-derive it as `estimate1RM(w,r) / value`, which is lossy and fragile. Add the fraction to the
`Estimated1RM` model so a recompute is a forward calculation.

Accepted drift, not fixed here: `loggedEffortKey(priorE1RM:)` written to `sessionStore`
(`CheckInView.swift:5891-5892`), whose own comment says the prior e1RM "cannot be reconstructed
after the fact". It affects effort labelling in the session UI, not stored training data.

---

## Phase 1 — Backend: the custody table and gate

### The table

`liftthebull-{env}-write-custody`, partition key `userId`, no sort key. Attributes:
`clientType`, `updatedAt`, `lastPath`. Declared in **`checkin_stack.py`** — not because it belongs
to checkin taxonomically, but because `checkin_stack` is created before `user_stack`
(`app.py:170` vs `:192`) and the table must exist before both consumers. This is the same pragmatic
ordering call already documented for `apns-tokens` at `app.py:324-330`.

Follow the existing shape exactly: `table_name=f"{self.project_name}-{self.env_name}-write-custody"`
(`checkin_stack.py:96-113`), env var `WRITE_CUSTODY_TABLE_NAME` (`:415-425`),
`grant_read_write_data` (`:429-434`). Pass the construct into `UserStack` the way insights takes
checkin's tables (`app.py:223-230`).

### `write_custody.py`

**There is no shared application code in this backend** — `response.py` exists in 7 copies,
`sentry_init.py` in 9, and the Lambda layers carry third-party deps only. So this module must be
**copied** into `services/checkin/lambda/utils/` and `services/user/lambda/utils/`. Note it in both
copies' headers so the next person knows there are two.

```python
def check_and_claim(user_id, client_type, expected_token, path) -> tuple[bool, str]:
    """-> (accepted, current_token). expected_token None means claim unconditionally."""
```

The token is `f"{client_type}-{int(time.time() * 1000)}"`, generated server-side. Milliseconds
matter: at second resolution two different clients writing in the same second produce an identical
token and the compare-and-swap below would wrongly pass.

Modelled on the one existing lease in this codebase — `claim_task()` in
`services/notifications/lambda/utils/tasks.py:141-170`, a conditional `update_item` returning a bool
rather than raising. Mind the reserved-keyword trap documented at `tasks.py:153-157`: a raw
`ConditionExpression` does **not** auto-alias the way boto3's `Key()` builder does.

```
# expected_token supplied -> compare-and-swap
ConditionExpression = "attribute_not_exists(userId) OR custodyToken = :expected"
UpdateExpression    = "SET custodyToken = :new, updatedAt = :now, lastPath = :path"
ReturnValues        = "ALL_NEW"
```

One round trip, atomic in itself, and **a compare-and-swap rather than a read-then-write** — which
is what the client-supplied token buys. Two clients can never both believe they claimed custody, and
the window the client cares about most is covered: nothing changed between its resync and its replay.
`ALL_NEW` returns the new token so the response can hand it back.

When `expected_token` is absent (first-ever write, or a client that has not adopted this yet) the
condition degrades to `attribute_not_exists(userId) OR attribute_exists(userId)` — i.e. claim
unconditionally.

**Honest limitation — the CAS makes the CLAIM atomic, not the whole request.** The checkin routes
are per-item `put_item` in loops (`checkin.py:412`, `:673`, `:878`, `:1315`, …), not `batch_writer`,
and `TransactWriteItems` appears nowhere in the repo and caps at 100 actions, which a batch POST can
exceed. So a window remains between claiming custody and writing the N items: if iOS claims, then
web claims at item 25, items 26-50 still land. The consequence is bounded — the *next* write from
the other client is rejected and triggers a resync that reconciles it — but do not describe the
request as atomic. Only the handoff is.

### Where the gate goes

**checkin — one insertion point.** `checkin.py:91-131` is a single flat `if/elif` over
`http_method` + `path.endswith(...)`, covering **12 mutating routes** (6 POST + 6 DELETE), all with
the identical `(event, user_id)` signature. One guard immediately before line 91, applied when
`http_method in ("POST", "DELETE")`, covers all 12.

**user — gate by payload, not by route.** `POST /user/properties` is one endpoint carrying both
buckets, and three different callers use it:

| caller | sends | must |
|---|---|---|
| `registerDeviceToken` (`APIService.swift:522`) | `apnsDeviceToken`, `apnsEnvironment` | **pass ungated** — gating breaks push on the non-custody device |
| `deregisterDeviceToken` (`:542`) | `apnsDeviceToken: null` | **pass ungated** — runs during logout, when custody is likely the other client's |
| `syncDeviceMetadataIfNeeded` (`SyncService.swift:354-363`) | timezone, utcOffsetSeconds, locale, language, latestAppVersion | **pass ungated** — device facts |
| everything else | bodyweight, minReps/maxReps, goals, weightUnit, activeSetPlanId, biologicalSex, `hasMetStrengthTierConditions` | **gate** |

So the guard inspects the request body: if it contains any shared-data key, gate it; if it contains
only device-scoped keys, pass through and do not touch custody. The device-scoped set is fixed and
small — enumerate it as a constant.

**Never gated:** all of `/auth/*`, `POST /entitlements` (and its unauthenticated webhook),
`/user/ad-attribution`, `/user/feedback`, `/user/delete-account`, `/notifications/test`, and
`POST /sessions/generate` — which despite being a POST writes nothing (`CLAUDE.md:68`, and
`services/sessions/lambda/` contains no `put_item`/`update_item`/`batch_writer` at all).

### The rejection response

**409**, with a body the client can act on. Today `ErrorResponse` on iOS is `message`-only
(`AuthModels.swift:71-73`), so the `error` key the backend sends 150 times over is discarded — the
client model needs extending alongside this:

```json
{ "error": "write_custody_lost", "message": "...",
  "currentToken": "web-1763500123456", "holder": "web", "since": "2026-..." }
```

`currentToken` is what the client stores before resyncing, and supplies on the replay — which is the
"nothing changed while I was recomputing" guarantee. A successful write returns its new token the
same way.

409 is currently returned by exactly one backend route (`auth.py:211`, duplicate email).

### Staged rollout

A request with no token claims unconditionally, so a client that has not adopted this yet keeps
working unchanged. With the web portal not in production that is convenience rather than safety —
but it means the two sides ship independently and the web adoption is a header plus a stored string,
not a migration.

---

## Phase 2 — iOS: send the header, handle 409, recover

### Send it

`APIConfig.swift:40` is where `Authorization` is set — add `X-Client-Type: ios` there so every
request carries it. The custody token itself goes on mutating requests as `X-Write-Custody`, read
from and written back to a single stored value (Keychain or UserDefaults; it is not a secret, and it
must survive logout so a re-login does not force a spurious resync).

Two call sites bypass `APIService` and build their own `URLRequest` — `EntitlementsService` and
`AdAttributionService` — but both hit ungated endpoints, so neither needs the token.

### Handle it

`APIService.swift:94-107` maps status codes, and the same block is **duplicated verbatim** at
`:691-702` — both need the new case. Add `APIError.writeCustodyLost(holder:)` rather than letting it
collapse into `httpError(409, …)`.

**Add 409 to the Sentry suppression at `APIService.swift:118-125`.** That block reports every non-2xx
except `.unauthorized` and `403`; without this, every custody rejection — a *routine, expected*
event — becomes a Sentry error. (This is a different and much narrower reason to touch that list
than the one reverted earlier.)

### Recover

On `writeCustodyLost`, carrying the `currentToken` from the 409 body:

0. Store that token. Everything below replays against it, so if a third write lands mid-recovery the
   replay is rejected again rather than overwriting it — this is the guarantee the token exists for.
   Cap the cycle at 3 attempts with exponential backoff; on exhaustion leave the work queued for the
   next launch and report to Sentry.
1. `forceResync()`-style full pull (Phase 0b gives it convergence).
2. Recompute e1RMs for everything still queued. **The queues make this cheap**: they store only
   `{uuid, opType, retryCount, createdAt}` in UserDefaults, and every `process*RetryQueue()` re-reads
   the live SwiftData object and calls `.toDTO()` at flush time (`SyncService.swift:899`, `:1319`,
   `:1060`, …). So writing corrected values into SwiftData makes replay pick them up for free — no
   payload rewriting.
   The recompute is a running-max prefix scan, and the pattern already exists three times:
   `MoreView.swift:1926-1931` (`runningBest1RM`), and the delete-driven recompute at
   `CheckInView.swift:5642-5657` / `HistoryView.swift:146-157`. Extract one shared implementation
   rather than adding a fourth.
3. Refresh `currentE1RMLocalCache`. **It is never corrected downward today** — `SyncService.swift:765`
   only raises it, and the launch refresh (`WeightAppApp.swift:306-324`) skips exercises with no rows
   in the window. After a resync that lowers a max, the cache must be rewritten, including to `nil`.
4. Replay the queues, then retry the original write.

**Background writes may claim custody.** iOS drains all seven queues on every authenticated launch
(`WeightAppApp.swift:332-338`) and syncs device metadata on every foreground (`:416`). Letting those
claim is fine *provided step 1–4 is resumable and idempotent* — a foreground transition can be cut
short, and a half-finished resync must not corrupt state. Build it resumable; do not add a policy
flag distinguishing user-initiated from automatic.

### The riskiest existing path

`processUserPropertiesRetryQueue` (`SyncService.swift:500-526`) is automatic, runs on every launch,
rebuilds its request from a **hardcoded partial field list**, and sends an explicit null
`activeSetPlanId` whenever the local value is nil (`:516-520`) — so it can erase a shared field the
other client set. It is simultaneously the most automatic and most destructive write in the app.
Gate it, and make the replay path rebuild from current local state after the resync.

---

## Verification

No test target; manual, and the second writer is real — use the web portal rather than simulating.

1. **Gate is inert without a token.** Write with no `X-Write-Custody` header and confirm it is
   accepted and claims unconditionally. This is what lets the web portal adopt on its own schedule.
2. **Basic handoff and the CAS.** iOS logs a set → token `ios-<t1>`, returned in the response. Issue a
   write by hand (curl, as the web client would) → token becomes `web-<t2>`. iOS's next write carries
   the stale `ios-<t1>` → **409 with `currentToken: web-<t2>`**. iOS resyncs, replays against that
   token, succeeds. Then repeat the hand-issued write *during* the resync and confirm the replay is
   rejected rather than landing — that is the window the token exists to close.
3. **The case that motivated this.** iOS offline, log a set at a known e1RM. Web logs a *heavier* set
   on the same lift. iOS back online → its queued set must land with an e1RM recomputed against the
   web's row, **not** the value it computed offline. Verify directly in DynamoDB.
4. **Device-scoped writes are never blocked.** With custody held by web: on iOS toggle notifications
   off/on (APNs re-register), change the device timezone, and log out. All three must succeed.
5. **e1RM retry queue actually retries** (Phase 0a). Force a failure on the e1RM POST only, confirm it
   enqueues, relaunch, confirm it drains. Before this change it vanished silently.
6. **Deletion reconciliation** (Phase 0b). Delete a set on web, force-resync iOS, confirm the row and
   its e1RM disappear locally and `currentE1RMLocalCache` drops if that set held the max.
7. **Resumability.** Trigger a rejection, then background the app mid-resync. Relaunch and confirm it
   completes rather than leaving partial state.
8. **No Sentry noise.** After a dozen handoffs, confirm zero new Sentry events.

Type-check with `swiftc -typecheck` against the simulator SDK plus DerivedData module paths;
`xcodebuild` is unavailable because Xcode is not `xcode-select`ed. Backend: `make diff-staging` then
`make deploy-staging`.

---

## Watch-outs

- **Client type is coarse and spoofable.** Two iPhones are one writer, so stale queued writes between
  two iOS devices are never rejected — the one hazard this design does not cover. Spoofing is
  irrelevant (the threat model is a user's own devices).
- **The gate protects nothing until web adopts it.** Correct and safe, but inert. Do not mistake
  "deployed" for "working" — verification step 1 is the only thing that distinguishes them.
- **The token must survive logout.** If it is cleared with the auth tokens, every re-login looks like
  a new client and forces a full resync for nothing.
- **The custody row is hot.** Every gated write now does one conditional `update_item` on a single
  item per user, before the data write. Fine at this scale; it is a per-user serialisation point.
- **Do not claim atomicity.** See the TOCTOU note in Phase 1.
- **`write_custody.py` will exist in two copies**, like `response.py`'s seven. There is no mechanism
  to share it. They will drift unless the duplication is called out in both headers.
- **Recovery is only cheap because raw and derived data are separable.** The set (weight × reps ×
  effort) stays true; only the e1RM is stale. Phase 0c exists to keep that true for baseline sets —
  without the persisted effort fraction, a calibrated set cannot be recomputed forward.
