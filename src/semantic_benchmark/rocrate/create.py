"""Create a main RO-Crate from per-configuration benchmark provenance crates."""

from __future__ import annotations

import argparse
import json
import logging
import re
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, TypedDict

from rocrate.model.computationalworkflow import ComputationalWorkflow
from rocrate.model.softwareapplication import SoftwareApplication
from rocrate.rocrate import ROCrate
from semantic_benchmark import semantics
from semantic_benchmark.semantics.models import MainProfile, ProfilePerson
from semantic_benchmark.profiles import load_main_profile
from semantic_benchmark.rocrate.validation import validate_rocrate

LOG_FORMAT = "%(levelname)s:%(name)s:%(message)s"
LOGGER = logging.getLogger(__name__)

ROCRATE_CONFORMS_TO = [
    {"@id": "https://w3id.org/ro/crate/1.1"},
]
ROOT_DATASET_CONFORMS_TO = [
    {"@id": "https://w3id.org/ro/wfrun/process/0.6"},
    {"@id": "https://w3id.org/ro/wfrun/workflow/0.6"},
    {"@id": "https://w3id.org/ro/wfrun/provenance/0.6"},
    {"@id": "https://w3id.org/workflowhub/workflow-ro-crate/1.1"},
]
GITHUB_ACTIONS_ID = "#github-actions"
MAIN_VALIDATION_PROFILE = "provenance-run-crate-0.5"
PROFILE_CREATIVE_WORKS = (
    {
        "@id": "https://w3id.org/ro/wfrun/process/0.6",
        "@type": "CreativeWork",
        "name": "Process Run Crate",
        "version": "0.6",
    },
    {
        "@id": "https://w3id.org/ro/wfrun/workflow/0.6",
        "@type": "CreativeWork",
        "name": "Workflow Run Crate",
        "version": "0.6",
    },
    {
        "@id": "https://w3id.org/ro/wfrun/provenance/0.6",
        "@type": "CreativeWork",
        "name": "Provenance Run Crate",
        "version": "0.6"
    },
    {
        "@id": "https://w3id.org/workflowhub/workflow-ro-crate/1.1",
        "@type": "CreativeWork",
        "name": "Workflow RO-Crate",
        "version": "1.1",
    },
)


class ConfigurationEntry(TypedDict):
    """Metadata needed to connect a benchmark configuration to a run action."""

    index: int
    config: semantics.ParameterSet
    config_id: str
    processing_step_id: str


class RunResultEntry(TypedDict):
    """Metric result node ids collected for one simulation result folder."""

    run_name: str
    result_ids: list[dict[str, str]]


def _new_jsonld_id() -> str:
    """Create a local JSON-LD fragment identifier.

    Returns:
        A string id in the form ``#<uuid>`` for generated crate nodes.
    """
    return f"#{uuid.uuid4()}"


