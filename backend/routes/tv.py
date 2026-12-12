"""
routes/tv.py — TV endpoints backed by Supabase + Pinecone.
"""

import json
import os
import time

from flask import Blueprint, jsonify, request
from sqlalchemy import create_engine, text
from dotenv import load_dotenv
from pinecone import Pinecone

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

tv_bp = Blueprint("tv", __name__, url_prefix="/api/tv")

# --- Connection Pooling ---
DB_URI = os.getenv('SUPABASE_DB_URI')
if DB_URI:
    if DB_URI.startswith('postgresql+psycopg://'):
        DB_URI = DB_URI.replace('postgresql+psycopg://', 'postgresql+psycopg2://')
    elif DB_URI.startswith('postgresql://'):
        DB_URI = DB_URI.replace('postgresql://', 'postgresql+psycopg2://')

engine = create_engine(
    DB_URI,
    pool_pre_ping=True,
    pool_size=3,
    max_overflow=5,
    pool_timeout=30,
    pool_recycle=300,
    connect_args={
        "connect_timeout": 10,
        "options": "-c statement_timeout=8000"
    }
)

pc = Pinecone(api_key=os.getenv('PINECONE_API_KEY'))
TV_INDEX_NAME = os.getenv('PINECONE_TV_INDEX')
tv_index = pc.Index(TV_INDEX_NAME)

MIN_SIMILARITY = 0.15


def safe_int(v):
    if v is None: return None
    try:
        if v != v: return None
    except Exception: pass
    try: return int(float(v))
    except (ValueError, TypeError): return None


def safe_float(v, ndigits=None):
    if v is None: return None
    try:
        if v != v: return None
    except Exception: pass
    try:
        f = float(v)
        return round(f, ndigits) if ndigits is not None else f
    except (ValueError, TypeError): return None


# ---------- Cached analytics from disk ----------
CACHE_DIR = os.path.join(os.path.dirname(__file__), '..', 'analytics_cache')


def load_cached(content_type: str, key: str, default):
    path = os.path.join(CACHE_DIR, f"{content_type}_{key}.json")
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        print(f"  WARNING: could not load {path}: {e}. Using default.")
        return default


print("Loading TV analytics from disk...")
_t0 = time.time()
CACHED_SUMMARY_STATS = load_cached('tv', 'summary_stats', {})
CACHED_GENRE_DISTRIBUTION = load_cached('tv', 'genre_distribution', {"genres": [], "uncategorized_count": 0, "uncategorized_percentage": 0.0})
CACHED_DECADE_TRENDS = load_cached('tv', 'decade_trends', [])
CACHED_NETWORK_PERFORMANCE = load_cached('tv', 'network_performance', [])
CACHED_COMPANY_PERFORMANCE = load_cached('tv', 'production_companies_performance', [])
CACHED_COUNTRY_PERFORMANCE = load_cached('tv', 'production_countries_performance', [])
CACHED_RANKINGS = load_cached('tv', 'show_rankings', {"top": [], "bottom": []})
CACHED_CULT_CLASSICS = load_cached('tv', 'cult_classics', {"hidden_gems": [], "overrated": [], "all_points": []})
print(f"  Loaded TV analytics in {time.time() - _t0:.2f}s")


