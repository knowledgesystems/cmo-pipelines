"""Stage ordering and skip options for the containerized import DAG."""


# Task IDs that may be listed in the skip_tasks param (dry-run support).
SKIPPABLE_TASK_IDS = (
    "clone_live_database_into_standby",
    "import_into_standby_database",
    "create_derived_tables_in_standby_database",
    "transfer_deployment_color",
)


def wire_import(ready, clone, prepare_scaling, scale_up, load, derive, scale_down, transfer, complete):
    ready >> prepare_scaling.as_setup() >> clone >> scale_up.as_setup() >> load >> derive
    # Setup validates configuration without resizing. Teardown can therefore
    # clean up even if the API accepted scale-up but readiness checking failed.
    derive >> scale_down.as_teardown(setups=[prepare_scaling, scale_up], on_failure_fail_dagrun=True)
    # Successful cleanup must never allow a failed import to promote traffic.
    [load, derive, scale_down] >> transfer >> complete