def add_tool_parameter(
    benchmark_object: semantics.SemanticBenchmark,
    name: str,
    additional_type: str,
    default_value: str,
    description: str | None = None,
) -> None:
    """Register a tool input before creating the aggregate RO-Crate.

    Each call adds one FormalParameter to the software application's ``input``.
    ``additional_type`` may be a type name or URL; it is stored as a string.
    """
    for field_name, value in (
        ("name", name),
        ("additional_type", additional_type),
        ("default_value", default_value),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be a string")
    parameter = {
        "name": name,
        "additionalType": additional_type,
        "defaultValue": default_value,
    }
    if description is not None:
        parameter["description"] = description
    benchmark_object.tool_parameters.append(parameter)


def _add_tool_parameters(
    crate: ROCrate, software_id: str, parameters: list[dict[str, str]]
) -> None:
    """Add registered FormalParameters and link them to the tool software."""
    software = crate.get(software_id)
    for parameter in parameters:
        parameter_id = _new_jsonld_id()
        crate.add_jsonld({"@id": parameter_id, "@type": "FormalParameter", **parameter})
        software.append_to("input", {"@id": parameter_id})


def _is_reporter_subcrate(path: Path) -> bool:
    """Identify a metadata4ing RO-Crate without extracting its contents."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return False
    return "ro-crate-metadata.json" in names


def _validate_subcrate_paths(input_path: Path, paths: list[str | Path]) -> list[Path]:
    """Resolve and validate explicitly supplied reporter RO-Crate ZIPs."""
    subcrates = sorted(Path(path).resolve() for path in paths)
    for subcrate in subcrates:
        if subcrate.parent.parent != input_path:
            raise ValueError(f"Reporter RO-Crate must be in a result subfolder: {subcrate}")
        if not subcrate.is_file():
            raise FileNotFoundError(subcrate)
        if not _is_reporter_subcrate(subcrate):
            raise ValueError(f"Not a reporter RO-Crate ZIP: {subcrate}")
    return subcrates


def _unzip_subcrates_for_reading(
    subcrates: list[Path], input_path: Path, extraction_path: Path
) -> None:
    """Extract run crates into a temporary workspace for metric and workflow reads.

    Args:
        subcrates: Zip files to extract.
        input_path: Root directory containing the run folders.
        extraction_path: Temporary root directory for extracted files.

    Returns:
        None. Extracted files remain outside the original run folders.
    """
    for subcrate in subcrates:
        destination = extraction_path / subcrate.parent.relative_to(input_path)
        destination.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(subcrate, "r") as archive:
            archive.extractall(destination)


def _add_subcrates_to_main(
    crate: ROCrate, subcrates: list[Path], input_path: Path
) -> None:
    """Add subcrate zip files as data files in the main crate.

    Args:
        crate: Main RO-Crate being built.
        subcrates: Zip files to add to the crate.
        input_path: Root simulation result directory used for relative crate paths.

    Returns:
        None. The function mutates ``crate``.
    """
    for subcrate in subcrates:
        crate.add_file(
            source=str(subcrate),
            dest_path=str(subcrate.relative_to(input_path)),
            properties={},
        )


def _formal_parameter_key(part: semantics.ParameterEntry) -> tuple[Any, ...]:
    """Build a stable de-duplication key for a benchmark parameter.

    Args:
        part: Benchmark parameter or variable entry.

    Returns:
        Tuple containing the fields that define a unique FormalParameter node.
    """
    return (
        type(part).__name__,
        part.label,
        getattr(part, "unit", None),
        getattr(part, "numerical_value", None),
        getattr(part, "string_value", None),
        getattr(part, "quantity_kind", None),
    )


def _formal_parameter_payload(
    part_id: str, part: semantics.ParameterEntry
) -> dict[str, Any]:
    """Create a JSON-LD FormalParameter payload.

    Args:
        part_id: JSON-LD id assigned to the FormalParameter.
        part: Benchmark parameter or variable entry to serialize.

    Returns:
        JSON-LD dictionary ready to add to the RO-Crate.
    """
    payload: dict[str, Any] = {
        "@id": part_id,
        "@type": "FormalParameter",
        "name": part.label,
    }

    unit = getattr(part, "unit", None)
    payload["additionalType"] = (
        "Float" if isinstance(part, (semantics.NumericalParameter, semantics.NumericalVariable)) else "Text"
    )

    if unit is not None:
        payload["unitText"] = {"@id": unit}

    if isinstance(part, semantics.NumericalParameter):
        payload["value"] = part.numerical_value
    elif isinstance(part, semantics.TextParameter):
        payload["value"] = part.string_value
    elif (
        isinstance(part, semantics.NumericalVariable)
        and part.quantity_kind is not None
    ):
        payload["valueReference"] = part.quantity_kind

    return payload


def _add_formal_parameter(
    crate: ROCrate,
    part: semantics.ParameterEntry,
    formal_param_registry: dict[tuple[Any, ...], str],
) -> dict[str, str]:
    """Add a FormalParameter node once and return its id reference.

    Args:
        crate: Main RO-Crate being built.
        part: Benchmark parameter or variable entry to add.
        formal_param_registry: Registry mapping parameter keys to existing ids.

    Returns:
        JSON-LD id reference of the form ``{"@id": "<id>"}``.
    """
    key = _formal_parameter_key(part)
    part_id = formal_param_registry.get(key)

    if part_id is None:
        part_id = _new_jsonld_id()
        formal_param_registry[key] = part_id
        crate.add_jsonld(_formal_parameter_payload(part_id, part))

    return {"@id": part_id}


def _add_configuration_node(
    crate: ROCrate,
    config: semantics.ParameterSet,
    config_id: str,
    formal_parameter_ids: list[dict[str, str]],
) -> None:
    """Add one benchmark configuration as a PropertyValue node.

    Args:
        crate: Main RO-Crate being built.
        config: Benchmark configuration to serialize.
        config_id: JSON-LD id assigned to this configuration node.
        formal_parameter_ids: FormalParameter references included in the configuration.

    Returns:
        None. The function mutates ``crate``.
    """
    crate.add_jsonld(
        {
            "@id": config_id,
            "@type": "PropertyValue",
            "name": config.label,
            "exampleOfWork": formal_parameter_ids,
        }
    )


def _add_configuration_nodes(
    crate: ROCrate,
    benchmark_object: semantics.SemanticBenchmark,
    workflow_inputs: dict[str, dict[str, str]],
) -> list[ConfigurationEntry]:
    """Add benchmark configuration nodes to the main crate.

    Args:
        crate: Main RO-Crate being built.
        benchmark_object: Parsed benchmark description containing processing steps
            and parameter sets.
        workflow_inputs: Receives references to benchmark input definitions.

    Returns:
        Metadata entries connecting each benchmark configuration to its generated
        JSON-LD id and processing step.

    Raises:
        ValueError: If the benchmark does not define processing steps.
    """
    if not benchmark_object.processing_steps:
        raise ValueError("Benchmark has no processing steps.")

    formal_param_registry: dict[tuple[Any, ...], str] = {}
    configuration_entries: list[ConfigurationEntry] = []

    for processing_step in benchmark_object.processing_steps:
        for index, config in enumerate(processing_step.configurations, start=1):
            config_id = _new_jsonld_id()
            formal_parameter_ids: list[dict[str, str]] = []

            for part in config.parts:
                reference = _add_formal_parameter(crate, part, formal_param_registry)
                formal_parameter_ids.append(reference)
                workflow_inputs[reference["@id"]] = reference

            _add_configuration_node(crate, config, config_id, formal_parameter_ids)
            configuration_entries.append(
                {
                    "index": index,
                    "config": config,
                    "config_id": config_id,
                    "processing_step_id": processing_step.id,
                }
            )

    return configuration_entries


def _normalize_value(value: Any) -> str | None:
    """Normalize a value for configuration matching.

    Args:
        value: Raw identifier value from benchmark metadata, parameters, or folder
            names.

    Returns:
        Normalized string value, or ``None`` for missing or empty values.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return f"{float(value):.15g}"
    text = str(value).strip()
    if not text:
        return None
    try:
        return f"{float(text):.15g}"
    except ValueError:
        return text.lower()


def _configuration_id_for_run(
    run_folder: Path,
    configuration_entries: list[ConfigurationEntry],
) -> str | None:
    """Resolve the generated configuration node id for a run.

    Args:
        run_folder: Simulation run folder being matched.
        run_parameters: Parameters loaded from the run folder.
        configuration_entries: Generated benchmark configuration entries for a
            processing step.

    Returns:
        Matching configuration JSON-LD id, or ``None`` if no match is found.
    """
    by_identifier: dict[str, str] = {}

    for entry in configuration_entries:
        config_id = entry["config_id"]
        config = entry["config"]

        identifier_key = _normalize_value(config.identifier)
        if identifier_key:
            by_identifier[identifier_key] = config_id

    candidate = _normalize_value(run_folder.name)

    if candidate and candidate in by_identifier:
        return by_identifier[candidate]

    return None


def _json_path_value(payload: Any, json_path: str) -> Any:
    """Read a value from nested JSON data using a slash-separated path.

    Args:
        payload: Parsed JSON-compatible data structure.
        json_path: Slash-separated path, for example ``/metrics/stress``.

    Returns:
        Value found at the path, or ``None`` if any path segment is missing or
        incompatible with the current data type.
    """
    current = payload

    for token in (part for part in json_path.strip().strip("/").split("/") if part):

        # Remove trailing unit in square brackets, e.g.
        # "max_von_mises_stress[Pa]" -> "max_von_mises_stress"
        normalized_token = re.sub(r"\[.*?\]$", "", token)

        if isinstance(current, dict):

            # Try exact match first
            if token in current:
                current = current[token]
                continue

            # Otherwise compare ignoring trailing [..]
            matched_key = next(
                (
                    key
                    for key in current
                    if re.sub(r"\[.*?\]$", "", key) == normalized_token
                ),
                None,
            )

            if matched_key is None:
                return None

            current = current[matched_key]
            continue

        if isinstance(current, list):
            if not token.isdigit():
                return None

            index = int(token)

            if index < 0 or index >= len(current):
                return None

            current = current[index]
            continue

        return None

    if isinstance(current, list):
        return ", ".join(str(value) for value in current)

    return current


def _load_json(path: Path, cache: dict[Path, Any]) -> Any:
    """Load and cache a JSON document.

    Args:
        path: JSON file to load.
        cache: Mutable cache keyed by file path.

    Returns:
        Parsed JSON payload from the cache or file.
    """
    if path not in cache:
        with path.open("r", encoding="utf-8") as handle:
            cache[path] = json.load(handle)
    return cache[path]


def _extract_evaluated_value(
    run_folder: Path,
    metric: semantics.NumericalVariable,
    json_cache: dict[Path, Any],
) -> tuple[Any, Path | None]:
    """Extract one evaluated metric value from a run folder.

    Args:
        run_folder: Simulation run folder containing result files.
        metric: Benchmark metric definition with field mapping information.
        json_cache: Cache for JSON result files read during this run.

    Returns:
        Tuple ``(value, source_file)``. ``value`` is ``None`` when the metric
        cannot be extracted. ``source_file`` is the expected/read file path when
        available, otherwise ``None``.
    """
    field_mapping = metric.field_mapping
    if (
        not field_mapping
        or not field_mapping.json_path
        or not field_mapping.file_object_label
    ):
        return None, None

    source_file = run_folder / field_mapping.file_object_label
    if not source_file.exists() or not source_file.is_file():
        return None, source_file

    try:
        payload = _load_json(source_file, json_cache)
    except (OSError, json.JSONDecodeError):
        return None, source_file

    return _json_path_value(payload, field_mapping.json_path), source_file


def _metric_result_payload(
    result_id: str,
    metric: semantics.NumericalVariable,
    value: Any,
    formal_parameter: dict[str, str],
) -> dict[str, Any]:
    """Create a JSON-LD payload for an evaluated metric result.

    Args:
        result_id: JSON-LD id assigned to the metric result node.
        metric: Benchmark metric definition.
        value: Extracted metric value.
        formal_parameter: Reference to the workflow output definition.

    Returns:
        JSON-LD dictionary ready to add to the RO-Crate.
    """
    payload: dict[str, Any] = {
        "@id": result_id,
        "@type": "PropertyValue",
        "name": metric.label,
        "value": value,
        "exampleOfWork": formal_parameter,
    }
    if metric.unit:
        payload["unitText"] = {"@id": metric.unit}
    return payload


def _add_evaluates_nodes(
    crate: ROCrate,
    benchmark_object: semantics.SemanticBenchmark,
    subfolders: list[Path],
    metric_parameters: dict[str, dict[str, str]],
) -> list[RunResultEntry]:
    """Add metric result nodes for all run folders.

    Args:
        crate: Main RO-Crate being built.
        benchmark_object: Parsed benchmark description containing evaluated metrics.
        subfolders: Simulation run folders to inspect.
        metric_parameters: References to workflow output definitions by metric id.

    Returns:
        One entry per run folder with JSON-LD references to metric result nodes.
        Runs without extracted metrics are included with an empty result list.
    """
    run_results: list[RunResultEntry] = []
    if not benchmark_object.evaluates:
        return run_results

    for run_folder in subfolders:
        json_cache: dict[Path, Any] = {}
        run_metric_results: list[dict[str, str]] = []
        for metric in benchmark_object.evaluates:
            value, source_file = _extract_evaluated_value(run_folder, metric, json_cache)
            if value is None:
                LOGGER.warning(
                    "Metric %s (%s) was not computed or could not be extracted "
                    "for run %s (source: %s)",
                    metric.label,
                    metric.id,
                    run_folder.name,
                    source_file or "no source file mapping",
                )
                continue

            result_id = _new_jsonld_id()
            crate.add_jsonld(
                _metric_result_payload(
                    result_id, metric, value, metric_parameters[metric.id]
                )
            )
            run_metric_results.append({"@id": result_id})

        run_results.append(
            {"run_name": run_folder.name, "result_ids": run_metric_results}
        )

    return run_results


def _run_results_by_name(
    run_results: list[RunResultEntry],
) -> dict[str, list[dict[str, str]]]:
    """Index metric result references by run folder name.

    Args:
        run_results: Metric result entries returned by ``_add_evaluates_nodes``.

    Returns:
        Mapping from run folder name to metric result JSON-LD id references.
    """
    return {entry["run_name"]: entry["result_ids"] for entry in run_results}


def _configuration_entries_for_step(
    configuration_entries: list[ConfigurationEntry],
    processing_step: semantics.ProcessingStep,
) -> list[ConfigurationEntry]:
    """Filter generated configuration entries by processing step.

    Args:
        configuration_entries: All generated configuration entries.
        processing_step: Benchmark processing step used for filtering.

    Returns:
        Configuration entries whose ``processing_step_id`` matches the step id.
    """
    return [
        entry
        for entry in configuration_entries
        if entry["processing_step_id"] == processing_step.id
    ]


def _add_run_actions(
    crate: ROCrate,
    subcrates: list[Path],
    input_path: Path,
    processing_steps: list[semantics.ProcessingStep],
    configuration_entries: list[ConfigurationEntry],
    run_results_by_name: dict[str, list[dict[str, str]]],
    workflow_id: str,
) -> list[str]:
    """Add run action nodes connecting runs, configurations, and results.

    Args:
        crate: Main RO-Crate being built.
        subcrates: Reporter RO-Crate files for the simulation runs.
        input_path: Parent directory of the run folders.
        processing_steps: Benchmark processing steps to represent as actions.
        configuration_entries: Generated configuration metadata entries.
        run_results_by_name: Mapping from run folder name to result references.
        workflow_id: JSON-LD id of the workflow instrument.

    Returns:
        IDs of the benchmark run ``CreateAction`` nodes added to ``crate``.
    """
    action_ids = []
    for subcrate in subcrates:
        run_folder = subcrate.parent
        run_name = run_folder.name
        result_ids = run_results_by_name.get(run_name, [])
        object_ids = []
        for processing_step in processing_steps:
            step_configuration_entries = _configuration_entries_for_step(
                configuration_entries, processing_step
            )
            config_id = _configuration_id_for_run(
                run_folder, step_configuration_entries
            )

            if config_id:
                object_ids.append({"@id": config_id})
        run_action: dict[str, Any] = {
            "@id": _new_jsonld_id(),
            "@type": "CreateAction",
            "name": f"Benchmark run {run_name}",
            "instrument": {"@id": workflow_id},
            "result": [{"@id": str(subcrate.relative_to(input_path))}, *result_ids],
        }
        if object_ids:
            run_action["object"] = object_ids
        action_id = run_action["@id"]
        crate.add_jsonld(run_action)
        crate.root_dataset.append_to("mentions", {"@id": action_id})
        action_ids.append(action_id)
    return action_ids


def _configure_crate_metadata(
    crate: ROCrate,
    workflow_id: str,
    crate_license: str,
    crate_name: str,
    crate_description: str,
) -> None:
    """Set crate-level metadata, profiles, license, and main workflow entity.

    Args:
        crate: Main RO-Crate being built.
        workflow_id: JSON-LD id/path of the main workflow file.
        crate_license: License URL stored on the main RO-Crate.
        crate_name: Human-readable name stored on the main RO-Crate.
        crate_description: Description stored on the main RO-Crate.

    Returns:
        None. The function mutates crate metadata and root dataset properties.
    """
    crate.mainEntity = {"@id": workflow_id}
    crate.license = crate_license
    crate.name = crate_name
    crate.description = crate_description
    crate.metadata["conformsTo"] = ROCRATE_CONFORMS_TO
    crate.root_dataset.append_to("conformsTo", ROOT_DATASET_CONFORMS_TO)


def _add_profile_creative_works(crate: ROCrate) -> None:
    """Add CreativeWork descriptions for crate profile documents.

    Args:
        crate: Main RO-Crate being built.

    Returns:
        None. The function mutates ``crate``.
    """
    for creative_work in PROFILE_CREATIVE_WORKS:
        crate.add_jsonld(creative_work)


_PICTURE_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _add_metadata_files(
    crate: ROCrate, files: tuple[Path, ...] | list[Path], software_id: str
) -> None:
    """Copy the profile's metadata files into ``metadata/`` of the crate.

    A file whose ``platformMetadata`` has ``scope: "implementation"`` is
    marked as being ``about`` the software node; the others are about the
    benchmark run as a whole. A picture (the benchmark's geometry, named by
    ``geometry_figure`` in the metadata) is copied as it is.
    """
    for source in files:
        source = Path(source)
        picture = _PICTURE_TYPES.get(source.suffix.lower())
        if picture:
            crate.add_file(
                source=str(source),
                dest_path=f"metadata/{source.name}",
                properties={
                    "name": source.name,
                    "encodingFormat": picture,
                    "description": "Geometry picture for the model validation platform",
                },
            )
            continue
        properties: dict[str, Any] = {
            "name": source.name,
            "encodingFormat": "application/ld+json",
            "description": "Metadata for the model validation platform",
        }
        try:
            document = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"metadata file is not JSON: {source}") from exc
        if _platform_scope(document) == "implementation":
            properties["about"] = {"@id": software_id}
        crate.add_file(
            source=str(source),
            dest_path=f"metadata/{source.name}",
            properties=properties,
        )


