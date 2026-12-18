"""
Guards for email templates and the images they load. No AWS; reads files in the repo.

Images are served from production (`https://liftthebull.io/email-assets/...`, from
`website/public/email-assets/`) for every environment, so a mistake here would otherwise only
show up in a live inbox. See `email-templates/README.md` for the rules this enforces:

  * a template references only `email-assets/<its own name>/...` — two emails can never
    overwrite each other's images
  * every referenced file exists in the repo, so the website deploy publishes it
  * every <img> has width, height and alt (alt may be empty)
  * the HTML stays under Gmail's ~102 KB clipping limit

To run:
    pytest services/email/tests/unit -v
"""

import re
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[4]
TEMPLATES = BACKEND / "email-templates"
PUBLIC = BACKEND / "website" / "public"
ASSET_URL = re.compile(r"https://liftthebull\.io/(email-assets/[^\"'\s)]+)")
IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _html(path: Path) -> str:
    """Template markup with comments removed — they may mention URLs that are not loaded."""
    return COMMENT.sub("", path.read_text(encoding="utf-8"))


TEMPLATE_FILES = sorted(TEMPLATES.glob("*.html"))


def test_templates_found():
    assert TEMPLATE_FILES, f"no templates under {TEMPLATES}"


# Variables that appear inside an image URL, and every value the service can fill them with.
# welcome-premium's member card is one image per year; `email_types.member_since_year` clamps to
# this range, so every URL it can produce must exist.
URL_VARIABLES = {"{{MEMBER_SINCE_YEAR}}": ["2026", "2027", "2028"]}


def _expand(rel: str) -> list[str]:
    for var, values in URL_VARIABLES.items():
        if var in rel:
            return [r for v in values for r in _expand(rel.replace(var, v))]
    return [rel]


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_assets_are_own_folder_and_exist(path):
    html = _html(path)
    own = f"email-assets/{path.stem}/"
    for raw in ASSET_URL.findall(html):
        assert raw.startswith(own), f"{path.name} uses {raw}, outside {own}"
        for rel in _expand(raw):
            assert "{{" not in rel, f"{path.name}: unknown variable in image URL {rel}"
            assert (PUBLIC / rel).is_file(), f"{path.name} references missing website/public/{rel}"


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_images_have_size_and_alt(path):
    for tag in IMG_TAG.findall(_html(path)):
        for attr in ("width=", "height=", "alt="):
            assert attr in tag, f"{path.name}: <img> missing {attr[:-1]}: {tag[:120]}"


@pytest.mark.parametrize("path", TEMPLATE_FILES, ids=lambda p: p.name)
def test_under_gmail_clip_size(path):
    assert path.stat().st_size < 100 * 1024, f"{path.name} is {path.stat().st_size} bytes"


def test_published_asset_folders_are_versioned():
    """`email-assets/<template>/<version>/` — files sitting loose in a template folder could not
    be superseded without editing what live emails point at."""
    root = PUBLIC / "email-assets"
    if not root.exists():
        return
    for template_dir in (p for p in root.iterdir() if p.is_dir()):
        for child in template_dir.iterdir():
            assert child.is_dir() and re.fullmatch(r"v\d+", child.name), \
                f"{child} should be inside a v<N>/ folder"
