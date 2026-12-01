"""Offline tests for the operator Ring EVM contract probe (issue #126)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import yaml

from lookout.adapters import ring_evm
from lookout.adapters.ring_native import decode_ring_token, encode_ring_token
from lookout.config.schema import RingConfig

_REPO_ROOT = Path(__file__).parent.parent
_PROBE_PATH = _REPO_ROOT / "scripts" / "ring_evm_probe.py"
_STATUS_PATH = _REPO_ROOT / "docs" / "reverse-engineering" / "ring-evm-history-status.md"
_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "ring_evm"


@lru_cache
def _probe() -> ModuleType:
    """Load the operator script once, outside the package namespace."""
    spec = importlib.util.spec_from_file_location("ring_evm_probe_under_test", _PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _marker(text: str, label: str) -> str:
    match = re.search(rf"^\*\*{re.escape(label)}:\*\*\s*(.+?)\s*$", text, re.MULTILINE)
    assert match is not None, f"missing {label} marker"
    return match.group(1)


def _table_rows(text: str, heading: str) -> list[list[str]]:
    lines = text.splitlines()
    try:
        start = lines.index(f"## {heading}")
    except ValueError:
        pytest.fail(f"missing {heading} section")
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
        if all(set(cell) <= {"-", ":"} and cell for cell in cells):
            continue
        rows.append(cells)
    return rows


def test_probe_reuses_the_redact_url_invariant() -> None:
    """TR-1: the probe imports the single URL sanitiser, not a copy."""
    probe = _probe()
    assert probe.redact_url is ring_evm.redact_url
    assert (
        probe.redact_url("https://user:pass@media.example.invalid/clip.mp4?sig=SECRET#frag")
        == "https://media.example.invalid/clip.mp4"
    )


def test_probe_dry_run_lists_every_candidate_without_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """TR-12: every id is printed and no transport is constructed."""
    probe = _probe()

    class NoTransport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("--dry-run must not construct an httpx transport")

    monkeypatch.setattr(httpx, "AsyncClient", NoTransport)
    assert probe.main(["--dry-run"]) == 0
    output = capsys.readouterr().out
    for candidate in probe.CANDIDATES:
        assert candidate.id in output
    assert "control_doorbot_history" in output
    assert "control_ring_devices" in output


def test_probe_self_check_passes_with_synthetic_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """TR-13: the redaction self-check passes with synthetic credentials."""
    monkeypatch.setenv("RING_ACCESS_TOKEN", "synthetic-not-a-real-token")
    monkeypatch.setenv("RING_HARDWARE_ID", "synthetic-hardware-id")
    probe = _probe()
    assert probe.main(["--self-check"]) == 0
    output = capsys.readouterr().out
    assert "synthetic-not-a-real-token" not in output
    assert "synthetic-hardware-id" not in output


def test_probe_redacts_header_values_and_body_values() -> None:
    """TR-14: names survive, every value is dropped."""
    probe = _probe()
    candidate = next(
        candidate for candidate in probe.CANDIDATES if candidate.id == "history_legacy"
    )
    token = "synthetic-not-a-real-token"
    hardware_id = "synthetic-hardware-id"
    device_id = "100000001"
    request = probe.build_request(
        candidate,
        access_token=token,
        hardware_id=hardware_id,
        device_id=device_id,
        since=datetime(2026, 1, 1, tzinfo=UTC),
    )
    response = httpx.Response(
        200,
        json={
            "events": [
                {
                    "eventId": "SYNTHETIC-RESPONSE-VALUE",
                    "sourceId": device_id,
                    "media": [
                        {"url": ("https://media.example.invalid/clip.mp4?sig=SYNTHETIC-SIGNATURE")}
                    ],
                }
            ]
        },
    )
    row = probe.result_for(candidate, request=request, response=response)
    serialized = json.dumps(row, sort_keys=True)

    for name in ("authorization", "hardware_id", "sourceId", "startTime"):
        assert name in serialized
    for value in (
        token,
        hardware_id,
        device_id,
        "sig=",
        "SYNTHETIC-RESPONSE-VALUE",
        "SYNTHETIC-SIGNATURE",
        "media.example.invalid",
    ):
        assert value not in serialized


def test_probe_counts_mapping_envelope_events() -> None:
    """The measured ``events`` mapping counts one event per dict value."""
    probe = _probe()
    payload = {
        "events": {
            "SYNTHETIC-EVENT-A": {"id": "SYNTHETIC-EVENT-A"},
            "SYNTHETIC-EVENT-B": {"id": "SYNTHETIC-EVENT-B"},
            "SYNTHETIC-EVENT-C": {"id": "SYNTHETIC-EVENT-C"},
        },
        "continuation": None,
    }

    assert probe.event_count_for(payload) == 3


def test_probe_event_count_unknown_shape_is_none() -> None:
    """An unrecognised body shape yields no event count, not a guess."""
    probe = _probe()

    assert probe.event_count_for({"events": "not-a-list-or-mapping"}) is None
    assert probe.event_count_for({"rows": [{"id": "SYNTHETIC-EVENT-A"}]}) is None


def test_probe_refuses_output_directory_inside_repository(tmp_path: Path) -> None:
    """TR-15: the report may not be written inside the repository."""
    probe = _probe()
    with pytest.raises(ValueError):
        probe.resolve_output_dir(_REPO_ROOT / "probe-out")
    resolved = probe.resolve_output_dir(tmp_path / "probe-out")
    assert resolved == (tmp_path / "probe-out").resolve()


def test_probe_writes_owner_only_report_outside_repository(tmp_path: Path) -> None:
    """TR-16: report file 0600, parent directory 0700."""
    probe = _probe()
    directory = probe.resolve_output_dir(tmp_path / "state")
    path = probe.write_report(directory, [{"candidate": "control_ring_devices"}])

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert json.loads(path.read_text(encoding="utf-8").strip())["candidate"] == (
        "control_ring_devices"
    )


def test_status_document_matches_pinned_contract() -> None:
    """TR-17: the status markers and the pinned constants agree."""
    probe = _probe()
    text = _STATUS_PATH.read_text(encoding="utf-8")
    status = _marker(text, "Status")
    decision = _marker(text, "Decision")
    history_candidate = _marker(text, "Accepted history candidate")
    feed_candidate = _marker(text, "Accepted feed candidate")
    candidate_ids = {candidate.id for candidate in probe.CANDIDATES}

    if status == "PENDING":
        assert ring_evm.PINNED_HISTORY_PROBE_CANDIDATE is None
        assert ring_evm.PINNED_FEED_PROBE_CANDIDATE is None
        verdicts = {row[3] for row in _table_rows(text, "Measured status")[1:]}
        assert not verdicts & {"accepted", "accepted_empty"}
    elif status == "MEASURED":
        assert decision == "GO"
        assert history_candidate == "none"
        assert feed_candidate == "feed_repro"
        assert ring_evm.PINNED_HISTORY_PROBE_CANDIDATE is None
        assert ring_evm.PINNED_FEED_PROBE_CANDIDATE == "feed_repro"
        assert feed_candidate == ring_evm.PINNED_FEED_PROBE_CANDIDATE
        assert feed_candidate in candidate_ids
        _, marker, live = text.partition("## Live end-to-end verification")
        assert marker, "MEASURED status requires a live verification section"
        assert "_Pending operator measurement._" not in live
    elif status == "UNAVAILABLE":
        assert decision == "NO-GO"
        assert ring_evm.PINNED_HISTORY_PROBE_CANDIDATE is None
        assert ring_evm.PINNED_FEED_PROBE_CANDIDATE is None
        assert "evm_history" not in RingConfig.model_fields
        example = (_REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
        assert "evm_history" not in example
    else:
        pytest.fail(f"unexpected status marker: {status}")


def test_status_document_lists_every_probe_candidate() -> None:
    """TR-18: the candidate and measured tables mirror the script exactly."""
    probe = _probe()
    text = _STATUS_PATH.read_text(encoding="utf-8")

    matrix = _table_rows(text, "Candidate matrix")
    assert matrix, "candidate matrix is empty"
    assert matrix[0][:3] == ["ID", "Method", "Path"]
    documented = {(row[0], row[1], row[2]) for row in matrix[1:]}
    expected = {(candidate.id, candidate.method, candidate.path) for candidate in probe.CANDIDATES}
    assert documented == expected

    measured = _table_rows(text, "Measured status")
    assert measured, "measured status table is empty"
    assert measured[0][0] == "ID"
    assert sorted(row[0] for row in measured[1:]) == sorted(
        candidate.id for candidate in probe.CANDIDATES
    )


def test_ring_evm_artifacts_contain_no_credential_material() -> None:
    """TR-19: docs, fixtures and the probe carry no token or signed URL."""
    paths = [_STATUS_PATH, _PROBE_PATH, *sorted(_FIXTURES.glob("*"))]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert re.search(r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}", text) is None, path
        assert re.search(r"refresh_token\s*[=:]\s*['\"]?[A-Za-z0-9._~+/=-]{20,}", text) is None, (
            path
        )
        assert re.search(r"eyJ[A-Za-z0-9_-]{10,}", text) is None, path
        for match in re.finditer(r"sig=([^\s\"'&]+)", text):
            assert match.group(1).strip("`.,);") == "SYNTHETIC-NOT-A-REAL-SIGNATURE", path


def test_probe_config_mode_refuses_without_persist_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """TR-20: no hand-back path means exit 2, no request, file untouched."""
    probe = _probe()
    old_refresh = "synthetic-old-refresh-token"
    encoded = encode_ring_token({"rt": old_refresh, "hid": "synthetic-hardware-id"})
    config = tmp_path / "config.yaml"
    config.write_text(f"ring:\n  refresh_token: {encoded}\n", encoding="utf-8")
    os.chmod(config, 0o600)
    before = config.read_bytes()

    class NoTransport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("missing --persist-token must not reach the network")

    monkeypatch.setattr(httpx, "AsyncClient", NoTransport)
    assert probe.main(["--config", str(config)]) == 2
    captured = capsys.readouterr()
    assert old_refresh not in captured.out
    assert old_refresh not in captured.err
    assert encoded not in captured.out
    assert encoded not in captured.err
    assert config.read_bytes() == before


def test_probe_config_mode_hands_back_rotated_token_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """TR-21: only ring.refresh_token changes, 0600, no token in output."""
    probe = _probe()
    old_refresh = "synthetic-old-refresh-token"
    new_refresh = "synthetic-new-refresh-token"
    old_encoded = encode_ring_token({"rt": old_refresh, "hid": "synthetic-hardware-id"})
    config = tmp_path / "config.yaml"
    config.write_text(
        f"ring:\n  refresh_token: {old_encoded}\n  email: synthetic@example.invalid\n",
        encoding="utf-8",
    )
    os.chmod(config, 0o600)

    async def exchange(inner: dict[str, Any], *, oauth_url: str, timeout: float) -> Any:
        return probe.OAuthTokens(
            access_token="synthetic-new-access-token", refresh_token=new_refresh
        )

    async def fake_send(
        client: httpx.AsyncClient, request: httpx.Request, timeout: float
    ) -> httpx.Response:
        return httpx.Response(
            200, json={"events": []}, headers={"content-type": "application/json"}
        )

    monkeypatch.setattr(probe, "_exchange_refresh_token", exchange)
    monkeypatch.setattr(probe, "_send", fake_send)
    out_dir = tmp_path / "report"
    assert (
        probe.main(
            [
                "--config",
                str(config),
                "--persist-token",
                str(config),
                "--only",
                "control_ring_devices",
                "--device-id",
                "100000001",
                "--delay",
                "0",
                "--out",
                str(out_dir),
            ]
        )
        == 0
    )

    parsed = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert parsed["ring"]["email"] == "synthetic@example.invalid"
    assert parsed["ring"]["refresh_token"] != old_encoded
    assert decode_ring_token(parsed["ring"]["refresh_token"])["rt"] == new_refresh
    assert stat.S_IMODE(config.stat().st_mode) == 0o600

    reports = list(out_dir.glob("*.jsonl"))
    assert len(reports) == 1
    report_text = reports[0].read_text(encoding="utf-8")
    captured = capsys.readouterr()
    for secret in (old_refresh, new_refresh, old_encoded, "synthetic-new-access-token"):
        assert secret not in captured.out
        assert secret not in report_text


async def test_probe_send_applies_request_scoped_timeout_extension() -> None:
    """Regression: the real _send carries its timeout on the request extensions."""
    probe = _probe()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"events": []}, headers={"content-type": "application/json"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0) as client:
        request = httpx.Request("GET", "https://api.example.invalid/example")
        response = await probe._send(client, request, 5.0)

    assert response.status_code == 200
    assert response.json() == {"events": []}
    assert seen == [request]
    # 5.0 comes from the argument, not the 30.0 client default.
    assert request.extensions.get("timeout") == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }
