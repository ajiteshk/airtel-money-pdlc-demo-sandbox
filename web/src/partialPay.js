export const MIN_PARTIAL_PAY_INR = 500;

export function validatePartialPay(amount, totalOverdue) {
  if (!Number.isFinite(amount) || amount < MIN_PARTIAL_PAY_INR) {
    return { ok: false, error: `Enter at least INR ${MIN_PARTIAL_PAY_INR}` };
  }
  if (amount > totalOverdue) {
    return { ok: false, error: "Amount is more than the overdue total" };
  }
  return { ok: true };
}
