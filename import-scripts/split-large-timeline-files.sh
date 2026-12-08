#!/usr/bin/env bash
# The importer loads each timeline file in one buffer that Java caps at 2 GB, so oversized
# data_timeline_*.txt files are split into parts just before import and restored afterwards.
# Remove once the importer redesign lifts that limit.
#
# Usage: split-large-timeline-files.sh split|restore ROOT_DIR ORIGINALS_DIR
#   split    moves each data_timeline_*.txt over MAX_TIMELINE_BYTES under ROOT_DIR into ORIGINALS_DIR
#            and writes ROOT_DIR/.../data_timeline_X.partNN.txt, each with the header line
#   restore  moves the parts to ORIGINALS_DIR-parts (kept until the next restore, for debugging
#            import errors) and moves the originals back

MAX_TIMELINE_BYTES=$((256 * 1024 * 1024))

action=$1
root_dir=${2%/}
originals_dir=${3%/}
kept_parts_dir=$originals_dir-parts

function restore_originals() {
    local original_relative_paths original_relative_path original_relative_dir
    [ -d "$originals_dir" ] && mapfile -t original_relative_paths < <(cd "$originals_dir" && find . -type f -name 'data_timeline_*.txt')
    [ ${#original_relative_paths[@]} -gt 0 ] || return 0
    rm -rf "$kept_parts_dir"
    for original_relative_path in "${original_relative_paths[@]}" ; do
        original_relative_path=${original_relative_path#./}
        original_relative_dir=$(dirname "$original_relative_path")
        mkdir -p "$kept_parts_dir/$original_relative_dir" &&
        find "$root_dir/$original_relative_dir" -maxdepth 1 -name "$(basename "${original_relative_path%.txt}").part[0-9]*.txt" \
            -exec mv -t "$kept_parts_dir/$original_relative_dir/" {} + &&
        mv "$originals_dir/$original_relative_path" "$root_dir/$original_relative_path" || return 1
        echo "restored $root_dir/$original_relative_path"
    done
}

function split_large_timelines() {
    # A run that died before restoring would leave files in ORIGINALS_DIR; put them back first
    restore_originals || return 1
    local large_timeline_paths timeline_path timeline_relative_path original_path
    mapfile -t large_timeline_paths < <(find "$root_dir" -name .git -prune -o -type f -name 'data_timeline_*.txt' -size +${MAX_TIMELINE_BYTES}c -print)
    for timeline_path in "${large_timeline_paths[@]}" ; do
        timeline_relative_path=${timeline_path#$root_dir/}
        original_path=$originals_dir/$timeline_relative_path
        mkdir -p "$(dirname "$original_path")" &&
        mv "$timeline_path" "$original_path" || return 1
        tail -n +2 "$original_path" | HEADER=$(head -n 1 "$original_path") \
            split -C $MAX_TIMELINE_BYTES -d -a 2 --additional-suffix=.txt \
            --filter='{ printf "%s\n" "$HEADER" ; cat ; } > "$FILE"' - "${timeline_path%.txt}.part" || return 1
        echo "split $timeline_path into $(ls "${timeline_path%.txt}".part[0-9]*.txt | wc -l) parts"
    done
}

if [ -z "$root_dir" ] || [ -z "$originals_dir" ] ; then
    action=usage
fi
case "$action" in
    split) split_large_timelines ;;
    restore) restore_originals ;;
    *) echo "usage: $0 split|restore ROOT_DIR ORIGINALS_DIR" >&2 ; exit 1 ;;
esac
