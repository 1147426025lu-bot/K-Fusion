#!/bin/bash
# Generate and build all four LET backends from a clean checkout.
set -euo pipefail
if (( $# != 1 )); then echo "usage: bash $0 OUTPUT_DIR" >&2; exit 2; fi
repo=$(cd "$(dirname "$0")/.." && pwd)
head=$(git -C "$repo" rev-parse HEAD)
if [[ -n "$(git -C "$repo" status --porcelain)" ]]; then
    echo "Build requires a clean checkout" >&2
    exit 2
fi
mkdir -- "$1"
dest=$(realpath "$1")
export PYTHONDONTWRITEBYTECODE=1
kernel="/lib/modules/$(uname -r)/build"
cli=("$repo"/scripts/fusion_codegen__*.py)
w5=("$repo"/examples/plc_multitask__*/mt_jobs.plan.json)
printf '%s\n' "$head" > "$dest/commit.txt"
printf 'GIT_COMMIT %s\n' "$head"
uname -a
git -C "$repo" status --short --branch
gcc --version | sed -n '1p'
python3 "$repo/backend/synthesis/test_block_irq.py"
python3 "${cli[0]}" "$repo/examples/rosace_let/plan.json" --mt-irq-out "$dest/rosace"
python3 "${cli[0]}" "${w5[0]}" --mt-irq-out "$dest/w5"
python3 "${cli[0]}" "$repo/examples/let_block/mt_jobs.plan.json" --mt-irq-out "$dest/block"
python3 "$repo/backend/synthesis/mt_irq_tacle.py" "$repo/examples/taclebench_mt_irq/sources" "$dest/tacle"
make -s -C "$dest/rosace" KDIR="$kernel"
for case_dir in w5 block tacle; do
    make -s -C "$kernel" M="$dest/$case_dir" modules
done
test -z "$(git -C "$repo" status --porcelain)"
(
    cd "$dest"
    sha256sum rosace/runner rosace/kf_rosace.ko rosace/plan.json \
        w5/kf_mt_irq.ko block/kf_wave.ko tacle/kf_mt_irq.ko | tee build.sha256
    chmod a-w build.sha256 commit.txt
)
echo CLEAN_BUILD_OK

