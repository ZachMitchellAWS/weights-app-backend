#!/usr/bin/env python3
"""
Vendor the AWS Lambda Web Adapter into services/web/adapter/ — or verify the vendored copy.

WHY VENDORED. The web Lambda runs a Next.js server through the Lambda Web Adapter. AWS
publishes it as a public layer ARN in its own account, but depending on that ARN means every
deploy depends on a third party's layer still existing and still resolving to what it did last
time. Running functions do not depend on it (Lambda copies layer contents into the function at
create/update time), so this is about reproducible, reviewable deploys rather than uptime.
We publish the vendored files as our own LayerVersion instead (see web_stack.py).

WHAT GETS WRITTEN (all committed to git):
    services/web/adapter/layer/bootstrap                 exec wrapper (AWS_LAMBDA_EXEC_WRAPPER=/opt/bootstrap)
    services/web/adapter/layer/extensions/lambda-adapter the adapter binary, run as a Lambda extension
    services/web/adapter/VERSION                         pinned adapter version
    services/web/adapter/SHA256SUMS                      checksums of the two layer files
    services/web/adapter/SOURCE                          image manifest digest + bootstrap URL (provenance)

WHERE IT COMES FROM. The GitHub releases ship no binaries; the official pre-built binaries are
in the public ECR image `public.ecr.aws/awsguru/aws-lambda-adapter`, which the project's own
README points at. This pulls the image over the plain OCI registry HTTP API (no docker needed),
checks every blob against its content digest, and extracts `/lambda-adapter`. The `bootstrap`
script is taken from the GitHub source tree at the matching tag.

Usage (from WeightApp-backend/):
    python scripts/update_lambda_adapter.py --verify             # check vendored files vs SHA256SUMS
    python scripts/update_lambda_adapter.py --version 1.1.0      # (re)vendor a version, arm64
"""

import argparse
import gzip
import hashlib
import io
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
ADAPTER_DIR = BACKEND_ROOT / "services" / "web" / "adapter"
LAYER_DIR = ADAPTER_DIR / "layer"
BOOTSTRAP = LAYER_DIR / "bootstrap"
BINARY = LAYER_DIR / "extensions" / "lambda-adapter"

REGISTRY = "https://public.ecr.aws"
REPOSITORY = "awsguru/aws-lambda-adapter"
BOOTSTRAP_URL = "https://raw.githubusercontent.com/aws/aws-lambda-web-adapter/v{version}/layer/bootstrap"

# Image tags carry the architecture suffix; the Lambda is arm64 (see web_stack.py).
ARCH_TAG_SUFFIX = {"arm64": "aarch64", "x86_64": "x86_64"}

MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def http_get(url: str, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "lambda-adapter-vendor", **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def registry_token() -> str:
    raw = http_get(f"{REGISTRY}/token/?scope=repository:{REPOSITORY}:pull")
    return json.loads(raw)["token"]


def fetch_manifest(token: str, ref: str) -> tuple[dict, str]:
    req = urllib.request.Request(
        f"{REGISTRY}/v2/{REPOSITORY}/manifests/{ref}",
        headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
        digest = resp.headers.get("Docker-Content-Digest") or f"sha256:{sha256(body)}"
    if digest.startswith("sha256:") and sha256(body) != digest.split(":", 1)[1]:
        sys.exit(f"Manifest digest mismatch for {ref}")
    return json.loads(body), digest


def fetch_blob(token: str, digest: str) -> bytes:
    data = http_get(f"{REGISTRY}/v2/{REPOSITORY}/blobs/{digest}", {"Authorization": f"Bearer {token}"})
    algo, expected = digest.split(":", 1)
    if algo != "sha256" or sha256(data) != expected:
        sys.exit(f"Blob digest mismatch: {digest}")
    return data


def resolve_arch_manifest(token: str, version: str, arch: str) -> tuple[dict, str]:
    manifest, digest = fetch_manifest(token, f"{version}-{ARCH_TAG_SUFFIX[arch]}")
    if "manifests" in manifest:  # an index after all — pick the platform explicitly
        oci_arch = "arm64" if arch == "arm64" else "amd64"
        match = next(
            (m for m in manifest["manifests"] if m.get("platform", {}).get("architecture") == oci_arch), None
        )
        if match is None:
            sys.exit(f"No {oci_arch} manifest in index for {version}")
        manifest, digest = fetch_manifest(token, match["digest"])
    config = json.loads(fetch_blob(token, manifest["config"]["digest"]))
    actual = config.get("architecture")
    expected = "arm64" if arch == "arm64" else "amd64"
    if actual != expected:
        sys.exit(f"Image architecture is {actual!r}, expected {expected!r}")
    return manifest, digest


def extract_binary(token: str, manifest: dict) -> bytes:
    # Later layers override earlier ones, so walk them in reverse and take the first hit.
    for layer in reversed(manifest["layers"]):
        blob = fetch_blob(token, layer["digest"])
        raw = gzip.decompress(blob) if blob[:2] == b"\x1f\x8b" else blob
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name.lstrip("./") == "lambda-adapter":
                    return tar.extractfile(member).read()
    sys.exit("lambda-adapter not found in any image layer")


def sums_text() -> str:
    return "".join(
        f"{sha256(p.read_bytes())}  {p.relative_to(ADAPTER_DIR)}\n" for p in (BOOTSTRAP, BINARY)
    )


def verify() -> int:
    sums_file = ADAPTER_DIR / "SHA256SUMS"
    if not (sums_file.exists() and BOOTSTRAP.exists() and BINARY.exists()):
        print("Vendored adapter is missing. Run: make update-lambda-adapter VERSION=<x.y.z>")
        return 1
    if sums_file.read_text() != sums_text():
        print("MISMATCH: vendored adapter files do not match SHA256SUMS")
        return 1
    print(f"OK: lambda-adapter {(ADAPTER_DIR / 'VERSION').read_text().strip()} matches SHA256SUMS")
    return 0


def vendor(version: str, arch: str) -> int:
    print(f"Vendoring Lambda Web Adapter {version} ({arch})...")
    token = registry_token()
    manifest, manifest_digest = resolve_arch_manifest(token, version, arch)
    binary = extract_binary(token, manifest)
    if not binary.startswith(b"\x7fELF"):
        sys.exit("Extracted lambda-adapter is not an ELF binary")
    bootstrap_url = BOOTSTRAP_URL.format(version=version)
    bootstrap = http_get(bootstrap_url)
    if not bootstrap.startswith(b"#!"):
        sys.exit(f"Unexpected bootstrap content from {bootstrap_url}")

    BINARY.parent.mkdir(parents=True, exist_ok=True)
    BINARY.write_bytes(binary)
    BOOTSTRAP.write_bytes(bootstrap)
    BINARY.chmod(0o755)
    BOOTSTRAP.chmod(0o755)
    (ADAPTER_DIR / "VERSION").write_text(f"{version}\n")
    (ADAPTER_DIR / "SHA256SUMS").write_text(sums_text())
    (ADAPTER_DIR / "SOURCE").write_text(
        f"architecture: {arch}\n"
        f"image: {REGISTRY.removeprefix('https://')}/{REPOSITORY}:{version}-{ARCH_TAG_SUFFIX[arch]}\n"
        f"image_manifest_digest: {manifest_digest}\n"
        f"bootstrap: {bootstrap_url}\n"
    )
    print(f"Wrote {BINARY.relative_to(BACKEND_ROOT)} ({len(binary):,} bytes) and {BOOTSTRAP.relative_to(BACKEND_ROOT)}")
    print("Review the diff (VERSION, SHA256SUMS, SOURCE) and commit all of services/web/adapter/.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", help="adapter version to vendor, e.g. 1.1.0")
    parser.add_argument("--arch", default="arm64", choices=sorted(ARCH_TAG_SUFFIX))
    parser.add_argument("--verify", action="store_true", help="only check vendored files against SHA256SUMS")
    args = parser.parse_args()
    if args.verify:
        return verify()
    if not args.version:
        parser.error("--version is required unless --verify is given")
    return vendor(args.version, args.arch)


if __name__ == "__main__":
    sys.exit(main())