def _platform_scope(document: Any) -> str | None:
    """Return ``platformMetadata.scope`` of a dataset JSON-LD file, if any."""
    nodes = document.get("@graph", []) if isinstance(document, dict) else []
    for node in nodes:
        if isinstance(node, dict) and node.get("@id") == "./":
            for key, block in node.items():
                if key.endswith("platformMetadata"):
                    if isinstance(block, dict) and "@value" in block:
                        block = block["@value"]
                    if isinstance(block, str):
                        try:
                            block = json.loads(block)
                        except ValueError:
                            return None
                    return block.get("scope") if isinstance(block, dict) else None
    return None


def _add_software_node(
    crate: ROCrate,
    software_id: str,
    software_name: str,
    software_version: str | None = None,
) -> None:
    """Add the software application node used as the action instrument.

    Args:
        crate: Main RO-Crate being built.
        software_id: JSON-LD id assigned to the software node.
        software_name: Human-readable software name.
        software_version: Version of the software, if known.

    Returns:
        None. The function mutates ``crate``.
    """
    properties = {"name": software_name}
    if software_version:
        properties["version"] = software_version
    crate.add(
        SoftwareApplication(crate, identifier=software_id, properties=properties)
    )


def _add_tool_run_action(crate: ROCrate, software_id: str, software_name: str) -> str:
    """Record a tool execution and link it to its software application."""
    action_id = _new_jsonld_id()
    crate.add_jsonld(
        {
            "@id": action_id,
            "@type": "CreateAction",
            "name": f"Run of {software_name}",
            "instrument": {"@id": software_id},
        }
    )
    crate.root_dataset.append_to("mentions", {"@id": action_id})
    return action_id


