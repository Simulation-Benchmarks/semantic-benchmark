"""Helpers for querying benchmark provenance from RoHub."""

from __future__ import annotations

from collections.abc import Sequence
import json
import logging
from pathlib import Path
import re
import time
from typing import Iterable

import pandas as pd
import rohub
from rocrate.model.softwareapplication import SoftwareApplication
from rocrate.rocrate import ROCrate


CONFIG_DIR = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)


def _load_json_config(filename: str) -> dict:
    """Load a JSON config file from the provenance package directory."""
    with (CONFIG_DIR / filename).open(encoding="utf-8") as config_file:
        return json.load(config_file)


ROHUB_CONFIG = _load_json_config("rohub_config.json")
SCHEMA = "https://schema.org/"
SCHEMA_HTTP = "http://schema.org/"
M4I = "http://w3id.org/nfdi4ing/metadata4ing#"
DCTERMS = "http://purl.org/dc/terms/"
FOAF = "http://xmlns.com/foaf/0.1/"
FORMAL_PARAMETER = "https://bioschemas.org/FormalParameter"
COMPUTATIONAL_WORKFLOW = "https://bioschemas.org/ComputationalWorkflow"
WORKFLOW_TERMS = "https://bioschemas.org/ComputationalWorkflow#"
PROVENANCE_RUN_PROFILE = "https://w3id.org/ro/wfrun/provenance/0.6"

ANNOTATION_PREDICATE = f"{M4I}investigates"
BENCHMARK_BASE_URL = "https://github.com/Simulation-Benchmarks"
CODE_REPOSITORY_PREDICATE = f"{SCHEMA}codeRepository"
FOAF_NAME = f"<{FOAF}name>"


def extract_software_metadata(provenance_folderpath: str) -> tuple[str, str]:
    """Read the software identifier and version from a main RO-Crate ZIP."""
    crate = ROCrate(provenance_folderpath)
    software = [
        entity
        for entity in crate.get_entities()
        if isinstance(entity, SoftwareApplication)
        and isinstance(entity.version, str)
        and entity.version.strip()
    ]
    if len(software) != 1:
        raise ValueError(
            "Expected exactly one SoftwareApplication with a version in the provenance RO-Crate"
        )
    software_url = software[0].id.strip()
    software_version = software[0].version.strip()
    if not software_url.startswith(("http://", "https://")) or not software_version:
        raise ValueError("The RO-Crate software must have a URL and non-empty version")
    return software_url, software_version


def build_benchmarks_query() -> str:
    """Build a query for research objects explicitly typed as benchmarks."""
    return (
        f"PREFIX schema: <{SCHEMA}>\n"
        f"PREFIX m4i: <{M4I}>\n"
        f"PREFIX dcterms: <{DCTERMS}>"
        """

    SELECT DISTINCT ?benchmark_url ?benchmark_title ?description ?research_problem_uri ?version ?repo
    WHERE {
        ?benchmark_url a m4i:Benchmark .
        OPTIONAL { ?benchmark_url dcterms:title ?benchmark_title . }
        OPTIONAL { ?benchmark_url dcterms:description ?description . }
        OPTIONAL { ?benchmark_url m4i:investigates ?research_problem_uri . }
        OPTIONAL { ?benchmark_url schema:version ?version . }
        OPTIONAL { ?benchmark_url schema:codeRepository ?repo . }
    }
    """
    )


def build_published_runs_query() -> str:
    """Build a query for runs linked to versioned benchmark research objects."""
    return (
        f"PREFIX schema: <{SCHEMA}>\n"
        f"PREFIX schema_http: <{SCHEMA_HTTP}>\n"
        f"PREFIX m4i: <{M4I}>\n"
        f"PREFIX dcterms: <{DCTERMS}>"
        """

    SELECT DISTINCT ?run_id ?title ?description ?benchmark_url ?benchmark_title ?research_problem_uri ?branch_url ?datePublished ?version
    WHERE {
        ?run_id m4i:investigates ?benchmark_url .
        ?run_id schema_http:datePublished ?datePublished .
        ?run_id schema:codeRepository ?branch_url .
        OPTIONAL { ?run_id dcterms:title ?title . }
        OPTIONAL { ?run_id dcterms:description ?description . }
        ?benchmark_url dcterms:title ?benchmark_title .
        ?benchmark_url m4i:investigates ?research_problem_uri .
        ?benchmark_url schema:version ?version .
    }
    """
    )


