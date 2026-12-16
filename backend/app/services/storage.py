"""Azure Table Storage 서비스 (비동기).

워크샵 메타데이터와 ARM 템플릿을 관리한다.
azure.data.tables.aio를 사용하여 진정한 비동기 I/O를 제공한다.

Tables:
- workshops: 워크샵 메타데이터 (PartitionKey="workshop", RowKey=workshop_id)
- templates: ARM 템플릿 (PartitionKey="template", RowKey=template_name)
"""
import base64
import gzip
import json
import logging
import time
from functools import lru_cache
from typing import Any

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.core import MatchConditions
from azure.data.tables.aio import TableServiceClient
from pydantic import ValidationError as PydanticValidationError

from app.config import settings
from app.exceptions import (
    ConflictError,
    EntityNotFoundError,
    ValidationError as AppValidationError,
)
from app.models import DeletionFailureItem, WorkshopMetadata
from app.services.credential import get_async_azure_credential

logger = logging.getLogger(__name__)

WORKSHOPS_TABLE = "workshops"
TEMPLATES_TABLE = "templates"
USERS_TABLE = "users"
DELETION_FAILURES_TABLE = "deletionfailures"
PORTAL_SETTINGS_TABLE = "portalsettings"

WORKSHOP_PARTITION_KEY = "workshop"
TEMPLATE_PARTITION_KEY = "template"
USER_PARTITION_KEY = "user"
PORTAL_SETTINGS_PARTITION_KEY = "config"
PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS = "subscriptions"
VM_SKUS_PARTITION_KEY = "vmskus"

_VM_SKUS_TABLE_CACHE_TTL_SECONDS = 7 * 24 * 3600  # 7일

_ACQUIRE_MAX_RETRIES = 3


