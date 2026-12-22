"""Tell an approver that a request is waiting for them.

On AWS this publishes to an SNS topic (APPROVAL_TOPIC_ARN). Each message carries an `approver_id` attribute, so a
manager's email or chat subscription can use an SNS filter policy to receive only their own team's requests. The
message holds what the approver needs to decide (who, what, dates, hours), not the conversation. A failed
notification is logged and never fails the employee's request: the approvals queue is the source of truth."""
from __future__ import annotations

import logging
import os

log = logging.getLogger("helpdesk.notify")


def summary(employee: str, pending: dict) -> str:
    p = pending.get("preview") or {}
    if pending.get("tool") == "request_leave":
        what = (f"{p.get('leave_type', '')} leave {p.get('start_date')} to {p.get('end_date')} "
                f"({p.get('hours', 0):g} hours; balance after: {p.get('balance_after', 0):g})")
    elif pending.get("tool") == "request_equipment":
        what = f"equipment: {p.get('item')}" + (f" (warning: {p['warning']})" if p.get("warning") else "")
    else:
        what = str(pending.get("tool"))
    return f"{employee} is waiting for your approval: {what}. Approve or reject it in the help desk's approvals queue."


class NullNotifier:
    def approval_needed(self, run: dict, employee: str) -> None:
        return None


class SNSNotifier:
    def __init__(self, topic_arn: str, client=None):
        self.topic_arn = topic_arn
        if client is None:
            import boto3

            client = boto3.client("sns")
        self._sns = client

    def approval_needed(self, run: dict, employee: str) -> None:
        try:
            self._sns.publish(
                TopicArn=self.topic_arn, Subject="Help desk: approval needed",
                Message=summary(employee, run.get("pending") or {}),
                MessageAttributes={"approver_id": {"DataType": "String", "StringValue": run["approver_id"] or "none"},
                                   "thread_id": {"DataType": "String", "StringValue": run["thread_id"]}})
        except Exception as e:  # noqa: BLE001 - the queue still has the request
            log.error("approval notification failed for thread %s: %s", run.get("thread_id"), type(e).__name__)


def from_env():
    arn = os.environ.get("APPROVAL_TOPIC_ARN")
    return SNSNotifier(arn) if arn else NullNotifier()
