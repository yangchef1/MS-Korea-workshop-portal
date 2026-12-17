"""Subscription discovery and assignment service."""
import asyncio
import logging
import time
from datetime import datetime
from functools import lru_cache
from typing import Any

from azure.mgmt.resource.subscriptions import SubscriptionClient

from app.config import settings
from app.exceptions import InsufficientSubscriptionsError, ServiceUnavailableError
from app.services.credential import get_azure_credential
from app.services.storage import storage_service

logger = logging.getLogger(__name__)

# Stale-while-revalidate: background refresh starts this many seconds before expiry
_REVALIDATE_AHEAD_SECONDS = 5


class SubscriptionService:
    """Azure 구독을 조회하고 참가자에게 배정한다."""

    def __init__(self) -> None:
        self._credential = get_azure_credential()
        self._azure_cache: list[dict[str, str]] = []
        self._cache_time: float = 0.0
        self._revalidation_task: asyncio.Task | None = None

    def _cache_valid(self) -> bool:
        if not self._azure_cache:
            return False
        return (time.time() - self._cache_time) < settings.subscription_cache_ttl_seconds

    def _should_revalidate(self) -> bool:
        """캐시가 유효하나 만료 임박하여 백그라운드 갱신이 필요한지 확인한다."""
        if not self._azure_cache:
            return False
        elapsed = time.time() - self._cache_time
        ttl = settings.subscription_cache_ttl_seconds
        return elapsed >= (ttl - _REVALIDATE_AHEAD_SECONDS) and elapsed < ttl

    def _trigger_background_revalidation(self) -> None:
        """캐시를 백그라운드에서 미리 갱신한다 (stale-while-revalidate)."""
        if self._revalidation_task and not self._revalidation_task.done():
            return
        self._revalidation_task = asyncio.create_task(self._background_refresh())

    async def _background_refresh(self) -> None:
        """백그라운드에서 Azure 구독 목록을 갱신한다."""
        try:
            subscriptions = await self._fetch_azure_subscriptions()
            self._azure_cache = subscriptions
            self._cache_time = time.time()
            logger.debug("Stale-while-revalidate: subscription cache refreshed")
        except Exception as e:
            # Background refresh failure is non-critical; stale cache will be used
            logger.warning("Background subscription refresh failed: %s", e)

    async def _fetch_azure_subscriptions(self) -> list[dict[str, str]]:
        def _list_subscriptions() -> list[dict[str, str]]:
            client = SubscriptionClient(credential=self._credential)
            try:
                subscriptions: list[dict[str, str]] = []
                for sub in client.subscriptions.list():
                    subscriptions.append(
                        {
                            "subscription_id": sub.subscription_id,
                            "display_name": getattr(sub, "display_name", ""),
                        }
                    )
                return subscriptions
            finally:
                try:
                    client.close()
                except Exception:
                    logger.warning("Failed to close SubscriptionClient", exc_info=True)

        return await asyncio.to_thread(_list_subscriptions)

    async def _get_azure_subscriptions(self, force_refresh: bool = False) -> tuple[list[dict[str, str]], bool]:
        if self._cache_valid() and not force_refresh:
            # Stale-while-revalidate: trigger background refresh when near expiry
            if self._should_revalidate():
                self._trigger_background_revalidation()
            return self._azure_cache, True

        subscriptions = await self._fetch_azure_subscriptions()
        self._azure_cache = subscriptions
        self._cache_time = time.time()
        return subscriptions, False

    async def _get_in_use_map(self) -> dict[str, str]:
        """현재 사용 중인 구독 매핑을 조회한다."""
        return await storage_service.get_in_use_map()

    def _exclude_deployment_subscription(
        self, subscriptions: list[dict[str, str]],
    ) -> list[dict[str, str]]:
        """포털 배포 구독을 목록에서 제외한다."""
        deployment_sub = settings.deployment_subscription_id.lower()
        if not deployment_sub:
            return subscriptions
        return [
            s for s in subscriptions
            if s["subscription_id"].lower() != deployment_sub
        ]

    async def get_available_subscriptions(
        self, force_refresh: bool = False,
    ) -> dict[str, Any]:
        """사용 가능한 구독 목록을 조회한다.

        포털 배포 구독을 제외하고, in_use_map을 포함하여 현재 사용 현황을
        반환한다.

        Args:
            force_refresh: 캐시를 무시하고 Azure에서 새로 조회할지 여부.

        Returns:
            subscriptions, in_use_map 등을 포함하는 딕셔너리.
        """
        subscriptions, from_cache = await self._get_azure_subscriptions(force_refresh)
        if not subscriptions:
            raise ServiceUnavailableError("No Azure subscriptions available for the portal")

        available = self._exclude_deployment_subscription(subscriptions)
        available.sort(key=lambda s: s.get("display_name", "").lower())
        in_use_map = await self._get_in_use_map()

        return {
            "subscriptions": available,
            "in_use_map": in_use_map,
            "from_cache": from_cache and not force_refresh,
        }

    async def check_temporal_availability(
        self,
        start_date: str,
        end_date: str,
        participant_count: int,
        exclude_workshop_id: str | None = None,
    ) -> None:
        """워크샵 기간 겹침 기반으로 구독 가용성을 검증한다.

        실제 구독을 잠그지 않고, 기간이 겹치는 기존 워크샵들의
        (예상) 구독 사용량과 신규 참가자 수를 합산하여 풀 크기를 초과하는지
        확인한다.

        Args:
            start_date: 워크샵 시작 날짜 (ISO 형식 문자열).
            end_date: 워크샵 종료 날짜 (ISO 형식 문자열).
            participant_count: 신규 워크샵 참가자 수.
            exclude_workshop_id: 겹침 계산에서 제외할 워크샵 ID (수정 시).

        Raises:
            InsufficientSubscriptionsError: 예상 구독 부족 시.
            ServiceUnavailableError: 구독이 전혀 없는 경우.
        """
        available_result = await self.get_available_subscriptions()
        pool_size = len(available_result["subscriptions"])

        if pool_size == 0:
            raise ServiceUnavailableError("No available subscriptions to assign")

        workshops = await storage_service.list_all_workshops()
        new_start = datetime.fromisoformat(start_date)
        new_end = datetime.fromisoformat(end_date)

        overlapping_count = 0
        for ws in workshops:
            if ws.get("status") not in ("active", "creating", "scheduled"):
                continue
            if exclude_workshop_id and ws.get("id") == exclude_workshop_id:
                continue

            ws_start_str = ws.get("start_date", "")
            ws_end_str = ws.get("end_date", "")
            if not ws_start_str or not ws_end_str:
                continue

            ws_start = datetime.fromisoformat(ws_start_str)
            ws_end = datetime.fromisoformat(ws_end_str)

            # Check period overlap: [A_start, A_end] ∩ [B_start, B_end] != ∅
            if ws_start <= new_end and new_start <= ws_end:
                # active/creating: count actual participants
                participants = ws.get("participants", [])
                planned = ws.get("planned_participants", [])
                overlapping_count += max(len(participants), len(planned))

        if overlapping_count + participant_count > pool_size:
            raise InsufficientSubscriptionsError(
                f"{participant_count} subscriptions required but only "
                f"{pool_size - overlapping_count} available during the period "
                f"({overlapping_count} used by overlapping workshops)",
                required=participant_count,
                available=pool_size - overlapping_count,
            )

    async def assign_subscriptions(
        self, participants: list[dict[str, str]], workshop_id: str,
    ) -> dict[str, Any]:
        """참가자에게 1:1로 전용 구독을 배타적으로 할당한다.

        각 참가자는 고유한 구독 1개를 받는다. 사용 가능한 구독 풀에서
        순차적으로 배정한다.
        사용 가능한 구독이 부족하면 InsufficientSubscriptionsError를 발생시킨다.

        Args:
            participants: alias, email을 포함하는 참가자 목록.
            workshop_id: 할당 대상 워크샵 ID.

        Returns:
            할당 결과 딕셔너리.

        Raises:
            InsufficientSubscriptionsError: 사용 가능 구독 수 < 참가자 수.
            ServiceUnavailableError: 구독이 전혀 없는 경우.
        """
        available_result = await self.get_available_subscriptions()
        available = available_result["subscriptions"]
        in_use_map = available_result.get("in_use_map", {})

        if not available:
            raise ServiceUnavailableError("No available subscriptions to assign")

        # in_use_map에서 사용 중인 구독 제외 (현재 워크샵이 사용 중인 건 허용)
        all_available_ids = [s["subscription_id"] for s in available]
        pool = [
            sid for sid in all_available_ids
            if sid not in in_use_map or in_use_map[sid] == workshop_id
        ]

        if len(participants) > len(pool):
            raise InsufficientSubscriptionsError(
                f"{len(participants)} participants require subscriptions, "
                f"but only {len(pool)} available",
                required=len(participants),
                available=len(pool),
            )

        # 1:1 순차 배정
        assigned: list[dict[str, str]] = []
        for idx, participant in enumerate(participants):
            assigned.append({**participant, "subscription_id": pool[idx]})

        return {
            "participants": assigned,
            "available_subscriptions": available,
            "from_cache": available_result["from_cache"],
        }


@lru_cache(maxsize=1)
def get_subscription_service() -> SubscriptionService:
    return SubscriptionService()


subscription_service = get_subscription_service()