def build_run_named_graphs_query(run_ids: Sequence[str]) -> str:
    """Resolve run graphs using linked software or older versioned metadata."""
    values = " ".join(f"<{run_id}>" for run_id in run_ids)
    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    PREFIX foaf: <{FOAF}>
    PREFIX dcterms: <{DCTERMS}>
    SELECT DISTINCT ?run_id ?graph ?software_url ?software_name ?software_version ?source ?profile
    WHERE {{
      VALUES ?run_id {{ {values} }}
      GRAPH ?graph {{
        ?run_id a schema:Dataset .
        OPTIONAL {{
          ?run_id dcterms:conformsTo <{PROVENANCE_RUN_PROFILE}> .
          BIND("provenance" AS ?profile)
        }}
        {{
          ?run_id schema:mentions ?action .
          ?action a schema:CreateAction ; schema:instrument ?software_url .
          ?software_url a schema:SoftwareApplication .
          BIND("linked" AS ?source)
        }} UNION {{
          ?software_url a schema:SoftwareApplication ; schema:version ?version .
          BIND("versioned" AS ?source)
        }}
        OPTIONAL {{ ?software_url foaf:name ?software_name . }}
        OPTIONAL {{ ?software_url schema:version ?software_version . }}
      }}
    }}
    """


def build_legacy_run_named_graphs_query(run_ids: Sequence[str]) -> str:
    """Resolve older run graphs that have no action-to-software link."""
    values = " ".join(f"<{run_id}>" for run_id in run_ids)
    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    PREFIX foaf: <{FOAF}>
    SELECT DISTINCT ?run_id ?graph ?software_url ?software_name ?software_version
    WHERE {{
      VALUES ?run_id {{ {values} }}
      GRAPH ?graph {{
        ?run_id a schema:Dataset .
        OPTIONAL {{
          ?software_url a schema:SoftwareApplication ; schema:version ?software_version .
          OPTIONAL {{ ?software_url foaf:name ?software_name . }}
        }}
      }}
    }}
    """


def build_tool_parameters_query(run_id: str, graph: str) -> str:
    """List a published run's software input FormalParameters."""
    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    PREFIX workflow: <https://bioschemas.org/ComputationalWorkflow#>
    PREFIX foaf: <{FOAF}>
    SELECT DISTINCT ?name ?additional_type ?default_value ?description
    WHERE {{
      GRAPH <{graph}> {{
        <{run_id}> a schema:Dataset .
        <{run_id}> schema:mentions ?action .
        ?action a schema:CreateAction ; schema:instrument ?software .
        ?software a schema:SoftwareApplication ;
            workflow:input ?parameter .
        ?parameter a <{FORMAL_PARAMETER}> ;
            foaf:name ?name ;
            schema:additionalType ?additional_type ;
            schema:defaultValue ?default_value .
        OPTIONAL {{ ?parameter schema:description ?description . }}
      }}
    }}
    ORDER BY ?name
    """


def build_runs_with_tool_parameters_query(run_ids: Sequence[str]) -> str:
    """Find runs whose linked software has displayable tool inputs."""
    values = " ".join(f"<{run_id}>" for run_id in run_ids)
    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    PREFIX workflow: <https://bioschemas.org/ComputationalWorkflow#>
    PREFIX foaf: <{FOAF}>
    SELECT DISTINCT ?run_id ?graph
    WHERE {{
      VALUES ?run_id {{ {values} }}
      GRAPH ?graph {{
        ?run_id a schema:Dataset ; schema:mentions ?action .
        ?action a schema:CreateAction ; schema:instrument ?software .
        ?software a schema:SoftwareApplication ; workflow:input ?parameter .
        ?parameter a <{FORMAL_PARAMETER}> ;
            foaf:name ?name ;
            schema:additionalType ?additional_type ;
            schema:defaultValue ?default_value .
      }}
    }}
    """


