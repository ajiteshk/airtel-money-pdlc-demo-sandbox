import logging

logger = logging.getLogger(__name__)
MAX_RETRIES = 3


def verify_penny_drop(loan_id: str, gateway_client) -> dict:
    return gateway_client.check(loan_id)
