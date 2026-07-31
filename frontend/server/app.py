"""Thin proxy between the frontend and the hearing search index.

Same shape as the legislation frontend's `main.py`: the browser posts to a
same-origin `/search`, this forwards to the Modal-hosted index, and the built
SPA is served from the same process in production. Keeping the Modal URL
server-side means the frontend has no deployment-specific configuration in it.

`SEARCH_BACKEND` is unset by default and the endpoint returns 503 until the
index exists — the frontend treats that as "fall back to the bundled demo
index" rather than as an error state, so the app is usable before the backend
is built.

Run:
    SEARCH_BACKEND=https://<your-modal-app>.modal.run/search \\
      uv run python server/app.py
"""

from __future__ import annotations

import os

import requests
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

app = Flask(__name__, static_folder="../dist", static_url_path="")
CORS(app)

SEARCH_BACKEND = os.environ.get(
    "SEARCH_BACKEND",
    "https://nathaniellovin--committee-search-flask-app.modal.run/search",
)
TIMEOUT = 60

# Exactly the filters modal_search.py's SearchRequest accepts. Anything else is
# dropped rather than forwarded — FastAPI would reject the request outright, so a
# stray key would turn into a 422 for the whole search. Note there is no `role`
# filter server-side; the frontend applies that one locally.
FILTER_KEYS = (
    "committee",
    "chamber",
    "caption_name",
    "speaker",
    "date_from",
    "date_to",
)


@app.route("/search", methods=["POST"])
def search():
    if not SEARCH_BACKEND:
        # Not an error worth logging loudly — the frontend treats a failure here
        # as "use the bundled demo index".
        return jsonify({"error": "no search backend configured"}), 503

    payload = request.get_json(silent=True) or {}
    query = (payload.get("query") or "").strip()
    if not query:
        return jsonify({"error": "query is required"}), 400

    body = {"query": query, "k": payload.get("k", 30)}
    for key in FILTER_KEYS:
        value = payload.get(key)
        if value and value != "All":
            body[key] = value

    try:
        resp = requests.post(SEARCH_BACKEND, json=body, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        return jsonify({"error": str(exc)}), 502

    # Passed through unchanged: the response envelope
    # ({results, n_results, may_have_more, ...}) is what the frontend reads.
    return jsonify(resp.json())


@app.route("/committees")
def committees():
    """Filter options, for when the result set stops being a good enough source."""
    if not SEARCH_BACKEND:
        return jsonify([]), 503
    try:
        resp = requests.get(SEARCH_BACKEND.replace("/search", "/committees"), timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify(resp.json())


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


if __name__ == "__main__":
    app.run(port=5000, debug=True)
