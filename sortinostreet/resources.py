"""Find data distributed with the benchmark, including editable checkouts."""
from pathlib import Path


def resource_path(*parts: str) -> Path:
    package = Path(__file__).resolve().parent
    installed = package.joinpath(*parts)
    if installed.exists():
        return installed
    # Examples and skill playbooks are editable files at the root of a checkout.
    if (package.parent / "pyproject.toml").is_file():
        return package.parent.joinpath(*parts)
    return installed
