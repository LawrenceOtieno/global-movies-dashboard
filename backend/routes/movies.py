"""
routes/movies.py — movie endpoints backed by Supabase + Upstash Vector.
"""

import json
import os
import time

import requests
from flask import Blueprint, jsonify, request
from sqlalchemy import create_engine, text, bindparam
from dotenv import load_dotenv
from upstash_vector import Index

from config import TMDB_API_KEY, TMDB_BASE_URL, fetch_tmdb_genre_map

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

movies_bp = Blueprint("movies", __name__)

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
    connect_args={"connect_timeout": 10}
)

upstash_index = Index(
    url=os.getenv('UPSTASH_VECTOR_REST_URL'),
    token=os.getenv('UPSTASH_VECTOR_REST_TOKEN'),
)

TMDB_GENRE_MAP = fetch_tmdb_genre_map("movie")
if TMDB_GENRE_MAP:
    print(f"Movie TMDB live lookup enabled ({len(TMDB_GENRE_MAP)} genres loaded).")

MIN_SIMILARITY = 0.40


def safe_int(v):
    if v is None: return None
    try:
        if v != v: return None
    except Exception: pass
    try:
        if isinstance(v, str):
            v = v.replace(',', '').strip()
        return int(float(v))
    except (ValueError, TypeError): return None


def safe_float(v, ndigits=None):
    if v is None: return None
    try:
        if v != v: return None
    except Exception: pass
    try:
        if isinstance(v, str):
            v = v.replace(',', '').strip()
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


print("Loading movie analytics from disk...")
_t0 = time.time()
CACHED_SUMMARY_STATS = load_cached('movie', 'summary_stats', {})
CACHED_GENRE_DISTRIBUTION = load_cached('movie', 'genre_distribution', {"genres": [], "uncategorized_count": 0, "uncategorized_percentage": 0.0})
CACHED_DECADE_TRENDS = load_cached('movie', 'decade_trends', [])
CACHED_COMPANY_PERFORMANCE = load_cached('movie', 'production_companies_performance', [])
CACHED_COUNTRY_PERFORMANCE = load_cached('movie', 'production_countries_performance', [])
CACHED_RANKINGS = load_cached('movie', 'movie_rankings', {"top": [], "bottom": []})
CACHED_CULT_CLASSICS = load_cached('movie', 'cult_classics', {"hidden_gems": [], "overrated": [], "all_points": []})
print(f"  Loaded analytics in {time.time() - _t0:.2f}s")

FULL_SELECT = """
    SELECT id, title, genres, keywords, primary_production_company,
           original_language, production_countries, spoken_languages,
           original_title, vote_count, release_year
    FROM movies
"""

def find_source_movie(title: str):
    """Fast SQL query: Tries exact match, then prefix."""
    try:
        with engine.connect() as conn:
            # 1. Exact match (Instant)
            q_exact = text(FULL_SELECT + " WHERE LOWER(title) = LOWER(:t) LIMIT 1")
            row = conn.execute(q_exact, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
            # 2. Starts with
            q_prefix = text(FULL_SELECT + " WHERE title ILIKE :t || '%' LIMIT 1")
            row = conn.execute(q_prefix, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
            # 3. Contains
            q_contains = text(FULL_SELECT + " WHERE title ILIKE '%' || :t || '%' LIMIT 1")
            row = conn.execute(q_contains, {"t": title}).fetchone()
            if row: return dict(row._mapping)
            
    except Exception as e:
        print(f"SQL Error searching for movie: {e}")
        
    return None

# ---------- Routes ----------
@movies_bp.route("/api/health", methods=["GET"])
def health_check():
    return jsonify({
        "status": "healthy",
        "total_movies": 1136706,
        "recommender_ready": True,
        "vector_backend": "upstash",
    })

@movies_bp.route("/api/model-metadata", methods=["GET"])
def model_metadata():
    try:
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT payload FROM analytics_cache WHERE content_type='movie' AND key='model_metadata'"
            )).fetchone()
        meta = row[0] if row else {}
    except Exception:
        meta = {}
    return jsonify({**meta, "recommender_ready": True})


