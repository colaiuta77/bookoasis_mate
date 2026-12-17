# gd-poller 변경 이벤트와 BookOasis 스캔 처리 결과를 FlaskFarm DB에 영속 저장합니다.
import json
import posixpath
from contextlib import contextmanager
from datetime import datetime, timedelta

from ..setup import *


@contextmanager
def scan_result_transaction():
    with F.app.app_context():
        try:
            yield
        except Exception:
            F.db.session.rollback()
            raise


class ScanEventBase(ModelBase):
    __abstract__ = True
    P = P
    __table_args__ = {"mysql_collate": "utf8_general_ci"}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now)
    ready_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    action = db.Column(db.String)
    item_type = db.Column(db.String)
    path = db.Column(db.Text)
    removed_path = db.Column(db.Text)
    status = db.Column(db.String)
    attempts = db.Column(db.Integer, default=0)
    db_type = db.Column(db.String)
    library_id = db.Column(db.Integer)
    library_name = db.Column(db.String)
    mapped_path = db.Column(db.Text)
    result_json = db.Column(db.Text)
    error = db.Column(db.Text)
    TERMINAL_STATUSES = ("completed", "failed")

    @classmethod
    def ensure_queue_indexes(cls):
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        with F.app.app_context():
            engine = F.db.session.get_bind(mapper=cls)
            if engine.dialect.name != "sqlite":
                return
            table = cls.__tablename__
            indexes = {"ready": "(status, ready_at)"}
            if table == "gdrive_scan_event":
                indexes["created"] = "(status, created_at)"
                # 일반 ready 인덱스로는 확인이 끝난 완료 이력도 매번 읽습니다.
                indexes["verify"] = "(status, ready_at) WHERE ready_at > completed_at"
            try:
                with engine.begin() as conn:
                    for name, definition in indexes.items():
                        conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_{name} ON {table} {definition}"))
            except SQLAlchemyError:
                P.logger.exception(f"{table} 인덱스 생성 실패. 기존 조회 방식으로 계속합니다.")

    @staticmethod
    def _next_ready_at(now, buffer_seconds):
        seconds = max(0, min(int(buffer_seconds or 0), 3600))
        if seconds == 0:
            return now
        remainder = seconds - (int(now.timestamp()) % seconds)
        return now + timedelta(seconds=remainder)

    @classmethod
    def _new_entity(cls, event, buffer_seconds=60):
        now = datetime.now()
        entity = cls()
        entity.created_at = now
        entity.updated_at = now
        entity.ready_at = cls._next_ready_at(now, buffer_seconds)
        entity.action = event["action"]
        entity.item_type = event["item_type"]
        entity.path = event["path"]
        entity.removed_path = event.get("removed_path") or ""
        entity.status = "queued"
        entity.attempts = 0
        result = {"drive": event["drive"]} if event.get("drive") else {}
        entity.result_json = json.dumps(result, ensure_ascii=False)
        entity.error = ""
        if event.get("activity_hold"):
            entity.status = "failed"
            entity.completed_at = now
            entity.error = str(event["ingestion_error"])[:4000]
            entity.result_json = json.dumps(dict(result, activity=event["activity_hold"]), ensure_ascii=False)
        return entity

    @classmethod
    def _result_json_with_drive(cls, event_id, result):
        entity = F.db.session.query(cls).filter(cls.id == int(event_id)).first()
        previous = entity.to_dict()["result"] if entity else {}
        drive = previous.get("drive") or {}
        if previous.get("processing_started_at"):
            result = dict(result, processing_started_at=previous["processing_started_at"])
        return json.dumps(dict(result, drive=drive) if drive else result, ensure_ascii=False)

    @classmethod
    def enqueue(cls, event, buffer_seconds=60):
        entity = cls._new_entity(event, buffer_seconds)
        with F.app.app_context():
            F.db.session.add(entity)
            F.db.session.commit()
            return entity.to_dict()

    @classmethod
    def enqueue_many(cls, events, buffer_seconds=60):
        with F.app.app_context():
            try:
                F.db.session.add_all([cls._new_entity(event, buffer_seconds) for event in events])
                F.db.session.commit()
            except Exception:
                F.db.session.rollback()
                raise

    @classmethod
    def recover_processing(cls):
        now = datetime.now()
        with F.app.app_context():
            count = (
                F.db.session.query(cls)
                .filter(cls.status == "processing")
                .filter(cls.result_json.is_(None) | ~cls.result_json.contains('"discord_completion":'))
                .update(
                    {
                        cls.status: "retry",
                        cls.ready_at: now,
                        cls.updated_at: now,
                        cls.error: "FlaskFarm 재시작 후 작업을 복구했습니다.",
                    },
                    synchronize_session=False,
                )
            )
            F.db.session.commit()
            return int(count or 0)

    @classmethod
    def claim_ready(cls, limit=500, quiet_seconds=0, max_wait_seconds=600):
        limit = max(1, min(int(limit or 500), 2000))
        quiet_seconds = max(0, min(int(quiet_seconds or 0), 3600))
        max_wait_seconds = max(quiet_seconds, min(int(max_wait_seconds or 600), 86400))
        now = datetime.now()
        claimed = []
        with F.app.app_context():
            candidates = (
                F.db.session.query(cls)
                .filter(cls.status.in_(("queued", "retry")))
                .filter(cls.ready_at <= now)
                .order_by(cls.ready_at.asc(), cls.id.asc())
                .limit(limit)
                .all()
            )
            if not candidates:
                return []
            folder_updates = {}
            if quiet_seconds and any(row.status == "queued" for row in candidates):
                recent = (F.db.session.query(cls.path, cls.removed_path, cls.created_at)
                          .filter(cls.status.in_(("queued", "retry")))
                          .filter(cls.created_at > now - timedelta(seconds=quiet_seconds)).all())
                for path, previous, created in recent:
                    for value in (path, previous):
                        if value:
                            folder = posixpath.dirname(value) or "/"
                            folder_updates[folder] = max(folder_updates.get(folder, created), created)
            for entity in candidates:
                if quiet_seconds and entity.status == "queued":
                    latest = max([entity.created_at] + [folder_updates.get(posixpath.dirname(path) or "/", entity.created_at)
                                 for path in (entity.path, entity.removed_path) if path])
                    deadline = min(latest + timedelta(seconds=quiet_seconds),
                                   entity.created_at + timedelta(seconds=max_wait_seconds))
                    if deadline > now:
                        entity.ready_at = deadline
                        continue
                snapshot = entity.to_dict()
                attempt_result = {key: value for key, value in snapshot["result"].items()
                                  if key in ("drive", "activity", "file_wait_started_at")}
                attempt_result["processing_started_at"] = now.isoformat(timespec="milliseconds")
                updated = (
                    F.db.session.query(cls)
                    .filter(cls.id == entity.id)
                    .filter(cls.status.in_(("queued", "retry")))
                    .update(
                        {
                            cls.status: "processing",
                            cls.attempts: int(entity.attempts or 0) + 1,
                            cls.updated_at: now,
                            cls.result_json: json.dumps(attempt_result, ensure_ascii=False),
                        },
                        synchronize_session=False,
                    )
                )
                if updated == 1:
                    snapshot["attempts"] = int(entity.attempts or 0) + 1
                    snapshot["status"] = "processing"
                    snapshot["result"] = attempt_result
                    claimed.append(snapshot)
            F.db.session.commit()
        return claimed

    @classmethod
    def finish(cls, event_id, result, notification=None):
        now = datetime.now()
        libraries = result.get("libraries") or []
        first_library = libraries[0] if libraries else {}
        with scan_result_transaction():
            if notification:
                entity = F.db.session.query(cls).filter(cls.id == int(event_id)).first()
                P.discord_delivery_model.enqueue_result(F.db.session, entity.to_dict(), result,
                    'completed', notification['destination'], now)
            (
                F.db.session.query(cls)
                .filter(cls.id == int(event_id))
                .update(
                    {
                        cls.status: "completed",
                        cls.updated_at: now,
                        cls.completed_at: now,
                        cls.ready_at: now + timedelta(seconds=20) if (result.get("db_verification") or {}).get("state") == "pending" else now,
                        cls.db_type: first_library.get("db_type"),
                        cls.library_id: first_library.get("id"),
                        cls.library_name: first_library.get("name"),
                        cls.mapped_path: result.get("mapped_path") or "",
                        cls.result_json: cls._result_json_with_drive(event_id, result),
                        cls.error: "",
                    },
                    synchronize_session=False,
                )
            )
            F.db.session.commit()

    @classmethod
    def verification_candidates(cls, limit=20, now=None):
        now = now or datetime.now()
        with F.app.app_context():
            # 완료 이벤트의 ready_at은 DB 확인 시각이며 스캔 claim_ready 대상이 아닙니다.
            rows = F.db.session.query(cls).filter(
                cls.status == "completed", cls.ready_at > cls.completed_at, cls.ready_at <= now,
            ).order_by(cls.ready_at.asc(), cls.id.asc()).limit(limit).all()
            return [row.to_dict() for row in rows]

    @classmethod
    def record_verification(cls, event_id, verification, now=None):
        now = now or datetime.now()
        with scan_result_transaction():
            entity = F.db.session.query(cls).filter(cls.id == int(event_id), cls.status == "completed").first()
            if entity is None:
                return
            result = entity.to_dict()["result"]
            if (result.get("db_verification") or {}).get("state") != "pending":
                return
            previous = entity.result_json
            result["db_verification"] = verification
            F.db.session.query(cls).filter(cls.id == int(event_id), cls.status == "completed", cls.result_json == previous).update({
                cls.result_json: json.dumps(result, ensure_ascii=False),
                cls.ready_at: now + timedelta(seconds=20) if verification["state"] == "pending" else entity.completed_at,
                cls.updated_at: now,
            }, synchronize_session=False)
            F.db.session.commit()

    @classmethod
    def fail_or_retry(cls, event, message, max_attempts=3, result=None, notification=None):
        attempts = int(event.get("attempts") or 0)
        max_attempts = max(1, min(int(max_attempts or 3), 20))
        result = result or {}
        if (event.get("result") or {}).get("file_wait_started_at"):
            result = dict(result, file_wait_started_at=event["result"]["file_wait_started_at"])
        terminal = attempts >= max_attempts or result.get("outcome_unknown") or result.get("retryable") is False
        if result.get("cancelled") or result.get("waiting"):
            terminal = False
        now = datetime.now()
        delay = min(300, max(5, 5 * (2 ** max(0, attempts - 1))))
        values = {
            cls.status: "failed" if terminal else "retry",
            cls.updated_at: now,
            cls.completed_at: now if terminal else None,
            cls.ready_at: now if terminal else now + timedelta(seconds=delay),
            cls.error: str(message or "변경 이벤트 처리에 실패했습니다.")[:4000],
        }
        if result:
            first_library = (result.get("libraries") or [{}])[0]
            values.update({
                cls.db_type: first_library.get("db_type"),
                cls.library_id: first_library.get("id"),
                cls.library_name: first_library.get("name"),
                cls.mapped_path: result.get("mapped_path") or "",
            })
        if result.get("cancelled"):
            values[cls.attempts] = max(0, attempts - 1)
            values[cls.ready_at] = now
        if result.get("waiting"):
            values[cls.attempts] = max(0, attempts - 1)
            values[cls.ready_at] = now + timedelta(seconds=max(5, min(int(result.get("retry_after") or 20), 300)))
        with scan_result_transaction():
            if notification and terminal:
                P.discord_delivery_model.enqueue_result(F.db.session, event, result,
                    'failed', notification['destination'], now)
            if result:
                values[cls.result_json] = cls._result_json_with_drive(event["id"], result)
            (
                F.db.session.query(cls)
                .filter(cls.id == int(event["id"]))
                .update(values, synchronize_session=False)
            )
            F.db.session.commit()
        return "failed" if terminal else "retry"

    @classmethod
    def retry(cls, event_id):
        now = datetime.now()
        with F.app.app_context():
            entity = F.db.session.query(cls).filter(cls.id == int(event_id)).filter(cls.status == "failed").first()
            if entity is None:
                return False
            previous = entity.to_dict()["result"]
            previous.pop("file_wait_started_at", None)
            previous.pop("waiting", None)
            count = (
                F.db.session.query(cls)
                .filter(cls.id == int(event_id))
                .filter(cls.status == "failed")
                .filter(cls.path != "")
                .update(
                    {
                        cls.status: "retry",
                        cls.ready_at: now,
                        cls.completed_at: None,
                        cls.updated_at: now,
                        cls.error: "",
                        cls.result_json: json.dumps(previous, ensure_ascii=False),
                    },
                    synchronize_session=False,
                )
            )
            F.db.session.commit()
            return count == 1

    @classmethod
    def failed(cls, event_id):
        with F.app.app_context():
            entity = (
                F.db.session.query(cls)
                .filter(cls.id == int(event_id))
                .filter(cls.status == "failed")
                .first()
            )
            return entity.to_dict() if entity else None

    @classmethod
    def failed_matching_prefix(cls, prefix):
        prefix = str(prefix or "").rstrip("/")
        if not prefix:
            return []
        escaped = (
            prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        pattern = f"{escaped}/%"
        with F.app.app_context():
            entities = (
                F.db.session.query(cls)
                .filter(cls.status == "failed")
                .filter(
                    (cls.path == prefix)
                    | cls.path.like(pattern, escape="\\")
                    | (cls.removed_path == prefix)
                    | cls.removed_path.like(pattern, escape="\\")
                )
                .order_by(cls.id.asc())
                .all()
            )
            return [entity.to_dict() for entity in entities]

    @classmethod
    def failed_matching_error(cls, error):
        error = str(error or "").strip()
        if not error:
            return []
        with F.app.app_context():
            entities = (
                F.db.session.query(cls)
                .filter(cls.status == "failed")
                .filter(cls.error == error)
                .order_by(cls.id.asc())
                .all()
            )
            return [entity.to_dict() for entity in entities]

    @classmethod
    def retry_many(cls, event_ids):
        event_ids = sorted({int(event_id) for event_id in event_ids})
        if not event_ids:
            return 0
        now = datetime.now()
        with F.app.app_context():
            try:
                count = 0
                for offset in range(0, len(event_ids), 500):
                    for entity in F.db.session.query(cls).filter(cls.id.in_(event_ids[offset : offset + 500])).filter(cls.status == "failed"):
                        previous = entity.to_dict()["result"]
                        previous.pop("file_wait_started_at", None)
                        previous.pop("waiting", None)
                        entity.result_json = json.dumps(previous, ensure_ascii=False)
                    count += (
                        F.db.session.query(cls)
                        .filter(cls.id.in_(event_ids[offset : offset + 500]))
                        .filter(cls.status == "failed")
                        .filter(cls.path != "")
                        .update(
                            {
                                cls.status: "retry",
                                cls.attempts: 0,
                                cls.ready_at: now,
                                cls.completed_at: None,
                                cls.updated_at: now,
                                cls.error: "",
                            },
                            synchronize_session=False,
                        )
                    )
                F.db.session.commit()
                return count
            except Exception:
                F.db.session.rollback()
                raise

    @classmethod
    def update_failed_paths_and_retry(cls, event_id, path, removed_path=""):
        now = datetime.now()
        with F.app.app_context():
            count = (
                F.db.session.query(cls)
                .filter(cls.id == int(event_id))
                .filter(cls.status == "failed")
                .update(
                    {
                        cls.path: path,
                        cls.removed_path: removed_path or "",
                        cls.status: "retry",
                        cls.attempts: 0,
                        cls.ready_at: now,
                        cls.completed_at: None,
                        cls.updated_at: now,
                        cls.db_type: None,
                        cls.library_id: None,
                        cls.library_name: None,
                        cls.mapped_path: "",
                        cls.result_json: cls._result_json_with_drive(event_id, {}),
                        cls.error: "",
                    },
                    synchronize_session=False,
                )
            )
            F.db.session.commit()
            return count == 1

    @classmethod
    def update_failed_paths_batch_and_retry(cls, updates):
        now = datetime.now()
        with F.app.app_context():
            try:
                for item in updates:
                    count = (
                        F.db.session.query(cls)
                        .filter(cls.id == int(item["id"]))
                        .filter(cls.status == "failed")
                        .update(
                            {
                                cls.path: item["path"],
                                cls.removed_path: item.get("removed_path") or "",
                                cls.status: "retry",
                                cls.attempts: 0,
                                cls.ready_at: now,
                                cls.completed_at: None,
                                cls.updated_at: now,
                                cls.db_type: None,
                                cls.library_id: None,
                                cls.library_name: None,
                                cls.mapped_path: "",
                                cls.result_json: cls._result_json_with_drive(item["id"], {}),
                                cls.error: "",
                            },
                            synchronize_session=False,
                        )
                    )
                    if count != 1:
                        F.db.session.rollback()
                        return 0
                F.db.session.commit()
                return len(updates)
            except Exception:
                F.db.session.rollback()
                raise

    @classmethod
    def list_page(
        cls,
        page=1,
        page_size=50,
        status="",
        action="",
        db_type="",
        library_id="",
        search="",
        order="desc",
    ):
        page = max(1, int(page or 1))
        page_size = max(10, min(int(page_size or 50), 500))
        status = str(status or "").strip()
        action = str(action or "").strip()
        db_type = str(db_type or "").strip()
        library_id = str(library_id or "").strip()
        search = str(search or "").strip()
        with F.app.app_context():
            query = F.db.session.query(cls)
            selected_library_id = library_id
            selected_db_type = ""
            if library_id not in {"", "unassigned"} and ":" in library_id:
                selected_db_type, selected_library_id = library_id.split(":", 1)
            if status:
                query = query.filter(cls.status == status)
            if action:
                query = query.filter(cls.action == action)
            if selected_db_type or db_type:
                query = query.filter(cls.db_type == (selected_db_type or db_type))
            if library_id == "unassigned":
                query = query.filter(cls.library_id.is_(None))
            elif library_id:
                query = query.filter(cls.library_id == int(selected_library_id))
            if search:
                pattern = f"%{search}%"
                query = query.filter(
                    (cls.path.like(pattern))
                    | (cls.removed_path.like(pattern))
                    | (cls.library_name.like(pattern))
                    | (cls.error.like(pattern))
                )
            total = int(query.count())
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            ordering = cls.id.asc() if str(order).lower() == "asc" else cls.id.desc()
            rows = (
                query.order_by(ordering)
                .offset((page - 1) * page_size)
                .limit(page_size)
                .all()
            )
            return {
                "items": [row.to_dict() for row in rows],
                "page": page,
                "page_size": page_size,
                "pages": pages,
                "total": total,
            }

    @classmethod
    def recent(cls, status="", search="", limit=200):
        return cls.list_page(
            page=1,
            page_size=limit,
            status=status,
            search=search,
        )["items"]

    @classmethod
    def filter_options(cls):
        with F.app.app_context():
            rows = (
                F.db.session.query(cls.db_type, cls.library_id, cls.library_name)
                .filter(cls.library_id.isnot(None))
                .distinct()
                .order_by(cls.db_type.asc(), cls.library_name.asc())
                .all()
            )
            return [
                {
                    "db_type": row[0] or "",
                    "library_id": int(row[1]),
                    "library_name": row[2] or str(row[1]),
                }
                for row in rows
            ]

    @classmethod
    def delete_terminal(cls, event_id):
        with F.app.app_context():
            count = (
                F.db.session.query(cls)
                .filter(cls.id == int(event_id))
                .filter(cls.status.in_(cls.TERMINAL_STATUSES))
                .delete(synchronize_session=False)
            )
            F.db.session.commit()
            return int(count or 0)

    @classmethod
    def cleanup_terminal(cls, retention_days=30, delete_all=False):
        retention_days = max(1, min(int(retention_days or 30), 3650))
        cutoff = datetime.now() - timedelta(days=retention_days)
        with F.app.app_context():
            query = F.db.session.query(cls).filter(
                cls.status.in_(cls.TERMINAL_STATUSES)
            )
            if not delete_all:
                query = query.filter(cls.updated_at < cutoff)
            count = query.delete(synchronize_session=False)
            F.db.session.commit()
            return int(count or 0)

    @classmethod
    def clear_pending(cls):
        with F.app.app_context():
            try:
                if F.db.session.query(cls.id).filter(cls.status == "processing").first():
                    raise ValueError("처리 중인 이벤트가 있습니다. 현재 배치가 끝난 뒤 다시 시도해 주세요.")
                count = F.db.session.query(cls).filter(
                    cls.status.in_(("queued", "retry"))
                ).delete(synchronize_session=False)
                F.db.session.commit()
                return int(count or 0)
            except Exception:
                F.db.session.rollback()
                raise

    @classmethod
    def counts(cls):
        statuses = ("queued", "retry", "processing", "completed", "failed")
        with F.app.app_context():
            return {
                status: int(
                    F.db.session.query(cls).filter(cls.status == status).count()
                )
                for status in statuses
            }

    def to_dict(self):
        try:
            result = json.loads(self.result_json or "{}")
        except (TypeError, ValueError):
            result = {}
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat(timespec="seconds")
            if self.created_at
            else None,
            "updated_at": self.updated_at.isoformat(timespec="seconds")
            if self.updated_at
            else None,
            "ready_at": self.ready_at.isoformat(timespec="seconds")
            if self.ready_at
            else None,
            "completed_at": self.completed_at.isoformat(timespec="milliseconds")
            if self.completed_at
            else None,
            "action": self.action,
            "item_type": self.item_type,
            "path": self.path,
            "removed_path": self.removed_path,
            "status": self.status,
            "attempts": int(self.attempts or 0),
            "db_type": self.db_type,
            "library_id": self.library_id,
            "library_name": self.library_name,
            "mapped_path": self.mapped_path,
            "result": result,
            "error": self.error,
        }


