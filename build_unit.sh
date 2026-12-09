#!/usr/bin/env bash
# Build a block-level DUT beside DCacheUT, preserving the top-level simulation package.
set -euo pipefail
cd "$(dirname "$0")"
root=$(pwd)
unit=$1
rtl="$root/../XiangShan/build/$unit/rtl"
case "$unit" in
    DCacheEccUT) top=$unit; flags=--ecc-ut ;;
    LoadNackUT) top=$unit; flags=--load-nack-ut ;;
    LoadFormatUT) top=$unit; flags=--load-format-ut ;;
    Sbuffer) top=$unit; flags=--sbuffer-ut ;;
    UncacheUT) top=UncacheUT; flags=--uncache-ut ;;
    StorePipeOff) top=$unit; flags=--store-pipe-ut ;;
    StorePipeOn) top=$unit; flags="--store-pipe-ut --prefetch-at-issue" ;;
    MissTrack) top=MissTrack; rtl=$(realpath "${RTL_DIR:-../XiangShan/build/dcache/rtl}") ;;
    *) exit 2 ;;
esac
if [[ $unit != MissTrack ]]; then
    make -C ../XiangShan dcache-verilog DCACHE_RTL_DIR="$rtl" DCACHE_UT_ARGS="$flags"
fi
mkdir -p "$root/build"
stage=$(mktemp -d "$root/build/$unit.XXXXXX")
cd "$rtl"
sed '/^$/d' filelist.f | xargs -d '\n' realpath -e -- > "$stage/rtl.txt"
picker export "$top.sv" --sname "$top" --tdir "$stage/package" --fs "$stage/rtl.txt" \
    --lang python --sim verilator -j "${JOBS:-2}" -w waveform.fst
test -s "$stage/package/_UT_$top.so"
destination="$root/build/$unit"
if [[ -e $destination ]]; then
    mv -T "$destination" "$stage/previous"
fi
if ! mv -T "$stage/package" "$destination"; then
    if [[ -e $stage/previous ]]; then
        mv -T "$stage/previous" "$destination"
    fi
    exit 1
fi
rm -rf "$stage"