def _add_tool_control_action(
    crate: ROCrate, tool_action_id: str, step_id: str, software_name: str
) -> str:
    """Connect the orchestrated step to its tool execution."""
    action_id = _new_jsonld_id()
    crate.add_jsonld(
        {
            "@id": action_id,
            "@type": "ControlAction",
            "name": f"{software_name} tool step",
            "instrument": {"@id": step_id},
            "object": {"@id": tool_action_id},
        }
    )
    return action_id


def _add_workflow_engine_run(
    crate: ROCrate, run_action_ids: list[str], control_action_id: str
) -> None:
    """Represent GitHub Actions and its orchestration of the workflow run."""
    _add_software_node(crate, GITHUB_ACTIONS_ID, "GitHub Actions")
    action_id = _new_jsonld_id()
    crate.add_jsonld(
        {
            "@id": action_id,
            "@type": "OrganizeAction",
            "name": "Run of GitHub Actions",
            "instrument": {"@id": GITHUB_ACTIONS_ID},
            "object": {"@id": control_action_id},
            "result": [{"@id": action_id} for action_id in run_action_ids],
        }
    )
    crate.root_dataset.append_to("mentions", {"@id": action_id})


def _add_yaml_language_node(crate: ROCrate) -> dict[str, str]:
    """Add the YAML language node and return its JSON-LD reference."""
    yaml_id = "https://www.wikidata.org/entity/Q281876"
    crate.add_jsonld(
        {
            "@id": yaml_id,
            "@type": "ComputerLanguage",
            "identifier": yaml_id,
            "name": "YAML",
            "url": "https://yaml.org/",
        }
    )
    return {"@id": yaml_id}


