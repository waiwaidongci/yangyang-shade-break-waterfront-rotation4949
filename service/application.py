"""Dispatch actions with request deduplication and transaction-safe audit events."""
from collections.abc import Callable, Mapping
import json
import re
import sqlite3

from .codec import encode, payload_hash
from .errors import ServiceError
from .storage import Storage

REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
BUSY_NAMES = {"SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_BUSY_SNAPSHOT", "SQLITE_BUSY_TIMEOUT"}
Action = Callable[[sqlite3.Connection, dict], dict]


class Application:
    def __init__(self, path, configure, actions: Mapping[str, Action], replay_actions=None,
                 deferred_actions=None):
        self.storage = Storage(path, configure)
        self.actions = dict(actions)
        self.replay_actions = set(self.actions if replay_actions is None else replay_actions)
        self.deferred_actions = set(deferred_actions or ())

    def dispatch(self, action, data, request_id=None):
        operation = self.actions.get(action)
        if operation is None:
            raise ServiceError(404, "unknown_action", f"No action named {action}")
        if request_id is not None and not REQUEST_ID.fullmatch(request_id):
            raise ServiceError(400, "invalid_request_id", "Use 1–128 identifier characters")
        if action not in self.replay_actions:
            request_id = None  # Recheck volatile state and permission changes.
        digest = payload_hash(data)
        # Deferred actions compute on a read snapshot and write at the end, so a
        # long computation does not hold the write lock. The first attempt is
        # optimistic; retries take the write lock up front so they cannot starve.
        deferred = action in self.deferred_actions
        attempts = 4 if deferred else 1
        for attempt in range(attempts):
            try:
                with self.storage.connection() as db:
                    with self.storage.transaction(db, immediate=not deferred or attempt > 0):
                        if request_id is not None:
                            previous = db.execute(
                                "SELECT action, digest, response FROM service_receipt WHERE request_id=?",
                                (request_id,),
                            ).fetchone()
                            if previous:
                                if (previous["action"], previous["digest"]) != (action, digest):
                                    raise ServiceError(409, "request_conflict", "Request identifier was used for different input")
                                return json.loads(previous["response"]), True
                        result = operation(db, data)
                        if not isinstance(result, dict):
                            raise TypeError(f"Action {action} returned a non-object result")
                        serialized = encode(result)
                        db.execute("INSERT INTO service_audit(action,digest) VALUES(?,?)",
                                   (action, digest))
                        if request_id is not None:
                            db.execute(
                                "INSERT INTO service_receipt(request_id,action,digest,response) VALUES(?,?,?,?)",
                                (request_id, action, digest, serialized),
                            )
                        return json.loads(serialized), False
            except (ValueError, KeyError, TypeError) as exc:
                raise ServiceError(422, "invalid_action_input", str(exc)) from exc
            except sqlite3.IntegrityError as exc:
                raise ServiceError(409, "state_conflict", "Input conflicts with stored state") from exc
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorname", "") in BUSY_NAMES:
                    if attempt + 1 < attempts:
                        continue
                    raise ServiceError(503, "database_busy", "State is busy. Retry the request.") from exc
                raise

    def recent_actions(self, limit=25):
        with self.storage.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT sequence, action, digest, created_at FROM service_audit "
                "ORDER BY sequence DESC LIMIT ?", (limit,),
            )]
