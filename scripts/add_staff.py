"""Add an employee to the Cognito user pool, so they can sign in as themselves.

    python scripts/add_staff.py --user-pool us-east-2_AbC --region us-east-2 --user u-alex --email alex@example.com

The username must be the employee's id in the help desk's records (u-alex, u-jordan, ...): that is how the API
finds their balances, their manager, and whose requests they may approve. Cognito emails them a temporary
password, which they change at first sign-in (scripts/sign_in.py). This script never sees a password.
"""
from __future__ import annotations

import argparse
import re

import boto3


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--user-pool", required=True)
    p.add_argument("--user", required=True, help="employee id, e.g. u-alex")
    p.add_argument("--email", required=True)
    p.add_argument("--region")
    a = p.parse_args()
    if not re.fullmatch(r"u-[a-z0-9-]{1,40}", a.user):
        raise SystemExit("--user must be an employee id like u-alex")
    idp = boto3.client("cognito-idp", region_name=a.region)
    idp.admin_create_user(UserPoolId=a.user_pool, Username=a.user, DesiredDeliveryMediums=["EMAIL"],
                          UserAttributes=[{"Name": "email", "Value": a.email},
                                          {"Name": "email_verified", "Value": "true"}])
    print(f"added {a.user}; Cognito has emailed them a temporary password")


if __name__ == "__main__":
    main()
