import os
from sqlalchemy import create_engine, text
from dotenv import load_dotenv

load_dotenv()

db_uri = os.getenv('SUPABASE_DB_URI')
if db_uri:
    if db_uri.startswith('postgresql+psycopg://'):
        db_uri = db_uri.replace('postgresql+psycopg://', 'postgresql+psycopg2://')
    elif db_uri.startswith('postgresql://'):
        db_uri = db_uri.replace('postgresql://', 'postgresql+psycopg2://')

print("Connecting to Supabase (Timeout set to 10s)...")
try:
    # Added a 10-second connection timeout so it doesn't hang forever
    engine = create_engine(db_uri, connect_args={"connect_timeout": 10})
    
    with engine.connect() as conn:
        print("✅ Connected successfully!")
        
        # Fetch just 1 row to test if data exists instantly
        movie = conn.execute(text("SELECT title FROM movies LIMIT 1")).fetchone()
        show = conn.execute(text("SELECT name FROM tv_shows LIMIT 1")).fetchone()
        
        if movie:
            print(f"✅ Movies table has data (e.g., '{movie[0]}')")
        else:
            print("❌ Movies table is EMPTY.")
            
        if show:
            print(f"✅ TV table has data (e.g., '{show[0]}')")
        else:
            print("❌ TV table is EMPTY.")
            
except Exception as e:
    print(f"❌ Database error: {e}")