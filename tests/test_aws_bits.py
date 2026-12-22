import json

import boto3
import pytest
from moto import mock_aws

from orchestrator.notify import NullNotifier, SNSNotifier, from_env, summary
from orchestrator.secrets_env import load_env_secret
from orchestrator.tools import HandbookClient

REGION = "us-east-1"
LEAVE = {"tool": "request_leave", "preview": {"leave_type": "annual", "start_date": "2026-12-21",
                                               "end_date": "2026-12-22", "hours": 16.0, "balance_after": 80.0}}


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield


def test_summary_names_the_request_not_the_conversation():
    s = summary("Alex Rivera", LEAVE)
    assert "Alex Rivera" in s and "2026-12-21 to 2026-12-22" in s and "16 hours" in s
    eq = summary("Kim", {"tool": "request_equipment", "preview": {"item": "laptop", "warning": "already has one"}})
    assert "laptop" in eq and "already has one" in eq


def test_sns_message_carries_the_approver_for_filtering(aws):
    sns, sqs = boto3.client("sns"), boto3.client("sqs")
    topic = sns.create_topic(Name="approvals")["TopicArn"]
    q = sqs.create_queue(QueueName="jordan")["QueueUrl"]
    qarn = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=qarn,
                  Attributes={"FilterPolicy": json.dumps({"approver_id": ["u-jordan"]}), "RawMessageDelivery": "true"})
    n = SNSNotifier(topic, client=sns)
    n.approval_needed({"thread_id": "t1", "approver_id": "u-jordan", "pending": LEAVE}, "Alex Rivera")
    n.approval_needed({"thread_id": "t2", "approver_id": "u-casey", "pending": LEAVE}, "Kim Nguyen")
    msgs = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10, MessageAttributeNames=["All"])["Messages"]
    assert len(msgs) == 1 and "Alex Rivera" in msgs[0]["Body"]  # Jordan's subscription gets only Jordan's team


def test_notification_failure_never_fails_the_request(aws, caplog):
    n = SNSNotifier("arn:aws:sns:us-east-1:123456789012:missing", client=boto3.client("sns"))
    n.approval_needed({"thread_id": "t1", "approver_id": "u-jordan", "pending": LEAVE}, "Alex")
    assert "approval notification failed" in caplog.text


def test_notifier_from_env(monkeypatch, aws):
    monkeypatch.delenv("APPROVAL_TOPIC_ARN", raising=False)
    assert isinstance(from_env(), NullNotifier)
    monkeypatch.setenv("APPROVAL_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:approvals")
    assert isinstance(from_env(), SNSNotifier)


def test_env_secret(aws, monkeypatch):
    sm = boto3.client("secretsmanager")
    arn = sm.create_secret(Name="hd", SecretString=json.dumps({"GATEWAY_API_KEY": "gw-1", "RAG_API_KEY": "rag-1"}))["ARN"]
    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("RAG_API_KEY", "set-locally")
    assert load_env_secret(arn, client=sm) == ["GATEWAY_API_KEY"]
    import os
    assert os.environ["GATEWAY_API_KEY"] == "gw-1" and os.environ["RAG_API_KEY"] == "set-locally"
    monkeypatch.delenv("GATEWAY_API_KEY")
    bad = sm.create_secret(Name="bad", SecretString=json.dumps({"AUTH_MODE": "dev"}))["ARN"]
    with pytest.raises(ValueError, match="unexpected name"):
        load_env_secret(bad, client=sm)
    monkeypatch.delenv("HELPDESK_SECRET_ARN", raising=False)
    assert load_env_secret(None) == []  # no ARN configured: nothing to do


def test_handbook_sends_the_rag_key():
    import httpx
    seen = {}

    def handler(req):
        seen["key"] = req.headers.get("x-api-key")
        return httpx.Response(200, json={"status": "declined", "decline_reason": "low_relevance"})

    HandbookClient("http://rag", api_key="k-123", transport=httpx.MockTransport(handler)).ask("q")
    assert seen["key"] == "k-123"
