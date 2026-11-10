import logging
import os
import sys

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from src.api.router import router
from src.config import settings

# 1. Setup Logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("src")

# 2. Initialize FastAPI
app = FastAPI(
    title="Automated Invoice Processing API",
    description="Production-ready asynchronous API for parsing PDF invoices and extracting structured data using Google Gemini API.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# 3. Add CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Adjust for production requirements
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 4. Include API Router
app.include_router(router)

# 5. Static Files Directory & Mount
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# 6. Global Exception Handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled exception during request {request.url.path}: {str(exc)}")
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred. Please contact support."},
    )


# 7. Root Route
@app.get("/", tags=["UI", "Health"])
async def root(request: Request):
    index_file = os.path.join(STATIC_DIR, "index.html")
    accept_header = request.headers.get("accept", "")
    if os.path.exists(index_file) and "application/json" not in accept_header:
        return FileResponse(index_file, media_type="text/html")
    return {
        "app_name": app.title,
        "version": app.version,
        "status": "healthy",
        "documentation": "/docs",
    }
