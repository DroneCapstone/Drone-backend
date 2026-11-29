from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    PROJECT_NAME: str = "DroneOptAI - Energy-Efficient Drone Delivery System"
    API_V1_STR: str = "/api/v1"

    SECRET_KEY: str = "tandeptrai123"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    DATABASE_URL: str = "postgresql+asyncpg://user:password@localhost:5432/droneoptai"

    # Google OAuth2
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/google/callback"

    # Brevo email
    BREVO_API_KEY: str = ""
    EMAIL_FROM: str = "noreply@droneoptai.com"
    FRONTEND_URL: str = "http://localhost:3000"

    # PayOS
    PAYOS_CLIENT_ID: str = ""
    PAYOS_API_KEY: str = ""
    PAYOS_CHECKSUM_KEY: str = ""
    BACKEND_URL: str = "https://isp492.onrender.com"

    # OAuth Redirect URLs (Multi-platform)
    GOOGLE_CALLBACK_WEB: str = "https://droneoptai.vercel.app/auth/google/callback"
    GOOGLE_CALLBACK_MOBILE: str = "droneoptai://auth/google/callback"

    # Google Gemini AI Chatbot
    GEMINI_API_KEY: str = ""
    GEMINI_API_KEYS: str = ""  # Tuỳ chọn: nhiều API key phân cách bằng dấu phẩy để xoay vòng quota
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_FALLBACK_MODELS: str = ""  # Tuỳ chọn: danh sách model ưu tiên phân cách bằng dấu phẩy

    # ESMS - SMS notification
    ESMS_API_KEY: str = ""
    ESMS_SECRET_KEY: str = ""
    ESMS_BRANDNAME: str = ""

    class Config:
        env_file = ".env"
        extra = "ignore"

settings = Settings()
