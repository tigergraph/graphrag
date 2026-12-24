"""Text to chunk pieces, with the graph's chunker settings."""

from __future__ import annotations

from typing import Callable


def chunker_for(graphname: str | None) -> Callable[[str], list[str]]:
    from common.chunkers.structured import StructuredChunker
    from common.config import get_graphrag_config

    settings = get_graphrag_config(graphname).get("chunker_config", {})
    chunker = StructuredChunker(
        chunk_size=settings.get("chunk_size", 0),
        overlap_size=settings.get("overlap_size", -1),
    )

    def chunk(text: str) -> list[str]:
        return [str(piece) for piece in chunker.chunk(text)]

    # Definitions read it as ``$chunk_size`` (``strip_logs:$chunk_size``).
    chunk.size = chunker.chunk_size
    return chunk