def sanitize_variable_name(name: str) -> str:
    """Convert a string into a SPARQL-safe variable name."""
    variable_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    if re.match(r"^\d", variable_name):
        variable_name = "_" + variable_name
    return variable_name or "_"


def _sparql_string_literal(value: str) -> str:
    """Escape a Python string for safe use inside a SPARQL string literal."""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _variable_map(names: Iterable[str]) -> dict[str, str]:
    """Map display names to SPARQL-safe variable names."""
    return {name: sanitize_variable_name(name) for name in names}


def _select_variables(names: Sequence[str], var_map: dict[str, str]) -> str:
    """Create a SPARQL SELECT variable list from display names."""
    return " ".join(f"?{var_map[name]}" for name in names)


def _create_action_links(include_tool: bool = False) -> list[str]:
    """Build the common CreateAction graph pattern."""
    links = [
        "?run a schema:Dataset .",
        "?runAction a schema:CreateAction .",
        "?runAction schema:object ?configuration .",
        "?configuration a schema:PropertyValue .",
    ]

    if include_tool:
        links.extend(
            [
                "?run schema:mentions ?toolAction .",
                "?toolAction a schema:CreateAction ; schema:instrument ?software .",
                "?software a schema:SoftwareApplication .",
                f"?software {FOAF_NAME} ?tool_name .",
            ]
        )

    return links


def _node_type(node_prefix: str) -> str:
    """Return the RDF type used by a parameter or metric node."""
    if node_prefix == "param":
        return f"<{FORMAL_PARAMETER}>"
    return "schema:PropertyValue"


def _value_block(
    parent: str,
    relation: str,
    node_prefix: str,
    name: str,
    var_map: dict[str, str],
    name_predicate: str,
) -> str:
    """Build a graph pattern that extracts one named value."""
    safe_name = var_map[name]
    escaped_name = _sparql_string_literal(name)

    return f"""
    {parent} {relation} ?{node_prefix}_{safe_name} .
    ?{node_prefix}_{safe_name} a {_node_type(node_prefix)} ;
        {name_predicate} "{escaped_name}" ;
        (schema:value|schema:defaultValue) ?{safe_name} .
    """.strip()


def _parameter_block(
    name: str,
    var_map: dict[str, str],
    name_predicate: str = FOAF_NAME,
) -> str:
    """Build a graph pattern that extracts one configuration parameter."""
    value_block = _value_block(
        "?configuration",
        "schema:exampleOfWork",
        "param",
        name,
        var_map,
        name_predicate,
    )
    return f"{value_block}\nGRAPH ?workflow_graph {{ ?workflow workflow:input ?param_{var_map[name]} . }}"


def _metric_block(
    name: str,
    var_map: dict[str, str],
    name_predicate: str = FOAF_NAME,
) -> str:
    """Build an optional graph pattern that extracts one run metric."""
    value_block = _value_block(
        "?runAction",
        "schema:result",
        "metric",
        name,
        var_map,
        name_predicate,
    )
    value_block += f"\n?metric_{var_map[name]} schema:exampleOfWork ?metric_definition_{var_map[name]} ."
    value_block += f"\n?metric_definition_{var_map[name]} a <{FORMAL_PARAMETER}> ."
    value_block += f"\nGRAPH ?workflow_graph {{ ?workflow workflow:output ?metric_definition_{var_map[name]} . }}"
    indented_block = "\n".join(f"  {line}" for line in value_block.splitlines())
    return f"OPTIONAL {{\n{indented_block}\n}}"


def _join_blocks(*blocks: str) -> str:
    """Join non-empty SPARQL graph pattern blocks."""
    return "\n".join(block for block in blocks if block)


def _named_graph_values_block(
    named_graphs: Sequence[str],
    inner_query: str,
) -> str:
    """Wrap a query in ``VALUES ?graph`` and ``GRAPH ?graph`` clauses."""
    if not named_graphs:
        return inner_query

    values_block = "VALUES ?graph {\n" + "\n".join(
        f"    <{graph}>" for graph in named_graphs
    ) + "\n}"

    return f"""
    {values_block}

    GRAPH ?graph {{
        {inner_query}
    }}
    """.strip()


