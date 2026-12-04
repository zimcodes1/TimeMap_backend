import datetime
from django.core.management.base import BaseCommand
from django.utils import timezone

from notifications.models import Notification
from notifications.services import dispatch_event_notifications_bulk, resolve_course_recipients
from scheduling.models import LectureSession


class Command(BaseCommand):
    help = "Send 30-minute timely reminder notifications for upcoming lectures, exams, and events."

    def add_arguments(self, parser):
        parser.add_argument(
            "--lead-minutes",
            type=int,
            default=30,
            help="Target minutes before session start (default: 30)",
        )
        parser.add_argument(
            "--window-minutes",
            type=int,
            default=5,
            help="Tolerance window in minutes around lead-minutes (default: 5)",
        )

    def handle(self, *args, **options):
        lead = options["lead_minutes"]
        window = options["window_minutes"]

        now = timezone.localtime(timezone.now())
        today = now.date()
        target_start = (now + datetime.timedelta(minutes=lead - window)).time()
        target_end = (now + datetime.timedelta(minutes=lead + window)).time()

        sessions = (
            LectureSession.objects.filter(
                session_date=today,
                session_start_time__gte=target_start,
                session_start_time__lte=target_end,
            )
            .exclude(status=LectureSession.Status.CANCELLED)
            .select_related("timetable_entry", "timetable_entry__course", "venue")
        )

        sent_total = 0
        for session in sessions:
            entry = session.timetable_entry
            if not entry or not entry.course:
                continue

            is_exam = entry.entry_type == "exam"
            notif_type = (
                Notification.NotificationType.EXAM_REMINDER
                if is_exam
                else Notification.NotificationType.LECTURE_REMINDER
            )

            recipients = resolve_course_recipients(entry.course)
            if not recipients:
                continue

            # Deduplicate: skip users already reminded for this session
            already_reminded_ids = set(
                Notification.objects.filter(
                    notification_type=notif_type,
                    related_model="LectureSession",
                    related_id=session.id,
                    recipient__in=recipients,
                ).values_list("recipient_id", flat=True)
            )
            pending_recipients = [u for u in recipients if u.id not in already_reminded_ids]
            if not pending_recipients:
                continue

            venue_name = session.venue.name if session.venue else "TBA"
            start_str = session.session_start_time.strftime("%I:%M %p").lstrip("0")
            title = (
                f"Exam in {lead} mins: {entry.course.code}"
                if is_exam
                else f"Class in {lead} mins: {entry.course.code}"
            )
            body = f"{entry.course.title} starts at {start_str} in {venue_name}."

            created = dispatch_event_notifications_bulk(
                recipients=pending_recipients,
                notification_type=notif_type,
                title=title,
                body=body,
                related_model="LectureSession",
                related_id=session.id,
            )
            sent_total += len(created)

        self.stdout.write(self.style.SUCCESS(f"Dispatched {sent_total} reminder notifications."))
