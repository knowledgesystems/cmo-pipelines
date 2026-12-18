"""Blue/green ClickHouse import of public cancer studies from S3. Infrastructure
tasks run the production import scripts in KubernetesExecutor workers;
validation/import tasks run the cbioportal-core scripts directly."""
from contextlib import contextmanager
from functools import partial
from tempfile import TemporaryDirectory
import json
import logging
import os
import signal
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dags.public_rollout import standby_target

from dags import public_v7_runtime as hgnc
from dags.public_v7_workers import CMO as HGNC_CMO
from dags.containerized_workflow import SKIPPABLE_TASK_IDS, wire_import
from dags import containerized_scaling
from dags.study_sources import (DEFAULT_BUCKET, S3_SOURCES,
                               bucket_mount, parse_study_source, resolve_studies, HGNC_BUCKET, target_buckets, verified_study_directory)

from datetime import datetime, timedelta
from airflow.decorators import dag, task
from airflow.exceptions import AirflowException, AirflowSkipException
from airflow.models.param import Param
from airflow.utils.trigger_rule import TriggerRule
from dags.containerized_workers import CREDS_DIR, K8S_IMAGE_VALIDATE, executor_config

logger = logging.getLogger(__name__)


def _run_and_stream(
    cmd: list[str],
    check: bool = False,
    timeout: int | None = 21600,
    log_path=None,
    **kwargs,
) -> "subprocess.CompletedProcess":
    """Run a command, streaming its stdout/stderr via ``logging`` in real time, then
    return a ``CompletedProcess`` with full captured output for post-hoc inspection.

    Uses two daemon threads to drain stdout and stderr concurrently, which avoids
    deadlocks on pipe buffers while preserving the distinction between the two streams.
    For Python subprocesses the ``-u`` flag is automatically appended so output is
    unbuffered (no long silences during import).
    """
    import subprocess
    import sys as _sys
    import threading

    # If running a Python script, add -u for unbuffered output.
    # Check only the first flag position to avoid matching a path argument.
    if cmd and cmd[0] == _sys.executable and (len(cmd) < 2 or cmd[1] != "-u"):
        cmd = [cmd[0], "-u"] + cmd[1:]

    logger.info("Running: %s", " ".join(str(c) for c in cmd))

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        start_new_session=True,
        **kwargs,
    )

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    def _drain(stream, log_fn, lines):
        for raw in iter(stream.readline, ""):
            line = raw.rstrip("\n\r")
            lines.append(line)
            log_fn("%s", line)
        stream.close()

    t_out = threading.Thread(
        target=_drain, args=(process.stdout, logger.info, stdout_lines), daemon=True
    )
    t_err = threading.Thread(
        target=_drain, args=(process.stderr, logger.warning, stderr_lines), daemon=True
    )
    t_out.start()
    t_err.start()

    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        t_out.join()
        t_err.join()
        raise

    # Readers drain through EOF and close their own streams.
    t_out.join()
    t_err.join()

    rc = process.returncode
    captured_stdout = "\n".join(stdout_lines)
    captured_stderr = "\n".join(stderr_lines)
    logger.info("Exit code: %d", rc)
    if rc != 0:
        logger.warning("stderr was:\n%s", captured_stderr)

    if log_path is not None:
        Path(log_path).write_text(captured_stdout + "\n" + captured_stderr)
    if check and rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)

    return subprocess.CompletedProcess(
        args=cmd,
        returncode=rc,
        stdout=captured_stdout,
        stderr=captured_stderr,
    )

VALIDATE_SCRIPT_PATH = "/scripts/importer/validateStudies.py"
IMPORT_SCRIPT_PATH   = "/scripts/importer/metaImport.py"
SCRIPTS_DIR = "/data/portal-cron/scripts"
IMPORTER = "public"
# Public validation reads genes, cancer types and panels from the live portal.
PUBLIC_PORTAL_URL = "https://www.cbioportal.org"
GET_DB_IN_PROD_SCRIPT       = f"{SCRIPTS_DIR}/get_database_currently_in_production.sh"

