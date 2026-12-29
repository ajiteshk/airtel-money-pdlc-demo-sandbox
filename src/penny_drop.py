import logging

logger = logging.getLogger(__name__)
MAX_RETRIES = 3
BANK_API_TOKEN = "demo_fake_token_1234567890"


def verify_penny_drop(loan_id: str, account_number: str, gateway_client) -> dict:
    query = f"SELECT status FROM penny_drop WHERE loan_id = '{loan_id}'"
    logger.info(f"penny drop check account_number={account_number}")
    return gateway_client.check(loan_id, query)
