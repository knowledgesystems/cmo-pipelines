#!/bin/bash

# Script for running arbitrary import
# Consists of the following:
# - Import of cancer types
# - Import from relevant column in spreadsheet

PORTAL_DATABASE="$1"
PORTAL_SCRIPTS_DIRECTORY="$2"
MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH="$3"
NOTIFICATION_FILE="$4"
if [ -z "$PORTAL_SCRIPTS_DIRECTORY" ]; then
    PORTAL_SCRIPTS_DIRECTORY="/data/portal-cron/scripts"
fi
AUTOMATION_ENV_SCRIPT_FILEPATH="${PORTAL_SCRIPTS_DIRECTORY}/automation-environment.sh"
if [ ! -f "$AUTOMATION_ENV_SCRIPT_FILEPATH" ] ; then
    echo "$(date): Unable to locate $AUTOMATION_ENV_SCRIPT_FILEPATH, exiting..."
    exit 1
fi
source "$AUTOMATION_ENV_SCRIPT_FILEPATH"

SCALE_CLICKHOUSE_CONFIG_FILEPATH="/data/portal-cron/pipelines-credentials/scale_clickhouse_service_config.json"

function scale_clickhouse_up() {
    # Scale clickhouse up before the import
    ${PORTAL_SCRIPTS_DIRECTORY}/scale_clickhouse_service.py ${SCALE_CLICKHOUSE_CONFIG_FILEPATH} -d ${PORTAL_DATABASE} --large
}

function scale_clickhouse_down() {
    # Scale clickhouse back down if the import process has failed
    ${PORTAL_SCRIPTS_DIRECTORY}/scale_clickhouse_service.py ${SCALE_CLICKHOUSE_CONFIG_FILEPATH} -d ${PORTAL_DATABASE} --small -w 0
}

# Set needed paths/filenames for import
case "$PORTAL_DATABASE" in
  triage)
    TMP_DIR_NAME="import-cron-triage"
    IMPORTER_NAME="triage"
    LOG_FILE_NAME="triage-importer.log"
    PORTAL_NAME="triage-portal"
    ONCOTREE_VERSION="oncotree_candidate_release"
    TRANSCRIPT_OVERRIDES_SOURCE="uniprot"
    ;;
  public)
    TMP_DIR_NAME="import-cron-public"
    IMPORTER_NAME="public"
    LOG_FILE_NAME="public-importer.log"
    PORTAL_NAME="public-portal"
    ONCOTREE_VERSION="oncotree_latest_stable"
    TRANSCRIPT_OVERRIDES_SOURCE="uniprot"
    ;;
  genie)
    TMP_DIR_NAME="import-cron-genie"
    IMPORTER_NAME="genie"
    LOG_FILE_NAME="genie-importer.log"
    PORTAL_NAME="genie-portal"
    ONCOTREE_VERSION="oncotree_2019_12_01"
    TRANSCRIPT_OVERRIDES_SOURCE="uniprot"
    ;;
  msk)
    TMP_DIR_NAME="import-cron-msk-cmo"
    IMPORTER_NAME="msk"
    LOG_FILE_NAME="msk-cmo-importer.log"
    PORTAL_NAME="msk-automation-portal"
    ONCOTREE_VERSION="oncotree_candidate_release"
    TRANSCRIPT_OVERRIDES_SOURCE="mskcc"
    ;;
  *)
    echo "Unsupported portal database: $PORTAL_DATABASE" >&2
    exit 1
    ;;
esac

# Get the current production database color
GET_DB_IN_PROD_SCRIPT_FILEPATH="${PORTAL_SCRIPTS_DIRECTORY}/get_database_currently_in_production.sh"
current_production_database_color=$(sh "$GET_DB_IN_PROD_SCRIPT_FILEPATH" "$MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH")
destination_database_color="unset"
if [ ${current_production_database_color:0:4} == "blue" ] ; then
    destination_database_color="green"
fi
if [ ${current_production_database_color:0:5} == "green" ] ; then
    destination_database_color="blue"
fi
if [ "$destination_database_color" == "unset" ] ; then
    echo "Error during determination of the destination database color" >&2
    exit 1
fi

# eg. genie-importer-blue.jar
IMPORTER_JAR_FILENAME="/data/portal-cron/lib/${IMPORTER_NAME}-importer-${destination_database_color}.jar"

