from __future__ import annotations


class UnsupportedFeatureError(ValueError):
    """Raised when a Responses request cannot be represented losslessly in Chat."""
