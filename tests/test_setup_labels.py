import importlib.util

import yaml

from conftest import KIT, ROOT

spec = importlib.util.spec_from_file_location("setup_labels", ROOT / "scripts" / "setup_labels.py")
setup_labels = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup_labels)


def test_plan_creates_missing_updates_changed_and_skips_matching():
    wanted = yaml.safe_load((KIT / "templates" / "labels.yml").read_text())
    existing = [
        {"name": "CI:Flaky", "color": "FBCA04", "description": wanted[1]["description"]},  # same, other case
        {"name": "ci:code-bug", "color": "000000", "description": "old"},
        {"name": "bug", "color": "d73a4a", "description": "unrelated label is left alone"},
    ]
    steps = setup_labels.plan(wanted, existing)
    assert ("update", wanted[0] | {"color": "d73a4a"}) in steps
    assert all(body["name"] != "ci:flaky" for _, body in steps)
    assert sum(action == "create" for action, _ in steps) == len(wanted) - 2
