#!/usr/bin/env bash
# The importer loads each timeline file in one buffer that Java caps at 2 GB, so oversized
# data_timeline_*.txt files are split into parts just before import and restored afterwards.
# Remove once the importer redesign lifts that limit.
#
# Usage: split-large-timeline-files.sh split|restore ROOT_DIR HOLDING_DIR
#   split    moves each data_timeline_*.txt over MAX_TIMELINE_BYTES under ROOT_DIR into HOLDING_DIR
#            and writes ROOT_DIR/.../data_timeline_X.partNN.txt, each with the header line
#   restore  deletes the parts and moves the originals back

MAX_TIMELINE_BYTES=$((256 * 1024 * 1024))

action=$1
root=${2%/}
holding=${3%/}

function restore() {
    [ -d "$holding" ] || return 0
    local rel
    while read -r rel ; do
        rel=${rel#./}
        rm -f "$root/${rel%.txt}".part[0-9]*.txt &&
        mv "$holding/$rel" "$root/$rel" || return 1
        echo "restored $root/$rel"
    done < <(cd "$holding" && find . -type f -name 'data_timeline_*.txt')
}

function split_large() {
    # A run that died before restoring would leave originals here; put them back first
    restore || return 1
    local files f rel
    mapfile -t files < <(find "$root" -name .git -prune -o -type f -name 'data_timeline_*.txt' -size +${MAX_TIMELINE_BYTES}c -print)
    for f in "${files[@]}" ; do
        rel=${f#$root/}
        mkdir -p "$holding/$(dirname "$rel")" &&
        mv "$f" "$holding/$rel" || return 1
        tail -n +2 "$holding/$rel" | HEADER=$(head -n 1 "$holding/$rel") \
            split -C $MAX_TIMELINE_BYTES -d -a 2 --additional-suffix=.txt \
            --filter='{ printf "%s\n" "$HEADER" ; cat ; } > "$FILE"' - "${f%.txt}.part" || return 1
        echo "split $f into $(ls "${f%.txt}".part[0-9]*.txt | wc -l) parts"
    done
}

case "$action" in
    split) split_large ;;
    restore) restore ;;
    *) echo "usage: $0 split|restore ROOT_DIR HOLDING_DIR" >&2 ; exit 1 ;;
esac
