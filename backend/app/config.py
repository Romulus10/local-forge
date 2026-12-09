from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    llm_base_url: str = "http://llama-cpp:8080/v1"
    llm_model: str = "qwen3.5-9b-q3_k_m"
    llm_timeout: float = 300.0
    data_dir: Path = Path("/app/data")
    projects_dir: Path = Path("/app/projects")
    max_agent_steps: int = 15

    @property
    def db_path(self) -> Path:
        return self.data_dir / "local_forge.db"

    @property
    def skills_dir(self) -> Path:
        return self.data_dir / "skills"


settings = Settings()