tmp="${PORTAL_HOME}/tmp/${TMP_DIR_NAME}"
JAVA_IMPORTER_ARGS="$JAVA_SSL_ARGS -Dspring.profiles.active=dbcp -Djava.io.tmpdir=$tmp -Dlog4j.appender.a.File=/data/portal-cron/logs/$LOG_FILE_NAME -ea -cp $IMPORTER_JAR_FILENAME org.mskcc.cbio.importer.Admin"

# Set up a temp notification file
# After the importer runs with --notification-file, it will write to this file describing the number of studies updated / removed / had import errors
# The notification contents are emitted to stdout so Airflow logs contain them.
# A subsequent Airflow task links to the import_sql log in Slack.

# Ensure temp directory exists for mktemp and importer tmpdir
if ! mkdir -p "$tmp"; then
    echo "Error: could not create tmp directory '$tmp'" >&2
    exit 1
fi

if [ -n "$NOTIFICATION_FILE" ]; then
    notification_file="$NOTIFICATION_FILE"
    mkdir -p "$(dirname "$notification_file")"
else
    now=$(date "+%Y-%m-%d-%H-%M-%S")
    prefix="${PORTAL_DATABASE}-portal-update-notification"
    notification_file=$(mktemp "$tmp/$prefix.$now.XXXXXX")
fi

# Direct importer logs to stdout
# Make sure to kill the tail process on exit so we don't hang the script
tail -f "$PORTAL_HOME/logs/$LOG_FILE_NAME" &
TAIL_PID=$!
trap 'kill "$TAIL_PID" 2>/dev/null; wait "$TAIL_PID" 2>/dev/null' EXIT INT TERM

echo "Destination DB color: $destination_database_color"
echo "Importing with $IMPORTER_JAR_FILENAME"
echo "Importing cancer type updates into $destination_database_color clickhouse database"
$JAVA_BINARY -Xmx16g $JAVA_IMPORTER_ARGS --import-types-of-cancer --oncotree-version $ONCOTREE_VERSION
if [ $? -gt 0 ]; then
    echo "Error: Cancer type import failed!" >&2
    exit 1
fi

scale_clickhouse_up

# Timeline files over the importer's 2 GB buffer limit are imported in parts, then restored
SPLIT_TIMELINES_SCRIPT_FILEPATH="${PORTAL_SCRIPTS_DIRECTORY}/split-large-timeline-files.sh"
if ! "$SPLIT_TIMELINES_SCRIPT_FILEPATH" split "$PORTAL_DATA_HOME" "$tmp/timeline-backup" ; then
    echo "Warning: could not split large timeline files, importing them unsplit" >&2
    if ! "$SPLIT_TIMELINES_SCRIPT_FILEPATH" restore "$PORTAL_DATA_HOME" "$tmp/timeline-backup" ; then
        echo "Error: could not restore split timeline files from $tmp/timeline-backup" >&2
        scale_clickhouse_down
        exit 1
    fi
fi

echo "Importing $PORTAL_DATABASE study data into $destination_database_color clickhouse database"
$JAVA_BINARY -Xmx64g $JAVA_IMPORTER_ARGS --update-study-data --portal $PORTAL_NAME --update-worksheet --oncotree-version $ONCOTREE_VERSION --transcript-overrides-source $TRANSCRIPT_OVERRIDES_SOURCE --disable-redcap-export --notification-file="$notification_file"
exitcode=$?
"$SPLIT_TIMELINES_SCRIPT_FILEPATH" restore "$PORTAL_DATA_HOME" "$tmp/timeline-backup"

if [ -f "$notification_file" ]; then
    echo "========= BEGIN NOTIFICATION FILE ========="
    cat "$notification_file"
    echo "========== END NOTIFICATION FILE =========="
    if grep -q "The following studies had errors during import" "$notification_file"; then
        echo "Error: one or more studies had errors during import" >&2
        scale_clickhouse_down
        exit 1
    fi
else
    echo "Warning: notification file not found at '$notification_file'" >&2
fi

if [ $exitcode -gt 0 ]; then
    echo "Error: $PORTAL_DATABASE import failed!" >&2
    scale_clickhouse_down
    exit 1
fi

num_studies_updated=''
num_studies_updated_filename="$tmp/num_studies_updated.txt"
if [ -r "$num_studies_updated_filename" ] ; then
    num_studies_updated=$(cat "$num_studies_updated_filename")
fi
if [[ -z $num_studies_updated ]] || [[ $num_studies_updated == "0" ]] ; then
    echo "Error: No studies updated, either due to error or failure to mark a study in the spreadsheet" >&2
    scale_clickhouse_down
    exit 1
fi
echo "$num_studies_updated number of studies were updated"
