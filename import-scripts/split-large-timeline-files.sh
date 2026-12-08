#!/usr/bin/env bash
# The importer loads each timeline file in one buffer that Java caps at 2 GB, so oversized
# data_timeline_*.txt files are split into parts just before import and restored afterwards.
# Remove once the importer redesign lifts that limit.
#
# Usage: split-large-timeline-files.sh split|restore STUDIES_DIR TIMELINE_BACKUP_DIR
#   split    moves each data_timeline_*.txt over MAX_TIMELINE_BYTES under STUDIES_DIR into TIMELINE_BACKUP_DIR
#            and writes STUDIES_DIR/.../data_timeline_X.partNN.txt, each with the header line
#   restore  moves the parts to timeline-split-parts next to TIMELINE_BACKUP_DIR (kept until the next
#            restore, for debugging import errors) and moves the originals back, dropping any backup
#            whose original is already back in place

set -o pipefail

MAX_TIMELINE_BYTES=$((256 * 1024 * 1024))

action=$1
studies_dir=${2%/}
timeline_backup_dir=${3%/}
timeline_split_parts_dir=$(dirname "$timeline_backup_dir")/timeline-split-parts

function restore_originals() {
    local original_relative_paths original_relative_path original_relative_dir
    [ -d "$timeline_backup_dir" ] && mapfile -t original_relative_paths < <(cd "$timeline_backup_dir" && find . -type f -name 'data_timeline_*.txt')
    [ ${#original_relative_paths[@]} -gt 0 ] || return 0
    rm -rf "$timeline_split_parts_dir"
    for original_relative_path in "${original_relative_paths[@]}" ; do
        original_relative_path=${original_relative_path#./}
        original_relative_dir=$(dirname "$original_relative_path")
        mkdir -p "$timeline_split_parts_dir/$original_relative_dir" &&
        find "$studies_dir/$original_relative_dir" -maxdepth 1 -name "$(basename "${original_relative_path%.txt}").part[0-9]*.txt" \
            -exec mv -t "$timeline_split_parts_dir/$original_relative_dir/" {} + || return 1
        # An original already back in place (e.g. reset from git after a killed run) is newer than its backup
        if [ -e "$studies_dir/$original_relative_path" ] ; then
            rm "$timeline_backup_dir/$original_relative_path" || return 1
            echo "dropped stale backup of $studies_dir/$original_relative_path"
            continue
        fi
        mv "$timeline_backup_dir/$original_relative_path" "$studies_dir/$original_relative_path" || return 1
        echo "restored $studies_dir/$original_relative_path"
    done
}

function split_large_timelines() {
    # A run that died before restoring would leave files in TIMELINE_BACKUP_DIR; put them back first
    restore_originals || return 1
    local large_timeline_paths timeline_path timeline_relative_path original_path
    mapfile -t large_timeline_paths < <(find "$studies_dir" -name .git -prune -o -type f -name 'data_timeline_*.txt' ! -name '*.part[0-9]*.txt' -size +${MAX_TIMELINE_BYTES}c -print)
    for timeline_path in "${large_timeline_paths[@]}" ; do
        timeline_relative_path=${timeline_path#"$studies_dir"/}
        original_path=$timeline_backup_dir/$timeline_relative_path
        mkdir -p "$(dirname "$original_path")" &&
        mv "$timeline_path" "$original_path" || return 1
        tail -n +2 "$original_path" | HEADER=$(head -n 1 "$original_path") \
            split -C $MAX_TIMELINE_BYTES -d -a 2 --additional-suffix=.txt \
            --filter='{ printf "%s\n" "$HEADER" ; cat ; } > "$FILE"' - "${timeline_path%.txt}.part" || return 1
        echo "split $timeline_path into $(ls "${timeline_path%.txt}".part[0-9]*.txt | wc -l) parts"
    done
}

if [ -z "$studies_dir" ] || [ -z "$timeline_backup_dir" ] ; then
    action=usage
fi
case "$action" in
    split) split_large_timelines ;;
    restore) restore_originals ;;
    *) echo "usage: $0 split|restore STUDIES_DIR TIMELINE_BACKUP_DIR" >&2 ; exit 1 ;;
esac