class ModelGDriveScanEvent(ScanEventBase):
    __tablename__ = "gdrive_scan_event"

    @classmethod
    def defer_discord_completion(cls, event, result, notification, max_attempts):
        # outbox 장애만으로 이미 실행한 스캔을 반복하지 않도록 결과 저장 의도를 같은 행에 보존합니다.
        previous = dict(event.get('result') or {})
        previous['discord_completion'] = {'result': result, 'notification': notification, 'max_attempts': max_attempts}
        with scan_result_transaction():
            F.db.session.query(cls).filter(cls.id == event['id']).update({
                cls.status: 'processing', cls.result_json: json.dumps(previous, ensure_ascii=False),
                cls.error: '스캔 결과 확인됨 · 알림 기록 재시도 대기', cls.updated_at: datetime.now()})
            F.db.session.commit()

    @classmethod
    def flush_discord_completions(cls):
        with F.app.app_context():
            rows = F.db.session.query(cls).filter(cls.status == 'processing',
                cls.result_json.contains('"discord_completion":')).order_by(cls.id).limit(100).all()
            snapshots = [row.to_dict() for row in rows]
        for event in snapshots:
            pending = event['result']['discord_completion']
            result = pending['result']
            if result.get('success'):
                cls.finish(event['id'], result, notification=pending['notification'])
            else:
                cls.fail_or_retry(event, result.get('message'), pending['max_attempts'],
                                  result=result, notification=pending['notification'])
        return len(snapshots)

    @classmethod
    def cancel_discord_completions(cls, destination):
        with scan_result_transaction():
            rows = F.db.session.query(cls).filter(cls.status == 'processing',
                cls.result_json.contains('"discord_completion":')).all()
            for row in rows:
                result = json.loads(row.result_json)
                pending = result['discord_completion']
                if pending['notification'].get('destination') == destination:
                    pending['notification'] = {}
                    row.result_json = json.dumps(result, ensure_ascii=False)
            F.db.session.commit()


