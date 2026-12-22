"""The application store on DynamoDB, for the AWS deployment. Same methods as AppDB (db.py).

One table, keys `pk` / `sk`, plus one sparse global secondary index `gsi1` (`gsi1pk` / `gsi1sk`):

    pk                 sk                   what
    user#<id>          profile              the employee (name, schedule, balances, manager); gsi1 reports#<manager>
    user#<id>          leave#<n>            a leave booking
    user#<id>          ticket#<n>           an IT ticket
    user#<id>          equip#<n>            an equipment request
    user#<id>          esc#<n>              an escalation to staff
    user#<id>          mem#<hash>           a remembered fact (the hash makes it unique per user)
    run#<thread>       run                  who owns the conversation, its status, and the approval waiting on it;
                                            while pending, gsi1 approver#<manager> so a manager's queue is one query
    run#<thread>       lease                held while a turn or decision on the conversation is running; has an expiry
    user#<id>          action#<id>          an approved action that was carried out, so it can't be repeated
    counter            <kind>               the last id handed out for leave / ticket / equip / esc

Booking leave is one transaction: take the hours off the balance only if the balance still covers them, and write
the booking. Either both happen or neither does, even with two approvals racing for the same balance or the same dates."""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .db import LEAVE_TYPES, SEED_USERS, USER_FIELDS, InsufficientBalance, OverlappingLeave

_ser, _de = TypeSerializer(), TypeDeserializer()
INT_FIELDS = {"id"}
_KEYS = {"pk", "sk", "gsi1pk", "gsi1sk"}


def _to_ddb(item: dict) -> dict:
    out = {}
    for k, v in item.items():
        if v is None:
            continue
        if isinstance(v, float):
            v = Decimal(str(v))
        out[k] = _ser.serialize(v)
    return out


def _from_ddb(item: dict) -> dict:
    out = {}
    for k, v in item.items():
        if k in _KEYS:
            continue
        x = _de.deserialize(v)
        if isinstance(x, Decimal):
            x = int(x) if k in INT_FIELDS else float(x)
        out[k] = x
    return out


def _user(item: dict) -> dict:
    u = _from_ddb(item)
    return {f: u.get(f) for f in USER_FIELDS}