# ---------- Source show lookup ----------
def find_source_show(title: str):
    """Fast SQL query: Tries exact match, then prefix."""
    try:
        with engine.connect() as conn:
            # 1. Exact match
            q_exact = text("SELECT id, name, genres, created_by, primary_network, primary_production_company, original_language, vote_count, first_air_year FROM tv_shows WHERE name = :t LIMIT 1")
            row = conn.execute(q_exact, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
            # 2. Case-insensitive exact
            q_iexact = text("SELECT id, name, genres, created_by, primary_network, primary_production_company, original_language, vote_count, first_air_year FROM tv_shows WHERE name ILIKE :t LIMIT 1")
            row = conn.execute(q_iexact, {"t": title}).fetchone()
            if row: return dict(row._mapping)

            # 3. Starts with
            q_prefix = text("SELECT id, name, genres, created_by, primary_network, primary_production_company, original_language, vote_count, first_air_year FROM tv_shows WHERE name ILIKE :t || '%' LIMIT 1")
            row = conn.execute(q_prefix, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
            # 4. Contains
            q_contains = text("SELECT id, name, genres, created_by, primary_network, primary_production_company, original_language, vote_count, first_air_year FROM tv_shows WHERE name ILIKE '%' || :t || '%' LIMIT 1")
            row = conn.execute(q_contains, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
    except Exception as e:
        print(f"SQL Error searching for TV show: {e}")
        
    return None


# ---------- Routes ----------
@tv_bp.route("/health", methods=["GET"])
def health_check():
    return jsonify({"status": "healthy", "total_shows": 250000, "recommender_ready": True})

@tv_bp.route("/model-metadata", methods=["GET"])
def model_metadata():
    try:
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT payload FROM analytics_cache WHERE content_type='tv' AND key='model_metadata'"
            )).fetchone()
        meta = row[0] if row else {}
    except Exception:
        meta = {}
    return jsonify({**meta, "recommender_ready": True})

@tv_bp.route("/summary-stats", methods=["GET"])
def summary_stats(): return jsonify(CACHED_SUMMARY_STATS)

@tv_bp.route("/show-rankings", methods=["GET"])
def show_rankings(): return jsonify(CACHED_RANKINGS)

@tv_bp.route("/genre-distribution", methods=["GET"])
def genre_distribution(): return jsonify(CACHED_GENRE_DISTRIBUTION)

@tv_bp.route("/decade-trends", methods=["GET"])
def decade_trends(): return jsonify(CACHED_DECADE_TRENDS)

@tv_bp.route("/network-performance", methods=["GET"])
def network_performance(): return jsonify(CACHED_NETWORK_PERFORMANCE)

@tv_bp.route("/production-companies-performance", methods=["GET"])
def production_companies_performance(): return jsonify(CACHED_COMPANY_PERFORMANCE)

@tv_bp.route("/production-countries-performance", methods=["GET"])
def production_countries_performance(): return jsonify(CACHED_COUNTRY_PERFORMANCE)

@tv_bp.route("/cult-classics", methods=["GET"])
def cult_classics(): return jsonify(CACHED_CULT_CLASSICS)


@tv_bp.route("/recommend", methods=["GET"])
def recommend():
    title = request.args.get("title", "").strip()
    n = int(request.args.get("n", 10))
    if not title:
        return jsonify({"error": "Pass a ?title= query param"}), 400

    source_row = find_source_show(title)

    if not source_row:
        return jsonify({"error": f"No show found matching '{title}'."}), 404

    source_title = source_row["name"]
    source_id = source_row["id"]

    try:
        res = tv_index.query(
            id=str(source_id),
            top_k=n + 1,
            include_metadata=True,
        )
    except Exception as e:
        return jsonify({"error": f"Pinecone query failed: {e}"}), 500

    matches = [m for m in res.get("matches", []) if str(m["id"]) != str(source_id)]
    matches = [m for m in matches if m["score"] >= MIN_SIMILARITY]
    matches = matches[:n]

    if not matches:
        return jsonify({
            "source_title": source_title,
            "source": "pinecone",
            "recommendations": [],
            "accuracy_note": "No close match found."
        })

    # FIX: Pass integer IDs directly. NEVER cast the database column.
    ids = [int(m["id"]) for m in matches]
    enrich_q = text("SELECT id, vote_count, first_air_year FROM tv_shows WHERE id = ANY(:ids)")
    with engine.connect() as conn:
        rows = conn.execute(enrich_q, {"ids": ids}).fetchall()
    enrich = {str(r[0]): {"vote_count": r[1], "first_air_year": r[2]} for r in rows}

    return jsonify({
        "source_title": source_title,
        "source": "pinecone",
        "recommendations": [
            {
                "name": m["metadata"].get("title"),
                "year": safe_int(enrich.get(str(m["id"]), {}).get("first_air_year")),
                "match": safe_float(m["score"] * 100, 1),
                "weighted_rating": safe_float(m["metadata"].get("weighted_rating"), 2),
                "vote_count": safe_int(enrich.get(str(m["id"]), {}).get("vote_count")),
            }
            for m in matches
        ],
    })