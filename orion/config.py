# pylint: disable = line-too-long
"""
Module file for config reading and loading
"""

import sys
import os
import re
import copy
from typing import Any, Dict, List
from collections import Counter
import jinja2
import yaml
from orion.logger import SingletonLogger


# Metric config keys interpreted by Orion itself. Single source of truth for
# every place that must tell metric *filters* apart from metric *settings*:
#
# - fan_out entries cannot use them as variable names or direct overrides
#   (expand_fan_out)
# - Matcher query building never sends them to OpenSearch as document filters
#   (get_results, get_agg_metric_query, get_agg_metrics_batch,
#   get_results_batch, discover_field_values)
# - KubeBurnerResults.filtered_datapoints never matches them against local
#   datapoints
#
# Utils.get_metric_data pops the per-metric analysis settings (labels,
# direction, threshold, acceptable_range, timestamp, correlation, context,
# dry_run) before metrics reach any query or the local loader; keeping those
# keys in this set makes the filtering robust even for raw config metrics.
# Any new Orion-interpreted metric key must be added here.
RESERVED_METRIC_CONFIG_KEYS = {
    "acceptable_range", "agg", "context", "correlation", "direction", "dry_run",
    "fan_out", "group_by", "labels", "local_metric_name", "metric_of_interest",
    "name", "not", "threshold", "timestamp", "type",
}


def load_config(config_path: str, input_vars: Dict[str, Any]) -> Dict[str, Any]:
    """Loads config file

    Args:
        config_path (str): file path to config file
        input_vars (Dict[str, Any]): dictionary of input variables

    Returns:
        Dict[str, Any]: dictionary of the config file
    """
    logger = SingletonLogger.get_logger("Orion")
    env_vars = {k.lower(): v for k, v in os.environ.items()}
    env_vars.update(input_vars)
    template_content = load_read_file(config_path, logger)
    rendered_config = render_template(template_content, env_vars, logger)

    # Get the directory of the config file for resolving relative paths
    config_dir = os.path.dirname(os.path.abspath(config_path))

    parent_config = {}
    if "parentConfig" in rendered_config:
        parent_config = load_config_file(
            rendered_config["parentConfig"],
            config_dir,
            env_vars,
            logger
        )

    # Inject test-specific config values into env_vars for metrics template
    # This allows metrics to use providers, payload_sizes, orion_concurrency_levels from config
    metrics_env_vars = env_vars.copy()
    for key in ["providers", "payload_sizes", "orion_concurrency_levels"]:
        if key in rendered_config:
            metrics_env_vars[key] = rendered_config[key]

    parent_metrics = []
    if "metricsFile" in rendered_config:
        parent_metrics = load_config_file(
            rendered_config["metricsFile"],
            config_dir,
            metrics_env_vars,
            logger
        )

    metrics = []
    for test in rendered_config["tests"]:
        test.setdefault("IgnoreGlobal", False)
        test.setdefault("IgnoreGlobalMetrics", False)
        local_config = {}
        local_metrics = {}
        test.setdefault("uuid_field", "uuid")
        test.setdefault("version_field", "ocpVersion")
        if "local_config" in test:
            local_config = load_config_file(test["local_config"], config_dir, env_vars, logger)
            test["metadata"] = merge_configs(test.get("metadata", {}), local_config)
        if "local_metrics" in test:
            local_metrics = load_config_file(test["local_metrics"], config_dir, env_vars, logger)
            test["metrics"] = merge_lists(test.get("metrics", []), local_metrics)
        if parent_config and not test["IgnoreGlobal"]:
            test["metadata"] = merge_configs(test.get("metadata", {}), parent_config)
        if parent_metrics and not test["IgnoreGlobalMetrics"]:
            test["metrics"] = merge_lists(test.get("metrics", []), parent_metrics)

        wildcard_fields = test.get("metadata", {}).get("wildcard", {})
        leading_star_keywords = [
            f for f in wildcard_fields
            if f.endswith(".keyword") and str(wildcard_fields[f]).startswith("*")
        ]
        if leading_star_keywords:
            logger.warning(
                "Test '%s': leading '*' on .keyword wildcard fields is an "
                "anti-pattern (see docs/configuration.md). Found: %s",
                test["name"], leading_star_keywords
            )

        # Expand fan_out metric templates into individual metrics
        test["metrics"] = expand_fan_out(test["metrics"], logger)

        for metric in test["metrics"]:
            metric_name = test["name"] + ":" + metric["name"]
            if "agg" in metric:
                if metric["agg"]["agg_type"] == "percentiles" and "percents" not in metric["agg"]:
                    logger.error(
                        "Metric '%s' in test '%s' has agg_type 'percentiles' "
                        "but no 'percents' list defined in the agg block",
                        metric["name"], test["name"]
                    )
                    sys.exit(1)
                metric_name = f"{metric_name}:{metric['agg']['agg_type']}"
            elif "metric_of_interest" in metric:
                metric_name = f"{metric_name}:{metric['metric_of_interest']}"
            metrics.append(metric_name)
        metric_counts = Counter(metrics)
        duplicated_metrics = [name for name, count in metric_counts.items() if count > 1]
        if duplicated_metrics:
            logger.error("Duplicate metric names in config for test %s, \
please fix metric to avoid unexpected behavior: %s", test["name"], [x.split(":")[1] for x in duplicated_metrics])
            sys.exit(1)
    return rendered_config


