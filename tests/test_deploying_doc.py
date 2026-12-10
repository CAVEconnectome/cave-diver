"""Guards that keep ``docs/deploying.md`` from drifting away from the code.

The page is an operator checklist. A variable or config key it names that no
longer exists sends someone looking for a setting that does nothing, so these
checks fail the suite when the code moves and the page does not. They cannot
see the Helm chart or the Terraform module, which live in other repositories;
the page's own "Keeping this page current" section covers those by hand.
"""

import re
from pathlib import Path

from cave_data_viewer.api.services.datastack_config import DatastackConfig

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "deploying.md"


def _doc() -> str:
    return DOC.read_text()


def _code() -> str:
    sources = [ROOT / "Dockerfile", *sorted((ROOT / "cave_data_viewer").rglob("*.py"))]
    return "\n".join(p.read_text() for p in sources)


def test_every_named_environment_variable_exists():
    named = set(re.findall(r"\bCDV_[A-Z0-9_]+\b", _doc()))
    assert named, (
        "the page should name at least the variables it tells operators to set"
    )
    code = _code()
    # `configure_app` reads `CDV_<KEY>` for every key in the config defaults,
    # so a variable is real if either spelling appears in the code.
    missing = sorted(
        name
        for name in named
        if name not in code and f'"{name.removeprefix("CDV_")}"' not in code
    )
    assert not missing, (
        f"docs/deploying.md names variables the code does not read: {missing}"
    )


def test_relative_links_resolve():
    targets = re.findall(r"\]\(([^)#]+?\.md)(?:#[^)]*)?\)", _doc())
    local = [t for t in targets if not t.startswith(("http://", "https://"))]
    assert local, "the page should link to the reference docs it defers to"
    missing = sorted(t for t in local if not (DOC.parent / t).exists())
    assert not missing, f"docs/deploying.md links to files that do not exist: {missing}"


def test_datastack_keys_named_in_step_two_are_config_fields():
    section = _doc().split("## 2. Datastack configuration", 1)[1].split("\n## ", 1)[0]
    keys = re.findall(r"^- \*\*`([a-z_]+)`\*\*", section, flags=re.MULTILINE)
    assert keys, "step 2 should call out the keys that matter for a first deployment"
    unknown = sorted(k for k in keys if k not in DatastackConfig.model_fields)
    assert not unknown, (
        f"docs/deploying.md names datastack keys that do not exist: {unknown}"
    )


def test_sizing_default_matches_the_chart_default_the_page_quotes():
    # The page quotes the app-side default indirectly via the chart; what it
    # must not get wrong is the single-worker rule the image ships with.
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "CDV_WORKERS=1" in dockerfile
    assert "CDV_WORKERS=1" in _doc()
