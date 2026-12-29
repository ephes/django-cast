from __future__ import annotations


class VoxhelmError(RuntimeError):
    """Raised when Voxhelm transcription or artifact retrieval fails."""

    # The HTTP status and the text of Voxhelm's answer, if it refused the request.
    status_code: int | None = None
    detail: str = ""


class VoxhelmConnectionError(VoxhelmError):
    """Raised when Voxhelm cannot be reached or drops the connection before answering."""