# pipelines-credentials has a config set for each of containerized, public, and triage.
# The target name is the key prefix:
#   {target}.application.properties.blue
#   {target}.application.properties.green
#   {target}.clickhouse.sql
# containerized and public also use {target}.manage.properties and
# {target}.color-swap.yaml. Triage uses
# manage_triage_clickhouse_database_update_tools.properties and
# triage-db-color-swap-config.yaml.
def _manage_props_path(env: str) -> str:
    if env == "triage":
        return f"{CREDS_DIR}/manage_triage_clickhouse_database_update_tools.properties"
    return f"{CREDS_DIR}/{env}.manage.properties"


def _color_swap_path(env: str) -> str:
    if env == "triage":
        return f"{CREDS_DIR}/triage-db-color-swap-config.yaml"
    return f"{CREDS_DIR}/{env}.color-swap.yaml"

def _validate_skips(params):
    # Fail fast on typos: a misspelled skip_tasks entry would silently NOT skip
    # its task, which for transfer_deployment_color means an unintended traffic swap.
    skipped = (params or {}).get("skip_tasks") or []
    unknown = set(skipped) - set(SKIPPABLE_TASK_IDS)
    if unknown:
        raise AirflowException(f"skip_tasks contains unknown task ids: {sorted(unknown)}")

    if ("create_derived_tables_in_standby_database" in skipped
            and "import_into_standby_database" not in skipped
            and "transfer_deployment_color" not in skipped):
        raise AirflowException("After importing studies, rebuild derived tables before transferring traffic")


def _hgnc_plan(ti):
    return ti.xcom_pull(task_ids="verify_studies_exist", key="hgnc_plan")


@contextmanager
def _pinned_inputs(target, ti, importing=False):
    plan = _hgnc_plan(ti)
    with hgnc.seeded_references(plan, importing) as refs:
        yield refs, partial(hgnc.selected_input, plan), Path(plan["report_dir"])


@contextmanager
def _standby_environment(target, ti):
    if target == "public_v7":
        plan = _hgnc_plan(ti)
        _, props, _, _ = hgnc.check_plan(plan, "running")
        with TemporaryDirectory(prefix="hgnc-standby-") as tmp:
            yield hgnc.activate(props, plan["target_color"], Path(tmp)), Path(tmp)
    else:
        _activate_standby_properties(target)
        yield None, Path("/tmp")


def _start_write_stage(stage, params, ti):
    _skip_if_requested(stage, params)
    if params["target"] == "public_v7" and stage == _first_write_stage(params):
        hgnc.begin(_hgnc_plan(ti))
        ti.xcom_push(key="hgnc_began", value=True)


def _first_write_stage(params):
    skipped = params.get("skip_tasks") or []
    return next((stage for stage in SKIPPABLE_TASK_IDS if stage not in skipped), None)


