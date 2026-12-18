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
pip download -q --no-deps --only-binary=:all: opencc-python-reimplemented==0.1.7 -d "$WORK/whl"
python3 -c "import zipfile,glob,sys;zipfile.ZipFile(glob.glob(sys.argv[1]+'/*.whl')[0]).extractall(sys.argv[2])" "$WORK/whl" "$T/runtime/Lib/site-packages"
find "$T/runtime" -name __pycache__ -type d -prune -exec rm -rf {} +
cp -r "$HERE/bundle/." "$T/"
mkdir -p "$OUT"
(cd "$WORK" && zip -qr -9 "$OUT/PAHK_PDF_Tool_v${VER}_win64.zip" PAHK_Tool)
echo "built $OUT/PAHK_PDF_Tool_v${VER}_win64.zip"
