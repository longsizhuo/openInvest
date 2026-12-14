"""Run repository jobs on Colab and connect stdio clients to Hosted Colab MCP."""

from .registry import ColabJobSpec, list_jobs, resolve_job

__all__ = ["ColabJobSpec", "list_jobs", "resolve_job"]