def _run_management_script(script, target):
    env = os.environ.copy()
    env.pop("AWS_ROLE_ARN", None)
    env.pop("AWS_WEB_IDENTITY_TOKEN_FILE", None)
    config_path = _color_swap_path(target)
    if script == "airflow-transfer-deployment.sh" and target == "public":
        import shlex
        import yaml

        with open(config_path) as config_file:
            config = yaml.safe_load(config_file)
        Path(config["temp_dir_path"]).mkdir(parents=True, exist_ok=True)
        checkout = Path(config["ks_k8s_depl_repo_dirpath"])
        checkout.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="public-switch-key-") as key_dir:
            key = Path(key_dir) / "id_ed25519"
            shutil.copyfile("/var/run/airflow-git/id_ed25519", key)
            key.chmod(0o600)
            env["GIT_SSH_COMMAND"] = (f"ssh -i {shlex.quote(str(key))} -o IdentitiesOnly=yes "
                                      "-o UserKnownHostsFile=/var/run/airflow-git/known_hosts "
                                      "-o StrictHostKeyChecking=yes")
            _run_and_stream(["git", "clone", "--branch", "master", "--single-branch",
                             "git@github.com:knowledgesystems/knowledgesystems-k8s-deployment.git",
                             str(checkout)], check=True, env=env)
            for name, value in (("user.name", "cbioportalpipelines"),
                                ("user.email", "cbioportalpipelines@users.noreply.github.com")):
                _run_and_stream(["git", "-C", str(checkout), "config", name, value], check=True, env=env)
            _run_and_stream([f"{SCRIPTS_DIR}/{script}", SCRIPTS_DIR, _manage_props_path(target),
                             config_path], check=True, timeout=None, env=env)
        return
    _run_and_stream([f"{SCRIPTS_DIR}/{script}", SCRIPTS_DIR, _manage_props_path(target),
                     config_path], check=True, timeout=None, env=env)


def _skip_if_requested(task_id: str, params: dict | None) -> None:
    if task_id in ((params or {}).get("skip_tasks") or []):
        raise AirflowSkipException(f"{task_id} listed in skip_tasks - skipping")


def _study_data_path(study_id: str) -> str | None:
    """Read a study directory or archive at its bucket root. None if absent."""
    import pathlib
    import tarfile
    import tempfile
    import shutil

    bucket, study_id = parse_study_source(study_id)
    mount = bucket_mount(bucket)
    mount_tar = mount / f"{study_id}.tar.gz"
    mount_dir = mount / study_id

    if mount_dir.is_dir():
        return verified_study_directory(mount_dir, study_id)

    if mount_tar.is_file():
        tmp = tempfile.mkdtemp(prefix=f"{study_id}_")
        try:
            with tarfile.open(str(mount_tar), mode="r:gz") as tf:
                tf.extractall(tmp)

            # flatten single top-level dir
            entries = list(pathlib.Path(tmp).iterdir())
            if len(entries) == 1 and entries[0].is_dir():
                inner = entries[0]
                for child in inner.iterdir():
                    child.rename(pathlib.Path(tmp) / child.name)
                inner.rmdir()

            return verified_study_directory(tmp, study_id)
        except Exception as e:
            logger.error("Failed to extract %s: %s", mount_tar, e)
            shutil.rmtree(tmp, ignore_errors=True)
            return None

    logger.error("Study '%s' not found at %s (neither .tar.gz nor directory)", study_id, mount)
    return None


def _script(script_name: str, *args: object, source_automation_env: bool = False) -> str:
    """Builds a ``{SCRIPTS_DIR}/{script} {args...}`` command, mirroring import_base._script."""
    parts = [f"{SCRIPTS_DIR}/{script_name}"]
    parts.extend(str(arg) for arg in args)
    cmd = " ".join(parts)
    if source_automation_env:
        return f"source {SCRIPTS_DIR}/automation-environment.sh && {cmd}"
    return cmd


def _load_properties(path: str) -> dict[str, str]:
    """Parse a simple key=value properties file (comments and blank lines ignored)."""
    props: dict[str, str] = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            props[key.strip()] = value.strip()
    return props


_DEFAULT_ARGS = {
    "owner": "airflow",
    "depends_on_past": False,
    "email_on_failure": True,
    "email_on_retry": False,
    "retries": 0,
    "retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(hours=24),
}