def sort_by_column(data: pd.DataFrame, column: str | None) -> pd.DataFrame:
    """Sort query results by one column, numerically if all values are numbers.

    The data queries do not sort in SPARQL: with ORDER BY over several named
    graphs, the RoHub Virtuoso endpoint has returned an empty result instead of
    the matching rows. SPARQL would also compare the plain string literals
    alphabetically, so that "0.1" precedes "0.0125".
    """
    if data.empty or not column or column not in data.columns:
        return data

    numeric = pd.to_numeric(data[column], errors="coerce")
    key = numeric if numeric.notna().all() else data[column].astype(str)
    order = key.sort_values(kind="mergesort").index
    return data.loc[order].reset_index(drop=True)


def _format_query(
    select_vars: str,
    where_block: str,
    order_clause: str = "",
    *,
    include_workflow: bool = False,
) -> str:
    """Format a complete SPARQL query."""
    workflow_prefix = f"PREFIX workflow: <{WORKFLOW_TERMS}>" if include_workflow else ""
    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    {workflow_prefix}

    SELECT {select_vars}
    WHERE {{
        {where_block}
    }}
    {order_clause}
    """.strip()


def build_dynamic_query(
    parameters: Sequence[str],
    metrics: Sequence[str],
    named_graphs: Sequence[str],
) -> str:
    """Build a SPARQL query for provenance spread across RoHub named graphs."""
    all_names = [*parameters, *metrics]
    var_map = _variable_map(all_names)
    select_vars = " ".join(["?tool_name", _select_variables(all_names, var_map)])

    inner_query = _join_blocks(
        "\n".join(_create_action_links(include_tool=True)),
        f"GRAPH ?workflow_graph {{ ?workflow a <{COMPUTATIONAL_WORKFLOW}> . }}",
        'FILTER(STRSTARTS(STR(?workflow_graph), CONCAT(STR(?run), "/")))',
        "\n".join(
            _parameter_block(name, var_map) for name in parameters
        ),
        "\n".join(_metric_block(name, var_map) for name in metrics),
    )

    return _format_query(
        select_vars,
        _named_graph_values_block(named_graphs, inner_query),
        include_workflow=True,
    )


def build_legacy_dynamic_query(
    parameters: Sequence[str],
    metrics: Sequence[str],
    named_graphs: Sequence[str],
) -> str:
    """Read run values from crates without workflow FormalParameter links."""
    var_map = _variable_map([*parameters, *metrics])
    metric_blocks = [
        "OPTIONAL {\n" + _value_block(
            "?runAction", "schema:result", "metric", name, var_map, FOAF_NAME
        ) + "\n}"
        for name in metrics
    ]
    inner_query = _join_blocks(
        "?runAction a schema:CreateAction ; schema:object ?configuration .",
        "?configuration a schema:PropertyValue .",
        "?software a schema:SoftwareApplication .",
        f"?software {FOAF_NAME} ?tool_name .",
        "\n".join(
            _value_block(
                "?configuration", "schema:exampleOfWork", "param", name,
                var_map, FOAF_NAME,
            )
            for name in parameters
        ),
        "\n".join(metric_blocks),
    )
    return _format_query(
        " ".join(["?tool_name", _select_variables([*parameters, *metrics], var_map)]),
        _named_graph_values_block(named_graphs, inner_query),
    )


def build_available_fields_query(named_graphs: Sequence[str]) -> str:
    """Build a query discovering parameter and metric names in named graphs."""
    inner_query = f"""
    {{
        ?runAction a schema:CreateAction ;
            schema:object ?configuration .
        ?configuration a schema:PropertyValue ;
            schema:exampleOfWork ?field .
        GRAPH ?workflow_graph {{ ?workflow workflow:input ?field . }}
        ?field a <{FORMAL_PARAMETER}> ;
            {FOAF_NAME} ?field_name .
        BIND("parameter" AS ?field_type)
    }}
    UNION
    {{
        ?runAction a schema:CreateAction ;
            schema:result ?field .
        ?field a schema:PropertyValue ;
            schema:exampleOfWork ?metric_definition ;
            {FOAF_NAME} ?field_name .
        ?metric_definition a <{FORMAL_PARAMETER}> .
        GRAPH ?workflow_graph {{ ?workflow workflow:output ?metric_definition . }}
        BIND("metric" AS ?field_type)
    }}
    """.strip()

    return _format_query(
        "DISTINCT ?field_type ?field_name",
        _named_graph_values_block(
            named_graphs,
            f"""
            ?run a schema:Dataset .
            GRAPH ?workflow_graph {{ ?workflow a <{COMPUTATIONAL_WORKFLOW}> . }}
            FILTER(STRSTARTS(STR(?workflow_graph), CONCAT(STR(?run), "/")))
            {inner_query}
            """,
        ),
        "\nORDER BY ?field_type ?field_name",
        include_workflow=True,
    )


def build_legacy_available_fields_query(named_graphs: Sequence[str]) -> str:
    """Discover fields from crates without workflow FormalParameter links."""
    inner_query = f"""
    {{
        ?runAction a schema:CreateAction ; schema:object ?configuration .
        ?configuration a schema:PropertyValue ; schema:exampleOfWork ?field .
        ?field a <{FORMAL_PARAMETER}> ; {FOAF_NAME} ?field_name .
        BIND("parameter" AS ?field_type)
    }} UNION {{
        ?runAction a schema:CreateAction ; schema:result ?field .
        ?field a schema:PropertyValue ; {FOAF_NAME} ?field_name .
        BIND("metric" AS ?field_type)
    }}
    """.strip()
    return _format_query(
        "DISTINCT ?field_type ?field_name",
        _named_graph_values_block(named_graphs, inner_query),
        "\nORDER BY ?field_type ?field_name",
    )


def configure_rohub(use_production_rohub: bool = False) -> None:
    """Configure RoHub client settings for development or production."""
    environment = "development" if not use_production_rohub else "production"
    config = ROHUB_CONFIG[environment]

    rohub.settings.SLEEP_TIME = ROHUB_CONFIG["sleep_time"]
    rohub.settings.API_URL = config["api_url"]
    rohub.settings.KEYCLOAK_CLIENT_ID = config["keycloak_client_id"]
    rohub.settings.KEYCLOAK_URL = config["keycloak_url"]
    rohub.settings.SPARQL_ENDPOINT = config["sparql_endpoint"]

    if "keycloak_client_secret" in config:
        rohub.settings.KEYCLOAK_CLIENT_SECRET = config["keycloak_client_secret"]


def login_to_rohub(
    username: str,
    password: str,
    use_production_rohub: bool = False,
) -> None:
    """Configure the RoHub client and authenticate with username/password."""
    configure_rohub(use_production_rohub=use_production_rohub)
    rohub.login(username=username, password=password)


def benchmark_annotation_object(
    benchmark_rohub_identifier: str,
    use_production_rohub: bool = False,
) -> str:
    """Return the benchmark RO IRI used for the investigates annotation."""
    environment = "production" if use_production_rohub else "development"
    ro_id_base = ROHUB_CONFIG[environment]["ro_id_base"]
    return f"https://w3id.org/{ro_id_base}/{benchmark_rohub_identifier}"


def build_benchmark_ro_uuids_query(benchmark_name: str) -> str:
    """Find runs investigating a benchmark RO with this code repository."""
    benchmark_repository = f"{BENCHMARK_BASE_URL}/{benchmark_name}"
    return f"""
    SELECT ?subject
    WHERE {{
      ?subject <{ANNOTATION_PREDICATE}> ?benchmark .
      ?benchmark <{CODE_REPOSITORY_PREDICATE}> <{benchmark_repository}> .
    }}
    """


def build_annotated_ro_uuids_query(
    benchmark_name: str,
    code_repository_url: str | None = None,
    software_url: str | None = None,
    software_version: str | None = None,
    benchmark_rohub_identifier: str | None = None,
    use_production_rohub: bool = False,
) -> str:
    """Build a query matching upload annotations and the crate's software version."""
    if benchmark_rohub_identifier:
        benchmark_url = benchmark_annotation_object(
            benchmark_rohub_identifier,
            use_production_rohub=use_production_rohub,
        )
        benchmark_pattern = f"      ?subject <{ANNOTATION_PREDICATE}> <{benchmark_url}> ."
    else:
        benchmark_repository = f"{BENCHMARK_BASE_URL}/{benchmark_name}"
        benchmark_pattern = f"""      ?subject <{ANNOTATION_PREDICATE}> ?benchmark .
      ?benchmark <{CODE_REPOSITORY_PREDICATE}> <{benchmark_repository}> ."""
    annotation_pairs = []

    if code_repository_url:
        annotation_pairs.append((CODE_REPOSITORY_PREDICATE, code_repository_url))

    annotation_patterns = benchmark_pattern + "\n" + "\n".join(
        f"      ?subject <{predicate}> <{value}> ."
        for predicate, value in annotation_pairs
    )

    software_pattern = ""
    if software_url or software_version:
        software = f"<{software_url}>" if software_url else "?software"
        software_version_pattern = ""
        if software_version:
            software_version_pattern = f"""
        {software} (<{SCHEMA_HTTP}version>|<{SCHEMA}version>) ?version .
        FILTER(STR(?version) = "{_sparql_string_literal(software_version)}")"""
        software_pattern = f"""
      GRAPH ?graph {{
        ?subject a <{SCHEMA_HTTP}Dataset> .
        {software} a <{SCHEMA_HTTP}SoftwareApplication> .
        {software_version_pattern}
      }}"""

    return f"""
    SELECT ?subject
    WHERE {{ {annotation_patterns}{software_pattern} }}
    """