class ModelLocalFolderEvent(ScanEventBase):
    __tablename__ = "local_folder_event"


class ModelGDriveScanState(ModelBase):
    P = P
    __tablename__ = "gdrive_scan_state"
    __table_args__ = {"mysql_collate": "utf8_general_ci"}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    remote = db.Column(db.String)
    root_id = db.Column(db.String)
    page_token = db.Column(db.Text)
    status = db.Column(db.String)
    last_poll_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.now)
    error = db.Column(db.Text)

    @classmethod
    def get(cls, remote, root_id):
        with F.app.app_context():
            entity = (
                F.db.session.query(cls)
                .filter(cls.remote == str(remote))
                .filter(cls.root_id == str(root_id))
                .first()
            )
            return entity.to_dict() if entity else None

    @classmethod
    def save_cursor(cls, remote, root_id, page_token, status="ready", error=""):
        now = datetime.now()
        with F.app.app_context():
            entity = (
                F.db.session.query(cls)
                .filter(cls.remote == str(remote))
                .filter(cls.root_id == str(root_id))
                .first()
            )
            if entity is None:
                entity = cls()
                entity.remote = str(remote)
                entity.root_id = str(root_id)
                F.db.session.add(entity)
            entity.page_token = str(page_token or "")
            entity.status = status
            entity.last_poll_at = now
            entity.updated_at = now
            entity.error = str(error or "")[:4000]
            F.db.session.commit()
            return entity.to_dict()

    @classmethod
    def set_error(cls, remote, root_id, message):
        current = cls.get(remote, root_id) or {}
        return cls.save_cursor(
            remote,
            root_id,
            current.get("page_token", ""),
            status="error",
            error=message,
        )

    @classmethod
    def reset(cls, remote, root_id):
        with F.app.app_context():
            count = (
                F.db.session.query(cls)
                .filter(cls.remote == str(remote))
                .filter(cls.root_id == str(root_id))
                .delete(synchronize_session=False)
            )
            F.db.session.commit()
            return int(count or 0)

    def to_dict(self):
        return {
            "remote": self.remote,
            "root_id": self.root_id,
            "page_token": self.page_token or "",
            "status": self.status or "",
            "last_poll_at": self.last_poll_at.isoformat(timespec="seconds") if self.last_poll_at else None,
            "error": self.error or "",
        }