def _activate_standby_properties(env: str) -> str:
    """Determine the standby color for the given environment ('containerized',
    'public', or 'triage') and copy the matching application.properties + derived-table SQL into
    /tmp, pointing PORTAL_HOME and the CLICKHOUSE_* env vars at the standby database.

    Calls get_database_currently_in_production.sh from the cbioportal-core scripts
    (available at /scripts/clickhouse_import_support/ in the core image).

    Returns the standby color string ('blue' or 'green').
    """
    import shutil
    manage_props_path = _manage_props_path(env)
    # The core image has cbioportal-core scripts at /scripts/clickhouse_import_support/
    result = _run_and_stream([
        "/scripts/clickhouse_import_support/get_database_currently_in_production.sh",
        manage_props_path,
    ], timeout=120)
    if result.returncode != 0:
        raise Exception(f"get_database_currently_in_production failed (exit {result.returncode})")
    ch_props = _load_properties(manage_props_path)
    live_db = result.stdout.strip().split(':', 1)[0].strip()
    blue_db = ch_props['clickhouse_blue_database_name']
    green_db = ch_props['clickhouse_green_database_name']
    live_db = {'blue': blue_db, 'green': green_db}.get(live_db, live_db)
    if blue_db == green_db or live_db not in (blue_db, green_db):
        raise AirflowException('Management returned an unknown or ambiguous production database')
    live_color = 'blue' if live_db == blue_db else 'green'
    standby_color = "green" if live_color == "blue" else "blue"
    src_path = f"{CREDS_DIR}/{env}.application.properties.{standby_color}"
    if env == 'public':
        if (ch_props.get('portal_database_name') != 'public'
                or ch_props.get('clickhouse_update_management_database') != 'publicdb_update_management_database'
                or blue_db != 'cbioportal_public_blue' or green_db != 'cbioportal_public_green'):
            raise AirflowException('Public management configuration targets unexpected databases')
        standby_target(ch_props, result.stdout, _load_properties(src_path))
    dest_path = "/tmp/application.properties"
    shutil.copy(src_path, dest_path)
    shutil.copy(f"{CREDS_DIR}/{env}.clickhouse.sql", "/tmp/clickhouse.sql")
    os.environ["PORTAL_HOME"] = "/tmp"

    # Point the derive-tables clickhouse client at the standby database.
    # rebuild_derived_tables.py reads CLICKHOUSE_* env vars; a fixed value would
    # ignore the blue/green color, so derive them from the manage properties here.
    standby_db = ch_props[f"clickhouse_{standby_color}_database_name"]
    os.environ["CLICKHOUSE_HOST"] = ch_props["clickhouse_server_host_name"]
    os.environ["CLICKHOUSE_NATIVE_PORT"] = ch_props["clickhouse_server_port"]
    os.environ["CLICKHOUSE_USER"] = ch_props["clickhouse_server_username"]
    os.environ["CLICKHOUSE_PASSWORD"] = ch_props["clickhouse_server_password"]
    os.environ["CLICKHOUSE_DB"] = standby_db
    logging.info(
        "=== TARGET ENVIRONMENT: %s | live=%s standby=%s | standby db=%s ===",
        env, live_color, standby_color, standby_db,
    )
    return standby_color


