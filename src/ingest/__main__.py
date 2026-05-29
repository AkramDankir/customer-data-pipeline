"""Package entry point: enables `python -m src.ingest`.

Delegates to ``cli.main``
"""

from src.ingest.cli import main


if __name__ == "__main__":
    main()