#!/usr/bin/env bash
# Exhaustive positive runs or separately required fault counterexamples.
set -euo pipefail
fizz=${FIZZ:-"$HOME/.cache/fizzbee/fizzbee-v0.5.4-linux_x86/fizz"}
output=${DELIVERY_MODEL_OUTPUT:-".cache/delivery-model"}
mode=${1:-positive}
mkdir -p "$output"
if [[ ! -x "$fizz" ]]; then
    echo "Install the pinned FizzBee 0.5.4 distribution or set FIZZ" >&2
    exit 1
fi
if [[ "$mode" != positive && "$mode" != negative ]]; then
    echo "Expected positive or negative" >&2
    exit 1
fi
for model in admission lifecycle; do
    source="verification/delivery/$model.fizz"
    if [[ "$mode" == negative ]]; then
        fault=early
        invariant=Conservation
        if [[ "$model" == lifecycle ]]; then
            fault=double
            invariant=SingleFinalization
        fi
        source="$output/$model-$fault.fizz"
        sed "s/FAULT = \"none\"/FAULT = \"$fault\"/" \
            "verification/delivery/$model.fizz" > "$source"
    fi
    log="$output/$model-$mode.log"
    status=0
    timeout 300 "$fizz" --output-dir "$output/$model-$mode" "$source" > "$log" 2>&1 || status=$?
    cat "$log"
    if [[ "$mode" == positive ]]; then
        [[ "$status" == 0 ]]
        grep -q 'PASSED: Model checker completed successfully' "$log"
    else
        [[ "$status" != 124 ]]
        grep -Eq "^FAILED: Model checker failed[.] Invariant: +${invariant}$" "$log"
    fi
done
