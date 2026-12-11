"""Vercel entrypoint: Vercel serves the top-level `app` from index.py.

Run locally:  uvicorn index:app --reload --port 8000
"""
from payroll_agent.api import app  # noqa: F401
