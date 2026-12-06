from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "Ecommerce ERP & AI Invoicing"
    ENVIRONMENT: str = "development"
    DATABASE_URL: str = "postgresql+psycopg://erp_user:erp_pass@localhost:5432/erp_db"
    LOGO_API_URL: str = "https://api.isbasi.com/v1"
    LOGO_API_KEY: str = ""
    OPENAI_API_KEY: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
