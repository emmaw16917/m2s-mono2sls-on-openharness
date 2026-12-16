"""Local HTTP target; the upstream source and inference math stay unmodified."""
import json
from pathlib import Path

from fastapi import Form, HTTPException
from clip_runtime import official_app, validate_tasks

PINS = json.loads(Path("/opt/clip/pins.json").read_text())
# A new container owns a fresh cache. Prepared graphs are generated on its CPU.
app = official_app()

from immich_ml.main import get_entries  # noqa: E402


def clip_entries(entries: str = Form()):
    # Preserve upstream parameter validation before restricting the target.
    found = get_entries(entries)
    try:
        validate_tasks(entries, PINS["model"])
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return found


app.dependency_overrides[get_entries] = clip_entries