def load_ack(ack: str, version: str = None, test_type: str = None) -> Dict[str,Any]:
    """Loads acknowledgment file content, optionally filtering by version and test type.

    Args:
        ack (str): path to the acknowledgment file
        version (str, optional): OCP version to filter by (e.g., "4.22")
        test_type (str, optional): Test type to filter by (e.g., "node-density")

    Returns:
        dict: dictionary of the acknowledgment file, filtered if version/test_type provided
    """
    logger = SingletonLogger.get_logger("Orion")
    template_content = load_read_file(ack, logger)
    try:
        rendered_config = yaml.safe_load(template_content)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("An error occurred: %s", e)
        sys.exit(1)
    # Empty rendered config
    if rendered_config is None:
        return rendered_config
    # Ensure the ack file is properly setup.
    if "ack" not in rendered_config:
        logger.error("Ack file not setup properly")
        sys.exit(1)

    # Filter by version and test type if provided
    if version or test_type:
        filtered_acks = []
        for entry in rendered_config["ack"]:
            # Include entry if:
            # 1. No version/test metadata (backward compatible with old format)
            # 2. Matches provided version (if version provided)
            # 3. Matches provided test_type (if test_type provided)
            entry_version = entry.get("version")
            entry_test = entry.get("test")

            version_match = not version or entry_version == version or entry_version is None
            test_match = not test_type or entry_test == test_type or entry_test is None

            if version_match and test_match:
                filtered_acks.append(entry)

        rendered_config["ack"] = filtered_acks
        if version or test_type:
            logger.debug("Filtered ACK entries: version=%s, test_type=%s, found %d entries",
                        version, test_type, len(filtered_acks))

    return rendered_config


