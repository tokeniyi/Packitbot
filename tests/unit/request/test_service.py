import pytest
from unittest.mock import AsyncMock, MagicMock

from bot.core.constants.enums import CancelledBy, DriverAvailability, DriverStatus, RequestStatus
from bot.core.exceptions import (
    DriverUnavailableError,
    InvalidStatusTransitionError,
    NotFoundError,
    PackitbotError,
    PermissionDeniedError,
    ValidationError,
)
from bot.core.models.delivery_request import DeliveryRequest
from bot.core.models.driver_profile import DriverProfile
from bot.core.models.feedback import Feedback
from bot.core.models.status_log import RequestStatusLog
from bot.request.events import (
    FeedbackSubmittedEvent,
    RequestAssignedEvent,
    RequestCancelledEvent,
    RequestCreatedEvent,
    RequestStatusChangedEvent,
)
from bot.driver.repository import DriverRepository
from bot.request.repository import (
    FeedbackRepository,
    RequestRepository,
    StatusLogRepository,
)
from bot.request.schemas import (
    AssignDriverDTO,
    CancelRequestDTO,
    CreateFeedbackDTO,
    CreateRequestDTO,
    RejectAssignmentDTO,
    TransitionDTO,
    UpdateRequestDTO,
)
from bot.request.service import RequestService
from bot.request.state_machine import can_transition


class _AsyncSessionCtx:
    """Helper to mock session.begin_nested() as an async context manager."""

    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_session():
    session = AsyncMock()
    # session.begin_nested() must return a real async context manager,
    # not a coroutine (AsyncMock.begin_nested() returns a coroutine).
    begin_nested_cm = MagicMock()
    begin_nested_cm.__aenter__ = AsyncMock(return_value=session)
    begin_nested_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=begin_nested_cm)
    return session


@pytest.fixture(autouse=True)
def configure_locked_request_reads(monkeypatch):
    async def locked_read(self, entity_id):
        return await self.session.get(self.model, entity_id)

    monkeypatch.setattr(RequestRepository, "get_by_id_for_update", locked_read)


def _make_request(
    id: int = 1,
    status: RequestStatus = RequestStatus.PENDING,
    student_id: int = 1,
    driver_id: int | None = None,
) -> DeliveryRequest:
    req = MagicMock(spec=DeliveryRequest)
    req.id = id
    req.status = status
    req.student_id = student_id
    req.driver_id = driver_id
    req.feedback = None
    return req


def _make_driver_profile(
    user_id: int = 7,
    status: DriverStatus = DriverStatus.APPROVED,
    availability: DriverAvailability = DriverAvailability.AVAILABLE,
) -> DriverProfile:
    driver = MagicMock(spec=DriverProfile)
    driver.user_id = user_id
    driver.status = status
    driver.availability = availability
    return driver


