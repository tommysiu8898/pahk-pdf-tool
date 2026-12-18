#!/usr/bin/env bash
# Build the PAHK_Tool Windows bundle on Linux (micromamba cross-platform solve).
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$HERE/dist}"
VER="${2:-1.0}"
WORK="$(mktemp -d)"
T="$WORK/PAHK_Tool"
mkdir -p "$T"
curl -sSL -o "$WORK/micromamba" https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-linux-64
chmod +x "$WORK/micromamba"
MAMBA_ROOT_PREFIX="$WORK/mmroot" "$WORK/micromamba" create -y -p "$T/runtime" --platform win-64 -f "$HERE/build/conda-win64-explicit.txt"
# keep only needed OCR models, drop headers / static libs
find "$T/runtime/share/tessdata" -maxdepth 1 -name '*.traineddata' ! -name 'chi_sim.traineddata' ! -name 'chi_tra.traineddata' ! -name 'eng.traineddata' ! -name 'osd.traineddata' -delete
rm -rf "$T/runtime/Library/include" "$T/runtime/pkgs"; rm -f "$T"/runtime/Library/lib/*.lib
pip download -q --no-deps --only-binary=:all: opencc-python-reimplemented==0.1.7 pystray==0.19.5 six==1.17.0 -d "$WORK/whl"
python3 -c "import zipfile,glob,sys;[zipfile.ZipFile(w).extractall(sys.argv[2]) for w in glob.glob(sys.argv[1]+'/*.whl')]" "$WORK/whl" "$T/runtime/Lib/site-packages"
find "$T/runtime" -name __pycache__ -type d -prune -exec rm -rf {} +
cp -r "$HERE/bundle/." "$T/"
mkdir -p "$OUT"
# Python zipfile marks non-ASCII names as UTF-8 (flag 0x800) so Windows Explorer extracts them correctly
python3 - "$WORK" "$OUT/PAHK_PDF_Tool_v${VER}_win64.zip" <<'PY'
import os, sys, zipfile
root, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for d, _, files in os.walk(os.path.join(root, 'PAHK_Tool')):
        for f in sorted(files):
            full = os.path.join(d, f)
            z.write(full, os.path.relpath(full, root))
bad = [i.filename for i in zipfile.ZipFile(out).infolist() if not i.filename.isascii() and not i.flag_bits & 0x800]
assert not bad, bad
PY
echo "built $OUT/PAHK_PDF_Tool_v${VER}_win64.zip"
