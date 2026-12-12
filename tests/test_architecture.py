"""Architectural fitness tests enforcing Hexagonal Architecture boundary rules."""

import ast
from pathlib import Path

from lookout.adapters import (
    FFmpegTranscoderAdapter,
    Go2RtcAdapter,
    RingAdapter,
)
from lookout.adapters.memory import (
    InMemoryEventRepository,
    MockAudioClassifierAdapter,
    MockFaceRecognitionAdapter,
    MockNotificationAdapter,
    MockTranscoderAdapter,
    MockVideoRecorderAdapter,
    MockVisionInferenceAdapter,
)
from lookout.adapters.sqlite import SqliteEventRepository
from lookout.domain.service import EventProcessingService
from lookout.ports.egress import (
    AudioClassifierPort,
    EventRepositoryPort,
    FaceRecognitionPort,
    MediaTranscoderPort,
    NotificationPort,
    VideoRecorderPort,
    VisionInferencePort,
)
from lookout.ports.ingress import EventIngressPort

LOOKOUT_ROOT = Path(__file__).parent.parent / "src" / "lookout"

# Layers a core package must never reach into. ``adapters`` covers the web
# composition adapter; ``api``/``cli``/``__main__`` are the composition roots.
OUTER_LAYERS = ("adapters", "providers", "config", "api", "cli", "__main__")


def _is_import_module_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "import_module"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and isinstance(func.value, ast.Name)
        and func.value.id == "importlib"
    )


def _extract_imported_modules(file_path: Path) -> list[str]:
    """Parse python AST and extract imported modules, including dynamic ones.

    Both ``import x``/``from x import y`` statements and string constants passed
    to ``importlib.import_module("x")``/``import_module("x")`` are returned, so a
    late-bound adapter import cannot slip past the boundary tests.
    """
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
        elif (
            isinstance(node, ast.Call)
            and _is_import_module_call(node)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            imports.append(node.args[0].value)
    return imports


def _violations_against(roots: tuple[str, ...], forbidden_layers: tuple[str, ...]) -> list[str]:
    """Return imports under ``roots`` that reach into ``forbidden_layers``."""
    violations: list[str] = []
    for root in roots:
        for py_file in (LOOKOUT_ROOT / root).rglob("*.py"):
            for mod in _extract_imported_modules(py_file):
                if any(
                    mod == f"lookout.{layer}" or mod.startswith(f"lookout.{layer}.")
                    for layer in forbidden_layers
                ):
                    violations.append(f"{py_file.relative_to(LOOKOUT_ROOT)} -> {mod}")
    return violations


def test_domain_has_no_adapter_or_external_imports() -> None:
    """TR-11: Verify lookout.domain has zero imports from adapters, config, or external I/O."""
    domain_dir = LOOKOUT_ROOT / "domain"
    forbidden_prefixes = (
        "lookout.adapters",
        "lookout.config",
        "requests",
        "httpx",
        "aiohttp",
        "urllib.request",
        "sqlite3",
        "socket",
        "subprocess",
    )

    forbidden_imports: list[str] = []
    for py_file in domain_dir.glob("*.py"):
        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes):
                forbidden_imports.append(f"{py_file.name} -> {mod}")

    assert forbidden_imports == []


def test_ports_are_runtime_checkable() -> None:
    """TR-12: Verify all defined ports are runtime_checkable protocols."""
    adapter = InMemoryEventRepository()
    PortProtocol = EventRepositoryPort
    assert isinstance(adapter, PortProtocol)

    # Verify all mock adapters implement their respective egress and ingress ports
    assert isinstance(MockAudioClassifierAdapter(), AudioClassifierPort)
    assert isinstance(MockFaceRecognitionAdapter(), FaceRecognitionPort)
    assert isinstance(MockNotificationAdapter(), NotificationPort)
    assert isinstance(MockVideoRecorderAdapter(), VideoRecorderPort)
    assert isinstance(MockVisionInferenceAdapter(), VisionInferencePort)
    assert isinstance(
        EventProcessingService(repository=InMemoryEventRepository()),
        EventIngressPort,
    )


