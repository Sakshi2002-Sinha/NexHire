"""Gunicorn settings for the API container. Every value can be overridden by environment variables.

Gunicorn supervises the uvicorn workers: it restarts a crashed worker and
replaces workers one by one on reload, which bare uvicorn doesn't do.
"""
import os

bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
worker_class = "uvicorn_worker.UvicornWorker"

# Keep 1 until rate limits move to Redis (phase 2 in docs/SYSTEM_DESIGN.md):
# each worker process keeps its own in-memory counters, so N workers would allow N times the limit.
workers = int(os.getenv("WEB_CONCURRENCY", "1"))

# Requests can wait on an LLM call for up to ~60 s (two 30 s attempts).
timeout = int(os.getenv("GUNICORN_TIMEOUT", "90"))
graceful_timeout = 30
keepalive = 5

# Recycle workers now and then so a slow memory leak can't grow forever. Jitter avoids restarting all at once.
max_requests = 2000
max_requests_jitter = 200

# The app logs every request with its request ID, so gunicorn's own access log would duplicate it.
accesslog = None
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info")

# Trust X-Forwarded-* only from these addresses (compose sets "*" because nginx is the only client).
forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
