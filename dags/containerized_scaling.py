"""Use the shared ClickHouse scaler from the same checkout as the DAG."""

from functools import partial
import hashlib
import json
import logging
from pathlib import Path
import runpy

from dags.containerized_credentials import CREDS_DIR, load_properties, manage_props_path


SCALER = Path(__file__).resolve().parents[1] / "import-scripts/scale_clickhouse_service.py"
CONFIG = Path(CREDS_DIR) / "scale_clickhouse_service_config.json"
CLUSTER_QUERY = (
    "SELECT hostName() AS host FROM clusterAllReplicas('default', system.one) "
    "SETTINGS skip_unavailable_shards=0 FORMAT JSONEachRow"
)
HEAVY_TASKS = {"import_into_standby_database", "create_derived_tables_in_standby_database"}


def scaling_needed(params):
    return bool(HEAVY_TASKS - set(params.get("skip_tasks") or []))


def _configuration(target, large):
    scaler = runpy.run_path(str(SCALER))
    contents = CONFIG.read_bytes()
    config = json.loads(contents)
    # A two-replica replacement took nine minutes before both hosts were stable.
    argv = [str(CONFIG), "-d", target, "--large" if large else "--small", "--max-wait-seconds", "900"]
    args = scaler["make_parser"]().parse_args(argv)
    scaler["validate_args_or_exit"](config, args)
    service = config["database_to_clickhouse_service_map"][target]
    # Validate both sizes before changing capacity. Preview/test targets must
    # have their own explicit mapping; never assume they use Public's service.
    for size in ("small", "large"):
        for field in ("replica_count", "replica_memory_gb"):
            value = config[f"clickhouse_service_to_{size}_{field}_map"][service]
            if type(value) is not int or value <= 0:
                raise ValueError(f"Invalid {size} {field} for {target}")
    plan = {
        "target": target,
        "service_id": config["clickhouse_service_to_id_map"][service],
        "config_sha256": hashlib.sha256(contents).hexdigest(),
    }
    return scaler, config, args, plan


def prepare_scaling(target):
    plan = _configuration(target, large=True)[3]
    # Validate the mounted credentials before cloning. Keep them out of XCom.
    _connection(target)
    return plan


def _connection(target):
    props = load_properties(manage_props_path(target))
    host = props.get("clickhouse_server_host_name")
    user = props.get("clickhouse_server_username")
    password = props.get("clickhouse_server_password")
    if not (host and user and password):
        raise ValueError(f"Missing ClickHouse connection properties for {target}")
    return f"https://{host}:8443/", (user, password)


def _check_cluster(target, hosts, timeout):
    """A retiring host can still refuse distributed queries after memory stabilizes."""
    import requests

    url, auth = _connection(target)
    try:
        response = requests.post(
            url, data=CLUSTER_QUERY, auth=auth, timeout=timeout,
            params={"wait_end_of_query": 1}, allow_redirects=False,
        )
        if response.status_code != 200:
            logging.warning("ClickHouse cluster query for %s returned HTTP %s", target, response.status_code)
            return False
        # A streamed HTTP 200 can contain both expected hosts followed by an
        # exception. Require the entire response to match, including row count.
        rows = [json.loads(line) for line in response.text.splitlines()]
    except (requests.RequestException, ValueError) as error:
        logging.warning("ClickHouse cluster query failed for %s (%s)", target, type(error).__name__)
        return False
    if len(rows) != len(hosts) or not all({"host": host} in rows for host in hosts):
        logging.warning("ClickHouse cluster query for %s did not confirm exactly %s", target, sorted(hosts))
        return False
    return True


def _log_replicas(scaler, config, args, phase, rows=None):
    import requests

    service = config["database_to_clickhouse_service_map"][args.database]
    direction = "up" if args.large else "down"
    target = scaler["find_service_parameters"](config, args)
    # A failed diagnostic request must never prevent scale-down.
    try:
        capacity = scaler["current_capacity"](config, args)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        capacity = "unavailable"
    try:
        if rows is None:
            rows = scaler["replica_memory"](config, args, timeout=30)
        memory = ", ".join(sorted(f"{row['host']}={int(row['value']) / 2**30:.2f} GiB" for row in rows))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        memory = ""
    logging.info(
        "ClickHouse %s %s scale-%s | target %s x %s GiB | Cloud: %s | max_server_memory_usage: %s",
        service, phase, direction, target["replica_count"], target["memory_gb"], capacity, memory or "unavailable",
    )


def scale(plan, large):
    # A Secret update must not redirect cleanup to a different service or size.
    scaler, config, args, current = _configuration(plan["target"], large)
    if current != plan:
        raise RuntimeError("ClickHouse scaling configuration changed during the run; reconcile capacity manually")
    _log_replicas(scaler, config, args, "before")
    # Resolve SQL credentials inside the poll so a missing file cannot stop
    # cleanup from requesting the smaller size.
    ready = scaler["scale_service"](config, args, check_cluster=partial(_check_cluster, plan["target"]))
    _log_replicas(scaler, config, args, "after", ready)