def test_ports_have_no_adapter_imports() -> None:
    """TR-13: Verify lookout.ports has zero dependencies on adapters."""
    ports_dir = LOOKOUT_ROOT / "ports"
    forbidden_imports: list[str] = []

    for py_file in ports_dir.glob("*.py"):
        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            if mod == "lookout.adapters" or mod.startswith("lookout.adapters."):
                forbidden_imports.append(f"{py_file.name} -> {mod}")

    assert forbidden_imports == []


def test_adapters_do_not_cross_import_siblings() -> None:
    """TR-14: Verify adapter implementations do not cross-import sibling adapters."""
    adapters_memory_dir = LOOKOUT_ROOT / "adapters" / "memory"
    adapter_module_names = {
        py_file.stem for py_file in adapters_memory_dir.glob("*.py") if py_file.stem != "__init__"
    }

    forbidden_cross_imports: list[str] = []
    for py_file in adapters_memory_dir.glob("*.py"):
        if py_file.stem == "__init__":
            continue
        current_module = py_file.stem
        sibling_modules = adapter_module_names - {current_module}

        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            for sibling in sibling_modules:
                if (
                    mod == f"lookout.adapters.memory.{sibling}"
                    or mod.endswith(f".{sibling}")
                    or mod == sibling
                ):
                    forbidden_cross_imports.append(f"{py_file.name} -> {mod}")

    assert forbidden_cross_imports == []


def test_sqlite_adapter_implements_event_repository_port() -> None:
    """TR-28: Verify SqliteEventRepository implements EventRepositoryPort protocol."""
    assert isinstance(SqliteEventRepository(":memory:"), EventRepositoryPort)


def test_media_transcoder_port_is_runtime_checkable() -> None:
    """TR-21: Verify MediaTranscoderPort is runtime checkable protocol."""
    assert isinstance(MockTranscoderAdapter(), MediaTranscoderPort)
    assert isinstance(FFmpegTranscoderAdapter(), MediaTranscoderPort)
    assert isinstance(Go2RtcAdapter(), VideoRecorderPort)
    assert isinstance(RingAdapter(), VideoRecorderPort)


def test_ai_ports_are_runtime_checkable() -> None:
    """TR-1: Verify AI ports (vision, audio, face) are runtime_checkable protocols."""
    assert isinstance(MockVisionInferenceAdapter(), VisionInferencePort)
    assert isinstance(MockAudioClassifierAdapter(), AudioClassifierPort)
    assert isinstance(MockFaceRecognitionAdapter(), FaceRecognitionPort)


def test_ai_adapters_do_not_cross_import_siblings() -> None:
    """TR-2: Verify AI adapters do not cross-import sibling adapters."""
    ai_modules = {"ai_cascade", "audio_classifier", "face_recognition", "immich"}
    adapters_dir = LOOKOUT_ROOT / "adapters"
    all_adapter_modules = {
        py_file.stem for py_file in adapters_dir.glob("*.py") if py_file.stem != "__init__"
    }

    forbidden_imports: list[str] = []
    for module_name in ai_modules:
        py_file = adapters_dir / f"{module_name}.py"
        if not py_file.exists():
            continue
        sibling_modules = all_adapter_modules - {module_name}

        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            for sibling in sibling_modules:
                if (
                    mod == f"lookout.adapters.{sibling}"
                    or mod.endswith(f".{sibling}")
                    or mod == sibling
                ):
                    forbidden_imports.append(f"{py_file.name} -> {mod}")

    # Issue #179: ai_cascade composes light_ml for the cascade's local ONNX
    # tier. That composition edge is frozen in TRACKED_SIBLING_ADAPTER_IMPORTS
    # (and the architecture guide), so defer to that register here instead of
    # keeping a second, drifting allow-list.
    tracked_edges = {
        f"{importer}.py -> lookout.adapters.{imported}"
        for imported, importers in TRACKED_SIBLING_ADAPTER_IMPORTS.items()
        for importer in importers
    }
    assert [entry for entry in forbidden_imports if entry not in tracked_edges] == []


def test_phase3_adapters_implement_egress_ports() -> None:
    """TR-33: Verify Phase 3 concrete adapters implement egress ports."""
    from lookout.adapters import (
        CascadeVisionAdapter,
        FaceRecognitionAdapter,
        YamnetAudioClassifierAdapter,
    )

    assert isinstance(CascadeVisionAdapter(), VisionInferencePort)
    assert isinstance(FaceRecognitionAdapter(), FaceRecognitionPort)
    assert isinstance(YamnetAudioClassifierAdapter(), AudioClassifierPort)


def test_domain_has_no_web_framework_imports() -> None:
    """TR-16: Verify lookout.domain has zero imports from web frameworks."""
    domain_dir = LOOKOUT_ROOT / "domain"
    forbidden_prefixes = (
        "fastapi",
        "starlette",
        "uvicorn",
        "jinja2",
        "multipart",
        "lookout.adapters.web",
    )

    forbidden_imports: list[str] = []
    for py_file in domain_dir.glob("*.py"):
        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes):
                forbidden_imports.append(f"{py_file.name} -> {mod}")

    assert forbidden_imports == []


def test_web_adapter_boundary_isolation() -> None:
    """TR-17: Verify lookout.adapters.web adheres to hexagonal boundaries."""
    web_dir = LOOKOUT_ROOT / "adapters" / "web"
    violations: list[str] = []
    for py_file in web_dir.rglob("*.py"):
        imported_modules = _extract_imported_modules(py_file)
        for mod in imported_modules:
            if mod.startswith("lookout.adapters.sqlite.schema"):
                violations.append(f"{py_file.name} -> {mod}")

    assert violations == []


def test_providers_have_no_web_framework_cross_coupling() -> None:
    """TR-16: Verify provider drivers maintain modular boundaries and avoid
    sibling cross-coupling.
    """
    providers_dir = LOOKOUT_ROOT / "providers"
    provider_violations: list[str] = []

    packages = ["wyze", "ring", "templates"]
    for pkg in packages:
        pkg_dir = providers_dir / pkg
        if not pkg_dir.is_dir():
            continue
        other_pkgs = [p for p in packages if p != pkg]
        for py_file in pkg_dir.rglob("*.py"):
            imported_modules = _extract_imported_modules(py_file)
            for mod in imported_modules:
                for other in other_pkgs:
                    if mod == f"lookout.providers.{other}" or mod.startswith(
                        f"lookout.providers.{other}."
                    ):
                        provider_violations.append(f"{py_file.name} -> {mod}")

    # Domain must not import providers
    domain_dir = LOOKOUT_ROOT / "domain"
    for py_file in domain_dir.glob("*.py"):
        imported = _extract_imported_modules(py_file)
        for mod in imported:
            if mod == "lookout.providers" or mod.startswith("lookout.providers."):
                provider_violations.append(f"{py_file.name} -> {mod}")

    # Ports must not import providers
    ports_dir = LOOKOUT_ROOT / "ports"
    for py_file in ports_dir.glob("*.py"):
        imported = _extract_imported_modules(py_file)
        for mod in imported:
            if mod == "lookout.providers" or mod.startswith("lookout.providers."):
                provider_violations.append(f"{py_file.name} -> {mod}")

    assert provider_violations == []


def test_ports_and_domain_do_not_import_hl_adapters() -> None:
    """TR-30: no domain/ports module may import the new HL adapter modules."""
    forbidden = {
        "lookout.adapters.wyze_hl",
        "lookout.adapters.wyze_motion_tag_router",
        "lookout.adapters.wyze_device_identity",
    }
    violations: list[str] = []
    for package in ("domain", "ports"):
        for py_file in (LOOKOUT_ROOT / package).glob("*.py"):
            for mod in _extract_imported_modules(py_file):
                if mod in forbidden:
                    violations.append(f"{package}/{py_file.name} -> {mod}")

    assert violations == []


def test_npu_adapters_and_hwaccel_maintain_hexagonal_boundaries() -> None:
    """Verify npu, ffmpeg, and benchmark reside in adapters and do not leak into domain/ports."""
    domain_dir = LOOKOUT_ROOT / "domain"
    for py_file in domain_dir.glob("*.py"):
        imported = _extract_imported_modules(py_file)
        for mod in imported:
            assert "lookout.adapters.npu" not in mod
            assert "lookout.adapters.ffmpeg" not in mod
            assert "lookout.adapters.benchmark" not in mod

    ports_dir = LOOKOUT_ROOT / "ports"
    for py_file in ports_dir.glob("*.py"):
        imported = _extract_imported_modules(py_file)
        for mod in imported:
            assert "lookout.adapters.npu" not in mod
            assert "lookout.adapters.ffmpeg" not in mod
            assert "lookout.adapters.benchmark" not in mod


