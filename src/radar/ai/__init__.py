"""Shared optional AI layer (DeepSeek OpenAI-compatible client, budget, translation cache).

This package is outside ``radar.core`` so core stays free of AI dependencies.
"""

from .config import AiConfig, load_ai_config

__all__ = ["AiConfig", "load_ai_config"]