class TestRequestServiceCreateRequest:
    async def test_create_request_returns_event(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        session.add.return_value = None

        request = _make_request(id=1, status=RequestStatus.PENDING)
        session.get.return_value = None
        session.execute.return_value = None

        repo.create = AsyncMock(return_value=request)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = CreateRequestDTO(
            student_id=1,
            pickup_detail="Gate",
            dropoff_address="Lagos",
            dropoff_landmark=None,
            hall_of_residence="Esther Hall",
            recipient_name="Jane",
            recipient_phone="08012345678",
            luggage_size="small",
            luggage_count=1,
            special_instructions=None,
            preferred_date=None,
            preferred_time_window="10-12",
        )

        result_request, event = await service.create_request(dto)

        assert result_request.id == 1
        assert isinstance(event, RequestCreatedEvent)
        assert event.request_id == 1
        assert event.student_id == 1

    async def test_create_request_handles_integrity_error(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        repo.create = AsyncMock(side_effect=ValidationError("FK violation"))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = CreateRequestDTO(
            student_id=1,
            pickup_detail="Gate",
            dropoff_address="Lagos",
            dropoff_landmark=None,
            hall_of_residence="Esther Hall",
            recipient_name="Jane",
            recipient_phone="08012345678",
            luggage_size="small",
            luggage_count=1,
            special_instructions=None,
            preferred_date=None,
            preferred_time_window="10-12",
        )

        with pytest.raises(ValidationError):
            await service.create_request(dto)


class TestRequestServiceUpdateRequest:
    async def test_update_request_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=42, status=RequestStatus.PENDING, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)

        service = RequestService(session)
        service.request_repo = repo

        dto = UpdateRequestDTO(request_id=42, actor_id=1, changed_fields={"pickup_detail": "New gate"})
        result = await service.update_request(dto)

        assert result.id == 42
        repo.update.assert_called_once_with(42, pickup_detail="New gate")

    async def test_update_request_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None


        service = RequestService(session)
        service.request_repo = repo

        dto = UpdateRequestDTO(request_id=42, actor_id=1, changed_fields={"pickup_detail": "New gate"})
        with pytest.raises(NotFoundError):
            await service.update_request(dto)

    async def test_update_request_permission_denied_wrong_actor(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=42, status=RequestStatus.PENDING, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = UpdateRequestDTO(request_id=42, actor_id=999, changed_fields={"pickup_detail": "New gate"})
        with pytest.raises(PermissionDeniedError):
            await service.update_request(dto)

    async def test_update_request_permission_denied_not_pending(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=42, status=RequestStatus.ASSIGNED, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = UpdateRequestDTO(request_id=42, actor_id=1, changed_fields={"pickup_detail": "New gate"})
        with pytest.raises(PermissionDeniedError):
            await service.update_request(dto)


class TestRequestServiceAssignDriver:
    async def test_assign_driver_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = AssignDriverDTO(request_id=1, driver_id=7, admin_id=3)
        driver = _make_driver_profile(user_id=7)
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)
        result_req, event = await service.assign_driver(dto, driver)

        assert result_req.id == 1
        assert isinstance(event, RequestAssignedEvent)
        assert event.driver_id == 7
        assert event.admin_id == 3

    async def test_assign_driver_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None


        service = RequestService(session)
        service.request_repo = repo

        dto = AssignDriverDTO(request_id=1, driver_id=7, admin_id=3)
        driver = _make_driver_profile()
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)
        with pytest.raises(NotFoundError):
            await service.assign_driver(dto, driver)

    async def test_assign_driver_driver_unavailable(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = AssignDriverDTO(request_id=1, driver_id=7, admin_id=3)
        driver = _make_driver_profile(status=DriverStatus.PENDING_APPROVAL)
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)
        with pytest.raises(DriverUnavailableError):
            await service.assign_driver(dto, driver)

    async def test_assign_driver_invalid_transition(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = AssignDriverDTO(request_id=1, driver_id=7, admin_id=3)
        driver = _make_driver_profile()
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)
        with pytest.raises(InvalidStatusTransitionError):
            await service.assign_driver(dto, driver)

    async def test_assign_driver_rejects_driver_profile_id(self):
        """A ``DriverProfile`` primary key must never reach the ``users.id`` FK.

        ``DeliveryRequest.driver_id`` is a foreign key to ``users.id``. Passing
        the profile row id (7) instead of the owning user id (99) is the bug
        that previously aborted assignments with an ``IntegrityError``.
        """
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = AssignDriverDTO(request_id=1, driver_id=7, admin_id=3)
        driver = _make_driver_profile(user_id=99)
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)

        with pytest.raises(ValidationError, match="users.id"):
            await service.assign_driver(dto, driver)

        # Nothing may be persisted when the id does not identify the driver.
        repo.update.assert_not_awaited()
        status_log_repo.create.assert_not_awaited()

    async def test_assign_driver_persists_users_id(self):
        """The value written to ``driver_id`` must be the driver's ``users.id``."""
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, student_id=1)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = AssignDriverDTO(request_id=1, driver_id=99, admin_id=3)
        driver = _make_driver_profile(user_id=99)
        service.driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver)
        repo.get_active_for_driver = AsyncMock(return_value=None)

        _, event = await service.assign_driver(dto, driver)

        repo.update.assert_awaited_once_with(1, driver_id=99, status=RequestStatus.ASSIGNED)
        assert event.driver_id == 99


