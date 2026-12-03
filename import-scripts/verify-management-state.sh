#!/usr/bin/env bash

# verify-management-state.sh
#
# compare the current ingress situation in the cluster against the active color reported by the management
# database. exit with error if there are any discrepancies.
#
# the main steps executed will be:
# - capture the production situation (green or blue in use) from the ingress rules in the production cluster
#   (or, when the config lists no hosts, from the deployment replica counts and the cbioportal-db-status
#   ConfigMap, which must agree)
# - capture the current database color according to the management database table
# - exit with error if they differ
# - when the config lists no hosts and sets go_snapshot_check: true, also exit with error if cbioportal-go
#   does not serve that color yet. cbioportal-go serves www, api, master and beta from its own copy of the
#   production color, made by its database mirror, so a go that has not followed the last color swap (or whose
#   mirror fails) shows users an older import than the management database says is live.
#
# usage: verify-management-state.sh db-properties-file color-swap-config-file [--skip-go-snapshot-check]
#   --skip-go-snapshot-check leaves out the cbioportal-go check. Rollbacks pass it : they import nothing, and
#   often run right after a swap, before go's mirror has followed it.

declare -a BLUE_SERVICE_LIST=()
declare -a GREEN_SERVICE_LIST=()
declare -A HOST_TO_INGRESS_NAME_MAP=()
declare -A HOST_TO_INGRESS_TYPE_MAP=()
declare -A DEPLOYMENT_TO_FULL_REPLICA_COUNT_MAP=()
ROUTING_ENABLED="true"
GO_SNAPSHOT_CHECK="false"
SKIP_GO_SNAPSHOT_CHECK="false"

