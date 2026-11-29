"""docs/real-stack.md says what the own-app path does and does not use, and says it truthfully."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "docs" / "real-stack.md").read_text(encoding="utf-8")


def test_the_status_paragraph_does_not_say_the_own_app_path_uses_none_of_the_adapter_files():
    assert "That path does not use the files below" not in PAGE


def test_the_status_sentence_says_what_is_built_and_what_was_tried():
    flat = " ".join(PAGE.split())
    assert "built for Docker Compose and systemd services, with one setup file and no code change" in flat
    assert "tried on one Compose app and one systemd app, each set up by a tester (an AI agent)" in flat
    assert "Not built" not in PAGE


def test_the_drivers_do_import_from_the_adapter_files_so_no_file_is_unused_outright():
    """Why the old sentence was false: the drivers share `clockbot/opsapi/jobs.py` with the shop's adapter."""
    for driver in ("docker", "systemd"):
        text = (ROOT / "clockbot" / "drivers" / f"{driver}.py").read_text(encoding="utf-8")
        assert re.search(r"from clockbot\.opsapi\.jobs import", text), driver