class StorageService:
    """Azure Table Storage를 사용하여 워크샵 데이터를 관리하는 비동기 서비스.

    azure.data.tables.aio의 네이티브 비동기 클라이언트를 사용하여
    스레드풀 자원 소모 없이 Non-blocking I/O를 제공한다.
    """

    _tables_initialized: bool = False

    def __init__(self) -> None:
        """Azure Identity를 사용하여 비동기 Table Storage 클라이언트를 초기화한다."""
        try:
            account_url = (
                f"https://{settings.table_storage_account}.table.core.windows.net"
            )
            credential = get_async_azure_credential()

            self.table_service_client = TableServiceClient(
                endpoint=account_url,
                credential=credential,
                retry_total=settings.azure_retry_total,
                retry_backoff_factor=settings.azure_retry_backoff_factor,
            )

            logger.info("Initialized async Table Storage service")
        except Exception as e:
            logger.error("Failed to initialize Table Storage client: %s", e)
            raise

    async def _ensure_tables_exist(self) -> None:
        """필요한 테이블이 존재하지 않으면 생성한다 (lazy 초기화)."""
        if StorageService._tables_initialized:
            return
        for table_name in (
            WORKSHOPS_TABLE,
            TEMPLATES_TABLE,
            USERS_TABLE,
            DELETION_FAILURES_TABLE,
            PORTAL_SETTINGS_TABLE,
        ):
            try:
                await self.table_service_client.create_table_if_not_exists(table_name)
                logger.info("Ensured table exists: %s", table_name)
            except Exception as e:
                logger.warning("Table check failed for '%s': %s", table_name, e)
        StorageService._tables_initialized = True

    # ------------------------------------------------------------------
    # Workshop metadata
    # ------------------------------------------------------------------

    async def save_workshop_metadata(self, workshop_id: str, metadata: dict[str, Any]) -> bool:
        """워크샵 메타데이터를 테이블 엔티티로 저장한다.

        Table Storage에는 스키마 검증이 없으므로, 저장 전에
        Pydantic 모델로 앱 레벨 검증을 수행한다.

        Args:
            workshop_id: 워크샵 고유 식별자.
            metadata: 워크샵 메타데이터 딕셔너리.

        Returns:
            성공 시 True.

        Raises:
            AppValidationError: 메타데이터가 스키마 검증에 실패한 경우.
        """
        self._validate_workshop_metadata(metadata)
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(WORKSHOPS_TABLE)
            entity = _workshop_to_entity(workshop_id, metadata)
            await table_client.upsert_entity(entity)
            logger.info("Saved workshop metadata: %s", workshop_id)
            return True
        except Exception as e:
            logger.error("Failed to save workshop metadata: %s", e)
            raise

    @staticmethod
    def _validate_workshop_metadata(metadata: dict[str, Any]) -> None:
        """Pydantic 모델을 사용하여 메타데이터를 검증한다.

        Args:
            metadata: 검증할 워크샵 메타데이터.

        Raises:
            AppValidationError: 검증 실패 시.
        """
        try:
            WorkshopMetadata.model_validate(metadata)
        except PydanticValidationError as e:
            error_details = [
                f"{err['loc']}: {err['msg']}" for err in e.errors()
            ]
            raise AppValidationError(
                f"Workshop metadata validation failed: {'; '.join(error_details)}"
            ) from e

    async def get_workshop_metadata(self, workshop_id: str) -> dict[str, Any] | None:
        """워크샵 메타데이터를 조회한다.

        Args:
            workshop_id: 워크샵 고유 식별자.

        Returns:
            워크샵 메타데이터 딕셔너리. 존재하지 않으면 None.
        """

        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(WORKSHOPS_TABLE)
            entity = await table_client.get_entity(
                partition_key=WORKSHOP_PARTITION_KEY,
                row_key=workshop_id,
            )
            return _entity_to_workshop(entity)
        except ResourceNotFoundError:
            logger.warning("Workshop not found: %s", workshop_id)
            return None
        except Exception as e:
            logger.error("Failed to retrieve workshop metadata: %s", e)
            raise

    async def list_all_workshops(self) -> list[dict[str, Any]]:
        """모든 워크샵 메타데이터를 조회한다.

        Returns:
            created_at 내림차순으로 정렬된 워크샵 메타데이터 목록.
        """

        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(WORKSHOPS_TABLE)
            query_filter = f"PartitionKey eq '{WORKSHOP_PARTITION_KEY}'"
            workshops = [
                _entity_to_workshop(e)
                async for e in table_client.query_entities(query_filter)
            ]
            workshops.sort(key=lambda x: x.get("created_at", ""), reverse=True)
            return workshops
        except Exception as e:
            logger.error("Failed to list workshops: %s", e)
            raise

    async def delete_workshop_metadata(self, workshop_id: str) -> bool:
        """워크샵 메타데이터를 삭제한다.

        Args:
            workshop_id: 워크샵 고유 식별자.

        Returns:
            성공 시 True.
        """

        await self._ensure_tables_exist()

        try:
            workshops_client = self.table_service_client.get_table_client(
                WORKSHOPS_TABLE
            )
            await workshops_client.delete_entity(
                partition_key=WORKSHOP_PARTITION_KEY,
                row_key=workshop_id,
            )

            logger.info("Deleted workshop: %s", workshop_id)
            return True
        except Exception as e:
            logger.error("Failed to delete workshop: %s", e)
            raise

    # ------------------------------------------------------------------
    # Portal Users (role management)
    # ------------------------------------------------------------------

    async def save_portal_user(self, user_data: dict[str, Any]) -> bool:
        """포털 사용자 정보를 저장 또는 업데이트한다.

        이메일(lowercase)을 RowKey로 사용하여 화이트리스트 조회를 지원한다.

        Args:
            user_data: 사용자 정보 (email, name, user_id, role, registered_at).

        Returns:
            성공 시 True.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(USERS_TABLE)
            email = user_data.get("email", "").strip().lower()
            entity = {
                "PartitionKey": USER_PARTITION_KEY,
                "RowKey": email,
                "user_id": user_data.get("user_id", ""),
                "name": user_data.get("name", ""),
                "role": user_data.get("role", "user"),
                "status": user_data.get("status", "active"),
                "registered_at": user_data.get("registered_at", ""),
            }
            await table_client.upsert_entity(entity)
            logger.info("Saved portal user: %s", email)
            return True
        except Exception as e:
            logger.error("Failed to save portal user: %s", e)
            raise

    async def get_portal_user(self, email: str) -> dict[str, Any] | None:
        """포털 사용자 정보를 이메일로 조회한다.

        Args:
            email: 사용자 이메일.

        Returns:
            사용자 정보 딕셔너리. 존재하지 않으면 None.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(USERS_TABLE)
            entity = await table_client.get_entity(
                partition_key=USER_PARTITION_KEY,
                row_key=email.strip().lower(),
            )
            return {
                "user_id": entity.get("user_id", ""),
                "name": entity.get("name", ""),
                "email": entity["RowKey"],
                "role": entity.get("role", "user"),
                "status": entity.get("status", "active"),
                "registered_at": entity.get("registered_at", ""),
            }
        except ResourceNotFoundError:
            return None
        except Exception as e:
            logger.error("Failed to get portal user: %s", e)
            raise

    async def delete_portal_user(self, email: str) -> bool:
        """포털 사용자를 삭제한다.

        Args:
            email: 삭제할 사용자 이메일.

        Returns:
            성공 시 True.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(USERS_TABLE)
            await table_client.delete_entity(
                partition_key=USER_PARTITION_KEY,
                row_key=email.strip().lower(),
            )
            logger.info("Deleted portal user: %s", email)
            return True
        except Exception as e:
            logger.error("Failed to delete portal user: %s", e)
            raise

    async def list_portal_users(self) -> list[dict[str, Any]]:
        """모든 포털 사용자를 조회한다.

        Returns:
            등록일 내림차순으로 정렬된 사용자 목록.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(USERS_TABLE)
            query_filter = f"PartitionKey eq '{USER_PARTITION_KEY}'"
            users = [
                {
                    "user_id": e.get("user_id", ""),
                    "name": e.get("name", ""),
                    "email": e["RowKey"],
                    "role": e.get("role", "user"),
                    "status": e.get("status", "active"),
                    "registered_at": e.get("registered_at", ""),
                }
                async for e in table_client.query_entities(query_filter)
            ]
            users.sort(
                key=lambda x: x.get("registered_at", ""), reverse=True
            )
            return users
        except Exception as e:
            logger.error("Failed to list portal users: %s", e)
            raise

    # ------------------------------------------------------------------
    # Portal settings (subscription in-use tracking)
    # ------------------------------------------------------------------

    async def get_in_use_map(self) -> dict[str, str]:
        """현재 사용 중인 구독 매핑을 조회한다.

        Returns:
            구독 ID → 워크샵 ID 매핑. 설정이 없으면 빈 딕셔너리.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)
            entity = await table_client.get_entity(
                partition_key=PORTAL_SETTINGS_PARTITION_KEY,
                row_key=PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
            )
            return json.loads(entity.get("in_use_map_json", "{}"))
        except ResourceNotFoundError:
            return {}
        except Exception as e:
            logger.error("Failed to get in_use_map: %s", e)
            raise

    async def acquire_subscriptions(
        self, subscription_ids: list[str], workshop_id: str,
    ) -> None:
        """구독을 워크샵에 배타적으로 할당한다 (ETag optimistic concurrency).

        in_use_map에 subscription_id → workshop_id 매핑을 추가한다.
        동시 수정 충돌(412 Precondition Failed) 시 최대 3회 재시도한다.

        Args:
            subscription_ids: 할당할 구독 ID 목록.
            workshop_id: 할당 대상 워크샵 ID.

        Raises:
            ConflictError: 재시도 한도 초과 시.
        """
        await self._ensure_tables_exist()
        table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)

        for attempt in range(_ACQUIRE_MAX_RETRIES):
            try:
                try:
                    entity = await table_client.get_entity(
                        partition_key=PORTAL_SETTINGS_PARTITION_KEY,
                        row_key=PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
                    )
                    etag = entity.metadata["etag"]
                except ResourceNotFoundError:
                    entity = {
                        "PartitionKey": PORTAL_SETTINGS_PARTITION_KEY,
                        "RowKey": PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
                        "in_use_map_json": "{}",
                    }
                    await table_client.upsert_entity(entity)
                    entity = await table_client.get_entity(
                        partition_key=PORTAL_SETTINGS_PARTITION_KEY,
                        row_key=PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
                    )
                    etag = entity.metadata["etag"]

                in_use_map: dict[str, str] = json.loads(
                    entity.get("in_use_map_json", "{}")
                )

                # 이미 다른 워크샵에 할당된 구독이 있는지 확인
                conflicts = [
                    sid for sid in subscription_ids
                    if sid in in_use_map and in_use_map[sid] != workshop_id
                ]
                if conflicts:
                    raise ConflictError(
                        f"Subscriptions already in use by other workshops: {conflicts}"
                    )

                for sid in subscription_ids:
                    in_use_map[sid] = workshop_id

                entity["in_use_map_json"] = json.dumps(in_use_map)
                await table_client.update_entity(
                    entity,
                    mode="replace",
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                logger.info(
                    "Acquired %d subscriptions for workshop %s",
                    len(subscription_ids), workshop_id,
                )
                return

            except HttpResponseError as e:
                if e.status_code == 412 and attempt < _ACQUIRE_MAX_RETRIES - 1:
                    logger.warning(
                        "ETag conflict on acquire_subscriptions (attempt %d/%d), retrying",
                        attempt + 1, _ACQUIRE_MAX_RETRIES,
                    )
                    continue
                raise ConflictError(
                    "Failed to acquire subscriptions due to concurrent modification"
                ) from e

    async def release_subscriptions(self, subscription_ids: list[str]) -> None:
        """워크샵에서 사용 중인 구독을 해제한다 (ETag optimistic concurrency).

        in_use_map에서 지정된 구독 ID를 제거한다.

        Args:
            subscription_ids: 해제할 구독 ID 목록.
        """
        if not subscription_ids:
            return

        await self._ensure_tables_exist()
        table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)

        for attempt in range(_ACQUIRE_MAX_RETRIES):
            try:
                try:
                    entity = await table_client.get_entity(
                        partition_key=PORTAL_SETTINGS_PARTITION_KEY,
                        row_key=PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
                    )
                    etag = entity.metadata["etag"]
                except ResourceNotFoundError:
                    return  # Nothing to release

                in_use_map: dict[str, str] = json.loads(
                    entity.get("in_use_map_json", "{}")
                )

                for sid in subscription_ids:
                    in_use_map.pop(sid, None)

                entity["in_use_map_json"] = json.dumps(in_use_map)
                await table_client.update_entity(
                    entity,
                    mode="replace",
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                logger.info(
                    "Released %d subscriptions", len(subscription_ids),
                )
                return

            except HttpResponseError as e:
                if e.status_code == 412 and attempt < _ACQUIRE_MAX_RETRIES - 1:
                    logger.warning(
                        "ETag conflict on release_subscriptions (attempt %d/%d), retrying",
                        attempt + 1, _ACQUIRE_MAX_RETRIES,
                    )
                    continue
                raise ConflictError(
                    "Failed to release subscriptions due to concurrent modification"
                ) from e

    async def release_subscriptions_by_workshop(
        self, workshop_id: str,
    ) -> list[str]:
        """워크샵 ID로 in_use_map에서 해당 워크샵의 모든 구독을 해제한다.

        참가자 목록 없이도 고아 구독(워크샵 생성 실패 후 남은 alloc 등)을
        정리할 수 있다. ETag optimistic concurrency로 동시 수정에 안전하다.

        Args:
            workshop_id: 해제할 워크샵 ID.

        Returns:
            해제된 구독 ID 목록. 해제할 항목이 없으면 빈 리스트.

        Raises:
            ConflictError: ETag 충돌 재시도 한도 초과 시.
        """
        if not workshop_id:
            return []

        await self._ensure_tables_exist()
        table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)

        for attempt in range(_ACQUIRE_MAX_RETRIES):
            try:
                try:
                    entity = await table_client.get_entity(
                        partition_key=PORTAL_SETTINGS_PARTITION_KEY,
                        row_key=PORTAL_SETTINGS_ROW_KEY_SUBSCRIPTIONS,
                    )
                    etag = entity.metadata["etag"]
                except ResourceNotFoundError:
                    return []

                in_use_map: dict[str, str] = json.loads(
                    entity.get("in_use_map_json", "{}")
                )

                to_release = [
                    sid for sid, wid in in_use_map.items() if wid == workshop_id
                ]
                if not to_release:
                    return []

                for sid in to_release:
                    del in_use_map[sid]

                entity["in_use_map_json"] = json.dumps(in_use_map)
                await table_client.update_entity(
                    entity,
                    mode="replace",
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                logger.info(
                    "Released %d subscription(s) for workshop %s: %s",
                    len(to_release), workshop_id, to_release,
                )
                return to_release

            except HttpResponseError as e:
                if e.status_code == 412 and attempt < _ACQUIRE_MAX_RETRIES - 1:
                    logger.warning(
                        "ETag conflict on release_subscriptions_by_workshop "
                        "(attempt %d/%d), retrying",
                        attempt + 1, _ACQUIRE_MAX_RETRIES,
                    )
                    continue
                raise ConflictError(
                    f"Failed to release subscriptions for workshop '{workshop_id}' "
                    "due to concurrent modification"
                ) from e

        return []

    # ------------------------------------------------------------------
    # VM SKU cache
    # ------------------------------------------------------------------

    async def get_vm_sku_cache(
        self, cache_key: str,
    ) -> tuple[list[dict] | None, float | None]:
        """Table Storage에서 VM SKU 캐시 데이터를 조회한다.

        gzip 압축 데이터(skus_json_gz)를 우선 읽고, 없으면 비압축(skus_json)으로 폴백한다.

        Args:
            cache_key: 리전 조합 키 (정렬된 리전명 쉼표 구분, 예: 'eastus,koreacentral').

        Returns:
            (SKU 목록, 저장 시각 unix timestamp) 튜플.
            데이터가 없으면 (None, None).
        """
        await self._ensure_tables_exist()
        try:
            table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)
            entity = await table_client.get_entity(
                partition_key=VM_SKUS_PARTITION_KEY,
                row_key=cache_key,
            )
            if "skus_json_gz" in entity:
                # gzip 압축 데이터 (base64 encoded)
                compressed = base64.b64decode(entity["skus_json_gz"])
                skus = json.loads(gzip.decompress(compressed).decode())
            else:
                # 구버전 비압축 폴백
                skus = json.loads(entity.get("skus_json", "[]"))
            saved_at = float(entity.get("saved_at", 0))
            return skus, saved_at
        except ResourceNotFoundError:
            return None, None
        except Exception as e:
            logger.error("Failed to get VM SKU cache (key: %s): %s", cache_key, e)
            return None, None

    async def set_vm_sku_cache(self, cache_key: str, skus: list[dict]) -> None:
        """VM SKU 목록을 gzip 압축 후 Table Storage에 저장한다.

        JSON → gzip → base64 변환 후 skus_json_gz 필드에 저장한다.
        Azure Table Storage의 64KB 속성 제한(~140KB JSON) 우회.

        Args:
            cache_key: 리전 조합 키 (정렬된 리전명 쉼표 구분).
            skus: 저장할 VM SKU 목록.
        """
        await self._ensure_tables_exist()
        try:
            compressed = base64.b64encode(
                gzip.compress(json.dumps(skus).encode())
            ).decode()
            table_client = self.table_service_client.get_table_client(PORTAL_SETTINGS_TABLE)
            entity = {
                "PartitionKey": VM_SKUS_PARTITION_KEY,
                "RowKey": cache_key,
                "skus_json_gz": compressed,
                "saved_at": str(time.time()),
            }
            await table_client.upsert_entity(entity)
            logger.info(
                "Saved VM SKU cache to Table Storage (key: %s, count: %d, compressed: %d bytes)",
                cache_key, len(skus), len(compressed),
            )
        except Exception as e:
            logger.error("Failed to save VM SKU cache (key: %s): %s", cache_key, e)

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    async def create_template(
        self,
        name: str,
        description: str,
        template_content: str,
        template_type: str = "arm",
        compiled_arm_content: str | None = None,
    ) -> dict[str, str]:
        """새 인프라 템플릿을 생성한다.

        Args:
            name: 템플릿 이름 (RowKey로 사용).
            description: 템플릿 설명.
            template_content: 템플릿 콘텐츠 문자열.
            template_type: 템플릿 유형 (arm, bicep).
            compiled_arm_content: Bicep 프리컴파일 ARM JSON 문자열.

        Returns:
            생성된 템플릿 정보 딕셔너리.

        Raises:
            ConflictError: 동일 이름의 템플릿이 이미 존재하는 경우.
        """
        await self._ensure_tables_exist()

        table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)

        # Check for duplicate name
        try:
            await table_client.get_entity(
                partition_key=TEMPLATE_PARTITION_KEY,
                row_key=name,
            )
            raise ConflictError(f"Template '{name}' already exists")
        except ResourceNotFoundError:
            pass  # Expected – template does not exist yet

        entity = {
            "PartitionKey": TEMPLATE_PARTITION_KEY,
            "RowKey": name,
            "description": description,
            "path": name,
            "template_type": template_type,
            "template_content": template_content,
        }
        if compiled_arm_content:
            entity["compiled_arm_content"] = compiled_arm_content

        await table_client.create_entity(entity)
        logger.info("Created template: %s (type=%s)", name, template_type)

        return {
            "name": name,
            "description": description,
            "path": name,
            "template_type": template_type,
        }

    async def list_templates(self) -> list[dict[str, str]]:
        """사용 가능한 인프라 템플릿 목록을 조회한다.

        Returns:
            템플릿 정보 딕셔너리 목록.
        """

        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)
            query_filter = f"PartitionKey eq '{TEMPLATE_PARTITION_KEY}'"
            templates = [
                {
                    "name": e["RowKey"],
                    "description": e.get("description", ""),
                    "path": e.get("path", e["RowKey"]),
                    "template_type": e.get("template_type", "arm"),
                }
                async for e in table_client.query_entities(query_filter)
            ]
            return sorted(templates, key=lambda x: x["name"])
        except Exception as e:
            logger.error("Failed to list templates: %s", e)
            raise

    async def get_template(self, template_name: str) -> dict[str, Any] | None:
        """배포용 ARM 템플릿 JSON dict를 조회한다.

        ARM 유형이면 template_content를 파싱하고,
        Bicep 유형이면 프리컴파일된 compiled_arm_content를 반환한다.

        Args:
            template_name: 템플릿 파일명 (RowKey로 사용).

        Returns:
            파싱된 ARM 템플릿 JSON dict. 존재하지 않으면 None.
        """

        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)
            entity = await table_client.get_entity(
                partition_key=TEMPLATE_PARTITION_KEY,
                row_key=template_name,
            )
            template_type = entity.get("template_type", "arm")

            if template_type == "bicep":
                compiled = entity.get("compiled_arm_content")
                if not compiled:
                    logger.warning(
                        "Bicep template '%s' has no compiled ARM content",
                        template_name,
                    )
                    return None
                return json.loads(compiled)

            return json.loads(entity.get("template_content", "{}"))
        except ResourceNotFoundError:
            logger.warning("Template not found: %s", template_name)
            return None
        except Exception as e:
            logger.error("Failed to retrieve template: %s", e)
            raise

    async def get_template_detail(self, template_name: str) -> dict[str, Any] | None:
        """템플릿 메타데이터와 콘텐츠를 함께 조회한다.

        Args:
            template_name: 템플릿 이름 (RowKey).

        Returns:
            name, description, template_content를 포함하는 딕셔너리. 없으면 None.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)
            entity = await table_client.get_entity(
                partition_key=TEMPLATE_PARTITION_KEY,
                row_key=template_name,
            )
            return {
                "name": entity["RowKey"],
                "description": entity.get("description", ""),
                "path": entity.get("path", entity["RowKey"]),
                "template_type": entity.get("template_type", "arm"),
                "template_content": entity.get("template_content", "{}"),
            }
        except ResourceNotFoundError:
            return None
        except Exception as e:
            logger.error("Failed to get template detail '%s': %s", template_name, e)
            raise

    async def update_template(
        self,
        template_name: str,
        description: str | None = None,
        template_content: str | None = None,
        template_type: str | None = None,
        compiled_arm_content: str | None = None,
    ) -> dict[str, str]:
        """기존 템플릿의 메타데이터 또는 콘텐츠를 업데이트한다.

        Args:
            template_name: 업데이트할 템플릿 이름 (RowKey).
            description: 새 설명. None이면 변경하지 않음.
            template_content: 새 콘텐츠 문자열. None이면 변경하지 않음.
            template_type: 새 템플릿 유형. None이면 변경하지 않음.
            compiled_arm_content: Bicep 프리컴파일 ARM JSON. None이면 변경하지 않음.

        Returns:
            업데이트된 템플릿 정보 딕셔너리.

        Raises:
            EntityNotFoundError: 템플릿이 존재하지 않는 경우.
        """
        await self._ensure_tables_exist()

        table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)

        try:
            entity = await table_client.get_entity(
                partition_key=TEMPLATE_PARTITION_KEY,
                row_key=template_name,
            )
        except ResourceNotFoundError:
            raise EntityNotFoundError(
                f"Template '{template_name}' not found"
            )

        if description is not None:
            entity["description"] = description
        if template_content is not None:
            entity["template_content"] = template_content
        if template_type is not None:
            entity["template_type"] = template_type
        if compiled_arm_content is not None:
            entity["compiled_arm_content"] = compiled_arm_content

        await table_client.update_entity(entity, mode="merge")
        logger.info("Updated template: %s", template_name)

        return {
            "name": entity["RowKey"],
            "description": entity.get("description", ""),
            "path": entity.get("path", entity["RowKey"]),
            "template_type": entity.get("template_type", "arm"),
        }

    async def delete_template(self, template_name: str) -> None:
        """인프라 템플릿을 삭제한다.

        Args:
            template_name: 삭제할 템플릿 이름 (RowKey).

        Raises:
            EntityNotFoundError: 템플릿이 존재하지 않는 경우.
        """
        await self._ensure_tables_exist()

        table_client = self.table_service_client.get_table_client(TEMPLATES_TABLE)

        try:
            await table_client.get_entity(
                partition_key=TEMPLATE_PARTITION_KEY,
                row_key=template_name,
            )
        except ResourceNotFoundError:
            raise EntityNotFoundError(
                f"Template '{template_name}' not found"
            )

        await table_client.delete_entity(
            partition_key=TEMPLATE_PARTITION_KEY,
            row_key=template_name,
        )
        logger.info("Deleted template: %s", template_name)


    # ------------------------------------------------------------------
    # Deletion failures
    # ------------------------------------------------------------------

    async def save_deletion_failure(self, failure: DeletionFailureItem) -> bool:
        """삭제 실패 항목을 저장한다.

        Args:
            failure: 삭제 실패 항목.

        Returns:
            성공 시 True.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(
                DELETION_FAILURES_TABLE
            )
            entity = _failure_to_entity(failure)
            await table_client.upsert_entity(entity)
            logger.info(
                "Saved deletion failure: %s (workshop: %s)",
                failure.id,
                failure.workshop_id,
            )
            return True
        except Exception as e:
            logger.error("Failed to save deletion failure: %s", e)
            raise

    async def list_deletion_failures_by_workshop(
        self, workshop_id: str
    ) -> list[DeletionFailureItem]:
        """워크샵별 삭제 실패 항목을 조회한다.

        PK=workshop_id 단일 파티션 쿼리로 최적화된다.

        Args:
            workshop_id: 워크샵 고유 식별자.

        Returns:
            삭제 실패 항목 목록 (failed_at 내림차순).
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(
                DELETION_FAILURES_TABLE
            )
            query_filter = f"PartitionKey eq '{workshop_id}'"
            failures = [
                _entity_to_failure(e)
                async for e in table_client.query_entities(query_filter)
            ]
            failures.sort(
                key=lambda x: x.get("failed_at", ""), reverse=True
            )
            return failures
        except Exception as e:
            logger.error(
                "Failed to list deletion failures for workshop %s: %s",
                workshop_id,
                e,
            )
            raise

    async def update_deletion_failure(
        self, failure_id: str, workshop_id: str, updates: dict[str, Any]
    ) -> bool:
        """삭제 실패 항목을 부분 업데이트한다.

        Args:
            failure_id: 실패 항목 ID (RowKey).
            workshop_id: 워크샵 ID (PartitionKey).
            updates: 업데이트할 필드 딕셔너리.

        Returns:
            성공 시 True.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(
                DELETION_FAILURES_TABLE
            )
            entity = {
                "PartitionKey": workshop_id,
                "RowKey": failure_id,
                **updates,
            }
            await table_client.update_entity(entity, mode="merge")
            logger.info("Updated deletion failure: %s", failure_id)
            return True
        except Exception as e:
            logger.error("Failed to update deletion failure %s: %s", failure_id, e)
            raise

    async def delete_deletion_failure(
        self, failure_id: str, workshop_id: str
    ) -> bool:
        """삭제 실패 항목을 제거한다.

        Args:
            failure_id: 실패 항목 ID (RowKey).
            workshop_id: 워크샵 ID (PartitionKey).

        Returns:
            성공 시 True.
        """
        await self._ensure_tables_exist()

        try:
            table_client = self.table_service_client.get_table_client(
                DELETION_FAILURES_TABLE
            )
            await table_client.delete_entity(
                partition_key=workshop_id,
                row_key=failure_id,
            )
            logger.info("Deleted deletion failure: %s", failure_id)
            return True
        except Exception as e:
            logger.error("Failed to delete deletion failure %s: %s", failure_id, e)
            raise


# ------------------------------------------------------------------
# Snapshot compression helpers (gzip + base64)
# ------------------------------------------------------------------


def _compress_json(data: dict | list | None) -> str:
    """JSON 직렬화 후 gzip + base64 인코딩한다.

    Azure Table Storage 64KB 프로퍼티 제한을 준수하기 위해 압축한다.
    data가 None이면 빈 문자열을 반환한다.
    """
    if data is None:
        return ""
    raw = json.dumps(data, default=str, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(gzip.compress(raw)).decode("ascii")


def _decompress_json(encoded: str | None) -> dict | list | None:
    """base64 + gzip 디코딩 후 JSON 파싱한다.

    빈 문자열이나 None이면 None을 반환한다.
    """
    if not encoded:
        return None
    try:
        raw = gzip.decompress(base64.b64decode(encoded))
        return json.loads(raw)
    except Exception:
        # Fall back: try plain JSON (migration compat)
        try:
            return json.loads(encoded)
        except Exception:
            logger.warning(
                "Failed to decode compressed JSON field (length=%d)",
                len(encoded),
                exc_info=True,
            )
            return None


# ------------------------------------------------------------------
# Entity ↔ Dict conversion helpers
# ------------------------------------------------------------------


def _workshop_to_entity(workshop_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """워크샵 메타데이터 dict를 Table Storage 엔티티로 변환한다.

    Table Storage는 플랫 프로퍼티 타입만 지원하므로,
    복합 필드(participants, policy)는 JSON 문자열로 직렬화한다.
    """
    return {
        "PartitionKey": WORKSHOP_PARTITION_KEY,
        "RowKey": workshop_id,
        "name": metadata.get("name", ""),
        "start_date": metadata.get("start_date", ""),
        "end_date": metadata.get("end_date", ""),
        "base_resources_template": metadata.get("base_resources_template", ""),
        "deployment_region": metadata.get("deployment_region", ""),
        "status": metadata.get("status", "active"),
        "created_at": metadata.get("created_at", ""),
        "created_by": metadata.get("created_by", ""),
        "description": metadata.get("description", ""),
        "survey_url": metadata.get("survey_url", ""),
        # JSON-serialized complex fields
        "participants_json": json.dumps(
            metadata.get("participants", []), default=str
        ),
        "planned_participants_json": json.dumps(
            metadata.get("planned_participants", []), default=str
        ),
        "policy_json": json.dumps(metadata.get("policy", {}), default=str),
        # Snapshot fields (compressed to stay within 64KB Table Storage limit)
        "cost_snapshot_json": _compress_json(metadata.get("cost_snapshot")),
        "resource_snapshot_json": _compress_json(metadata.get("resource_snapshot")),
    }


def _entity_to_workshop(entity: dict[str, Any]) -> dict[str, Any]:
    """Table Storage 엔티티를 워크샵 메타데이터 dict로 변환한다."""
    return {
        "id": entity["RowKey"],
        "name": entity.get("name", ""),
        "start_date": entity.get("start_date", ""),
        "end_date": entity.get("end_date", ""),
        "base_resources_template": entity.get("base_resources_template", ""),
        "deployment_region": entity.get("deployment_region", ""),
        "status": entity.get("status", "active"),
        "created_at": entity.get("created_at", ""),
        "created_by": entity.get("created_by"),
        "description": entity.get("description"),
        "survey_url": entity.get("survey_url", ""),
        "participants": json.loads(entity.get("participants_json", "[]")),
        "planned_participants": json.loads(entity.get("planned_participants_json", "[]")),
        "policy": json.loads(entity.get("policy_json", "{}")),
        "cost_snapshot": _decompress_json(entity.get("cost_snapshot_json", "")),
        "resource_snapshot": _decompress_json(entity.get("resource_snapshot_json", "")),
    }


def _failure_to_entity(failure: DeletionFailureItem) -> dict[str, Any]:
    """DeletionFailureItem을 Table Storage 엔티티로 변환한다."""
    return {
        "PartitionKey": failure.workshop_id,
        "RowKey": failure.id,
        "workshop_name": failure.workshop_name,
        "resource_type": failure.resource_type,
        "resource_name": failure.resource_name,
        "subscription_id": failure.subscription_id or "",
        "error_message": failure.error_message,
        "failed_at": failure.failed_at,
        "status": failure.status,
        "retry_count": failure.retry_count,
    }


def _entity_to_failure(entity: dict[str, Any]) -> dict[str, Any]:
    """Table Storage 엔티티를 삭제 실패 항목 dict로 변환한다."""
    return {
        "id": entity["RowKey"],
        "workshop_id": entity["PartitionKey"],
        "workshop_name": entity.get("workshop_name", ""),
        "resource_type": entity.get("resource_type", ""),
        "resource_name": entity.get("resource_name", ""),
        "subscription_id": entity.get("subscription_id") or None,
        "error_message": entity.get("error_message", ""),
        "failed_at": entity.get("failed_at", ""),
        "status": entity.get("status", "pending"),
        "retry_count": int(entity.get("retry_count", 0)),
    }


# ------------------------------------------------------------------
# Singleton
# ------------------------------------------------------------------


@lru_cache(maxsize=1)
def get_storage_service() -> StorageService:
    """StorageService 싱글턴 인스턴스를 반환한다."""
    return StorageService()


storage_service = get_storage_service()
