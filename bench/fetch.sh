#!/usr/bin/env bash
# Fetches the public VeriEQL benchmark at a fixed commit. Licence: CC BY-NC-SA 4.0 (not redistributed here).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data
if [ ! -d data/VeriEQL ]; then
  git clone --quiet https://github.com/VeriEQL/VeriEQL data/VeriEQL
fi
git -C data/VeriEQL checkout --quiet "${VERIEQL_COMMIT:-493cbb81000205e33b0623cfd1c39106fa035fae}"
git -C data/VeriEQL log -1 --format='VeriEQL %H (%cs)'