def merge_ack_files(ack_maps: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges multiple ACK file dictionaries into a single ACK map.

    Args:
        ack_maps: List of ACK dictionaries to merge

    Returns:
        dict: Merged ACK dictionary with all entries combined
    """
    logger = SingletonLogger.get_logger("Orion")
    merged_acks = []
    seen_entries = set()

    for ack_map in ack_maps:
        if ack_map and "ack" in ack_map:
            for entry in ack_map["ack"]:
                # Create a unique key for deduplication (uuid + metric)
                entry_key = (entry.get("uuid"), entry.get("metric"))
                if entry_key not in seen_entries:
                    seen_entries.add(entry_key)
                    merged_acks.append(entry)
                else:
                    logger.debug("Skipping duplicate ACK entry: uuid=%s, metric=%s",
                                entry.get("uuid"), entry.get("metric"))

    return {"ack": merged_acks}


def load_config_file(config_file: str,
                    config_dir: str,
                    env_vars: Dict[str, Any],
                    logger: SingletonLogger) -> Dict[str, Any]:
    """Loads parent config file content.

    Args:
        config_file (str): path to the config file
        config_dir (str): directory of the config file
        env_vars (Dict[str, Any]): dictionary of input variables
        logger (SingletonLogger): logger instance
    """
    # Determine if path is absolute or relative
    if os.path.isabs(config_file):
        config_path = config_file
    else:
        # Resolve relative path relative to config file directory
        config_path = os.path.join(config_dir, config_file)
    config_content = load_read_file(config_path, logger)
    # Load YAML content from config file
    # Render with Jinja2 if it contains templates
    return render_template(config_content, env_vars, logger)


def load_read_file(file_path: str, logger: SingletonLogger) -> str:
    """Loads file content.

    Args:
        file_path (str): path to the file
        logger (SingletonLogger): logger instance
    """
    try:
        with open(file_path, "r", encoding="utf-8") as template_file:
            template_content = template_file.read()
            logger.debug("The %s file has successfully loaded", file_path)
            return template_content
    except FileNotFoundError as e:
        logger.error("File %s not found: %s", file_path, e)
        sys.exit(1)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("An error occurred with file %s: %s", file_path, e)
        sys.exit(1)


def render_template(template: str, env_vars: Dict[str, Any], logger: SingletonLogger) -> Dict[str, Any]:
    """Renders a template with Jinja2.

    Args:
        template (str): template to render
        env_vars (Dict[str, Any]): dictionary of input variables
        logger (SingletonLogger): logger instance
    """
    template = jinja2.Template(template, undefined=jinja2.StrictUndefined)
    try:
        rendered_config_yaml = template.render(env_vars)
    except jinja2.exceptions.UndefinedError as e:
        logger.critical("Jinja rendering error: %s, define it through the input-variables flag", e)
        sys.exit(1)
    return yaml.safe_load(rendered_config_yaml)


def merge_configs(config: Dict[str, Any], inherited_config: Dict[str, Any]) -> Dict[str, Any]:
    """Merges two config dictionaries with config taking precedence.

    If a key exists in config, it will be used instead of the same key from
    inherited_config. Keys that only exist in inherited_config will be included.

    Args:
        config (Dict[str, Any]): The primary config dictionary (takes precedence)
        inherited_config (Dict[str, Any]): The inherited config dictionary to merge from

    Returns:
        Dict[str, Any]: Merged dictionary with config values taking precedence
    """
    logger = SingletonLogger.get_logger("Orion")
    if inherited_config is None:
        inherited_config = {}
    if config is None:
        config = {}

    logger.debug(f"config: {config}")
    logger.debug(f"inherited_config: {inherited_config}")
    # Start with a copy of inherited_config
    merged = inherited_config.copy()

    # Iterate through config keys and add them, overriding inherited_config values
    # If a key exists in config, skip adding it from inherited_config (config takes precedence)
    for key in config:
        logger.info("Adding key %s with value %s", key, config[key])
        merged[key] = config[key]

    logger.debug(f"merged config: {merged}")
    return merged

def merge_lists(metrics: List[Any], inherited_metrics: List[Any]) -> List[Any]:
    """Merges two lists with list1 taking precedence.

    Args:
        list1 (List[Any]): The primary list (takes precedence)
        list2 (List[Any]): The inherited list to merge from

    Returns:
        List[Any]: Merged list with list1 values taking precedence
    """
    logger = SingletonLogger.get_logger("Orion")
    if inherited_metrics is None:
        inherited_metrics = []
    if metrics is None:
        metrics = []

    logger.debug(f"metrics: {metrics}")
    logger.debug(f"inherited_metrics: {inherited_metrics}")
    merged = []

    # Iterate through metrics keys and add them, overriding inherited_metrics values
    for m in inherited_metrics:
        found = False
        for metric in metrics:
            if metric["name"] == m["name"]:
                if "metricName" in metric and "metricName" in m and metric["metricName"] == m["metricName"]:
                    logger.info("Use metric in lower level config file %s - %s", m["name"], m["metricName"])
                    found = True
                if "metricName.keyword" in metric and "metricName.keyword" in m and metric["metricName.keyword"] == m["metricName.keyword"]:
                    logger.info("Use metric in lower level config file %s - %s", m["name"], m["metricName.keyword"])
                    found = True
        if not found:
            merged.append(m)
    merged.extend(metrics)

    logger.debug(f"merged metrics: {merged}")
    return merged


def _parse_pull_number(token) -> int:
    """Validate and convert a single pull number token.

    Raises:
        ValueError: if the token is not a positive integer.
    """
    try:
        num = int(token)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid pull number: '{token}'") from exc
    if num < 0:
        raise ValueError(f"invalid pull number: '{token}'")
    return num


def collect_pull_numbers(kwargs: dict, input_vars: dict) -> list:
    """Collect and deduplicate pull numbers from CLI flags and input-vars.

    Zero is filtered out — pullNumber 0 means "periodic" internally.

    Raises:
        ValueError: if any token is non-numeric or negative.
    """
    numbers = set()
    for num in kwargs.get("pull_number", ()):
        parsed = _parse_pull_number(num)
        if parsed > 0:
            numbers.add(parsed)
    for key in ("pull_numbers", "pull_number"):
        if key not in input_vars:
            continue
        val = input_vars[key]
        if isinstance(val, list):
            for v in val:
                parsed = _parse_pull_number(v)
                if parsed > 0:
                    numbers.add(parsed)
        elif isinstance(val, str):
            for part in val.split(","):
                part = part.strip()
                if part:
                    parsed = _parse_pull_number(part)
                    if parsed > 0:
                        numbers.add(parsed)
        else:
            parsed = _parse_pull_number(val)
            if parsed > 0:
                numbers.add(parsed)
    return sorted(numbers)

def expand_fan_out(metrics: List[Dict[str, Any]], logger: SingletonLogger) -> List[Dict[str, Any]]:
    """Expands metrics with fan_out into multiple individual metrics.

    For each metric containing a 'fan_out' key, creates one copy per
    fan_out entry with ${var} placeholders substituted and field overrides applied.
    Metrics without fan_out are passed through unchanged.

    Args:
        metrics (List[Dict[str, Any]]): list of metric definitions
        logger (SingletonLogger): logger instance

    Returns:
        List[Dict[str, Any]]: expanded list of metric definitions
    """
    expanded = []
    for metric in metrics:
        if "fan_out" not in metric:
            expanded.append(metric)
            continue

        fan_out_entries = metric["fan_out"]
        for entry in fan_out_entries:
            reserved_keys = RESERVED_METRIC_CONFIG_KEYS.intersection(entry)
            if reserved_keys:
                logger.error(
                    "%s cannot be used in a fan_out entry for metric template '%s'; "
                    "these are reserved metric configuration keys",
                    ", ".join(sorted(reserved_keys)), metric.get("name", "<unnamed>")
                )
                sys.exit(1)

        metric.pop("fan_out")
        template = metric

        for entry in fan_out_entries:
            new_metric = copy.deepcopy(template)

            # Apply ${var} substitutions in all string values
            _substitute_vars(new_metric, entry)

            # Apply direct field overrides (entry keys matching metric fields)
            for key, value in entry.items():
                if key in new_metric:
                    new_metric[key] = value

            expanded.append(new_metric)

        logger.info("Expanded fan_out metric template into %d metrics", len(fan_out_entries))

    return expanded


def _substitute_vars(obj, variables: Dict[str, str]):
    """Recursively substitutes ${var} placeholders in all string values.

    Args:
        obj: dict or list to process in-place
        variables (Dict[str, str]): variable name to value mapping
    """
    if isinstance(obj, dict):
        for key in obj:
            if isinstance(obj[key], str):
                obj[key] = _replace_placeholders(obj[key], variables)
            elif isinstance(obj[key], (dict, list)):
                _substitute_vars(obj[key], variables)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, str):
                obj[i] = _replace_placeholders(item, variables)
            elif isinstance(item, (dict, list)):
                _substitute_vars(item, variables)


def _replace_placeholders(s: str, variables: Dict[str, str]) -> str:
    """Replaces ${var} patterns in a string with values from variables dict.

    Unmatched placeholders are left as-is.

    Args:
        s (str): string containing ${var} placeholders
        variables (Dict[str, str]): variable name to value mapping

    Returns:
        str: string with placeholders replaced
    """
    def replacer(match):
        var_name = match.group(1)
        if var_name in variables:
            return str(variables[var_name])
        return match.group(0)
    return re.sub(r'\$\{([\w.]+)\}', replacer, s)


def expand_group_by(
    metrics: List[Dict[str, Any]],
    matcher,
    uuids: List[str],
    logger: SingletonLogger,
) -> List[Dict[str, Any]]:
    """Expand metrics containing 'group_by' by discovering distinct values from OpenSearch.

    For each metric with a 'group_by' key, queries OpenSearch for distinct values
    of the specified field, scoped by the metric's other filter fields and the
    given UUIDs. Creates one metric copy per discovered value.

    Args:
        metrics: list of metric definitions
        matcher: Matcher instance with active OpenSearch connection
        uuids: list of UUIDs to scope the discovery query
        logger: logger instance
        timestamp_field: timestamp field name

    Returns:
        Expanded list of metric definitions with group_by resolved.
    """
    expanded = []
    for metric in metrics:
        if "group_by" not in metric:
            expanded.append(metric)
            continue

        group_by_fields = metric.pop("group_by")
        if not isinstance(group_by_fields, list):
            group_by_fields = [group_by_fields]

        if len(group_by_fields) != 1:
            logger.error(
                "group_by currently supports exactly one field, got %d: %s",
                len(group_by_fields), group_by_fields
            )
            sys.exit(1)

        field = group_by_fields[0]
        values = matcher.discover_field_values(metric, field, uuids)

        if not values:
            logger.warning(
                "group_by on field '%s' returned no values for metric template '%s'; "
                "metric will be skipped",
                field, metric.get("name", "<unnamed>")
            )
            continue

        template = metric
        for value in values:
            new_metric = copy.deepcopy(template)
            new_metric[field] = value
            _substitute_vars(new_metric, {field: value})
            expanded.append(new_metric)

        logger.info(
            "Expanded group_by metric template '%s' into %d metrics (field=%s)",
            template.get("name", "<unnamed>"), len(values), field
        )

    return expanded
