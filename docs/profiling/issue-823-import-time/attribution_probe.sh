#!/usr/bin/env bash
# Reproduce the attribution experiments behind the issue-823 ExecPlan.
#
# Extracts a release with `git archive` so no wheel or editable install can
# shadow the tree, then counts the `cuprum.*` modules reached from
# `import cuprum.sh` under four conditions: as shipped, with an emptied
# `cuprum/__init__.py`, with the three `SafeCmd` mixin modules replaced by
# stubs, and with the mixin bases dropped from `SafeCmd` altogether.
#
# The conditions are cumulative: the tree is mutated in place and measured
# after each change, so each count keeps every earlier intervention. The third
# condition therefore measures the mixins with the facade already empty, not
# the mixins alone; the fourth keeps both earlier changes.
#
# A release that lacks a mixin module, or whose `SafeCmd` does not declare the
# expected bases, records that stage as "n/a" and continues rather than failing:
# beta2 predates the byte-stream and detached-launch mixins, so its fourth stage
# is not applicable and the README marks that cell accordingly.
#
# Usage: attribution_probe.sh PYTHON TAG_OR_REF OUTPUT_DIR
set -euo pipefail

python=$1
revision=$2
out=$3

mkdir -p "$out"
git archive "$revision" cuprum | tar -x -C "$out"

count() {
  local label=$1
  "$python" -P -S - "$out" "$label" <<'PY'
import sys

root, label = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)
try:
    import cuprum.sh  # noqa: F401
except Exception as exc:  # noqa: BLE001 - a broken experiment is data too
    print(f"{label} failed: {exc!r}", file=sys.stderr)
    raise SystemExit(1)
names = sorted(
    name for name in sys.modules if name == "cuprum" or name.startswith("cuprum.")
)
print(f"{label} {len(names)} modules", file=sys.stderr)
print("\n".join(names))
PY
}

count shipped > "$out/module-set-shipped.txt"

: > "$out/cuprum/__init__.py"
find "$out/cuprum" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
count empty-facade > "$out/module-set-empty-facade.txt"

# The mixins are defined in their own modules, so emptying those removes each
# mixin's import closure while leaving class names for SafeCmd to inherit.
"$python" - "$out" <<'PY'
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
# Each replacement keeps every name the module exports, so the only thing
# removed is the import closure each real definition pulls in.
HEADER = '"""Stubbed for attribution."""\n\n\n'
STUBS = {
    "cuprum/_process_handle/owned_start.py": (
        "class _OwnedStart:\n    pass\n\n\n"
        "def _spawn_owned_run(*args, **kwargs):\n"
        '    raise NotImplementedError("stubbed for attribution")\n\n\n'
        "def _with_capture(*args, **kwargs):\n"
        '    raise NotImplementedError("stubbed for attribution")\n'
    ),
    "cuprum/_byte_stream/owned_start.py": "class _OwnedBytesStart:\n    pass\n",
    "cuprum/_detached_launch.py": (
        "class DetachedLaunch:\n    pass\n\n\n"
        "class _DetachedLaunchEntryPoints:\n    pass\n\n\n"
        "def _launch_detached(*args, **kwargs):\n"
        '    raise NotImplementedError("stubbed for attribution")\n'
    ),
}
for rel, body in STUBS.items():
    path = root / rel
    if not path.exists():
        print(f"absent: {rel}", file=sys.stderr)
        continue
    path.write_text(HEADER + body, encoding="utf-8")
    print(f"stubbed: {rel}", file=sys.stderr)
PY
find "$out/cuprum" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
count stubbed-mixins > "$out/module-set-stubbed-mixins.txt"

# A stronger variant: drop the three mixin bases from `SafeCmd` entirely, so
# `safe_cmd` never imports their modules at all. A release that predates those
# mixins lacks the imports, so this stage records "n/a" and the run continues
# rather than aborting half-way; the mutation decides applicability.
if "$python" - "$out" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / "cuprum" / "sh" / "safe_cmd.py"
text = path.read_text(encoding="utf-8")
for line in (
    "from cuprum._byte_stream.owned_start import _OwnedBytesStart\n",
    "from cuprum._detached_launch import _DetachedLaunchEntryPoints\n",
    "from cuprum._process_handle.owned_start import _OwnedStart\n",
):
    if line not in text:
        print(f"absent import: {line.strip()}", file=sys.stderr)
        raise SystemExit(1)
    text = text.replace(line, "")
rewritten = text.replace(
    "    _OwnedStart,\n    _OwnedBytesStart,\n    _DetachedLaunchEntryPoints,\n",
    "",
)
if rewritten == text:
    print("class bases not rewritten", file=sys.stderr)
    raise SystemExit(1)
path.write_text(rewritten, encoding="utf-8")
PY
then
  find "$out/cuprum" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
  count mixin-bases-removed > "$out/module-set-mixin-bases-removed.txt"
else
  echo "mixin-bases-removed not applicable on $revision" >&2
  printf 'n/a\n' > "$out/module-set-mixin-bases-removed.txt"
fi