def query_sparql(query: str):
    """Run a SPARQL query against the configured RoHub endpoint."""
    return rohub.query_sparql_endpoint(
        query,
        endpoint_url=rohub.settings.SPARQL_ENDPOINT,
    )


def build_named_graph_query(
    uuid: str,
    use_production_rohub: bool = False,
) -> str:
    """Build a query for the SPARQL named graph of a research object UUID."""
    environment = "production" if use_production_rohub else "development"
    ro_id_base = ROHUB_CONFIG[environment]["ro_id_base"]

    return f"""
    PREFIX schema: <{SCHEMA_HTTP}>
    SELECT ?graph WHERE {{
        GRAPH ?graph {{ <https://w3id.org/{ro_id_base}/{uuid}> a schema:Dataset . }}
    }}
    """


def query_metric_data_from_named_graphs(
    parameters: Sequence[str],
    metrics: Sequence[str],
    named_graphs: Sequence[str],
    *,
    legacy: bool = False,
):
    """Query benchmark parameter and metric data from resolved RoHub graphs.

    With ``legacy`` the query matches crates without workflow FormalParameter
    links, as written by earlier versions of the publishing workflow.
    """
    if not named_graphs:
        raise RuntimeError("No RoHub named graphs provided.")

    builder = build_legacy_dynamic_query if legacy else build_dynamic_query
    query = builder(
        parameters,
        metrics,
        named_graphs,
    )

    return sort_by_column(query_sparql(query), parameters[0] if parameters else None)


