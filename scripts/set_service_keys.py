"""Store the help desk's keys for the LLM gateway and the RAG service in Secrets Manager.

    python scripts/set_service_keys.py --secret-arn <service_keys_secret_arn> --region us-east-2

Each key is read from the terminal without echo, so it never lands in shell history or a file. Leave a prompt
empty to keep that key's current value. The function reads the secret at its next cold start.
"""
from __future__ import annotations

import argparse
import getpass
import json

import boto3

NAMES = ("GATEWAY_API_KEY", "RAG_API_KEY")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--secret-arn", required=True)
    p.add_argument("--region")
    a = p.parse_args()
    sm = boto3.client("secretsmanager", region_name=a.region)
    doc = json.loads(sm.get_secret_value(SecretId=a.secret_arn)["SecretString"] or "{}")
    for name in NAMES:
        v = getpass.getpass(f"{name} ({'set' if doc.get(name) else 'not set'}; empty = keep): ")
        if v:
            doc[name] = v
    sm.put_secret_value(SecretId=a.secret_arn, SecretString=json.dumps(doc))
    print("saved:", ", ".join(n for n in NAMES if doc.get(n)) or "nothing")


if __name__ == "__main__":
    main()
