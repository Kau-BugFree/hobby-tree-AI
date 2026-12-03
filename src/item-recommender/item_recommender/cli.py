"""Local administration and batch worker entry point; no force-window escape hatch."""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from time import monotonic

from .batch import BatchWorker, utcnow
from .catalog_domain import in_batch_window
from .catalog_store import open_store
from .config import Settings
from .material_export import ExportError, read_reference_snapshot, validate_export
from .provider import AdpickClient


def _emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


def _document(path: str) -> dict:
    # Exports can hold many activities, but unrestricted file sizes are not needed.
    with Path(path).open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("export too large")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ValueError("expected JSON object")
    return document


def _query(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError("invalid preparation name")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid preparation name")
    return value.strip()


def _material_queries(document: dict) -> list[str]:
    payload = document.get("result", document)
    if not isinstance(payload, dict) or not isinstance(payload.get("materials"), list):
        raise ValueError("expected exported materials")
    queries = []
    for material in payload["materials"]:
        if not isinstance(material, dict):
            raise ValueError("invalid material")
        queries.append(_query(material.get("name")))
    return queries


async def _worker(settings: Settings, store, once: bool) -> None:
    provider = AdpickClient(settings)
    try:
        worker = BatchWorker(store, provider, settings)
        last_summary = None
        while True:
            started = monotonic()
            summary = await worker.run_once()
            if summary != last_summary or once:
                _emit(summary)
            last_summary = summary
            if once:
                return
            # Throttling never becomes an immediate retry loop. Outside-window
            # waits are bounded so shutdown and clock changes remain responsive.
            retry = summary.get("retryAfterSeconds", 0)
            if summary.get("providerStatus") == "PROVIDER_TIMEOUT":
                # next_attempt_at already delays this job. Other queries can proceed.
                retry = 0
            delay = settings.poll_interval
            if summary["status"] == "COMPLETED" and settings.worker_poll_seconds is None:
                # Pace busy workers start-to-start when the quota permits faster polling.
                spacing = 60 / settings.rate_limit_per_minute
                if spacing < delay:
                    delay = max(0.0, spacing - (monotonic() - started))
            await asyncio.sleep(min(max(delay, retry), 60))
    finally:
        await provider.aclose()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="하비트리 준비물 상품 수집 작업 관리")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("validate-material-export", "BE 준비물 전체 export v1 파일 검증"),
        ("sync-material-export", "준비물 전체 export의 수신 판정 및 승인 반영"),
        ("preview-material-references", "준비물 원본 참조와 카탈로그 검색어 비교"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--file", type=Path, required=True)
        command.add_argument("--source-id", required=True, help="허용된 원본 식별자")
        command.add_argument("--source-epoch", required=True, help="허용된 원본 계보 UUID")
        if name == "sync-material-export":
            command.add_argument("--apply", action="store_true", help="검토한 전체 export 반영")
            command.add_argument("--approve-plan", help="비활성화 후보 검토 결과의 planSha256")
    commands.add_parser("init-db", help="수집 메타데이터와 상품 저장소 초기화")
    register = commands.add_parser("register", help="BE 내보내기 JSON의 준비물 검색어 등록")
    register.add_argument("--file", required=True)
    register.add_argument(
        "--origin",
        choices=("MANUAL", "BE_MATERIAL"),
        default="MANUAL",
        help="MANUAL: 운영자 등록(기본값), BE_MATERIAL: 지원 취미의 공개 활동 export 등록",
    )
    fallback = commands.add_parser("fallbacks", help="운영자가 확인한 대체 검색어 등록")
    fallback.add_argument("--file", required=True)
    worker = commands.add_parser("worker", help="DB가 예약한 작업 처리")
    worker.add_argument("--once", action="store_true")
    commands.add_parser("schedule", help="SQLite 로컬 실행용 야간 작업 예약")
    commands.add_parser("status", help="작업 개수와 설정 상태 확인")
    commands.add_parser("purge", help="보관 기한이 지난 상품 삭제")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "validate-material-export":
        try:
            report = validate_export(args.file, args.source_id, args.source_epoch)
        except ExportError as error:
            _emit({"status": str(error)})
            return 2
        _emit(report)
        return 0
    try:
        settings = Settings.from_env()
    except Exception:
        _emit({"status": "INVALID_CONFIGURATION"})
        return 2

    store = None
    try:
        if args.command == "sync-material-export":
            if args.approve_plan is not None and not args.apply:
                raise ExportError("REJECT_APPROVAL")
            snapshot = read_reference_snapshot(args.file, args.source_id, args.source_epoch)
            store = open_store(settings, read_only=not args.apply)
            report = store.sync_material_export(
                snapshot, utcnow(), apply=args.apply, approve_plan=args.approve_plan
            )
            _emit(report)
            if report["status"].startswith("REJECT_"):
                return 2
            if args.apply and report["status"] in {"HOLD_EMPTY", "REVIEW_DEACTIVATION"}:
                return 3
            return 0
        if args.command == "preview-material-references":
            snapshot = read_reference_snapshot(args.file, args.source_id, args.source_epoch)
            store = open_store(settings, read_only=True)
            _emit(store.preview_material_references(snapshot))
            return 0
        if args.command == "schedule" and (
            settings.app_env != "local" or settings.catalog_database_url
        ):
            _emit({"status": "SCHEDULE_MANAGED_BY_DATABASE"})
            return 2
        # Validate a whole import before writing anything; never echo its contents.
        document = _document(args.file) if args.command in {"register", "fallbacks"} else None
        queries = _material_queries(document) if args.command == "register" else None
        if args.command == "fallbacks":
            primary = _query(document.get("primary"))
            raw_fallbacks = document.get("fallbacks")
            if not isinstance(raw_fallbacks, list) or len(raw_fallbacks) > 10:
                raise ValueError("invalid fallback list")
            fallbacks = [_query(value) for value in raw_fallbacks]
        store = open_store(settings)
        now = utcnow()
        if args.command == "init-db":
            store.initialize()
            _emit({"status": "INITIALIZED"})
        elif args.command == "register":
            count = store.register_queries(queries, now, origin=args.origin)
            _emit({"status": "REGISTERED", "registeredCount": count, "origin": args.origin})
        elif args.command == "fallbacks":
            store.set_fallbacks(primary, fallbacks, now)
            _emit({"status": "FALLBACKS_UPDATED", "fallbackCount": len(fallbacks)})
        elif args.command == "schedule":
            if not in_batch_window(now):
                _emit({"status": "OUTSIDE_BATCH_WINDOW", "enqueuedCount": 0})
            else:
                _emit({"status": "SCHEDULED", "enqueuedCount": store.enqueue_due(now)})
        elif args.command == "status":
            _emit(
                {
                    "status": "OK",
                    "jobs": store.job_counts(),
                    "inBatchWindow": in_batch_window(now),
                    "providerConfigured": bool(settings.adpick_api_key),
                    "filteringApproved": settings.adpick_filtering_approved,
                    "storageApproved": settings.storage_approved,
                }
            )
        elif args.command == "purge":
            _emit({"status": "PURGED", "deletedCount": store.purge_expired(now)})
        elif args.command == "worker":
            asyncio.run(_worker(settings, store, args.once))
        return 0
    except ExportError as error:
        _emit({"status": str(error)})
        return 2
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        _emit({"status": "INVALID_INPUT"})
        return 2
    except KeyboardInterrupt:
        _emit({"status": "STOPPED"})
        return 0
    except Exception:
        _emit({"status": "COMMAND_FAILED"})
        return 1
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