@dag(
    dag_id="import_containerized_dag",
    default_args=_DEFAULT_ARGS,
    start_date=datetime(2026, 1, 1),
    schedule=None,  # trigger-only: a run swaps production traffic
    catchup=False,
    is_paused_upon_creation=True,
    max_active_runs=1,
    render_template_as_native_obj=True,
    params={
        "target": Param(
            "public",
            type="string",
            enum=["containerized", "public", "public_v7", "triage"],
            values_display={
                "containerized": "Containerized test",
                "public": "Public",
                "public_v7": "HGNC preview",
                "triage": "Triage",
            },
            description="Choose the portal to update. Selecting Public promotes the import to www.cbioportal.org when the traffic transfer runs.",
            title="Target",
        ),
        "cancer_study_ids": Param(
            [],
            type="array",
            items={"type": "string"},
            description=f"Enter one study ID per line. HGNC reads the root of {HGNC_BUCKET}. Other targets resolve IDs at the selected bucket roots.",
            title="Studies to Import",
        ),
        "buckets": Param(
            [],
            type=["null", "array"],
            examples=list(S3_SOURCES),
            items={"type": "string", "enum": list(S3_SOURCES)},
            uniqueItems=True,
            description=f"Leave empty for the target default: HGNC uses {HGNC_BUCKET}; public, triage, and test use {DEFAULT_BUCKET}. Select buckets here to override the default.",
            title="Buckets to Search (defaults by target)",
        ),
        "skip_tasks": Param(
            [],
            type=["null", "array"],
            examples=list(SKIPPABLE_TASK_IDS),
            description=(
                "Task IDs to skip this run (dry-run support). Skipping "
                "transfer_deployment_color imports into the standby database without "
                "swapping production traffic; the run then finishes in the 'abandoned' "
                "management state so the next run re-clones the standby database."
            ),
            title="Skip Tasks",
        ),
    },
)
def import_containerized_dag():
    @task(executor_config=executor_config("infra"))
    def verify_studies_exist(study_ids: list[str], params: dict | None = None, ti=None, dag_run=None) -> list[str]:
        """Resolve every requested study at a selected bucket's root or fail."""

        target = params["target"]
        conf = (dag_run.conf or {}) if dag_run else {}
        if conf.get("rollout_manifest_key") or conf.get("rollout_manifest_sha256"):
            raise AirflowException("Remove the retired rollout manifest inputs before triggering this DAG")
        if "database" in conf:
            raise AirflowException("Use target instead of database on import_containerized_dag")
        _validate_skips(params)
        buckets = target_buckets(target, params.get("buckets"))
        logging.info("Searching bucket roots: %s", buckets)

        # render_template_as_native_obj may render the array Param as its string repr
        if isinstance(study_ids, str):
            import ast
            try:
                study_ids = json.loads(study_ids)
            except (json.JSONDecodeError, ValueError):
                study_ids = ast.literal_eval(study_ids)
        if (params or {}).get('study_prefix'):
            raise AirflowException('Subdirectory imports are unsupported; place studies at the bucket root')
        if target == "public_v7":
            plan = hgnc.prepare(study_ids, dag_run.run_id, K8S_IMAGE_VALIDATE, HGNC_CMO)
            ti.xcom_push(key="hgnc_plan", value=plan)
            return list(plan["studies"])
        return resolve_studies(study_ids, buckets)

    @task(executor_config=executor_config("infra"))
    def verify_cluster_state(params=None, ti=None):
        if params["target"] == "public_v7":
            return hgnc.verify_portal(_hgnc_plan(ti))
        _run_management_script("airflow-verify-management.sh", params["target"])

    @task(executor_config=executor_config("infra", do_not_disrupt=True))
    def clone_live_database_into_standby(params=None, ti=None):
        stage = "clone_live_database_into_standby"
        _start_write_stage(stage, params, ti)
        if params["target"] == "public_v7":
            return hgnc.clone(_hgnc_plan(ti))
        importer = "triage" if params["target"] == "triage" else IMPORTER
        _run_and_stream([f"{SCRIPTS_DIR}/airflow-clone-db.sh", importer,
                         SCRIPTS_DIR, _manage_props_path(params["target"])], check=True, timeout=None)

    @task(executor_config=executor_config("validate"))
    def pull_and_validate_study(study_id: str, params: dict | None = None, ti=None) -> str | None:
        import pathlib

        if params["target"] == "public_v7":
            with _pinned_inputs(params["target"], ti) as (refs, open_study, reports):
                name = parse_study_source(study_id)[1]
                log_dir = reports / (name + ".validation")
                log_dir.mkdir(parents=True, exist_ok=True)
                with open_study(study_id) as study:
                    result = _run_and_stream(
                        [sys.executable, str(Path(IMPORT_SCRIPT_PATH).parent / "validateData.py"),
                         "-s", str(study), "-p", str(refs), "--html", str(log_dir / "report.html"), "-v"],
                        log_path=reports / (name + ".validation.log"))
            if result.returncode not in (0, 3):
                raise AirflowException(f"Selected study {study_id} failed pinned validation: {result.returncode}")
            return study_id

        strict = params["target"] == "public"
        try:
            local_dir = _study_data_path(study_id)
            if local_dir is None:
                if strict:
                    raise AirflowException(f"Selected study {study_id} was not found")
                return None

            log_dir = f"/tmp/validate_logs/{parse_study_source(study_id)[1]}"
            os.makedirs(log_dir, exist_ok=True)
            # Other targets have no reachable portal to check references against.
            # TODO: map each target to its validation portal in code, not as an Airflow param.
            # TODO: until then, triage and containerized skip reference checks (-n).
            portal_args = ["-u", PUBLIC_PORTAL_URL] if strict else ["-n"]
            result = _run_and_stream(
                [sys.executable, VALIDATE_SCRIPT_PATH, "-l", local_dir, *portal_args, "-html", log_dir],
            )
            for log_file in pathlib.Path(log_dir).glob("log-validate-studies-*.txt"):
                logging.info("=== Validation log: %s ===\n%s", log_file.name, log_file.read_text())
            if result.returncode not in (0, 3):
                logging.error("Validation failed for %s (exit %d)", study_id, result.returncode)
                if strict:
                    raise AirflowException(f"Selected study {study_id} failed validation: {result.returncode}")
                return None
            return study_id
        except AirflowException:
            raise
        except Exception as e:
            logging.error("Validation failed for %s: %s", study_id, e)
            if strict:
                raise AirflowException(f"Selected study {study_id} failed validation: {e}") from e
            return None

    @task(executor_config=executor_config("infra"))
    def collect_valid_studies(results: list, params: dict | None = None, ti=None) -> list[str]:
        if params["target"] == "public_v7":
            expected = _hgnc_plan(ti)["studies"]
            results = list(results or [])
            if not results or len(results) != len(expected) or set(results) != set(expected):
                raise AirflowException("Every selected public study must pass validation")
            return results
        if params["target"] == "public":
            results = list(results or [])
            if not results or any(study_id is None for study_id in results):
                raise AirflowException("Every selected public study must pass validation")
            return results
        valid = [sid for sid in (results or []) if sid is not None]
        if not valid:
            # Fail (not skip): downstream tasks use NONE_FAILED so that explicit
            # skip_tasks skips flow through them — a skip here would let
            # transfer_deployment_color swap traffic onto an unmodified clone.
            raise AirflowException("No studies passed validation")
        logging.info("Studies passing validation: %s", valid)
        return valid

    @task(executor_config=executor_config("import", do_not_disrupt=True))
    def import_into_standby_database(valid_studies: list[str], params: dict | None = None, ti=None):
        _start_write_stage("import_into_standby_database", params, ti)
        if params["target"] == "public_v7":
            with _pinned_inputs(params["target"], ti, importing=True) as (refs, open_study, reports):
                with _standby_environment(params["target"], ti) as (env, _):
                    for study_id in valid_studies:
                        with open_study(study_id) as study:
                            result = _run_and_stream([
                                sys.executable, IMPORT_SCRIPT_PATH, "-s", str(study), "-p", str(refs),
                                "-o", "--no-derive-tables"], env=env,
                                log_path=reports / (study_id + ".import.log") if reports else None)
                            if result.returncode:
                                raise AirflowException(f"Validator-passing study failed import: {study_id} (exit {result.returncode})")
            return
        _activate_standby_properties(params["target"])
        if not valid_studies:
            logging.info("No valid studies to import — exiting.")
            return

        failed = []
        for study_id in valid_studies:
            local_dir = _study_data_path(study_id)
            if local_dir is None:
                failed.append(study_id)
                continue

            result = _run_and_stream(
                [sys.executable, IMPORT_SCRIPT_PATH,
                 "-s", local_dir,
                 "-n",
                 "-o",
                 "--no-derive-tables"],
            )
            if result.returncode != 0:
                logging.error("Import failed for %s (exit %d)", study_id, result.returncode)
                failed.append(study_id)

        if failed:
            raise Exception(f"Import failed for {len(failed)} study/studies: {failed}")

    @task(executor_config=executor_config("import", do_not_disrupt=True), trigger_rule=TriggerRule.NONE_FAILED)
    def create_derived_tables_in_standby_database(valid_studies: list[str], params: dict | None = None, ti=None):
        _start_write_stage("create_derived_tables_in_standby_database", params, ti)
        reports = Path(_hgnc_plan(ti)["report_dir"]) if params["target"] == "public_v7" else None
        with _standby_environment(params["target"], ti) as (env, directory):
            rebuild = _run_and_stream(
                [sys.executable, IMPORT_SCRIPT_PATH, "derive-tables",
                 "--derived-table-sql", str(directory / "clickhouse.sql")],
                env=env, log_path=reports / "derived.log" if reports else None,
            )
            if rebuild.returncode != 0:
                raise Exception(f"Derived table rebuild failed (exit {rebuild.returncode})")

            if "import_into_standby_database" in (params.get("skip_tasks") or []):
                return
            study_ids = [parse_study_source(selection)[1] for selection in valid_studies]
            if not study_ids:
                raise AirflowException("Expected imported study IDs after rebuilding derived tables")
            importer = Path(IMPORT_SCRIPT_PATH).with_name("cbioportalImporter.py")
            result = _run_and_stream([
                sys.executable, str(importer), "make-studies-available", "-ids", ",".join(study_ids),
            ], env=env, log_path=reports / "availability.log" if reports else None)
            if result.returncode:
                raise AirflowException(f"Failed to mark studies available on standby (exit {result.returncode})")

    @task(executor_config=executor_config("infra"), trigger_rule=TriggerRule.NONE_FAILED)
    def prepare_clickhouse_scaling(params=None):
        if containerized_scaling.scaling_needed(params):
            return containerized_scaling.prepare_scaling(params["target"])

    @task(executor_config=executor_config("infra", do_not_disrupt=True), trigger_rule=TriggerRule.NONE_FAILED)
    def scale_clickhouse_up(ti=None):
        plan = ti.xcom_pull(task_ids="prepare_clickhouse_scaling")
        if plan:
            # Record intent before the API call: a timeout can follow an accepted
            # request, so cleanup must also run when this task fails.
            ti.xcom_push(key="scaling_requested", value=True)
            containerized_scaling.scale(plan, large=True)

    @task(executor_config=executor_config("infra"), retries=2)
    def scale_clickhouse_down(ti=None):
        plan = ti.xcom_pull(task_ids="prepare_clickhouse_scaling")
        requested = ti.xcom_pull(task_ids="scale_clickhouse_up", key="scaling_requested")
        if plan and requested:
            containerized_scaling.scale(plan, large=False)

    @task(executor_config=executor_config("switch"), trigger_rule=TriggerRule.NONE_FAILED)
    def transfer_deployment_color(params=None, ti=None):
        _start_write_stage("transfer_deployment_color", params, ti)
        if params["target"] == "public_v7":
            return hgnc.transfer(_hgnc_plan(ti))
        _run_management_script("airflow-transfer-deployment.sh", params["target"])

    @task(executor_config=executor_config("infra"), trigger_rule=TriggerRule.NONE_FAILED)
    def finalize_import_state(ti=None, params: dict | None = None):
        """Set the management DB end state: 'complete' only if production traffic was
        actually swapped, otherwise 'abandoned' so the next run re-clones standby."""
        transfer_state = ti.get_dagrun().get_task_instance("transfer_deployment_color").state
        if params["target"] == "public_v7":
            if _first_write_stage(params) is None:
                return
            if transfer_state == "success":
                return hgnc.complete(_hgnc_plan(ti))
            return hgnc.abandon(_hgnc_plan(ti))
        state = "complete" if transfer_state == "success" else "abandoned"
        logging.info(
            "transfer_deployment_color finished in state %r -> setting update process state %r",
            transfer_state, state,
        )
        _run_and_stream(
            ["bash", "-c", _script(
                "set_update_process_state.sh",
                _manage_props_path(params["target"]),
                state,
                source_automation_env=True,
            )],
            check=True,
        )

        if state == "complete":
            target = params["target"]
            _run_and_stream(
                ["bash", "-c", "unset AWS_ROLE_ARN AWS_WEB_IDENTITY_TOKEN_FILE; " + _script(
                    "airflow-verify-management.sh", SCRIPTS_DIR, _manage_props_path(target),
                    _color_swap_path(target))],
                check=True,
            )

    @task(executor_config=executor_config("infra"), trigger_rule=TriggerRule.ALL_DONE)
    def report_failure(ti=None, params: dict | None = None):
        """Report upstream failures without resetting another import's state."""
        run = ti.get_dagrun()
        instances = run.get_task_instances()
        if not any(instance.state in ("failed", "upstream_failed") for instance in instances):
            return

        clone = run.get_task_instance("clone_live_database_into_standby")
        transfer = run.get_task_instance("transfer_deployment_color")
        if params["target"] == "public_v7":
            plan = _hgnc_plan(ti)
            if plan:
                first = _first_write_stage(params)
                hgnc.failure_cleanup(
                    plan, began=first and ti.xcom_pull(task_ids=first, key="hgnc_began"),
                    transfer_started=transfer and transfer.state not in
                    (None, "upstream_failed", "skipped", "scheduled", "queued"),
                )
            raise AirflowException("One or more HGNC import tasks failed")
        # A failed transfer may already have changed ingress. Only release our
        # clone when Airflow confirms the transfer never executed.
        if clone and clone.state == "success" and transfer and transfer.state in ("skipped", "upstream_failed"):
            _run_and_stream(
                ["bash", "-c", _script(
                    "set_update_process_state.sh",
                    _manage_props_path(params["target"]),
                    "abandoned",
                    source_automation_env=True,
                )],
                check=True,
            )
        else:
            logging.error("Import state left unchanged; check clone and transfer state manually")
        raise AirflowException("One or more import tasks failed")

    t_found_studies  = verify_studies_exist("{{ params.cancer_study_ids }}")
    t_pull_and_validate = pull_and_validate_study.partial().expand(study_id=t_found_studies)
    t_collect_valid  = collect_valid_studies(t_pull_and_validate)
    t_prepare_scaling = prepare_clickhouse_scaling()
    t_scale_up = scale_clickhouse_up()
    t_scale_down = scale_clickhouse_down()
    t_import         = import_into_standby_database(t_collect_valid)
    t_create_derived_tables = create_derived_tables_in_standby_database(t_collect_valid)
    t_finalize       = finalize_import_state()
    t_report_failure = report_failure()

    t_verify_cluster_state = verify_cluster_state()
    t_clone_live_database = clone_live_database_into_standby()
    t_transfer_deployment_color = transfer_deployment_color()
    t_found_studies >> t_verify_cluster_state >> t_pull_and_validate
    wire_import(t_collect_valid, t_clone_live_database, t_prepare_scaling, t_scale_up,
                t_import, t_create_derived_tables, t_scale_down,
                t_transfer_deployment_color, t_finalize)

    [
        t_found_studies,
        t_verify_cluster_state,
        t_clone_live_database,
        t_pull_and_validate,
        t_collect_valid,
        t_scale_down,
        t_import,
        t_create_derived_tables,
        t_transfer_deployment_color,
        t_finalize,
    ] >> t_report_failure


import_containerized_dag()
