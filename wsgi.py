"""WSGI entry point for production Gunicorn deployment."""
from app import create_app

app = create_app()
