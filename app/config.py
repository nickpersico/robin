import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    _db_url = os.environ.get("DATABASE_URL", "postgresql://localhost/robin")
    # Fly.io provides postgres:// which SQLAlchemy 2.x requires as postgresql://
    if _db_url.startswith("postgres://"):
        _db_url = _db_url.replace("postgres://", "postgresql://", 1)
    SQLALCHEMY_DATABASE_URI = _db_url
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # 5 are kept open and up to 15 more opened when busy. Website requests, AI
    # apps and lead checks can need 17 at once, plus one for a token refresh.
    SQLALCHEMY_ENGINE_OPTIONS = {"max_overflow": 15}

    CLOSE_CLIENT_ID = os.environ.get("CLOSE_CLIENT_ID")
    CLOSE_CLIENT_SECRET = os.environ.get("CLOSE_CLIENT_SECRET")
    CLOSE_REDIRECT_URI = os.environ.get("CLOSE_REDIRECT_URI")

    # Where people reach Robin, with no trailing slash. Taken from the sign-in
    # return address unless set.
    PUBLIC_URL = (
        os.environ.get("PUBLIC_URL")
        or (CLOSE_REDIRECT_URI or "http://localhost:5000").split("/auth/")[0]
    ).rstrip("/")
    # Lets AI apps connect to Robin over MCP. Off unless set to "true".
    MCP_ENABLED = os.environ.get("MCP_ENABLED", "").strip().lower() == "true"
    # Also lets them make changes, for people who agreed to it. Off unless "true".
    MCP_WRITES_ENABLED = os.environ.get("MCP_WRITES_ENABLED", "").strip().lower() == "true"

    CLOSE_AUTHORIZE_URL = "https://app.close.com/oauth2/authorize/"
    CLOSE_TOKEN_URL = "https://api.close.com/oauth2/token/"
    CLOSE_API_BASE = "https://api.close.com/api/v1"
