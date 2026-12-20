"""Errors safe to include in download receipts and console summaries."""


class AcquisitionError(RuntimeError):
    """An incomplete request or invalid input; never a successful empty result."""