def _add_workflow_node(
    crate: ROCrate,
    workflow_path: Path,
    software_id: str,
    software_name: str,
    authors: tuple[ProfilePerson, ...],
    creator: ProfilePerson,
    workflow_inputs: list[dict[str, str]],
    workflow_outputs: list[dict[str, str]],
) -> str:
    """Add the main workflow file to the main crate.

    Args:
        crate: Main RO-Crate being built.
        workflow_path: Location of the workflow file to add.
        software_id: JSON-LD id of the software application requirement.
        software_name: Human-readable name of the tool used by the workflow.
        authors: Authors of the workflow.
        creator: Person who created the workflow crate.
        workflow_inputs: Benchmark parameter definitions.
        workflow_outputs: Benchmark metric definitions.

    Returns:
        ID of the HowToStep added to ``crate``.
    """
    workflow = crate.add(ComputationalWorkflow(crate, source=str(workflow_path)))
    workflow.type.append("HowTo")
    workflow["encodingFormat"] = "application/yaml"
    workflow["softwareRequirements"] = {"@id": software_id}
    workflow["hasPart"] = [{"@id": software_id}]
    if workflow_inputs:
        workflow["input"] = workflow_inputs
    if workflow_outputs:
        workflow["output"] = workflow_outputs
    step_id = f"{workflow.id}#tool-step"
    workflow["step"] = {"@id": step_id}
    crate.add_jsonld(
        {
            "@id": step_id,
            "@type": "HowToStep",
            "name": f"{software_name} tool step",
            "workExample": {"@id": software_id},
        }
    )
    workflow["programmingLanguage"] = _add_yaml_language_node(crate)
    workflow["author"] = [{"@id": person.orcid} for person in authors]
    workflow["creator"] = {"@id": creator.orcid}
    for person in {person.orcid: person for person in (*authors, creator)}.values():
        crate.add_jsonld({"@id": person.orcid, "@type": "Person", "name": person.name})
    return step_id


