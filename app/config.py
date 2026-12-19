"""Application settings, read from environment variables (and an optional .env file) with typed defaults."""

from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables and .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Telegram bot & backend ---
    telegram_bot_token: str = ""
    admin_telegram_id: Optional[int] = None
    backend_url: str = "http://localhost:8000"
    # Shared secret the bot sends in the X-Internal-Token header; the backend rejects calls without it.
    internal_api_token: str = ""
    # Development only: show email verification codes in the chat when SMTP is not configured.
    dev_mode: bool = False

    # --- Ollama LLM & embeddings ---
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "qwen2.5:7b"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_keep_alive: str = "24h"
    ollama_num_predict: int = 400

    # --- ChromaDB & policy RAG ---
    chroma_host: str = "chromadb"
    chroma_port: int = 8000
    chroma_collection: str = "country_park_policy"
    policy_pdf_path: str = "data/country_park_club_policy.pdf"
    rag_chunk_size: int = 700
    rag_top_k: int = 4

    # --- Databases ---
    database_url: str = "sqlite:///./country_park.db"
    langgraph_db_path: str = "./langgraph_state.db"

    # --- SMTP email ---
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_email: str = ""
    smtp_app_password: str = ""
    smtp_sender_name: str = "Country Park Club"

    # --- Google Calendar ---
    enable_google_calendar: bool = True
    google_service_account_file: str = "/app/credentials/google_service_account.json"
    club_schedule_calendar_id: str = ""
    google_calendar_timezone: str = "Asia/Jerusalem"

    # --- Background maintenance (plan expiry, request expiry, monthly calendar sync; the PDF is indexed at start-up) ---
    maintenance_interval_minutes: int = 15


settings = Settings()
