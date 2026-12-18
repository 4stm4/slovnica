#!/bin/sh
# Local launcher. Working data defaults to ./data next to this script.
set -eu
cd "$(dirname "$0")"
if command -v uv >/dev/null 2>&1; then
    exec uv run --quiet --python 3.13 --with-requirements requirements.lock python -m slovnica "$@"
fi
if [ ! -x .venv/bin/python ]; then
    if ! command -v python3.13 >/dev/null 2>&1; then
        echo 'Нужен uv или Python 3.13. Для Docker Compose см. README.md.' >&2
        exit 1
    fi
    python3.13 -m venv .venv
fi
if ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3,13))'; then
    echo 'Для этой версии создайте отдельную .venv с Python 3.13.' >&2
    exit 1
fi
if ! cmp -s requirements.lock .venv/slovnica.lock; then
    .venv/bin/python -m pip install -r requirements.lock >&2
    cp requirements.lock .venv/slovnica.lock
fi
exec .venv/bin/python -m slovnica "$@"