#######################################
# Load needed config properties into global variables
# Gobals:
#   COLOR_SWAP_CONFIG_FILEPATH 
#   YQ_BINARY path to yq executable
#   SERVICE_ACCOUNT the name of the service account selector for use with aws authentication
#   CLUSTER_KUBECONFIG path to a .kube/config style function defining the kubectl cluster to interact with
#   TEMP_DIR_PATH
#   HOST_TO_INGRESS_NAME_MAP for each host connected to the database, the name of the ingress resource it uses
#   HOST_TO_INGRESS_TYPE_MAP the type of each ingress resource mapped (either 'ingress' or 'ingressroute')
#   BLUE_SERVICE_LIST an array holding all the blue deployment/service names connected to a database
#   GREEN_SERVICE_LIST an array holding all the green deployment/service names connected to a database
#   ROUTING_ENABLED 'false' when the host maps are absent or empty (the color swap does not change routing)
#   DEPLOYMENT_TO_FULL_REPLICA_COUNT_MAP (only read when ROUTING_ENABLED is 'false')
#   DB_STATUS_CONFIGMAP_NAME the ConfigMap holding the active color (only when ROUTING_ENABLED is 'false',
#           optional, default cbioportal-db-status)
#   DB_STATUS_CONFIGMAP_KEY the data key in that ConfigMap for this database, e.g. public_db.active_color
#           (required when ROUTING_ENABLED is 'false')
#   GO_SNAPSHOT_CHECK 'true' to also check the color cbioportal-go serves (only read when ROUTING_ENABLED is
#           'false', optional, default false)
#   GO_SNAPSHOT_CONFIGMAP_NAME the ConfigMap where cbioportal-go's mirror records what go serves (optional,
#           default cbioportal-go-active)
#   GO_SNAPSHOT_CONFIGMAP_KEY the data key in that ConfigMap (optional, default SOURCE_SNAPSHOT). Its value
#           starts with the production color go serves, e.g. 'green 2026-11-24 08:32:30'
#   UPDATES_DISABLED when this is not 'false', verify-management-state.sh will exit early with a failure code
# Arguments:
#   none
# Output:
#   none, except for error messages to stderr
# Side effects:
#   a directory at the provided TEMP_DIR_PATH location will be created if not yet existing
#######################################
function load_color_swap_config() {
    if ! [ -f "$COLOR_SWAP_CONFIG_FILEPATH" ] || ! [ -r "$COLOR_SWAP_CONFIG_FILEPATH" ] ; then
        echo "Error : unable to read config file '$COLOR_SWAP_CONFIG_FILEPATH'" >&2
        exit 1
    fi
    if ! command -v "$YQ_BINARY" >/dev/null 2>&1 ; then
        echo "Error : unable to locate yq binary '$YQ_BINARY' required to read config file" >&2
        exit 1
    fi
    SERVICE_ACCOUNT=$(read_scalar_from_yaml "$COLOR_SWAP_CONFIG_FILEPATH" '.service_account')
    CLUSTER_KUBECONFIG=$(read_scalar_from_yaml "$COLOR_SWAP_CONFIG_FILEPATH" '.cluster_cfg')
    TEMP_DIR_PATH=$(read_scalar_from_yaml "$COLOR_SWAP_CONFIG_FILEPATH" '.temp_dir_path')
    read_optional_map_from_yaml HOST_TO_INGRESS_NAME_MAP "$COLOR_SWAP_CONFIG_FILEPATH" '.host_to_ingress_name_map'
    read_optional_map_from_yaml HOST_TO_INGRESS_TYPE_MAP "$COLOR_SWAP_CONFIG_FILEPATH" '.host_to_ingress_type_map'
    if [ "${#HOST_TO_INGRESS_NAME_MAP[@]}" -eq 0 ] && [ "${#HOST_TO_INGRESS_TYPE_MAP[@]}" -eq 0 ] ; then
        ROUTING_ENABLED="false"
    elif [ "${#HOST_TO_INGRESS_NAME_MAP[@]}" -eq 0 ] || [ "${#HOST_TO_INGRESS_TYPE_MAP[@]}" -eq 0 ] ; then
        echo "Error : host_to_ingress_name_map and host_to_ingress_type_map in $COLOR_SWAP_CONFIG_FILEPATH must be both present with entries or both absent/empty" >&2
        exit 1
    fi
    if [ "$ROUTING_ENABLED" == "false" ] ; then
        read_map_from_yaml DEPLOYMENT_TO_FULL_REPLICA_COUNT_MAP "$COLOR_SWAP_CONFIG_FILEPATH" '.deployment_to_full_replica_count_map'
        DB_STATUS_CONFIGMAP_KEY=$(read_scalar_from_yaml "$COLOR_SWAP_CONFIG_FILEPATH" '.db_status_configmap_key')
        DB_STATUS_CONFIGMAP_NAME=$("$YQ_BINARY" -r '.db_status_configmap_name // "cbioportal-db-status"' "$COLOR_SWAP_CONFIG_FILEPATH")
        if [ -z "$DB_STATUS_CONFIGMAP_KEY" ] ; then
            echo "Error : db_status_configmap_key is required in $COLOR_SWAP_CONFIG_FILEPATH when no hosts are configured" >&2
            exit 1
        fi
        GO_SNAPSHOT_CHECK=$("$YQ_BINARY" -r '.go_snapshot_check // "false"' "$COLOR_SWAP_CONFIG_FILEPATH")
        GO_SNAPSHOT_CONFIGMAP_NAME=$("$YQ_BINARY" -r '.go_snapshot_configmap_name // "cbioportal-go-active"' "$COLOR_SWAP_CONFIG_FILEPATH")
        GO_SNAPSHOT_CONFIGMAP_KEY=$("$YQ_BINARY" -r '.go_snapshot_configmap_key // "SOURCE_SNAPSHOT"' "$COLOR_SWAP_CONFIG_FILEPATH")
        if [ "$GO_SNAPSHOT_CHECK" != "true" ] && [ "$GO_SNAPSHOT_CHECK" != "false" ] ; then
            echo "Error : go_snapshot_check in $COLOR_SWAP_CONFIG_FILEPATH must be true or false, not '$GO_SNAPSHOT_CHECK'" >&2
            exit 1
        fi
    fi
    read_array_from_yaml BLUE_SERVICE_LIST "$COLOR_SWAP_CONFIG_FILEPATH" '.blue_deployment_list'
    read_array_from_yaml GREEN_SERVICE_LIST "$COLOR_SWAP_CONFIG_FILEPATH" '.green_deployment_list'
    UPDATES_DISABLED=$(read_scalar_from_yaml "$COLOR_SWAP_CONFIG_FILEPATH" '.updates_disabled')
    mkdir -p "$TEMP_DIR_PATH"
}

function usage() {
    echo "usage: verify-management-state.sh db-properties-file color-swap-config-file [--skip-go-snapshot-check]"
    exit 1
}