class DynamoStore:
    def __init__(self, table: str, client=None, seed: bool = True):
        self.table = table
        self.c = client or boto3.client("dynamodb")
        if seed:
            self.seed()

    # --- plumbing
    def _put(self, item: dict, **kw) -> None:
        self.c.put_item(TableName=self.table, Item=_to_ddb(item), **kw)

    def _get(self, pk: str, sk: str) -> dict | None:
        r = self.c.get_item(TableName=self.table, Key=_to_ddb({"pk": pk, "sk": sk}), ConsistentRead=True)
        return r.get("Item")

    def _query(self, pk: str, prefix: str) -> list[dict]:
        items, kw = [], {}
        while True:
            r = self.c.query(TableName=self.table, KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
                             ExpressionAttributeValues=_to_ddb({":p": pk, ":s": prefix}), ConsistentRead=True, **kw)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return items
            kw = {"ExclusiveStartKey": r["LastEvaluatedKey"]}

    def _gsi(self, key: str) -> list[dict]:
        items, kw = [], {}
        while True:
            r = self.c.query(TableName=self.table, IndexName="gsi1", KeyConditionExpression="gsi1pk = :p",
                             ExpressionAttributeValues=_to_ddb({":p": key}), **kw)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return items
            kw = {"ExclusiveStartKey": r["LastEvaluatedKey"]}

    def _next_id(self, kind: str) -> int:
        r = self.c.update_item(TableName=self.table, Key=_to_ddb({"pk": "counter", "sk": kind}),
                               UpdateExpression="ADD n :one", ExpressionAttributeValues=_to_ddb({":one": 1}),
                               ReturnValues="UPDATED_NEW")
        return int(r["Attributes"]["n"]["N"])

    def _rows(self, user_id: str, kind: str, fields: tuple[str, ...]) -> list[dict]:
        rows = [_from_ddb(i) for i in self._query(f"user#{user_id}", f"{kind}#")]
        return sorted(({f: r.get(f) for f in fields} for r in rows), key=lambda r: r["id"])

    def seed(self) -> None:
        """Add the demo employees if they aren't there yet (never overwrites balances already in the table)."""
        for row in SEED_USERS:
            u = dict(zip(USER_FIELDS, row, strict=True))
            item = {"pk": f"user#{u['id']}", "sk": "profile", **u}
            if u["manager_id"]:
                item.update(gsi1pk=f"reports#{u['manager_id']}", gsi1sk=u["id"])
            try:
                self._put(item, ConditionExpression="attribute_not_exists(pk)")
            except ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise

    # --- people
    def user(self, user_id: str) -> dict | None:
        item = self._get(f"user#{user_id}", "profile")
        return _user(item) if item else None

    def users(self) -> list[dict]:
        items, kw = [], {}
        while True:  # the directory is small; a filtered scan is fine at this size
            r = self.c.scan(TableName=self.table, FilterExpression="sk = :s",
                            ExpressionAttributeValues=_to_ddb({":s": "profile"}), **kw)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                break
            kw = {"ExclusiveStartKey": r["LastEvaluatedKey"]}
        return sorted((_user(i) for i in items), key=lambda u: u["id"])

    def reports(self, manager_id: str) -> list[dict]:
        return sorted((_user(i) for i in self._gsi(f"reports#{manager_id}")), key=lambda u: u["id"])

    # --- leave
    def leave_requests(self, user_id: str) -> list[dict]:
        return self._rows(user_id, "leave", ("id", "start_date", "end_date", "leave_type", "hours", "status"))

    def overlapping_leave(self, user_id: str, start: str, end: str) -> int | None:
        for r in self.leave_requests(user_id):
            if r["status"] == "approved" and not (r["end_date"] < start or r["start_date"] > end):
                return r["id"]
        return None

    def book_leave(self, user_id: str, start: str, end: str, leave_type: str, hours: float,
                   action_id: str | None = None) -> int:
        if leave_type not in LEAVE_TYPES:
            raise ValueError(f"leave_type must be one of {LEAVE_TYPES}")
        col, rid = f"{leave_type}_leave_hours", None
        for _ in range(8):
            # Every booking raises leave_ver. The transaction goes through only if it hasn't moved since the dates
            # were checked, so two approvals at the same moment can't book the same day twice.
            profile = _from_ddb(self._get(f"user#{user_id}", "profile") or {})
            ver = profile.get("leave_ver", 0.0)
            taken = self.overlapping_leave(user_id, start, end)
            if taken:
                raise OverlappingLeave(taken)
            if profile.get(col, 0.0) < hours:
                raise InsufficientBalance(f"insufficient {leave_type} leave for {hours:g} hours")
            rid = rid or self._next_id("leave")
            item = {"pk": f"user#{user_id}", "sk": f"leave#{rid:08d}", "id": rid, "user_id": user_id,
                    "start_date": start, "end_date": end, "leave_type": leave_type, "hours": float(hours),
                    "status": "approved", "created": time.time()}
            update = {"TableName": self.table, "Key": _to_ddb({"pk": f"user#{user_id}", "sk": "profile"}),
                      "UpdateExpression": "SET #b = #b - :h, leave_ver = :next",
                      "ConditionExpression": "#b >= :h AND (leave_ver = :ver OR attribute_not_exists(leave_ver))",
                      "ExpressionAttributeNames": {"#b": col},
                      "ExpressionAttributeValues": _to_ddb({":h": float(hours), ":ver": ver, ":next": ver + 1})}
            if self._transact([{"Update": update}, self._new(item), *self._action(user_id, action_id, rid)]):
                return rid
        raise RuntimeError("could not book the leave: too many bookings for this employee at the same moment")

    # --- approved actions already carried out, so resuming a run after a crash can't repeat one
    def done_action(self, user_id: str, action_id: str) -> int | None:
        item = self._get(f"user#{user_id}", f"action#{action_id}")
        return int(_from_ddb(item)["record_id"]) if item else None

    def _action(self, user_id: str, action_id: str | None, record_id: int) -> list[dict]:
        return [self._new({"pk": f"user#{user_id}", "sk": f"action#{action_id}", "record_id": record_id})] \
            if action_id else []

    def _new(self, item: dict) -> dict:
        return {"Put": {"TableName": self.table, "Item": _to_ddb(item),
                        "ConditionExpression": "attribute_not_exists(pk)"}}

    def _transact(self, items: list[dict]) -> bool:
        """False if a condition no longer held or another transaction was touching the same items."""
        try:
            self.c.transact_write_items(TransactItems=items)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                return False
            raise

    # --- IT
    def create_ticket(self, user_id: str, category: str, summary: str, priority: str) -> int:
        tid = self._next_id("ticket")
        self._put({"pk": f"user#{user_id}", "sk": f"ticket#{tid:08d}", "id": tid, "user_id": user_id,
                   "category": category, "summary": summary, "priority": priority, "status": "open",
                   "created": time.time()})
        return tid

    def ticket(self, user_id: str, ticket_id: int) -> dict | None:
        item = self._get(f"user#{user_id}", f"ticket#{int(ticket_id):08d}")
        if not item:
            return None
        t = _from_ddb(item)
        return {f: t.get(f) for f in ("id", "category", "summary", "priority", "status")}

    def tickets(self, user_id: str) -> list[dict]:
        return self._rows(user_id, "ticket", ("id", "category", "summary", "priority", "status"))

    def equipment_requests(self, user_id: str) -> list[dict]:
        return self._rows(user_id, "equip", ("id", "item", "status"))

    def approved_equipment(self, user_id: str, item: str) -> int | None:
        return next((r["id"] for r in self.equipment_requests(user_id)
                     if r["item"] == item and r["status"] == "approved"), None)

    def add_equipment_request(self, user_id: str, item: str, justification: str, action_id: str | None = None) -> int:
        rid = self._next_id("equip")
        row = {"pk": f"user#{user_id}", "sk": f"equip#{rid:08d}", "id": rid, "user_id": user_id, "item": item,
               "justification": justification, "status": "approved", "created": time.time()}
        if not self._transact([self._new(row), *self._action(user_id, action_id, rid)]):
            raise RuntimeError("could not record the equipment request")
        return rid

    # --- escalations
    def add_escalation(self, user_id: str, thread_id: str, reason: str, request: str) -> int:
        eid = self._next_id("esc")
        self._put({"pk": f"user#{user_id}", "sk": f"esc#{eid:08d}", "id": eid, "user_id": user_id,
                   "thread_id": thread_id, "reason": reason, "request": request, "status": "open",
                   "created": time.time()})
        return eid

    def escalations(self, user_id: str) -> list[dict]:
        return self._rows(user_id, "esc", ("id", "reason", "status"))

    # --- memories
    def add_memory(self, user_id: str, fact: str) -> bool:
        fact = fact.strip()
        h = hashlib.sha256(fact.encode()).hexdigest()[:24]
        try:
            self._put({"pk": f"user#{user_id}", "sk": f"mem#{h}", "fact": fact, "created": time.time_ns()},
                      ConditionExpression="attribute_not_exists(pk)")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def memories(self, user_id: str, limit: int = 20) -> list[str]:
        rows = sorted((_from_ddb(i) for i in self._query(f"user#{user_id}", "mem#")), key=lambda r: r["created"])
        return [r["fact"] for r in rows[-limit:]]

    # --- runs
    def set_run(self, thread_id: str, user_id: str, status: str, pending: dict | None = None) -> None:
        item = {"pk": f"run#{thread_id}", "sk": "run", "thread_id": thread_id, "user_id": user_id, "status": status,
                "pending": json.dumps(pending) if pending else None, "updated": time.time()}
        if status == "pending_approval":
            u = self.user(user_id)
            item["approver_id"] = u["manager_id"] if u else None
            if item["approver_id"]:  # only pending runs are in the index: it is the approvers' queue
                item.update(gsi1pk=f"approver#{item['approver_id']}", gsi1sk=f"{item['updated']:020.6f}")
        else:
            prev = self.run(thread_id)
            item["approver_id"] = prev["approver_id"] if prev else None
        self._put(item)

    def run(self, thread_id: str) -> dict | None:
        item = self._get(f"run#{thread_id}", "run")
        if not item:
            return None
        r = _from_ddb(item)
        r.setdefault("approver_id", None)
        r["pending"] = json.loads(r["pending"]) if r.get("pending") else None
        return {k: r.get(k) for k in ("thread_id", "user_id", "status", "pending", "updated", "approver_id")}

    # --- leases: one turn or decision at a time per conversation (see AppDB.acquire)
    def acquire(self, thread_id: str, seconds: float) -> str | None:
        token, now = secrets.token_hex(8), time.time()
        try:
            self._put({"pk": f"run#{thread_id}", "sk": "lease", "token": token, "until": now + seconds},
                      ConditionExpression="attribute_not_exists(pk) OR #u < :now",
                      ExpressionAttributeNames={"#u": "until"}, ExpressionAttributeValues=_to_ddb({":now": now}))
            return token
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

    def release(self, thread_id: str, token: str) -> None:
        try:
            self.c.delete_item(TableName=self.table, Key=_to_ddb({"pk": f"run#{thread_id}", "sk": "lease"}),
                               ConditionExpression="#t = :t", ExpressionAttributeNames={"#t": "token"},
                               ExpressionAttributeValues=_to_ddb({":t": token}))
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":  # it ran out and someone else has it
                raise

    def pending_approvals(self, approver_id: str | None = None) -> list[dict]:
        if approver_id is None:
            items, kw = [], {}
            while True:
                r = self.c.scan(TableName=self.table, FilterExpression="sk = :s AND #st = :p",
                                ExpressionAttributeNames={"#st": "status"},
                                ExpressionAttributeValues=_to_ddb({":s": "run", ":p": "pending_approval"}), **kw)
                items += r["Items"]
                if "LastEvaluatedKey" not in r:
                    break
                kw = {"ExclusiveStartKey": r["LastEvaluatedKey"]}
        else:
            items = self._gsi(f"approver#{approver_id}")
        runs = [self.run(_from_ddb(i)["thread_id"]) for i in items]  # re-read: the index is eventually consistent
        return sorted((r for r in runs if r and r["status"] == "pending_approval"), key=lambda r: r["updated"])
