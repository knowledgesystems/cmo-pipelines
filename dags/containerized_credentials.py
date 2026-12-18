"""Mounted credentials shared by the containerized import tasks."""


CREDS_DIR = "/data/portal-cron/pipelines-credentials"


def manage_props_path(env: str) -> str:
    if env == "triage":
        return f"{CREDS_DIR}/manage_triage_clickhouse_database_update_tools.properties"
    return f"{CREDS_DIR}/{env}.manage.properties"


def load_properties(path: str) -> dict[str, str]:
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
