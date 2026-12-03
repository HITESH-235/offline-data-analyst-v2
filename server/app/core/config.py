import os
import logging # used for printing logs
from pydantic_settings import BaseSettings
from pydantic import SecretStr, Field
from typing import Literal

class Settings(BaseSettings):
    APP_NAME: str = os.getenv("APP_NAME", "Offline Data Analyst V2")
    DEBUG: bool = os.getenv("DEBUG", "True").lower() == "true"
    HOST: str = os.getenv("HOST", "0.0.0.0")  # Bind to 0.0.0.0 for Docker compatibility
    PORT: int = int(os.getenv("PORT", "8000"))
    
    # Workspace storage paths (mount point in Docker)
    WORKSPACE_DIR: str = os.getenv(
        "WORKSPACE_DIR", 
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../workspace"))
    )
    
    # Pre-loaded fixed datasets catalog directory
    DATASETS_DIR: str = os.getenv(
        "DATASETS_DIR",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../datasets"))
    )
    
    # Database configurations
    METADATA_DB_URL: str = os.getenv("METADATA_DB_URL", "sqlite:///workspace/metadata.db")
    
    # Hosted inference is optional. Keep credentials in the local environment.
    LLM_PROVIDER: Literal["ollama", "openrouter"] = "ollama"
    OPENROUTER_API_KEY: SecretStr = SecretStr("")
    OPENROUTER_MODEL: str = "nvidia/nemotron-3.5-super-vl:free"

    CHAT_REQUEST_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0, le=3600)
    OLLAMA_CHAT_REQUEST_TIMEOUT_SECONDS: float = Field(default=360.0, gt=0, le=3600)
    METRIC_SOURCE_REPRESENTATION: Literal["canonical", "tables", "relationships"] = "canonical"

    # Ollama configurations
    OLLAMA_BASE_URL: str = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:7b")

    class Config:
        env_file = ".env"
        extra = "ignore"

settings = Settings()

# Configure logging format and default level
def setup_logging():
    logging.basicConfig(
        level=logging.INFO if not settings.DEBUG else logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler()
        ]
    )