def discover_benchmark_fields(
    named_graphs: Sequence[str],
    *,
    legacy: bool = False,
) -> tuple[list[str], list[str]]:
    """Return all parameter and metric names present in named graphs."""
    if not named_graphs:
        raise RuntimeError("No RoHub named graphs provided.")

    builder = build_legacy_available_fields_query if legacy else build_available_fields_query
    result = query_sparql(builder(named_graphs))
    if result.empty:
        return [], []

    field_types = result["field_type"].astype(str)
    parameters = list(
        dict.fromkeys(
            str(name)
            for name in result.loc[
                field_types == "parameter", "field_name"
            ]
        )
    )
    metrics = list(
        dict.fromkeys(
            str(name)
            for name in result.loc[
                field_types == "metric", "field_name"
            ]
        )
    )
    return parameters, metrics


def find_benchmark_ro_uuids(benchmark_name: str) -> list[str]:
    """Find RoHub research object UUIDs annotated with a benchmark IRI."""
    result = query_sparql(build_benchmark_ro_uuids_query(benchmark_name))

    if result.empty:
        return []

    return extract_uuids_from_subjects(result["subject"])


def extract_uuids_from_subjects(subjects: Iterable[str]) -> list[str]:
    """Extract unique UUIDs from RoHub subject IRIs."""
    return list(
        dict.fromkeys(
            str(subject).rstrip("/").split("/")[-1]
            for subject in subjects
        )
    )


