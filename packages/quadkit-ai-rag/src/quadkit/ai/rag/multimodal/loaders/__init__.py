"""Loaders for multi-modal documents."""

from __future__ import annotations

from quadkit.ai.rag.multimodal.loaders.audio import AudioLoader
from quadkit.ai.rag.multimodal.loaders.image import ImageLoader
from quadkit.ai.rag.multimodal.loaders.video import VideoLoader

__all__ = [
    "AudioLoader",
    "ImageLoader",
    "VideoLoader",
]
