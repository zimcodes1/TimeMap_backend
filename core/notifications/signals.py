import logging
import threading
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Notification
from .services import _is_running_tests, send_fcm_push_notification

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Notification)
def trigger_push_on_notification_create(sender, instance, created, **kwargs):
    """
    Safety net: if any code path creates an in-app Notification directly
    (bypassing dispatch_event_notification), still trigger a push notification.
    """
    if not created:
        return
    if getattr(instance, "_push_dispatched", False):
        return

    if _is_running_tests():
        send_fcm_push_notification(instance)
    else:
        threading.Thread(
            target=send_fcm_push_notification,
            args=(instance,),
            daemon=True,
        ).start()
