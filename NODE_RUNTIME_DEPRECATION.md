# Node.js 22 runtime deprecation

**Status: planned, not started.** Written 2026-12-04 from the AWS Health notice. Nothing in here has
been implemented.

AWS Lambda ends support for `nodejs22.x` in account `569134947863`:

| date | what stops |
|---|---|
| **2027-05-30** | security patches and technical support; runtime leaves the console |
| 2027-07-29 | creating new functions on it |
| **2027-08-31** | **updating existing functions on it** — the deadline that actually bites |

Invocation is never affected. Functions keep running on an unpatched runtime indefinitely.

The notice reads like a one-line fix and is not one. Only one of the seven affected functions is
ours; the other six are emitted by `aws-cdk-lib` and cannot be moved at the version this project
runs, which drags in the `requirements.txt` pin that `CLAUDE.md` already warns about.

---

## Scope — all seven are staging

Measured with `aws lambda list-functions --function-version ALL` in both regions, 2026-12-04.
**Production has zero Node.js functions**; every Python service is already on `python3.13`.

| function | region | owner |
|---|---|---|
| `liftthebull-staging-web-server` | us-west-1 | **ours** |
| `liftthebull-staging-web-CustomS3AutoDeleteObjects…` | us-west-1 | aws-cdk-lib |
| `liftthebull-staging-web-CustomCrossRegionExportRea…` | us-west-1 | aws-cdk-lib |
| `liftthebull-staging-websi-CustomS3AutoDeleteObject…` | us-west-1 | aws-cdk-lib |
| `liftthebull-staging-websi-CustomCrossRegionExportR…` | us-west-1 | aws-cdk-lib |
| `liftthebull-staging-email-CustomS3AutoDeleteObject…` | us-west-1 | aws-cdk-lib |
| `liftthebull-staging-websi-CustomCrossRegionExportW…` | us-east-1 | aws-cdk-lib |

**Why production is clean, and why that is structural rather than luck.** `config/staging.py` sets
`REMOVAL_POLICY = DESTROY`, production sets `RETAIN`, and all three buckets gate on it —
`auto_delete_objects=(self.config.REMOVAL_POLICY == RemovalPolicy.DESTROY)` in
`services/web/infrastructure/web_stack.py:112`, `website_stack.py:67`, `email_stack.py:88`. No
`DESTROY`, no auto-delete custom resource. On top of that, `web_stack` has never been deployed to
production at all.

So nothing user-facing is on a deprecated runtime, and staging can be fixed and verified with no
production risk. That is what makes this schedulable rather than urgent.

---

## The two classes of fix

### 1. Our function — one line, already supported

`services/web/infrastructure/web_stack.py:229`:

```python
runtime=lambda_.Runtime.NODEJS_22_X,   # -> Runtime.NODEJS_24_X
```

The installed `aws-cdk-lib` 2.248.0 already exposes `Runtime.NODEJS_24_X`, so this needs no upgrade.
Deploy with `make deploy-web-infra-staging`.

Then in `weights-app-web-frontend`, bump both Node pins and rebuild:

- `.nvmrc`: `22` → `24`
- `web/package.json` `engines.node`: `">=22"` → `">=24"`

**Local Node is v20.9.0 — already below the existing `>=22` pin.** `nvm install 24` first; the
machine as it stands cannot produce a correct bundle for either version.

### 2. The six CDK helpers — needs an `aws-cdk-lib` upgrade

Their runtime is the framework's choice, not ours. `CustomResourceProviderRuntime` in 2.248.0 **stops
at `NODEJS_22_X`** — `Runtime.NODEJS_24_X` exists at that version, but the custom-resource enum is a
separate list and does not include it. `NODEJS_24_X` reached it in **2.259.0**, so that is the floor.
Current release is ~2.276.0.

Upgrade the library, then redeploy the four owning stacks (`web`, `website`, `website-cert`,
`email`). The runtime is baked into the synthesized template, so a plain `cdk deploy` picks it up —
there is nothing to configure and no per-function change to make.

**This is where the existing landmine is.** `requirements.txt` pins `aws-cdk-lib==2.118.0`, which has
no `Runtime.PYTHON_3_13` and crashes synth in `auth_stack.py` before reaching any other stack; the
live virtualenv runs 2.248.0, which is why `CLAUDE.md` says never to run `make install`. Correcting
the pin to a version actually in use is a prerequisite for this work, and it **retires that
warning** — delete the `make install` caveat from both `CLAUDE.md` files when it lands.

The upgrade crosses 130-odd releases, so treat it as a change in its own right: read
`make diff-staging` properly and expect unrelated resource churn.

---

## Sequencing

1. **Before the web stack launches in production** — do §1 first, so production never starts life on
   a runtime that is already being retired. This is the only time-sensitive item, and it is driven by
   our launch date, not AWS's.
2. **Opportunistically, with the next `aws-cdk-lib` upgrade** — correct the pin and let the six
   helpers move with it. Done this way the deprecation costs almost nothing.
3. **Hard stop 2027-08-31.** After that, `update-function-code` against a Node 22 function is
   refused — which would block web deploys outright, since `scripts/deploy.sh` in the web repo is
   exactly that call.

## Why Node 24, not 26

Node 24 is GA in Lambda today — proven in this account, `starcove-staging-auth-LogRetention…` runs
`nodejs24.x` — and is LTS until April 2028, so it buys a full cycle. Node 26 is not a Lambda runtime
yet; there is an open CDK PR moving framework defaults to `nodejs26.x`, so it is coming, but waiting
for it means sitting on a deprecated runtime to save a single upgrade.

---

## Three things that look like problems and are not

Recorded so they are not re-investigated.

- **`nodejs18.x` appears in `cdk.out`.** Six templates reference it and Node 18 support ended in
  2025. Every one of them is named `project-staging-*` — stale synth artifacts from before
  `PROJECT_NAME` became `liftthebull`. The live account has no `nodejs18.x` function. Cleared by any
  `cdk synth`.
- **The vendored Lambda Web Adapter is unaffected.** `_create_adapter_layer` sets only
  `compatible_architectures=[ARM_64]` and no `compatible_runtimes`, and the artifact is a
  self-contained binary. No re-vendoring, no `make update-lambda-adapter`.
- **The web repo's deploy path is unaffected.** `aws lambda update-function-code` cannot change a
  runtime. The runtime is purely a CDK concern, which leaves the two repos' responsibilities exactly
  as they are today.

---

## Verification, when implemented

1. `workon liftthebull-backend`, then `make diff-staging` and `make diff-web-staging`. Confirm the
   only intended runtime change is `nodejs22.x` → `nodejs24.x`, and read the CDK-upgrade churn.
2. `make whitelist-ip-staging`, then `make deploy-web-infra-staging`.
3. `make verify-web-origin ENV=staging` — Function URL still private, signed POST accepted,
   `/assets` served from S3.
4. In the web repo on Node 24: `nvm use 24`, clean rebuild, deploy code, then exercise **sign-in and
   logging a real set on the Lift tab**. That path touches `web-sessions`, KMS and the check-in API,
   and is the likeliest place for a Node behaviour change to surface.
5. Re-run the inventory and expect nothing back, in both regions:

   ```bash
   aws lambda list-functions --region us-west-1 --function-version ALL --output text \
     --query "Functions[?Runtime=='nodejs22.x'].FunctionArn"
   ```

6. `pip install -r requirements.txt` into a scratch virtualenv and confirm it now synths — that is
   the whole point of correcting the pin.
