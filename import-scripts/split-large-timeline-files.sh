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
root=${2%/}
originals=${3%/}
parts=$originals-parts

function restore() {
    local rels rel
    [ -d "$originals" ] && mapfile -t rels < <(cd "$originals" && find . -type f -name 'data_timeline_*.txt')
    [ ${#rels[@]} -gt 0 ] || return 0
    rm -rf "$parts"
    for rel in "${rels[@]}" ; do
        rel=${rel#./}
        mkdir -p "$parts/$(dirname "$rel")" &&
        find "$root/$(dirname "$rel")" -maxdepth 1 -name "$(basename "${rel%.txt}").part[0-9]*.txt" -exec mv -t "$parts/$(dirname "$rel")/" {} + &&
        mv "$originals/$rel" "$root/$rel" || return 1
        echo "restored $root/$rel"
    done
}

function split_large() {
    # A run that died before restoring would leave files in ORIGINALS_DIR; put them back first
    restore || return 1
    local files f rel
    mapfile -t files < <(find "$root" -name .git -prune -o -type f -name 'data_timeline_*.txt' -size +${MAX_TIMELINE_BYTES}c -print)
    for f in "${files[@]}" ; do
        rel=${f#$root/}
        mkdir -p "$originals/$(dirname "$rel")" &&
        mv "$f" "$originals/$rel" || return 1
        tail -n +2 "$originals/$rel" | HEADER=$(head -n 1 "$originals/$rel") \
            split -C $MAX_TIMELINE_BYTES -d -a 2 --additional-suffix=.txt \
            --filter='{ printf "%s\n" "$HEADER" ; cat ; } > "$FILE"' - "${f%.txt}.part" || return 1
        echo "split $f into $(ls "${f%.txt}".part[0-9]*.txt | wc -l) parts"
    done
}

if [ -z "$root" ] || [ -z "$originals" ] ; then
    action=usage
fi
case "$action" in
    split) split_large ;;
    restore) restore ;;
    *) echo "usage: $0 split|restore ROOT_DIR ORIGINALS_DIR" >&2 ; exit 1 ;;
esac