def find_annotated_ro_uuids(
    benchmark_name: str,
    code_repository_url: str | None = None,
    software_url: str | None = None,
    software_version: str | None = None,
    benchmark_rohub_identifier: str | None = None,
    use_production_rohub: bool = False,
) -> list[str]:
    """Find RoHub research object UUIDs matching upload annotations."""
    result = query_sparql(
        build_annotated_ro_uuids_query(
            benchmark_name=benchmark_name,
            code_repository_url=code_repository_url,
            software_url=software_url,
            software_version=software_version,
            benchmark_rohub_identifier=benchmark_rohub_identifier,
            use_production_rohub=use_production_rohub,
        )
    )

    if result.empty:
        return []

    return extract_uuids_from_subjects(result["subject"])


def find_named_graphs_for_uuids(
    uuids: Sequence[str],
    use_production_rohub: bool = False,
) -> dict[str, str]:
    """Find RoHub SPARQL named graphs for research object UUIDs."""
    named_graphs = {}

    for uuid in uuids:
        result = query_sparql(
            build_named_graph_query(
                uuid,
                use_production_rohub=use_production_rohub,
            )
        )

        if not result.empty:
            named_graphs[uuid] = result.iloc[0]["graph"]

    return named_graphs


def fetch_benchmark_data(
    benchmark_name: str,
    parameters: Sequence[str] | None = None,
    metrics: Sequence[str] | None = None,
    code_repository_url: str | None = None,
    use_production_rohub: bool = False,
) -> pd.DataFrame:
    """Authenticate with RoHub and fetch benchmark parameter/metric data."""
    if code_repository_url:
        uuids = find_annotated_ro_uuids(
            benchmark_name,
            code_repository_url=code_repository_url,
        )
    else:
        uuids = find_benchmark_ro_uuids(benchmark_name)
    named_graphs = find_named_graphs_for_uuids(
        uuids,
        use_production_rohub=use_production_rohub,
    )

    if not named_graphs:
        raise RuntimeError(
            f"No RoHub named graphs found for benchmark {benchmark_name}."
        )

    graphs = list(named_graphs.values())

    # Crates published before the workflow linked its FormalParameters carry no
    # fields for the current query. Fall back to the legacy query for them, so
    # that records that are already published stay readable.
    discovered_parameters, discovered_metrics = discover_benchmark_fields(graphs)
    legacy = not discovered_parameters and not discovered_metrics
    if legacy:
        discovered_parameters, discovered_metrics = discover_benchmark_fields(
            graphs, legacy=True
        )
    if parameters is None:
        parameters = discovered_parameters
    if metrics is None:
        metrics = discovered_metrics

    result = query_metric_data_from_named_graphs(
        parameters=parameters,
        metrics=metrics,
        named_graphs=graphs,
        legacy=legacy,
    )

    if result.empty:
        raise RuntimeError(
            f"No RoHub metric data found for benchmark {benchmark_name}."
        )

    return result


def load_benchmark_metric_data(
    benchmark_name: str,
    parameters: Sequence[str] | None = None,
    metrics: Sequence[str] | None = None,
    code_repository_url: str | None = None,
    use_production_rohub: bool = False,
) -> pd.DataFrame:
    """Fetch data, automatically discovering omitted parameters and metrics."""
    configure_rohub(use_production_rohub)
    return fetch_benchmark_data(
        benchmark_name=benchmark_name,
        parameters=parameters,
        metrics=metrics,
        code_repository_url=code_repository_url,
        use_production_rohub=use_production_rohub,
    )


