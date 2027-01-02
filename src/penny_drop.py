import logging

logger = logging.getLogger(__name__)
MAX_RETRIES = 3


class RetryExhausted(Exception):
    pass


def verify_penny_drop(loan_id: str, gateway_client) -> dict:
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return gateway_client.check(loan_id)
        except TimeoutError:
            logger.warning("penny-drop timeout loan_id=%s attempt=%d", loan_id, attempt)
            if attempt == MAX_RETRIES:
                raise RetryExhausted(loan_id)
