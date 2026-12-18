"""Use the shared ClickHouse scaler from the same checkout as the DAG."""

import hashlib
import json
from pathlib import Path
import runpy


SCALER = Path(__file__).resolve().parents[1] / "import-scripts/scale_clickhouse_service.py"
CONFIG = Path("/data/portal-cron/pipelines-credentials/scale_clickhouse_service_config.json")
HEAVY_TASKS = {"import_into_standby_database", "create_derived_tables_in_standby_database"}


def scaling_needed(params):
    return bool(HEAVY_TASKS - set(params.get("skip_tasks") or []))


def _configuration(target, large):
    scaler = runpy.run_path(str(SCALER))
    contents = CONFIG.read_bytes()
    config = json.loads(contents)
    argv = [str(CONFIG), "-d", target, "--large" if large else "--small"]
    if not large:
        argv += ["--max-wait-seconds", "0"]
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
    return _configuration(target, large=True)[3]


def scale(plan, large):
    # A Secret update must not redirect cleanup to a different service or size.
    scaler, config, args, current = _configuration(plan["target"], large)
    if current != plan:
        raise RuntimeError("ClickHouse scaling configuration changed during the run; reconcile capacity manually")
    scaler["scale_service"](config, args)
