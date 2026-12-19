"""Business services. Build them together with `Services(context)` so they share one DB session."""

from app.services.bookings import BookingService
from app.services.calendar_sync import CalendarSyncService
from app.services.classes import ClassAdminService, ClassChanges
from app.services.context import CalendarGateway, NoCalendar, Notifier, ServiceContext, ServiceError
from app.services.freezes import Attachment, FreezeService
from app.services.members import MemberService
from app.services.otp import OtpService
from app.services.schedule import ScheduleService


class Services:
    """All business services of one request, sharing one ServiceContext (and so one database session)."""

    def __init__(self, ctx: ServiceContext):
        """Create every service and wire the ones that depend on each other."""
        self.ctx = ctx
        self.schedule = ScheduleService(ctx)
        self.bookings = BookingService(ctx, self.schedule)
        self.classes = ClassAdminService(ctx, self.schedule, self.bookings)
        self.otp = OtpService(ctx)
        self.members = MemberService(ctx, self.otp, self.bookings)
        self.freezes = FreezeService(ctx, self.bookings)
        self.calendar_sync = CalendarSyncService(ctx, self.schedule)


__all__ = [
    "Attachment",
    "CalendarGateway",
    "ClassChanges",
    "NoCalendar",
    "Notifier",
    "ServiceContext",
    "ServiceError",
    "Services",
]
