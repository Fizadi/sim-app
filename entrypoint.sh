#!/usr/bin/env bash
set -e
echo "[entrypoint] waiting for DB..."
python - <<'PY'
import time, os, pyodbc
cs = (
    f"DRIVER={{{os.environ.get('DB_DRIVER','ODBC Driver 18 for SQL Server')}}};"
    f"SERVER={os.environ['DB_SERVER']};DATABASE={os.environ['DB_NAME']};"
    f"UID={os.environ['DB_USER']};PWD={os.environ['DB_PASSWORD']};"
    "TrustServerCertificate=yes;"
)
for i in range(30):
    try:
        pyodbc.connect(cs, timeout=3).close()
        print("DB ready"); break
    except Exception as e:
        print(f"  try {i+1}/30: {e}"); time.sleep(2)
else:
    raise SystemExit("DB not reachable")
PY
exec gunicorn -w 2 -b 0.0.0.0:5001 "run:app"
