#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
if [ ! -f config.json ]; then
    cp config.example.json config.json
    echo "Created config.json - edit it to connect a real LLM."
else
    echo "config.json already exists - left untouched."
fi
echo "Done. Run with: .venv/bin/python roleplay_stage.py"