@movies_bp.route("/api/summary-stats", methods=["GET"])
def summary_stats(): return jsonify(CACHED_SUMMARY_STATS)

@movies_bp.route("/api/movie-rankings", methods=["GET"])
def movie_rankings(): return jsonify(CACHED_RANKINGS)

@movies_bp.route("/api/genre-distribution", methods=["GET"])
def genre_distribution(): return jsonify(CACHED_GENRE_DISTRIBUTION)

@movies_bp.route("/api/decade-trends", methods=["GET"])
def decade_trends(): return jsonify(CACHED_DECADE_TRENDS)

@movies_bp.route("/api/production-companies-performance", methods=["GET"])
def production_companies_performance(): return jsonify(CACHED_COMPANY_PERFORMANCE)

@movies_bp.route("/api/production-countries-performance", methods=["GET"])
def production_countries_performance(): return jsonify(CACHED_COUNTRY_PERFORMANCE)

@movies_bp.route("/api/cult-classics", methods=["GET"])
def cult_classics(): return jsonify(CACHED_CULT_CLASSICS)


@movies_bp.route("/api/recommend", methods=["GET"])
def recommend():
    title = request.args.get("title", "").strip()
    n = int(request.args.get("n", 10))
    if not title:
        return jsonify({"error": "Pass a ?title= query param"}), 400

    source_row = find_source_movie(title)

    if not source_row:
        return jsonify({"error": f"No movie found matching '{title}'."}), 404

    source_title = source_row["title"]
    source_id = source_row["id"]

    try:
        # Fetch the vector first, then query!
        fetch_res = upstash_index.fetch([str(source_id)], include_vectors=True)
        if not fetch_res:
            return jsonify({"error": "Source movie vector not found in Upstash."}), 404
        
        source_vector = fetch_res[0].vector
        
        res = upstash_index.query(
            vector=source_vector,
            top_k=n + 1,
            include_metadata=True,
            include_vectors=False,
        )
    except Exception as e:
        print(f"UPSTASH ERROR: {e}")
        return jsonify({"error": f"Upstash query failed: {e}"}), 500

    matches = []
    for m in res:
        if str(m.id) == str(source_id):
            continue
        if m.score is None or m.score < MIN_SIMILARITY:
            continue
        matches.append(m)
        if len(matches) >= n:
            break

    if not matches:
        return jsonify({
            "source_title": source_title,
            "source": "upstash",
            "recommendations": [],
            "accuracy_note": "No close match found."
        })

    # FETCH REAL VOTE COUNTS AND YEARS FROM SUPABASE (IDs are TEXT columns!)
    ids = [str(m.id) for m in matches]
    enrich = {}
    try:
        enrich_q = text("SELECT id, vote_count, release_year FROM movies WHERE id IN :ids").bindparams(bindparam("ids", expanding=True))
        with engine.connect() as conn:
            rows = conn.execute(enrich_q, {"ids": ids}).fetchall()
        enrich = {str(r[0]): {"vote_count": r[1], "release_year": r[2]} for r in rows}
    except Exception as e:
        print(f"Enrich query failed (falling back to 0s): {e}")

    return jsonify({
        "source_title": source_title,
        "source": "upstash",
        "recommendations": [
            {
                "title": m.metadata.get("title", "Unknown Title"),
                "year": safe_int(enrich.get(str(m.id), {}).get("release_year")) or 0,
                "match": safe_float((m.score or 0) * 100, 1) or 0,
                "weighted_rating": safe_float(m.metadata.get("weighted_rating"), 2) or 0,
                "vote_count": safe_int(enrich.get(str(m.id), {}).get("vote_count")) or 0,
            }
            for m in matches
        ],
    })