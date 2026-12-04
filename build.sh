#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
rtl=$(realpath "${RTL_DIR:-$here/../XiangShan/build/dcache/rtl}")
out=$here/build
mkdir -p "$out"
cd "$rtl"
# 将 RTL 文件列表中的相对路径转成绝对路径，方便 Picker 在独立目录中编译。
while IFS= read -r src || [[ -n "$src" ]]; do
    [[ -z "$src" ]] || realpath -e "$src"
done < filelist.f > "$out/rtl.txt"
# 指定顶层，用 Verilator 编译仿真模型，同时导出本项目使用的 Python 包。
picker export DCacheUT.sv --sname DCacheUT --tdir "$out/DCacheUT" \
    --fs "$out/rtl.txt" --lang python --sim verilator -j "${JOBS:-2}"
