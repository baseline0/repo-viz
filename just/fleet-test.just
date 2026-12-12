# Vendored from fleet-base @ v0.8.0. Do not edit: the next install overwrites this file.
# Update: uv run python -m fleet_base.vendor_just install <this repo> (run in fleet-base's checkout)
# fleet-test-sha256: cf2f5d66a1f6eed7756eca0dbc819b1d3f7128563fe1695547124b0e3eada2b4
# fleet-test-body

# Run the unit tests in tests/unit. Arguments go to pytest, for example: just fleet-test -k parser
# FLEET_TEST_WORKERS controls xdist parallelism (default 4). Set to 0 to disable; falls back when xdist is absent.
[group("test")]
fleet-test *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    workers="${FLEET_TEST_WORKERS:-4}"
    if [ "$workers" != "0" ] && uv run python -c "import xdist" >/dev/null 2>&1; then
        exec uv run pytest tests/unit -q -n "$workers" {{ARGS}}
    else
        exec uv run pytest tests/unit -q {{ARGS}}
    fi

# Verify this copy is unedited: the hash in its header must match the body below the marker.
[group("test")]
check-fleet-test:
    #!/usr/bin/env bash
    set -euo pipefail
    want=$(sed -n 's/^# fleet-test-sha256: //p' just/fleet-test.just)
    got=$(sed -n '/^# fleet-test-body$/,$p' just/fleet-test.just | sha256sum | cut -d' ' -f1)
    if [ "$want" != "$got" ]; then
        echo "just/fleet-test.just was edited by hand (header $want, body $got). Reinstall it from fleet-base." >&2
        exit 1
    fi
    echo "just/fleet-test.just matches fleet-base"