def create_main_ro(
    path: str,
    benchmark_object: semantics.SemanticBenchmark,
    rocrate_path: str,
    subcrate_paths: list[str | Path],
    main_profile: MainProfile,
    workflow_path: str | Path = "",
    tool_parameters_file: str | Path | None = None,
) -> None:
    """Create and write a main RO-Crate for a benchmark result directory.

    Args:
        path: Directory containing one subfolder per simulation run.
        benchmark_object: Parsed benchmark description used to create configuration
            and metric nodes.
        rocrate_path: Output zip filename/path for the main crate.
        main_profile: Loaded main crate metadata.
        workflow_path: Required YAML workflow file to add as the main entity.
        subcrate_paths: Exact reporter RO-Crate ZIPs to include.
        tool_parameters_file: Optional Croissant description whose source files
            are relative to its directory.

    Returns:
        None. The function writes the main RO-Crate zip to
        ``rocrate_path``.

    Raises:
        NotADirectoryError: If ``path`` is not a directory.
        FileNotFoundError: If the workflow path is not a file.
        ValueError: If no matching subcrate zip files are found.
    """
    metadata = main_profile
    software_name = metadata.software_name
    software_url = metadata.software_url
    software_version = metadata.software_version
    crate = ROCrate(version="1.1")
    input_path = Path(path)

    if not input_path.is_dir():
        raise NotADirectoryError(f"{path} is not a valid directory")
    if not workflow_path:
        raise ValueError("workflow_path is required")
    workflow_file = Path(workflow_path).resolve()
    if not workflow_file.is_file():
        raise FileNotFoundError(f"{workflow_file} is not a valid workflow file")
    if workflow_file.suffix.lower() not in {".yaml", ".yml"}:
        raise ValueError("workflow_path must be a YAML file")
    LOGGER.info(
        "Creating main RO-Crate from simulation results in %s...",
        input_path,
    )
    input_path = input_path.resolve()
    subcrates = _validate_subcrate_paths(input_path, subcrate_paths)
    subfolders = sorted({subcrate.parent for subcrate in subcrates})

    if not subcrates:
        raise ValueError(
            "No reporter RO-Crate ZIP files found inside result subfolders"
        )

    with tempfile.TemporaryDirectory(prefix="benchmark-subcrates-") as extraction_dir:
        extraction_path = Path(extraction_dir)
        _unzip_subcrates_for_reading(subcrates, input_path, extraction_path)
        extracted_subfolders = [
            extraction_path / subfolder.relative_to(input_path)
            for subfolder in subfolders
        ]

        _add_subcrates_to_main(crate, subcrates, input_path)

        workflow_inputs: dict[str, dict[str, str]] = {}
        configuration_entries = _add_configuration_nodes(
            crate, benchmark_object, workflow_inputs
        )
        metric_registry: dict[tuple[Any, ...], str] = {}
        metric_parameters = {
            metric.id: _add_formal_parameter(crate, metric, metric_registry)
            for metric in benchmark_object.evaluates
        }
        run_results = _add_evaluates_nodes(
            crate, benchmark_object, extracted_subfolders, metric_parameters
        )
        run_results_by_name = _run_results_by_name(run_results)

        workflow_id = workflow_file.name
        software_id = software_url or _new_jsonld_id()

        run_action_ids = _add_run_actions(
            crate=crate,
            subcrates=subcrates,
            input_path=input_path,
            processing_steps=benchmark_object.processing_steps,
            configuration_entries=configuration_entries,
            run_results_by_name=run_results_by_name,
            workflow_id=workflow_id,
        )
        _configure_crate_metadata(
            crate,
            workflow_id,
            crate_license=metadata.crate_license,
            crate_name=metadata.crate_name,
            crate_description=metadata.crate_description,
        )
        _add_software_node(crate, software_id, software_name, software_version)
        _add_metadata_files(crate, getattr(metadata, "metadata_files", ()), software_id)
        tool_parameters = list(benchmark_object.tool_parameters)
        if tool_parameters_file is not None:
            from semantic_benchmark.rocrate.tool_parameters import extract_tool_parameters

            tool_parameters.extend(extract_tool_parameters(tool_parameters_file))
        _add_tool_parameters(crate, software_id, tool_parameters)
        _add_profile_creative_works(crate)
        step_id = _add_workflow_node(
            crate,
            workflow_file,
            software_id,
            software_name,
            metadata.authors,
            metadata.creator,
            list(workflow_inputs.values()),
            list(metric_parameters.values()),
        )
        tool_action_id = _add_tool_run_action(crate, software_id, software_name)
        control_action_id = _add_tool_control_action(
            crate, tool_action_id, step_id, software_name
        )
        _add_workflow_engine_run(crate, run_action_ids, control_action_id)

        crate.write_zip(rocrate_path)

    with tempfile.TemporaryDirectory(prefix="benchmark-validation-") as validation_dir:
        with zipfile.ZipFile(rocrate_path, "r") as zip_ref:
            zip_ref.extractall(validation_dir)

        validate_rocrate(
            rocrate_path=validation_dir,
            profile=MAIN_VALIDATION_PROFILE,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for main RO-Crate creation.

    Returns:
        Parsed command-line arguments with benchmark file, simulation result path,
        output RO-Crate path, and software name.
    """
    parser = argparse.ArgumentParser(
        description="Create a benchmark provenance RO-Crate from simulation results."
    )
    parser.add_argument(
        "--benchmark-file",
        required=True,
        help="Path to benchmark JSON-LD file",
    )
    parser.add_argument(
        "--simulation-result-path",
        required=True,
        help="Path containing simulation result subfolders",
    )
    parser.add_argument(
        "--subcrate-path",
        dest="subcrate_paths",
        action="append",
        required=True,
        help="Reporter RO-Crate ZIP path; repeat for each run",
    )
    parser.add_argument(
        "--rocrate-path",
        required=True,
        help="Path for the generated RO-Crate zip file",
    )
    parser.add_argument(
        "--workflow-path",
        required=True,
        help="Path to the YAML workflow file used as the main entity",
    )
    parser.add_argument("--profile", type=Path, required=True, help="Exact main YAML profile file")

    return parser.parse_args(argv)


def main() -> None:
    """Run the command-line entry point.

    Returns:
        None. The function loads the benchmark description and writes the
        main RO-Crate requested by the CLI arguments.
    """
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    args = parse_args()
    benchmark_object = semantics.BenchmarkLoader(args.benchmark_file).load()
    benchmark_object.main_profile = load_main_profile(args.profile)
    create_main_ro(
        args.simulation_result_path,
        benchmark_object,
        rocrate_path=args.rocrate_path,
        subcrate_paths=args.subcrate_paths,
        main_profile=benchmark_object.main_profile,
        workflow_path=args.workflow_path,
    )


if __name__ == "__main__":
    main()
