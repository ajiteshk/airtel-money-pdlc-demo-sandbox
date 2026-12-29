import unittest

from src.penny_drop import MAX_RETRIES, verify_penny_drop as _verify


def verify_account(gw, loan_id):
    return _verify(loan_id, gw)


class FlakyGateway:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def check(self, loan_id):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("gateway timeout")
        return {"loan_id": loan_id, "status": "VERIFIED"}


class TC10101RetryThenSuccess(unittest.TestCase):
    def test_tc_101_01_two_timeouts_then_success(self):
        gw = FlakyGateway(2)
        self.assertEqual(verify_account(gw, "LN-1")["status"], "VERIFIED")
        self.assertEqual(gw.calls, 3)


class TC10102RetryExhausted(unittest.TestCase):
    def test_tc_101_02_stops_after_max_retries(self):
        gw = FlakyGateway(10)
        with self.assertRaises(Exception) as ctx:
            verify_account(gw, "LN-2")
        self.assertEqual(type(ctx.exception).__name__, "RetryExhausted")
        self.assertEqual(gw.calls, MAX_RETRIES)
