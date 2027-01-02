import logging

logger = logging.getLogger(__name__)


def log_verification(loan_id, account_number, status):
    logger.info("penny-drop loan=%s account_number=%s status=%s", loan_id, account_number, status)
