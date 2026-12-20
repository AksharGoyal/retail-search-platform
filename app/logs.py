import logging

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    """Send app logs to stderr. Without this, Python drops INFO messages and only prints warnings and errors."""
    logging.basicConfig(level=level.upper(), format=FORMAT, force=True)
    # Libraries log every HTTP request at INFO; keep them to warnings.
    for noisy in ("elastic_transport", "httpx", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # The Docker image is offline on purpose (models are baked in); don't warn that the Hub is unreachable.
    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