# ----------------------------------------------------------------------
# Hexagonal boundary audit (issue #157): layer rules and frozen ratchets
# ----------------------------------------------------------------------

# Frozen by issue #157. Each key is an imported top-level adapter module and
# each value is the set of top-level adapters importing it (24 keys / 46
# edges). These are intra-vendor composition, shared utility leaves and thin
# alias modules; see docs/ARCHITECTURE.md §6 "Tracked exceptions".
TRACKED_SIBLING_ADAPTER_IMPORTS: dict[str, frozenset[str]] = {
    "ffmpeg": frozenset({"benchmark"}),
    "light_ml": frozenset({"benchmark", "ai_cascade"}),
    "subprocess_utils": frozenset({"continuous_recorder", "ffmpeg", "native_stream_manager"}),
    "native_event_poller": frozenset({"continuous_recorder", "ring_native", "wyze_native"}),
    "memory": frozenset({"fastapi_ingress"}),
    "fastapi_ingress": frozenset({"fastapi", "ingress_fastapi"}),
    "tempfile": frozenset({"ffmpeg", "go2rtc", "ring"}),
    "home_assistant": frozenset({"home_assistant_egress"}),
    "ntfy": frozenset({"ntfy_dispatcher"}),
    "native_stream_manager": frozenset(
        {
            "continuous_recorder",
            "native_event_poller",
            "ring_native",
            "runtime_health",
            "wyze_native",
        }
    ),
    "ring_native": frozenset({"ring_auth"}),
    "ring_api_compat": frozenset({"ring_native"}),
    "ring_evm": frozenset({"ring_native"}),
    "ring_rendering_control": frozenset({"ring_native"}),
    "ring_snapshot": frozenset({"ring_native"}),
    "ring_auth": frozenset({"ring_webrtc"}),
    "sidecar_registry": frozenset({"sidecar_discovery", "sidecar_sync"}),
    "sqlite": frozenset({"storage_service"}),
    "wyze_device_identity": frozenset(
        {
            "wyze_agora_ptz",
            "wyze_hl",
            "wyze_iot_cloud",
            "wyze_pan_scan",
            "wyze_push_settings",
            "wyze_sd_coverage",
        }
    ),
    "wyze_iot_cloud": frozenset(
        {"wyze_agora_ptz", "wyze_native", "wyze_pan_scan", "wyze_push_settings"}
    ),
    "wyze_identity": frozenset({"wyze_iot_cloud"}),
    "wyze_signing": frozenset({"wyze_iot_cloud", "wyze_native"}),
    "wyze_native": frozenset({"wyze_iot_cloud"}),
    "wyze_agora_ptz": frozenset({"wyze_native"}),
}

# Frozen by issue #157: the provider -> adapter edges that form the tracked
# providers <-> adapters cycle (source path relative to src/lookout, import).
TRACKED_PROVIDER_ADAPTER_IMPORTS: tuple[tuple[str, str], ...] = (
    ("providers/auth_service.py", "lookout.adapters.ring_auth"),
    ("providers/auth_service.py", "lookout.adapters.ring_native"),
    ("providers/credential_probe.py", "lookout.adapters.ring_native"),
    ("providers/ring/authenticator.py", "lookout.adapters.ring_auth"),
    ("providers/ring/authenticator.py", "lookout.adapters.ring_native"),
    ("providers/ring/device_settings.py", "lookout.adapters.ring_auth"),
    ("providers/ring/device_settings.py", "lookout.adapters.ring_device_settings"),
    ("providers/ring/device_settings.py", "lookout.adapters.ring_native"),
)


def _sibling_adapter_edges() -> set[tuple[str, str]]:
    """Return (importer, imported) pairs between top-level adapter modules."""
    adapters_dir = LOOKOUT_ROOT / "adapters"
    targets = {
        entry.stem
        for entry in adapters_dir.iterdir()
        if entry.name != "__init__.py" and (entry.is_dir() or entry.suffix == ".py")
    }
    edges: set[tuple[str, str]] = set()
    for py_file in adapters_dir.glob("*.py"):
        if py_file.stem == "__init__":
            continue
        for mod in _extract_imported_modules(py_file):
            if not mod.startswith("lookout.adapters."):
                continue
            target = mod.split(".")[2]
            if target == py_file.stem or target not in targets:
                continue
            edges.add((py_file.stem, target))
    return edges