class TestRequestServiceTransitionStatus:
    async def test_transition_status_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=3,
            note="Accepted by driver",
        )
        result_req, event = await service.transition_status(dto)

        assert result_req.id == 1
        assert isinstance(event, RequestStatusChangedEvent)
        assert event.new_status == RequestStatus.ACCEPTED
        repo.update.assert_called_once_with(
            1, status=RequestStatus.ACCEPTED
        )

    async def test_transition_status_rejects_non_assigned_driver(self):
        """A user who is not the assigned driver must not drive the request."""
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock()

        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=999,
            note="Guessed request id",
        )
        with pytest.raises(PermissionDeniedError):
            await service.transition_status(dto)

        # No write may have been attempted.
        repo.update.assert_not_called()

    async def test_transition_status_rejects_unassigned_request(self):
        """An unassigned request has no legitimate driver actor."""
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=None)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock()

        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=3,
        )
        with pytest.raises(PermissionDeniedError):
            await service.transition_status(dto)

        repo.update.assert_not_called()

    async def test_transition_status_ownership_checked_before_transition(self):
        """Ownership is rejected before the state machine, so a non-owner
        cannot distinguish a legal from an illegal transition."""
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock()

        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.DELIVERED,
            actor_id=999,
        )
        with pytest.raises(PermissionDeniedError):
            await service.transition_status(dto)

        repo.update.assert_not_called()

    async def test_transition_status_opt_out_allows_admin_override(self):
        """A caller with a different authorisation basis may opt out."""
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=999,
            require_assigned_driver=False,
        )
        result_req, _event = await service.transition_status(dto)

        assert result_req.id == 1
        repo.update.assert_called_once_with(1, status=RequestStatus.ACCEPTED)

    async def test_transition_status_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None


        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(request_id=1, new_status=RequestStatus.CANCELLED, actor_id=3)
        with pytest.raises(NotFoundError):
            await service.transition_status(dto)

    async def test_transition_status_invalid_transition(self):
        session = _make_session()
        repo = RequestRepository(session)
        # driver_id matches actor_id so the ownership guard passes and this
        # test isolates the state-machine rule.
        req = _make_request(id=1, status=RequestStatus.PENDING, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(request_id=1, new_status=RequestStatus.DELIVERED, actor_id=3)
        with pytest.raises(InvalidStatusTransitionError):
            await service.transition_status(dto)

    async def test_transition_status_rejects_non_assigned_driver(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req

        service = RequestService(session)
        service.request_repo = repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=999,
        )
        with pytest.raises(PermissionDeniedError):
            await service.transition_status(dto)

    async def test_transition_status_can_opt_out_of_driver_check(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, driver_id=3)
        session.get.return_value = req
        session.execute.return_value = req
        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = TransitionDTO(
            request_id=1,
            new_status=RequestStatus.ACCEPTED,
            actor_id=999,
            require_assigned_driver=False,
        )
        result, _ = await service.transition_status(dto)
        assert result.id == 1


class TestRequestServiceCancelRequest:
    async def test_cancel_request_by_student_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req


        async def _apply_updates(entity_id, **kwargs):
            for key, value in kwargs.items():
                setattr(req, key, value)
            return req

        repo.update = _apply_updates
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = CancelRequestDTO(
            request_id=1,
            actor_id=42,
            cancelled_by=CancelledBy.STUDENT,
            cancellation_reason="Need to change date",
        )
        result_req, event = await service.cancel_request(dto)

        assert result_req.status == RequestStatus.CANCELLED
        assert isinstance(event, RequestCancelledEvent)
        assert event.cancelled_by == CancelledBy.STUDENT

    async def test_cancel_request_by_student_permission_denied(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.EN_ROUTE_TO_PICKUP, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = CancelRequestDTO(
            request_id=1,
            actor_id=42,
            cancelled_by=CancelledBy.STUDENT,
        )
        with pytest.raises(PermissionDeniedError):
            await service.cancel_request(dto)

    async def test_cancel_request_by_admin_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        req = _make_request(id=1, status=RequestStatus.ASSIGNED, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req


        async def _apply_updates(entity_id, **kwargs):
            for key, value in kwargs.items():
                setattr(req, key, value)
            return req

        repo.update = _apply_updates
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo

        dto = CancelRequestDTO(
            request_id=1,
            actor_id=3,
            cancelled_by=CancelledBy.ADMIN,
            cancellation_reason="Driver unavailable",
        )
        result_req, event = await service.cancel_request(dto)

        assert result_req.status == RequestStatus.CANCELLED
        assert event.cancelled_by == CancelledBy.ADMIN

    async def test_cancel_request_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None


        service = RequestService(session)
        service.request_repo = repo

        dto = CancelRequestDTO(request_id=1, actor_id=3, cancelled_by=CancelledBy.ADMIN)
        with pytest.raises(NotFoundError):
            await service.cancel_request(dto)

    async def test_cancel_request_invalid_transition(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req


        service = RequestService(session)
        service.request_repo = repo

        dto = CancelRequestDTO(request_id=1, actor_id=3, cancelled_by=CancelledBy.ADMIN)
        with pytest.raises(InvalidStatusTransitionError):
            await service.cancel_request(dto)


class TestRequestServiceSubmitFeedback:
    async def test_submit_feedback_success(self):
        session = _make_session()
        repo = RequestRepository(session)
        feedback_repo = FeedbackRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req

        feedback_repo.get_for_request = AsyncMock(return_value=None)

        feedback = MagicMock(spec=Feedback)
        feedback.id = 10
        feedback.request_id = 1
        feedback.student_id = 42
        feedback.rating = 5
        comment = "x" * 500
        feedback.comment = comment
        feedback_repo.create = AsyncMock(return_value=feedback)

        service = RequestService(session)
        service.request_repo = repo
        service.feedback_repo = feedback_repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=5, comment=comment)
        result_feedback, event = await service.submit_feedback(dto)

        assert result_feedback.id == 10
        assert isinstance(event, FeedbackSubmittedEvent)
        assert event.rating == 5
        feedback_repo.create.assert_awaited_once_with(
            request_id=1, student_id=42, rating=5, comment=comment
        )

    async def test_submit_feedback_rejects_comment_over_500_characters(self):
        session = _make_session()
        service = RequestService(session)
        dto = CreateFeedbackDTO(
            request_id=1, student_id=42, rating=5, comment="x" * 501
        )

        with pytest.raises(ValidationError, match="500 characters or fewer"):
            await service.submit_feedback(dto)

        session.get.assert_not_awaited()

    async def test_submit_feedback_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None


        service = RequestService(session)
        service.request_repo = repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=5)
        with pytest.raises(NotFoundError):
            await service.submit_feedback(dto)

    async def test_submit_feedback_already_rated(self):
        session = _make_session()
        repo = RequestRepository(session)
        feedback_repo = FeedbackRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED)
        session.get.return_value = req
        session.execute.return_value = req

        existing_feedback = MagicMock(spec=Feedback)
        feedback_repo.get_for_request = AsyncMock(return_value=existing_feedback)

        service = RequestService(session)
        service.request_repo = repo
        service.feedback_repo = feedback_repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=5)
        with pytest.raises(PermissionDeniedError):
            await service.submit_feedback(dto)

    async def test_submit_feedback_not_delivered(self):
        session = _make_session()
        repo = RequestRepository(session)
        feedback_repo = FeedbackRepository(session)
        req = _make_request(id=1, status=RequestStatus.PENDING, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req

        feedback_repo.get_for_request = AsyncMock(return_value=None)

        service = RequestService(session)
        service.request_repo = repo
        service.feedback_repo = feedback_repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=5)
        with pytest.raises(PermissionDeniedError):
            await service.submit_feedback(dto)

    async def test_submit_feedback_invalid_rating(self):
        session = _make_session()
        repo = RequestRepository(session)
        feedback_repo = FeedbackRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req

        feedback_repo.get_for_request = AsyncMock(return_value=None)

        service = RequestService(session)
        service.request_repo = repo
        service.feedback_repo = feedback_repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=6)
        with pytest.raises(ValidationError):
            await service.submit_feedback(dto)

    async def test_submit_feedback_rating_zero(self):
        session = _make_session()
        repo = RequestRepository(session)
        feedback_repo = FeedbackRepository(session)
        req = _make_request(id=1, status=RequestStatus.DELIVERED, student_id=42)
        session.get.return_value = req
        session.execute.return_value = req

        feedback_repo.get_for_request = AsyncMock(return_value=None)

        service = RequestService(session)
        service.request_repo = repo
        service.feedback_repo = feedback_repo

        dto = CreateFeedbackDTO(request_id=1, student_id=42, rating=0)
        with pytest.raises(ValidationError):
            await service.submit_feedback(dto)


