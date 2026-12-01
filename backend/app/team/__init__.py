"""Hosted team API (Supabase Postgres + Supabase Auth). Separate from the local sidecar in app/main.py:
run it with `uvicorn app.team.main:app`. It connects as the database owner, so every permission is
checked here in code (service.py); the RLS policies in supabase/migrations protect direct client access."""