#######################################
# Exit with error if main() was called with inappropriate arguments
# Gobals:
#   none
# Arguments:
#   all arguements received by main(), 2 or 3 expected:
#     MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH
#     COLOR_SWAP_CONFIG_FILEPATH
#     optionally --skip-go-snapshot-check
# Output:
#   none, except for error messages to stderr
# Side effects:
#   process exit if argument count is wrong or file paths are not readable
#######################################
function validate_arguments() {
    if [ $# -ne "2" ] && [ $# -ne "3" ] ; then
        usage
    fi
    if [ $# -eq "3" ] && [ "$3" != "--skip-go-snapshot-check" ] ; then
        echo "Error : unknown option '$3'" >&2
        usage
    fi
    if ! [ -f "$1" ] || ! [ -r "$1" ] ; then
        echo "Error : unable to read config file '$1'" >&2
        usage
    fi
    if ! [ -f "$2" ] || ! [ -r "$2" ] ; then
        echo "Error : unable to read file '$2'" >&2
        usage
    fi
}

#######################################
# Output current in-production color based on update management database content
# Gobals:
#   none
# Arguments:
#   MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH path to file with properties for accessing update management database
# Output:
#   'blue' or 'green' depending on database contents
# Side effects:
#   process exit if color cannot be determined
#######################################
function output_production_color_from_management_database() {
    MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH=$1
    local GET_DATABASE_CURRENTLY_IN_PRODUCTION_SCRIPT="/data/portal-cron/scripts/get_database_currently_in_production.sh"
    local CURRENT_DATABASE_OUTPUT_FILEPATH="$TEMP_DIR_PATH/get_current_database_output.txt"
    rm -f "$CURRENT_DATABASE_OUTPUT_FILEPATH"
    if ! $GET_DATABASE_CURRENTLY_IN_PRODUCTION_SCRIPT $MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH > "$CURRENT_DATABASE_OUTPUT_FILEPATH"; then
        echo "Error during determination of the production database color from management database" >&2
        exit 1
    else
        current_production_database_color=$(tail -n 1 "$CURRENT_DATABASE_OUTPUT_FILEPATH")
        current_database_color="unset"
        if [ ${current_production_database_color:0:4} == "blue" ] ; then
            current_database_color="blue"
        fi
        if [ ${current_production_database_color:0:5} == "green" ] ; then
            current_database_color="green"
        fi
        if [ "$current_production_database_color" == "unset" ] ; then
            echo "Error during determination of the production database color from management database" >&2
            exit 1
        fi
    fi
    rm -f "$CURRENT_DATABASE_OUTPUT_FILEPATH"
    echo "$current_database_color"
}

#######################################
# Exit process if UPDATES_DISABLED is not 'false'
# Gobals:
#   UPDATES_DISABLED a property from the color swap config file
# Arguments:
#   none
# Output:
#   none, except for error messages to stderr
# Side effects:
#   none
#######################################
function exit_if_updates_are_disabled() {
    if ! [ "$UPDATES_DISABLED" == "false" ] ; then
        echo "Updates are currently disabled for this database. When the maintenance period is over, 'updates_disabled' will be set to false in the color swap config file." >&2
        exit 1
    fi
}

#######################################
# Output current in-production color based on kubernetes cluster configuration
# Gobals:
#   SERVICE_ACCOUNT
#   TEMP_DIR_PATH
#   HOST_TO_INGRESS_NAME_MAP
#   BLUE_SERVICE_LIST
#   GREEN_SERVICE_LIST
# Arguments:
#   none
# Output:
#   'blue' or 'green' depending on output of all relevant ingress resources for database-linked portals
# Side effects:
#   process exit if color cannot be determined
#######################################
function output_production_color_from_kubernetes_cluster() {
    # dump all ingress rules into common file
    /data/portal-cron/scripts/authenticate_service_account.sh "$SERVICE_ACCOUNT" >&2
    # all related ingress files are concatenated into a common file, which will later be scanned for blue or green service names
    local ingress_output_filepath="$(mktemp "$TEMP_DIR_PATH/ingress_output_XXXXXXXX.yaml")"
    rm -f "$ingress_output_filepath"
    unset ingress_name_already_output
    declare -A ingress_name_already_output
    for host_name in ${!HOST_TO_INGRESS_NAME_MAP[*]} ; do
        local ingress_name="${HOST_TO_INGRESS_NAME_MAP[$host_name]}"
        local ingress_type="${HOST_TO_INGRESS_TYPE_MAP[$host_name]}"
        if [ -z ${ingress_name_already_output[$ingress_name]} ] ; then
            if !  kubectl --kubeconfig "$CLUSTER_KUBECONFIG" get $ingress_type --output=yaml "$ingress_name" >> "$ingress_output_filepath" ; then
                echo "Warning : received non-zero exit status for command kubectl --kubeconfig $CLUSTER_KUBECONFIG get $ingress_type --output=yaml $ingress_name" >&2
            fi
            ingress_name_already_output[$ingress_name]="done"
        fi
    done
    unset ingress_name_already_output
    # examine services in dump file
    found_blue_services="false"
    found_green_services="false"
    pos=0
    while [ $pos -lt ${#BLUE_SERVICE_LIST[*]} ] ; do
        if grep -q "${BLUE_SERVICE_LIST[$pos]}" "$ingress_output_filepath" ; then
            found_blue_services="true"
            break
        fi
        pos=$(($pos+1))
    done
    pos=0
    while [ $pos -lt ${#GREEN_SERVICE_LIST[*]} ] ; do
        if grep -q "${GREEN_SERVICE_LIST[$pos]}" "$ingress_output_filepath" ; then
            found_green_services="true"
            break
        fi
        pos=$(($pos+1))
    done
    if [ "$found_blue_services" == "true" ] && ! [ "$found_green_services" == "true" ] ; then
        echo "blue"
    fi
    if [ "$found_green_services" == "true" ] && ! [ "$found_blue_services" == "true" ] ; then
        echo "green"
    fi
    if [ "$found_blue_services" == "true" ] && [ "$found_green_services" == "true" ] ; then
        echo "error : a mixture of blue and green services are used in the ingress rules for the portal cluster" >&2
        exit 1
    fi
    if ! [ "$found_green_services" == "true" ] && ! [ "$found_blue_services" == "true" ] ; then
        echo "error : neither blue nor green services are used in the ingress rules for the portal cluster" >&2
        exit 1
    fi
    rm -f "$ingress_output_filepath"
    return 0
}

#######################################
# Output the color whose deployments are fully scaled while the other color's deployments are at 0,
# read live from the kubernetes cluster. Deployments with a full replica count of 0 are ignored.
# Gobals:
#   CLUSTER_KUBECONFIG
#   BLUE_SERVICE_LIST
#   GREEN_SERVICE_LIST
#   DEPLOYMENT_TO_FULL_REPLICA_COUNT_MAP
# Arguments:
#   none
# Output:
#   'blue', 'green', or a description of the replica state when neither color is cleanly in production
# Returns:
#   0 when exactly one color is fully scaled and the other is at 0, 1 otherwise
#######################################
function output_production_color_from_deployment_replicas() {
    local color
    local deployment
    local full_replica_count
    local replicas
    local blue_is_full="true"
    local blue_is_zero="true"
    local green_is_full="true"
    local green_is_zero="true"
    local replica_report=""
    for color in blue green ; do
        local deployment_list=("${BLUE_SERVICE_LIST[@]}")
        if [ "$color" == "green" ] ; then
            deployment_list=("${GREEN_SERVICE_LIST[@]}")
        fi
        for deployment in "${deployment_list[@]}" ; do
            full_replica_count="${DEPLOYMENT_TO_FULL_REPLICA_COUNT_MAP[$deployment]}"
            if [ "$full_replica_count" == "0" ] ; then
                continue
            fi
            if ! replicas=$(kubectl --kubeconfig "$CLUSTER_KUBECONFIG" get deployment "$deployment" --output=jsonpath='{.spec.replicas}') || ! [[ "$replicas" =~ ^[0-9]+$ ]] ; then
                echo "Warning : unable to read the replica count of deployment $deployment" >&2
                replicas="unknown"
            fi
            replica_report="$replica_report $deployment=$replicas/$full_replica_count"
            if [ "$replicas" != "$full_replica_count" ] ; then
                if [ "$color" == "blue" ] ; then blue_is_full="false" ; else green_is_full="false" ; fi
            fi
            if [ "$replicas" != "0" ] ; then
                if [ "$color" == "blue" ] ; then blue_is_zero="false" ; else green_is_zero="false" ; fi
            fi
        done
    done
    if [ "$blue_is_full" == "true" ] && [ "$green_is_zero" == "true" ] && [ "$blue_is_zero" != "true" ] ; then
        echo "blue"
        return 0
    fi
    if [ "$green_is_full" == "true" ] && [ "$blue_is_zero" == "true" ] && [ "$green_is_zero" != "true" ] ; then
        echo "green"
        return 0
    fi
    echo "no single color is fully scaled with the other at 0 (replicas/full:$replica_report)"
    return 1
}

#######################################
# Output the active color recorded in the cbioportal-db-status ConfigMap, which the color swap sets
# Gobals:
#   CLUSTER_KUBECONFIG
#   DB_STATUS_CONFIGMAP_NAME
#   DB_STATUS_CONFIGMAP_KEY
# Arguments:
#   none
# Output:
#   the value stored under DB_STATUS_CONFIGMAP_KEY (expected 'blue' or 'green'), or a description of the failure
# Returns:
#   0 when the value is 'blue' or 'green', 1 otherwise
#######################################
function output_production_color_from_db_status_configmap() {
    local escaped_key="${DB_STATUS_CONFIGMAP_KEY//./\\.}"
    local value
    if ! value=$(kubectl --kubeconfig "$CLUSTER_KUBECONFIG" get configmap "$DB_STATUS_CONFIGMAP_NAME" --output=jsonpath="{.data.$escaped_key}") ; then
        echo "unreadable (kubectl get configmap $DB_STATUS_CONFIGMAP_NAME failed)"
        return 1
    fi
    if [ "$value" != "blue" ] && [ "$value" != "green" ] ; then
        echo "'$value' (expected blue or green under $DB_STATUS_CONFIGMAP_KEY)"
        return 1
    fi
    echo "$value"
}

#######################################
# Output current in-production color when the config lists no hosts (the color swap does not change routing).
# Two independent facts must agree : which color's Java deployments are fully scaled (with the other at 0),
# and the color the swap recorded in the cbioportal-db-status ConfigMap.
# Gobals:
#   SERVICE_ACCOUNT
#   DB_STATUS_CONFIGMAP_NAME
#   DB_STATUS_CONFIGMAP_KEY
# Arguments:
#   none
# Output:
#   'blue' or 'green' when both facts agree
# Side effects:
#   process exit if the color cannot be determined or the two facts disagree
#######################################
function output_production_color_without_routing() {
    /data/portal-cron/scripts/authenticate_service_account.sh "$SERVICE_ACCOUNT" >&2
    local replica_color
    local configmap_color
    local replica_status=0
    local configmap_status=0
    replica_color=$(output_production_color_from_deployment_replicas) || replica_status=1
    configmap_color=$(output_production_color_from_db_status_configmap) || configmap_status=1
    if [ "$replica_status" -ne 0 ] || [ "$configmap_status" -ne 0 ] || [ "$replica_color" != "$configmap_color" ] ; then
        echo "error : the portal cluster color could not be determined consistently" >&2
        echo "              by deployment replicas : $replica_color" >&2
        echo "              by $DB_STATUS_CONFIGMAP_NAME $DB_STATUS_CONFIGMAP_KEY : $configmap_color" >&2
        exit 1
    fi
    echo "$replica_color"
}
#######################################
# Compare production color from management database to color of kubernetes config and output report
# Gobals:
#   ROUTING_ENABLED
# Arguments:
#   actual_production_color from kubernetes ("blue" or "green")
#   management_database_color ("blue" or "green")
# Output:
#   success if colors match or warning/failure if colors mismatch
# Side effects:
#   none
#######################################
function compare_state_and_report() {
    local actual_production_color="$1"
    local management_database_color="$2"
    local cluster_state="ingress"
    local cluster_color_source="ingress rules"
    if [ "$ROUTING_ENABLED" != "true" ] ; then
        cluster_state="deployments"
        cluster_color_source="deployment replicas and $DB_STATUS_CONFIGMAP_NAME"
    fi
    if ! [ "$management_database_color" == "$actual_production_color" ] ; then
        echo "Warning : management database state DOES NOT MATCH actual cluster $cluster_state." >&2
        echo "              management database color is : $management_database_color" >&2
        echo "              actual cluster color (by $cluster_color_source) : $actual_production_color" >&2
        exit 1
    fi
    echo "management database state matches actual cluster $cluster_state. color is $actual_production_color"
    return 0
}

#######################################
# Exit with error unless cbioportal-go serves the production color. go's database mirror follows each color swap
# and records the production snapshot go serves in a ConfigMap; the first word of that value is its color. Right
# after a swap, go still serves its copy of the old color until the mirror has rebuilt it from the new one.
# Gobals:
#   CLUSTER_KUBECONFIG
#   GO_SNAPSHOT_CONFIGMAP_NAME
#   GO_SNAPSHOT_CONFIGMAP_KEY
# Arguments:
#   production_color ("blue" or "green"), on which the management database and the cluster agree
# Output:
#   a success message, or error messages to stderr
# Side effects:
#   process exit if go's color cannot be read or differs from production_color
#######################################
function verify_go_serves_production_color() {
    local production_color="$1"
    local escaped_key="${GO_SNAPSHOT_CONFIGMAP_KEY//./\\.}"
    local snapshot
    local mirror_help="              check the latest mirror Job (job names start with cbioportal-go-mirror) and its log :
                  kubectl --namespace=default get jobs --sort-by=.metadata.creationTimestamp | grep cbioportal-go-mirror
                  kubectl --namespace=default logs job/<newest cbioportal-go-mirror job> --container=mirror
              a failed or refused mirror run says why at the end of that log."
    if ! snapshot=$(kubectl --kubeconfig "$CLUSTER_KUBECONFIG" get configmap "$GO_SNAPSHOT_CONFIGMAP_NAME" --output=jsonpath="{.data.$escaped_key}") ; then
        echo "Error : unable to read ConfigMap $GO_SNAPSHOT_CONFIGMAP_NAME, which records the color cbioportal-go serves." >&2
        exit 1
    fi
    if [ -z "$snapshot" ] ; then
        echo "Error : ConfigMap $GO_SNAPSHOT_CONFIGMAP_NAME has no value under $GO_SNAPSHOT_CONFIGMAP_KEY, so the color cbioportal-go serves is unknown." >&2
        echo "              go's database mirror writes it on every run once it runs a go release that does. Until then, set" >&2
        echo "              go_snapshot_check: false in $COLOR_SWAP_CONFIG_FILEPATH. Otherwise" >&2
        echo "$mirror_help" >&2
        exit 1
    fi
    local go_color="${snapshot%% *}"
    if [ "$go_color" != "$production_color" ] ; then
        echo "Error : cbioportal-go, which serves www, does not serve the production color yet. Its database mirror has not" >&2
        echo "              followed the last color swap, so users still see an older import." >&2
        echo "              production color (management database and cluster) : $production_color" >&2
        echo "              cbioportal-go serves ($GO_SNAPSHOT_CONFIGMAP_NAME $GO_SNAPSHOT_CONFIGMAP_KEY) : $snapshot" >&2
        echo "              go's mirror follows a swap within about 5 minutes, or within the hour (it also runs hourly) if that run" >&2
        echo "              was missed. Wait and run again. If go stays behind," >&2
        echo "$mirror_help" >&2
        exit 1
    fi
    echo "cbioportal-go serves the production color $production_color ($snapshot)"
    return 0
}

#######################################
# Verify that production color (based on update management database) matches production color (based on ingress rules in kubernetes cluster)
# Gobals / Arguments:
#   MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH path to database properties file to access the update management database
#   COLOR_SWAP_CONFIG_FILEPATH path to color swap config file to access kubernetes cluster configuration resources
#   optionally --skip-go-snapshot-check, to leave out the cbioportal-go check
# Output:
#   success if colors match or warning/failure if colors mismatch. also fail quickly if UPDATES_DISABLED property is not false
# Side effects:
#   none
#######################################
function main() {
    MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH=$1
    COLOR_SWAP_CONFIG_FILEPATH=$2
    validate_arguments "$@"
    if [ "$3" == "--skip-go-snapshot-check" ] ; then
        SKIP_GO_SNAPSHOT_CHECK="true"
    fi
    source /data/portal-cron/scripts/automation-environment.sh
    source /data/portal-cron/scripts/color-config-parsing-functions.sh
    load_color_swap_config
    echo "starting verify-management-state.sh"
    exit_if_updates_are_disabled
    if [ "$ROUTING_ENABLED" == "true" ] ; then
        actual_production_color=$(output_production_color_from_kubernetes_cluster)
    else
        actual_production_color=$(output_production_color_without_routing)
    fi
    management_database_color=$(output_production_color_from_management_database $MANAGE_DATABASE_TOOL_PROPERTIES_FILEPATH)
    compare_state_and_report "$actual_production_color" "$management_database_color"
    if [ "$ROUTING_ENABLED" != "true" ] && [ "$GO_SNAPSHOT_CHECK" == "true" ] ; then
        if [ "$SKIP_GO_SNAPSHOT_CHECK" == "true" ] ; then
            echo "skipping the cbioportal-go color check (--skip-go-snapshot-check)"
        else
            verify_go_serves_production_color "$actual_production_color"
        fi
    fi
    return 0
}

main "$@"
