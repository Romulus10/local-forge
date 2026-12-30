from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    llm_base_url: str = "http://llama-cpp:8080/v1"
    llm_model: str = "qwen3.5-9b-q3_k_m"
    llm_ctx_size: int = 16384
    llm_timeout: float = 420.0
    llm_sync_wait_timeout: float = 60.0
    llm_health_poll_interval: float = 2.0
    llm_health_ready_poll_interval: float = 15.0
    data_dir: Path = Path("/app/data")
    projects_dir: Path = Path("/app/projects")
    max_agent_steps: int = 25
    execution_review_passes: int = 2
    triage_discovery_steps: int = 4
    triage_followup_steps: int = 3
    triage_max_tokens: int = 3072
    git_author_name: str = "Local Forge"
    git_author_email: str = "local-forge@localhost"
    git_https_token: str = ""
    git_command_timeout: int = 120
    run_command_timeout: int = 120
    qdrant_url: str = ""
    embedding_base_url: str = ""
    embedding_model: str = "local-embed"
    rag_collection: str = "local_forge_docs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "local_forge.db"

    @property
    def skills_dir(self) -> Path:
        return self.data_dir / "skills"

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"


settings = Settings()
