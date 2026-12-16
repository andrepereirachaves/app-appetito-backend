"""Supabase clients for the Appetito core backend.

Two clients, two powers:
- supabase_admin (service_role): data access that bypasses RLS. Only the
  backend holds this key; frontends never connect to Supabase directly.
- auth client (publishable/anon key): Supabase Auth operations mediated
  by this backend (register, login, token validation). Created per call
  so sessions never bleed between users. When SUPABASE_ANON_KEY is not
  configured, get_auth_client() returns None and auth endpoints fail
  closed with 503 instead of breaking the rest of the app at import.
"""

import os
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY")

if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise ValueError("Supabase environment variables not configured")

supabase_admin: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


def get_admin_db() -> Client:
    if supabase_admin is None:
        raise RuntimeError("Supabase admin client not initialized")
    return supabase_admin


def get_auth_client() -> Client | None:
    """Fresh Supabase client for Auth calls, or None when unconfigured."""
    anon_key = os.getenv("SUPABASE_ANON_KEY") or SUPABASE_ANON_KEY
    if not SUPABASE_URL or not anon_key:
        return None
    return create_client(SUPABASE_URL, anon_key)
