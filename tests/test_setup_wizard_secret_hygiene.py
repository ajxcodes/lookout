"""Secret-hygiene regression coverage for the Setup Wizard (#204).

The wizard must keep credentials in memory only: the sessionStorage draft never
holds a typed key or URL credential, the step-5 review is a redacted projection,
finalize sends a typed key but treats a blank one as "keep the stored value",
and a failure is announced inline instead of through a blocking dialog.

The DOM-level scenarios run through ``tests/js/setup_wizard_secret_hygiene_check.mjs``
on the real ES modules.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lookout.config.setup_wizard import WIZARD_SECRET_KEYS

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"
_HARNESS = Path(__file__).parent / "js" / "setup_wizard_secret_hygiene_check.mjs"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the setup-wizard secret-hygiene harness")
    proc = subprocess.run(
        [node, str(_HARNESS), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS: setup wizard secret hygiene" in proc.stdout, proc.stdout
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            result: dict[str, Any] = json.loads(line[len("DOM_RESULT=") :])
            return result
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


# TR-2
def test_wizard_draft_never_persists_credentials(tmp_path: Path) -> None:
    """AC3: the v2 draft holds no typed key, URL credential, or legacy secret."""
    result = _run_harness(tmp_path)

    assert result["draftVersion"] == 2
    assert result["draftContainsSentinel"] is False
    assert result["draftContainsUrlUserinfo"] is False
    assert result["legacyDraftPresent"] is False
    assert result["secretFieldsInDraft"] == []


# TR-3
def test_wizard_review_redacts_credentials(tmp_path: Path) -> None:
    """AC2: step 5 is a redacted summary, never a raw config document."""
    result = _run_harness(tmp_path)

    assert result["reviewTextHasSentinel"] is False
    assert result["reviewTextHasApiKeyLiteral"] is False
    assert result["reviewTextHasConfiguredMask"] is True
    assert result["reviewInnerHtmlEmpty"] is True
    assert result["reviewCameraUrlRedacted"] is True


# TR-4
def test_wizard_finalize_sends_typed_secret_and_keeps_blank(tmp_path: Path) -> None:
    """AC3/AC5: typed keys reach finalize, blanks post null, redacted URLs block."""
    result = _run_harness(tmp_path)

    assert result["typedSecretInPayload"] is True
    assert result["blankSecretIsNull"] is True
    assert result["otherSecretValuesInPayload"] == []
    assert result["redactedUrlBlocked"] is True
    assert result["redactedUrlRequests"] == 0
    assert "Redacted Cam" in result["redactedUrlErrorText"]


# TR-5
def test_wizard_finalize_error_is_inline_and_non_blocking(tmp_path: Path) -> None:
    """AC4: a failed finalize renders inline, re-enables the button, stays on step 5."""
    result = _run_harness(tmp_path)

    assert result["alertCalls"] == 0
    assert result["inlineErrorVisible"] is True
    assert "simulated finalize failure" in result["inlineErrorText"]
    assert result["finalizeDisabledAfter"] is False
    assert result["finalizeLabelAfter"] == "Finalize & Launch"
    assert result["stepAfterFailure"] == 5


# TR-6
def test_client_secret_mirror_matches_server() -> None:
    """The client redaction list cannot drift from the server's secret set."""
    text = (_JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    match = re.search(
        r"const WIZARD_SECRET_FIELD_NAMES = new Set\(\[(.*?)\]\);",
        text,
        re.DOTALL,
    )
    assert match is not None, "WIZARD_SECRET_FIELD_NAMES literal not found"

    client_names = sorted(re.findall(r'"([^"]+)"', match.group(1)))
    assert client_names == sorted(WIZARD_SECRET_KEYS)
