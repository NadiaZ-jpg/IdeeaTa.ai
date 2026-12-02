import json
import os
import sys
from datetime import datetime, timezone

from flask import Flask, render_template

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATUS_FILE = os.environ.get("WATCHDOG_STATUS_FILE", os.path.join(BASE_DIR, "status.json"))
STALE_AFTER_SECONDS = 180  # dacă Watchdog nu a mai scris de 3 minute, datele sunt vechi

# Implicit doar local. Dashboard-ul se vede prin tunel SSH sau prin nginx cu parolă.
HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("DASHBOARD_PORT", "5000"))

app = Flask(__name__)


def _mark_stale(domain):
    iso = domain.get("last_check_iso")
    if not iso:
        return domain
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return domain
    if age > STALE_AFTER_SECONDS:
        domain = dict(domain)
        domain["last_check"] = f"{domain.get('last_check', '')} (VECHI: Watchdog nu a mai verificat de {int(age // 60)} min)"
    return domain


def load_real_status():
    default_data = {
        "domains": [{"url": "https://ideeata.ai", "status": "UNKNOWN", "last_check": "Așteptare watchdog..."}],
        "alerts": [],
    }
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("alerts", [])
            data["domains"] = [_mark_stale(d) for d in data.get("domains") or default_data["domains"]]
            return data
        except Exception as e:
            print(f"Eroare citire {STATUS_FILE}: {e}")
    return default_data


@app.route("/")
def index():
    status_data = load_real_status()
    return render_template("index.html", domains=status_data["domains"], alerts=status_data["alerts"])


if __name__ == "__main__":
    # debug=False: debugger-ul Werkzeug permite execuție de cod pe server.
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False)
