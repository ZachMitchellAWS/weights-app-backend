#!/usr/bin/env python3
"""
Verify the web stack's origin lock after a deploy. Read-only: sends a handful of HTTP requests.

The web Lambda's Function URL is AWS_IAM-authenticated and only CloudFront (via Origin Access
Control) may call it. Lambda refuses unsigned request bodies, so a POST through CloudFront only
works when the browser supplies `x-amz-content-sha256`. This checks all of that end to end:

    1. GET  <distribution>/                      → 200            (CloudFront can invoke the Lambda)
    2. GET  <function-url>/                      → 403            (the URL is not public)
    3. POST <distribution>/__spike, no hash      → 403            (unsigned bodies refused)
    4. POST <distribution>/__spike, with hash    → 200 + echo     (the postJson() pattern works)
    5. GET  <distribution>/assets/<missing>      → 403/404 from S3 (assets behavior routes to S3)

Checks 3–4 target the placeholder's /__spike route; once the real Next.js app is deployed that
route is gone, so 4 is reported as skipped rather than failed if it returns 404.

Staging sits behind an IP allow-list WAF — run `make whitelist-ip-staging` first, or every
CloudFront check returns 403 from WAF instead.

Usage (from WeightApp-backend/):
    python scripts/verify_web_origin.py --env staging
"""

import argparse
import hashlib
import json
import socket
import sys
import urllib.error
import urllib.request

import boto3

REGION = "us-west-1"

# Force IPv4. The staging WAF allow-list (and `make whitelist-ip-staging`) is IPv4-only, but
# CloudFront is dual-stack and a dual-stack Mac prefers IPv6 — which the WAF then blocks.
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *a, **kw: _getaddrinfo(host, port, socket.AF_INET, *a, **kw)


def request(url: str, method: str = "GET", body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", choices=["staging", "production"], default="staging")
    args = parser.parse_args()

    ssm = boto3.client("ssm", region_name=REGION)
    prefix = f"/liftthebull/{args.env}/web"
    base_url = ssm.get_parameter(Name=f"{prefix}/url")["Parameter"]["Value"].rstrip("/")
    function_name = ssm.get_parameter(Name=f"{prefix}/function-name")["Parameter"]["Value"]
    function_url = boto3.client("lambda", region_name=REGION).get_function_url_config(
        FunctionName=function_name
    )["FunctionUrl"].rstrip("/")

    print(f"distribution: {base_url}\nfunction url: {function_url}\n")
    body = json.dumps({"spike": "origin-access-control"}).encode()
    body_hash = hashlib.sha256(body).hexdigest()
    json_headers = {"content-type": "application/json"}

    results = []

    def check(name: str, ok: bool, detail: str, skipped: bool = False):
        results.append(ok or skipped)
        label = "SKIP" if skipped else ("PASS" if ok else "FAIL")
        print(f"[{label}] {name}: {detail}")

    status, headers, payload = request(f"{base_url}/")
    if status == 403 and b"Request blocked" in payload:
        # CloudFront's own error page = WAF rejected us before any origin was involved. Every
        # later check would also be a WAF 403, and check 3 would "pass" for the wrong reason.
        print("STOP: blocked by WAF before reaching any origin — nothing below would be meaningful.")
        print("      Run `make whitelist-ip-staging`, wait ~1 minute for WAF to propagate, then re-run.")
        return 2
    check("1. GET via CloudFront", status == 200, str(status))

    status, _, _ = request(f"{function_url}/")
    check("2. GET raw Function URL", status == 403, f"{status} (want 403)")

    status, _, _ = request(f"{base_url}/__spike", "POST", body, json_headers)
    check("3. POST without body hash", status == 403, f"{status} (want 403)")

    status, _, payload = request(
        f"{base_url}/__spike", "POST", body, {**json_headers, "x-amz-content-sha256": body_hash}
    )
    if status == 404:
        check("4. POST with body hash", False, "404 — /__spike gone (real app deployed?)", skipped=True)
    else:
        echoed = status == 200 and json.loads(payload or b"{}").get("echoed") == body.decode()
        check("4. POST with body hash", echoed, f"{status} {payload[:120]!r}")

    status, headers, _ = request(f"{base_url}/assets/__does-not-exist__")
    from_s3 = headers.get("Server", headers.get("server", "")) == "AmazonS3"
    check("5. /assets/* routes to S3", status in (403, 404) and from_s3, f"{status} server={headers.get('Server')}")

    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