def _tracked_sibling_edges() -> set[tuple[str, str]]:
    return {
        (importer, imported)
        for imported, importers in TRACKED_SIBLING_ADAPTER_IMPORTS.items()
        for importer in importers
    }


def _provider_adapter_edges() -> tuple[tuple[str, str], ...]:
    edges: set[tuple[str, str]] = set()
    for py_file in (LOOKOUT_ROOT / "providers").rglob("*.py"):
        for mod in _extract_imported_modules(py_file):
            if mod == "lookout.adapters" or mod.startswith("lookout.adapters."):
                edges.add((str(py_file.relative_to(LOOKOUT_ROOT)), mod))
    return tuple(sorted(edges))


def test_domain_imports_stay_within_core() -> None:
    """TR-201: domain imports only domain/ports and the stdlib (static or dynamic)."""
    assert _violations_against(("domain",), OUTER_LAYERS) == []


def test_ports_imports_stay_within_core() -> None:
    """TR-202: ports import only ports/domain typing and the stdlib."""
    assert _violations_against(("ports",), OUTER_LAYERS) == []


def test_config_does_not_import_outer_layers() -> None:
    """TR-203: config may import domain but never adapters or providers."""
    violations = _violations_against(("config",), ("adapters", "providers"))
    assert violations == []


def test_memory_and_sqlite_adapters_are_isolated() -> None:
    """TR-204: memory and sqlite are leaf adapters with no sibling adapter imports."""
    violations: list[str] = []
    for package in ("memory", "sqlite"):
        for py_file in (LOOKOUT_ROOT / "adapters" / package).rglob("*.py"):
            for mod in _extract_imported_modules(py_file):
                if mod != "lookout.adapters" and not mod.startswith("lookout.adapters."):
                    continue
                parts = mod.split(".")
                if len(parts) < 3 or parts[2] != package:
                    violations.append(f"{py_file.relative_to(LOOKOUT_ROOT)} -> {mod}")
    assert violations == []


def test_top_level_adapter_cross_imports_are_tracked() -> None:
    """TR-205: the frozen register matches the real top-level adapter cross-imports."""
    actual = _sibling_adapter_edges()
    assert actual == _tracked_sibling_edges()


def test_native_event_poller_importers_are_tracked() -> None:
    """TR-208: native_event_poller's importers are exactly the three native adapters."""
    importers = {
        importer
        for importer, imported in _sibling_adapter_edges()
        if imported == "native_event_poller"
    }
    assert importers == {"continuous_recorder", "ring_native", "wyze_native"}
    assert TRACKED_SIBLING_ADAPTER_IMPORTS["native_event_poller"] == importers


def test_architecture_guide_register_counts_match() -> None:
    """TR-209: the architecture guide quotes the live register's edge count."""
    guide = (Path(__file__).parent.parent / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    edge_count = len(_tracked_sibling_edges())
    assert f"| V6 | {edge_count} top-level adapter sibling imports |" in guide
    assert f"the {edge_count} edges are intra-vendor composition" in guide


def test_audio_pipeline_sibling_edges_are_not_registered() -> None:
    """TR-278-8: the audio pipeline composes from the root, not between siblings."""
    edges = _sibling_adapter_edges()
    assert len(_tracked_sibling_edges()) == 46
    assert ("media_audio", "ffmpeg") not in edges
    assert ("media_audio", "clip_audio") not in edges
    assert ("continuous_recorder", "clip_audio") not in edges
    assert ("clip_audio", "recordings_index") not in edges
    assert "clip_audio" not in TRACKED_SIBLING_ADAPTER_IMPORTS
    assert "recordings_index" not in TRACKED_SIBLING_ADAPTER_IMPORTS


def test_provider_adapter_imports_are_tracked() -> None:
    """TR-206: the providers <-> adapters cycle is frozen to the documented edges."""
    actual = _provider_adapter_edges()
    assert actual == TRACKED_PROVIDER_ADAPTER_IMPORTS


def test_architecture_guide_documents_enforced_boundaries() -> None:
    """TR-207: the delivered architecture note documents the audit and its exceptions."""
    guide = (Path(__file__).parent.parent / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "## 6. Boundary Audit" in guide
    assert "### Tracked exceptions" in guide
