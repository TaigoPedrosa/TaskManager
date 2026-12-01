"""Web visualizer package for TaskManager."""

from taskmanager.web.app import create_app
from taskmanager.web.ui import get_web_html

__all__ = ["create_app", "get_web_html"]