class ModelGDriveItemState(ModelBase):
    P = P
    __tablename__ = "gdrive_item_state"
    __table_args__ = {"mysql_collate": "utf8_general_ci"}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    remote = db.Column(db.String)
    file_id = db.Column(db.String)
    parent_id = db.Column(db.String)
    path = db.Column(db.Text)
    mime_type = db.Column(db.String)
    is_directory = db.Column(db.Integer, default=0)
    content_signature = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now)

    @classmethod
    def ensure_schema(cls):
        from sqlalchemy import inspect, text

        with F.app.app_context():
            engine = F.db.session.get_bind(mapper=cls)
            with engine.begin() as connection:
                schema = inspect(connection)
                if "content_signature" not in {column["name"] for column in schema.get_columns(cls.__tablename__)}:
                    connection.execute(text("ALTER TABLE gdrive_item_state ADD COLUMN content_signature TEXT"))
                if "ix_gdrive_item_remote_file" not in {index["name"] for index in schema.get_indexes(cls.__tablename__)}:
                    connection.execute(text("CREATE INDEX ix_gdrive_item_remote_file ON gdrive_item_state (remote, file_id)"))

    @classmethod
    def get(cls, remote, file_id):
        with F.app.app_context():
            entity = (
                F.db.session.query(cls)
                .filter(cls.remote == str(remote))
                .filter(cls.file_id == str(file_id))
                .first()
            )
            return entity.to_dict() if entity else None

    @classmethod
    def replace_remote(cls, remote, items):
        remote = str(remote)
        with F.app.app_context():
            F.db.session.query(cls).filter(cls.remote == remote).delete(synchronize_session=False)
            for item in items:
                if not item.get("file_id"):
                    continue
                entity = cls()
                entity.remote = remote
                entity.file_id = str(item["file_id"])
                entity.parent_id = str(item.get("parent_id") or "")
                entity.path = str(item.get("path") or "")
                entity.mime_type = str(item.get("mime_type") or "")
                entity.is_directory = 1 if item.get("is_directory") else 0
                entity.content_signature = str(item.get("content_signature") or "")
                entity.updated_at = datetime.now()
                F.db.session.add(entity)
            F.db.session.commit()

    @classmethod
    def upsert(cls, remote, item):
        if not item.get("file_id"):
            return
        with F.app.app_context():
            cls._upsert(item, remote)
            F.db.session.commit()

    @classmethod
    def _upsert(cls, item, remote):
        entity = F.db.session.query(cls).filter(cls.remote == str(remote)).filter(
            cls.file_id == str(item["file_id"])
        ).first()
        if entity is None:
            entity = cls()
            entity.remote = str(remote)
            entity.file_id = str(item["file_id"])
            F.db.session.add(entity)
        entity.parent_id = str(item.get("parent_id") or "")
        entity.path = str(item.get("path") or "")
        entity.mime_type = str(item.get("mime_type") or "")
        entity.is_directory = 1 if item.get("is_directory") else 0
        entity.content_signature = str(item.get("content_signature") or "")
        entity.updated_at = datetime.now()

    @classmethod
    def record_change(cls, remote, file_id, previous, current, event, event_model, buffer_seconds, receipt=None):
        # 이벤트와 비교 기준을 함께 저장해야 중간 장애 후 같은 페이지를 안전하게 재생할 수 있습니다.
        old_path = str((previous or {}).get("path") or "")
        new_path = str((current or {}).get("path") or "")
        with F.app.app_context():
            try:
                if previous and previous.get("is_directory") and old_path and old_path != new_path:
                    escaped = old_path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    children = F.db.session.query(cls).filter(cls.remote == str(remote)).filter(
                        cls.path.like(escaped + "/%", escape="\\")
                    )
                    if new_path:
                        for child in children.all():
                            child.path = new_path + child.path[len(old_path):]
                    else:
                        children.delete(synchronize_session=False)
                if new_path:
                    cls._upsert(current, remote)
                else:
                    F.db.session.query(cls).filter(cls.remote == str(remote)).filter(
                        cls.file_id == str(file_id)
                    ).delete(synchronize_session=False)
                if event is not None:
                    F.db.session.add(event_model._new_entity(event, buffer_seconds))
                if receipt:
                    cls._upsert(receipt, remote + ":receipts")
                F.db.session.commit()
            except Exception:
                F.db.session.rollback()
                raise

    @classmethod
    def prune_activity_receipts(cls, remote, before):
        with F.app.app_context():
            F.db.session.query(cls).filter(cls.remote == remote + ":receipts").filter(
                cls.parent_id < str(before)
            ).delete(synchronize_session=False)
            F.db.session.commit()

    @classmethod
    def clear_remote(cls, remote):
        with F.app.app_context():
            count = F.db.session.query(cls).filter(cls.remote == str(remote)).delete(synchronize_session=False)
            F.db.session.commit()
            return int(count or 0)

    def to_dict(self):
        return {
            "file_id": self.file_id,
            "parent_id": self.parent_id or "",
            "path": self.path or "",
            "mime_type": self.mime_type or "",
            "is_directory": bool(self.is_directory),
            "trashed": False,
            "content_signature": self.content_signature or "",
        }
