"""Operator-only scheduled capture; no historical date override."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'admin-backend'))
import db
import inventory_snapshots


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--expected-db', required=True)
    args = parser.parse_args()
    if db.DB_NAME != args.expected_db:
        parser.error('Unexpected inventory database')
    result = inventory_snapshots.capture()
    print(json.dumps(result))
    if result['status'] == 'outside_window':
        parser.exit(2, 'Outside the Beijing month-end capture window; no historical data fabricated\n')