class TestRequestServiceRejectAssignment:
    """Covers driver hand-back of an assignment (P1 #9).

    The regression these guard: the driver_reject handler used to write
    ``status=PENDING`` straight through ``RequestRepository.update``, so the
    ``ASSIGNED -> PENDING`` transition was never validated against the state
    machine, no ``RequestStatusLog`` row was written (silently dropping the
    rejection from ``admin/service.py::get_stats``), and driver availability
    was never reset.
    """

    def _service(self, session, request, driver_profile=None):
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        driver_repo = DriverRepository(session)

        session.get.return_value = request
        session.execute.return_value = request

        repo.update = AsyncMock(return_value=request)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))
        driver_repo.get_by_user_id_for_update = AsyncMock(return_value=driver_profile)
        repo.get_active_for_driver = AsyncMock(return_value=None)

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo
        service.driver_repo = driver_repo
        return service, repo, status_log_repo, driver_repo

    async def test_reject_assignment_returns_request_to_pending(self):
        session = _make_session()
        req = _make_request(
            id=5, status=RequestStatus.ASSIGNED, student_id=42, driver_id=7
        )
        driver = _make_driver_profile(
            user_id=7, availability=DriverAvailability.BUSY
        )
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, driver
        )

        dto = RejectAssignmentDTO(request_id=5, driver_id=7, reason="No capacity")
        result_req, event = await service.reject_assignment(dto)

        # driver_id must be cleared so the request re-enters the assignable pool.
        repo.update.assert_called_once_with(
            5, status=RequestStatus.PENDING, driver_id=None
        )
        assert result_req.id == 5
        assert isinstance(event, RequestStatusChangedEvent)
        assert event.old_status == RequestStatus.ASSIGNED
        assert event.new_status == RequestStatus.PENDING
        assert event.actor_id == 7

    async def test_reject_assignment_writes_status_log(self):
        session = _make_session()
        req = _make_request(
            id=5, status=RequestStatus.ASSIGNED, student_id=42, driver_id=7
        )
        driver = _make_driver_profile(user_id=7)
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, driver
        )

        dto = RejectAssignmentDTO(request_id=5, driver_id=7, reason="No capacity")
        await service.reject_assignment(dto)

        status_log_repo.create.assert_called_once_with(
            request_id=5,
            old_status=RequestStatus.ASSIGNED,
            new_status=RequestStatus.PENDING,
            changed_by_user_id=7,
            note="No capacity",
        )

    async def test_reject_assignment_default_note_when_reason_missing(self):
        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, driver_id=7)
        driver = _make_driver_profile(user_id=7)
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, driver
        )

        await service.reject_assignment(
            RejectAssignmentDTO(request_id=5, driver_id=7)
        )

        _, kwargs = status_log_repo.create.call_args
        assert kwargs["note"] == "Assignment declined by driver 7"

    async def test_reject_assignment_resets_driver_availability(self):
        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, driver_id=7)
        driver = _make_driver_profile(
            user_id=7, availability=DriverAvailability.BUSY
        )
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, driver
        )

        await service.reject_assignment(
            RejectAssignmentDTO(request_id=5, driver_id=7)
        )

        driver_repo.get_by_user_id_for_update.assert_awaited_once_with(7)
        assert driver.availability == DriverAvailability.AVAILABLE

    async def test_reject_assignment_survives_missing_driver_profile(self):
        """A driver with no profile must not abort the hand-back."""
        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, driver_id=7)
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, None
        )

        result_req, event = await service.reject_assignment(
            RejectAssignmentDTO(request_id=5, driver_id=7)
        )

        assert result_req.id == 5
        assert event.new_status == RequestStatus.PENDING
        repo.update.assert_called_once_with(
            5, status=RequestStatus.PENDING, driver_id=None
        )

    async def test_reject_assignment_refuses_non_assigned_driver(self):
        """Ownership: a driver other than the assignee cannot hand a request back.

        Backlog outstanding #1. ``reject_assignment`` does not go through
        ``transition_status``, so the explicit ``can_driver_act_on_request``
        check in the service is the guard. This pins it.
        """
        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, student_id=42, driver_id=7)
        service, repo, status_log_repo, driver_repo = self._service(session, req, None)

        with pytest.raises(PermissionDeniedError):
            await service.reject_assignment(RejectAssignmentDTO(request_id=5, driver_id=99))

        repo.update.assert_not_called()
        status_log_repo.create.assert_not_called()
        driver_repo.get_by_user_id_for_update.assert_not_called()

    async def test_reject_assignment_refuses_unassigned_request(self):
        """A request with no assignee cannot be handed back; the ownership check refuses it."""
        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.PENDING, student_id=42, driver_id=None)
        service, repo, status_log_repo, _ = self._service(session, req, None)

        with pytest.raises(PermissionDeniedError):
            await service.reject_assignment(RejectAssignmentDTO(request_id=5, driver_id=7))

        repo.update.assert_not_called()
        status_log_repo.create.assert_not_called()

    async def test_reject_assignment_not_found(self):
        session = _make_session()
        repo = RequestRepository(session)
        session.get.return_value = None
        session.execute.return_value = None

        service = RequestService(session)
        service.request_repo = repo

        with pytest.raises(NotFoundError):
            await service.reject_assignment(
                RejectAssignmentDTO(request_id=99, driver_id=7)
            )

    @pytest.mark.parametrize(
        "current_status",
        [
            RequestStatus.PENDING,
            RequestStatus.ACCEPTED,
            RequestStatus.IN_TRANSIT,
            RequestStatus.DELIVERED,
            RequestStatus.CANCELLED,
            RequestStatus.FAILED,
        ],
    )
    async def test_reject_assignment_rejects_illegal_source_status(
        self, current_status
    ):
        """Only an ASSIGNED request may be handed back."""
        session = _make_session()
        req = _make_request(id=5, status=current_status, driver_id=7)
        repo = RequestRepository(session)
        status_log_repo = StatusLogRepository(session)
        driver_repo = DriverRepository(session)

        session.get.return_value = req
        session.execute.return_value = req

        repo.update = AsyncMock(return_value=req)
        status_log_repo.create = AsyncMock(return_value=MagicMock(spec=RequestStatusLog))
        driver_repo.get_by_user_id_for_update = AsyncMock(return_value=None)

        service = RequestService(session)
        service.request_repo = repo
        service.status_log_repo = status_log_repo
        service.driver_repo = driver_repo

        with pytest.raises(InvalidStatusTransitionError):
            await service.reject_assignment(
                RejectAssignmentDTO(request_id=5, driver_id=7)
            )

        repo.update.assert_not_called()
        status_log_repo.create.assert_not_called()

    async def test_reject_assignment_translates_integrity_error(self):
        from sqlalchemy.exc import IntegrityError

        session = _make_session()
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, driver_id=7)
        driver = _make_driver_profile(user_id=7)
        service, repo, status_log_repo, driver_repo = self._service(
            session, req, driver
        )
        repo.update = AsyncMock(
            side_effect=IntegrityError("stmt", {}, Exception("fk"))
        )

        with pytest.raises(ValidationError):
            await service.reject_assignment(
                RejectAssignmentDTO(request_id=5, driver_id=7)
            )

    async def test_reject_assignment_rejects_non_owner(self):
        session = _make_session()
        repo = RequestRepository(session)
        req = _make_request(id=5, status=RequestStatus.ASSIGNED, driver_id=7)
        session.get.return_value = req
        session.execute.return_value = req

        service = RequestService(session)
        service.request_repo = repo

        with pytest.raises(PermissionDeniedError):
            await service.reject_assignment(RejectAssignmentDTO(request_id=5, driver_id=8))
