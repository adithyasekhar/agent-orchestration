"""Sign in to the help desk's Cognito user pool and print an access token for the API.

    $env:HD_TOKEN = python scripts/sign_in.py --client-id <app client id> --region us-east-2 --user u-alex
    curl.exe -s -H "Authorization: Bearer $env:HD_TOKEN" <function url>me

The password is read from the terminal without echo and sent only to Cognito. At the first sign-in Cognito asks
for a new password in place of the emailed temporary one. Prompts go to stderr, so only the token reaches stdout.
"""
from __future__ import annotations

import argparse
import getpass
import sys

import boto3


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--client-id", required=True)
    p.add_argument("--user", required=True)
    p.add_argument("--region")
    a = p.parse_args()
    idp = boto3.client("cognito-idp", region_name=a.region)
    r = idp.initiate_auth(ClientId=a.client_id, AuthFlow="USER_PASSWORD_AUTH",
                          AuthParameters={"USERNAME": a.user, "PASSWORD": getpass.getpass("Password: ", sys.stderr)})
    if r.get("ChallengeName") == "NEW_PASSWORD_REQUIRED":
        new = getpass.getpass("Choose a new password: ", sys.stderr)
        if new != getpass.getpass("Repeat it: ", sys.stderr):
            raise SystemExit("the passwords don't match")
        r = idp.respond_to_auth_challenge(ClientId=a.client_id, ChallengeName="NEW_PASSWORD_REQUIRED",
                                          Session=r["Session"],
                                          ChallengeResponses={"USERNAME": a.user, "NEW_PASSWORD": new})
    if r.get("ChallengeName") == "SOFTWARE_TOKEN_MFA":
        code = input("Authenticator code: ") if sys.stdin.isatty() else sys.stdin.readline().strip()
        r = idp.respond_to_auth_challenge(ClientId=a.client_id, ChallengeName="SOFTWARE_TOKEN_MFA",
                                          Session=r["Session"],
                                          ChallengeResponses={"USERNAME": a.user, "SOFTWARE_TOKEN_MFA_CODE": code})
    if "AuthenticationResult" not in r:
        raise SystemExit(f"sign-in needs a step this script doesn't handle: {r.get('ChallengeName')}")
    print(r["AuthenticationResult"]["AccessToken"])


if __name__ == "__main__":
    main()