def delete_research_objects_by_annotations(
    benchmark_name: str,
    code_repository_url: str | None = None,
    software_url: str | None = None,
    software_version: str | None = None,
    benchmark_rohub_identifier: str | None = None,
    use_production_rohub: bool = False,
) -> None:
    """Delete existing research objects matching upload annotations."""
    uuids = find_annotated_ro_uuids(
        benchmark_name=benchmark_name,
        code_repository_url=code_repository_url,
        software_url=software_url,
        software_version=software_version,
        benchmark_rohub_identifier=benchmark_rohub_identifier,
        use_production_rohub=use_production_rohub,
    )

    if not uuids:
        LOGGER.info("No existing annotated research objects found to delete.")
        return

    for uuid in uuids:
        LOGGER.info("Deleting existing annotated research object: %s", uuid)
        try:
            rohub.ros_delete(uuid)
        except SystemExit as e:
            LOGGER.error("Failed to delete research object %s: %s", uuid, e)


def upload_research_object(path_to_zip: str) -> tuple[str, str]:
    """Upload an RO-Crate zip to RoHub and return job id and RO UUID."""
    upload_result = rohub.ros_upload(path_to_zip=path_to_zip)
    job_id = upload_result["identifier"]
    uuid = upload_result["results"].rstrip("/").split("/")[-1]

    return job_id, uuid


def wait_for_job_success(
    job_id: str,
    timeout_seconds: int = 5 * 60,
    poll_interval: int = 10,
) -> bool:
    """Poll a RoHub job until success or timeout."""
    start_time = time.time()

    while True:
        success_result = rohub.is_job_success(job_id=job_id)
        status = success_result.get("status", "UNKNOWN")

        if status == "SUCCESS":
            LOGGER.info("Upload successful: %s", success_result)
            return True

        if time.time() - start_time > timeout_seconds:
            LOGGER.warning(
                "Upload did not succeed within %s seconds. Last status: %s",
                timeout_seconds,
                status,
            )
            return False

        LOGGER.info("Current status: %s, waiting %ss...", status, poll_interval)
        time.sleep(poll_interval)


def add_benchmark_annotation(
    uuid: str,
    benchmark_rohub_identifier: str,
    code_repository_url: str | None = None,
    use_production_rohub: bool = False,
) -> None:
    """Add benchmark semantic annotations to a RoHub research object."""
    research_object = rohub.ros_load(uuid)
    annotation_json = [
        {
            "property": ANNOTATION_PREDICATE,
            "value": benchmark_annotation_object(
                benchmark_rohub_identifier,
                use_production_rohub=use_production_rohub,
            ),
        }
    ]

    if code_repository_url:
        annotation_json.append(
            {
                "property": CODE_REPOSITORY_PREDICATE,
                "value": code_repository_url,
            }
        )

    add_annotations_result = research_object.add_annotations(
        body_specification_json=annotation_json
    )
    LOGGER.info("Annotations added: %s", add_annotations_result)


def upload_provenance_rocrate(
    provenance_folderpath: str,
    benchmark_name: str,
    benchmark_rohub_identifier: str,
    username: str,
    password: str,
    code_repository_url: str | None = None,
    use_production_rohub: bool = False,
) -> str:
    """Upload a provenance RO-Crate to RoHub and add semantic annotations."""
    software_url, software_version = extract_software_metadata(provenance_folderpath)
    login_to_rohub(
        username=username,
        password=password,
        use_production_rohub=use_production_rohub,
    )

    delete_research_objects_by_annotations(
        benchmark_name=benchmark_name,
        code_repository_url=code_repository_url,
        software_url=software_url,
        software_version=software_version,
        benchmark_rohub_identifier=benchmark_rohub_identifier,
        use_production_rohub=use_production_rohub,
    )
    job_id, uuid = upload_research_object(provenance_folderpath)

    if wait_for_job_success(job_id):
        add_benchmark_annotation(
            uuid=uuid,
            benchmark_rohub_identifier=benchmark_rohub_identifier,
            code_repository_url=code_repository_url,
            use_production_rohub=use_production_rohub,
        )

    return uuid
