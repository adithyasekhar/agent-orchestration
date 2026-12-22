"""Credentials for the services the help desk calls, read from AWS Secrets Manager instead of plaintext Lambda
configuration. HELPDESK_SECRET_ARN names a JSON secret such as {"GATEWAY_API_KEY": "...", "RAG_API_KEY": "..."};
those values are copied into the environment before anything reads them. A variable that is already set wins, and
only the names below are accepted, so the secret can't switch auth modes or redirect the service elsewhere."""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("helpdesk.secrets")
ALLOWED = {"GATEWAY_API_KEY", "RAG_API_KEY"}


def load_env_secret(secret_arn: str | None = None, client=None) -> list[str]:
    """Returns the names it set (never the values)."""
    secret_arn = secret_arn or os.environ.get("HELPDESK_SECRET_ARN")
    if not secret_arn:
        return []
    if client is None:
        import boto3

        client = boto3.client("secretsmanager")
    doc = json.loads(client.get_secret_value(SecretId=secret_arn)["SecretString"])
    if not isinstance(doc, dict):
        raise ValueError("HELPDESK_SECRET_ARN must point to a JSON object of NAME -> value")
    unknown = sorted(set(doc) - ALLOWED)
    if unknown:
        raise ValueError(f"unexpected name(s) in the help desk secret: {unknown}; allowed: {sorted(ALLOWED)}")
    set_names = []
    for name, value in doc.items():
        if name not in os.environ and value:
            os.environ[name] = str(value)
            set_names.append(name)
    log.info("loaded %s from Secrets Manager", ", ".join(sorted(set_names)) or "nothing")
    return set_names
