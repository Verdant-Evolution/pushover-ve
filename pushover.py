import contextvars
import logging
import os
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import List, Optional, Set, Union

import requests
import segno


LOGGER = logging.getLogger(__name__)
ENDPOINT = "https://api.pushover.net/1/messages.json"


@contextmanager
def context_var(var: contextvars.ContextVar, value):
    token = var.set(value)
    try:
        yield
    finally:
        var.reset(token)


@dataclass
class Application:
    token: str
    subscription_code: Optional[str] = None
    group_key: Optional[str] = None
    
    @property
    def subscription_url(self) -> Optional[str]:
        if self.subscription_code is not None:
            return f"https://pushover.net/subscribe/{self.subscription_code}"
        return None

    def print_subscription_qr(self):
        url = self.subscription_url
        if url is None:
            LOGGER.warning(
                "No subscription code set for application. Cannot display QR code."
            )
            return

        qr = segno.make(url)
        qr.terminal(compact=True)

    @contextmanager
    def context(self, user_tokens: List[str] = []):
        if user_tokens and self.group_key is not None:
            raise ValueError(
                "Cannot provide both user tokens and a group key at the same time."
            )
        with context_var(APPLICATION, self), \
            context_var(USERS, list(user_tokens)), \
            context_var(MESSAGE_CACHE, set()):
            yield


def _get_environment_user_tokens() -> List[str]:
    tokens = os.getenv("PUSHOVER_USERS")
    if tokens is None:
        return []
    return list(map(str.strip, tokens.split(",")))


def _get_user_tokens() -> List[str]:
    tokens = USERS.get() + _get_environment_user_tokens()
    if len(tokens) > 50:
        LOGGER.warning(
            "Pushover supports a maximum of 50 user tokens. Ignoring extra tokens."
        )
    return tokens


def _get_application():
    app = APPLICATION.get()
    if app is None:
        env_token = os.getenv("PUSHOVER_TOKEN")
        if env_token is None:
            raise RuntimeError(
                "Pushover token not set in environment or application context."
            )
        app = Application(token=env_token)
    if app.token is None:
        LOGGER.warning("Pushover token not set in environment or application context.")
    return app


def _make_key(token: str, users: Union[List[str],str], message: str, additional_keys: str):
    if isinstance(users, str):
        users = [users]
    return f"{token}:{','.join(users)}:{message}:{additional_keys}"


MESSAGE_CACHE: contextvars.ContextVar[Set[str]] = contextvars.ContextVar(
    "message_cache", default=set()
)
USERS: contextvars.ContextVar[List[str]] = contextvars.ContextVar("users", default=[])
APPLICATION: contextvars.ContextVar[Optional[Application]] = contextvars.ContextVar(
    "application", default=None
)


def notify(
    message: str,
    additional_keys: str = "",
    priority: int = 0,
    retry: Optional[int] = None,
    expire: Optional[float] = None,
):
    token = _get_application().token
    users = _get_user_tokens() or _get_application().group_key
    if token is None or not users:
        LOGGER.warning("Pushover token or user tokens/group key not set. Skipping notification.")
        LOGGER.warning(f"Message: {message}")
        return

    notification_key = _make_key(token, users, message, additional_keys)
    if notification_key in MESSAGE_CACHE.get():
        LOGGER.debug(
            "Pushover notification has already been sent for this message and additional keys. Skipping."
        )
        return

    data = {
        "token": token,
        "user": users,
        "message": message,
        "priority": priority,
    }
    if retry is not None:
        data["retry"] = retry
    if expire is not None:
        data["expire"] = expire

    try:
        response = requests.post(ENDPOINT, data=data)
        response.raise_for_status()
        LOGGER.info("Pushover notification sent successfully.")
        cache = MESSAGE_CACHE.get()
        cache.add(notification_key)
    except requests.RequestException as e:
        LOGGER.error(f"Failed to send Pushover notification: {e}")
        LOGGER.error(f"Message: {message}")
        LOGGER.error(f"data: {data}")

    return


def lowest_priority(message: str, additional_keys: str = ""):
    """
    When the priority parameter is specified with a value of -2,
    messages will be considered lowest priority and will not generate any notification.
    On iOS, the application badge number will be increased.
    """
    notify(message, additional_keys=additional_keys, priority=-2)


def low_priority(message: str, additional_keys: str = ""):
    """
    Messages with a priority parameter of -1 will be considered low priority and will not generate any sound or vibration,
    but will still generate a popup/scrolling notification depending on the client operating system.
    Messages delivered during a user's quiet hours are sent as though they had a priority of (-1).
    """
    notify(message, additional_keys=additional_keys, priority=-1)


def normal_priority(message: str, additional_keys: str = ""):
    """
    Messages sent without a priority parameter, or sent with the parameter set to 0, will have the default priority.
    These messages trigger sound, vibration, and display an alert according to the user's device settings.

        On iOS, the message will display at the top of the screen or as a modal dialog, as well as in the notification center.
        On Android, the message will scroll at the top of the screen and appear in the notification center.

    If a user has quiet hours set and your message is received during those times, your message will be delivered as though it had a priority of -1.
    """
    notify(message, additional_keys=additional_keys, priority=0)


def high_priority(message: str, additional_keys: str = ""):
    """
    Messages sent with a priority of 1 are high priority messages that bypass a user's quiet hours.
    These messages will always play a sound and vibrate (if the user's device is configured to) regardless of the delivery time.

    High-priority should only be used when necessary and appropriate.

    High-priority messages are highlighted in red in the device clients.
    """
    notify(message, additional_keys=additional_keys, priority=1)


class EmergencyReceipt(str): ...


@dataclass
class EmergencyStatus:
    status: int
    acknowledged: bool
    acknowledged_at: Optional[float]
    acknowledged_by: Optional[str]
    acknowledged_by_device: Optional[str]
    last_delivered_at: Optional[float]
    expired: bool
    expires_at: Optional[float]
    called_back: bool
    called_back_at: Optional[float]


def emergency(
    message: str,
    retry: int,
    expire: float,
) -> EmergencyReceipt:
    """
    Emergency-priority notifications are similar to high-priority notifications, but they are repeated until the notification is acknowledged by the user.
    These are designed for dispatching and on-call situations where it is critical that a notification be repeatedly shown to the user
    (or all users of the group that the message was sent to) until it is acknowledged.

    The first user in a group to acknowledge a message will cancel retries for all other users in the group.

    Applications sending emergency notifications are issued a receipt that can be used to get the status of a notification
    and find out whether it was acknowledged, or automatically receive a callback when the user has acknowledged the notification.
    """
    token = _get_application().token
    users = _get_user_tokens()
    if token is None or users is None:
        raise ValueError("Pushover token or user tokens not set.")

    data = {
        "token": token,
        "user": users,
        "message": message,
        "priority": 2,
    }
    if retry is not None:
        data["retry"] = retry
    if expire is not None:
        data["expire"] = expire

    try:
        response = requests.post(ENDPOINT, data=data)
        response.raise_for_status()
        LOGGER.info("Pushover notification sent successfully.")

        receipt = response.json().get("receipt")
        if receipt is None:
            raise RuntimeError("Did not receive emergency receipt from pushover.")

        return EmergencyReceipt(receipt)

    except requests.RequestException as e:
        raise RuntimeError(f"Failed to send Emergency Pushover notification: {e}")


LAST_POLL_TS = defaultdict(float)


def throttle_emergency_polling(receipt: EmergencyReceipt):
    while True:
        wait_time = LAST_POLL_TS[receipt] + 5 - time.time()
        if wait_time <= 0:
            break
        time.sleep(wait_time)
    LAST_POLL_TS[receipt] = time.time()


def poll_emergency_status(receipt: EmergencyReceipt) -> EmergencyStatus:
    token = os.getenv("PUSHOVER_TOKEN")
    if token is None:
        raise ValueError("Pushover token not set.")

    throttle_emergency_polling(receipt)

    try:
        response = requests.get(
            f"https://api.pushover.net/1/receipts/{receipt}.json",
            params={"token": token},
        )
        response.raise_for_status()
        data = response.json()
        return EmergencyStatus(
            status=data.get("status"),
            acknowledged=data.get("acknowledged"),
            acknowledged_at=data.get("acknowledged_at"),
            acknowledged_by=data.get("acknowledged_by"),
            acknowledged_by_device=data.get("acknowledged_by_device"),
            last_delivered_at=data.get("last_delivered_at"),
            expired=data.get("expired"),
            expires_at=data.get("expires_at"),
            called_back=data.get("called_back"),
            called_back_at=data.get("called_back_at"),
        )
    except requests.RequestException as e:
        raise RuntimeError(f"Failed to poll emergency status: {e}")


def wait_for_emergency_ack(
    receipt: EmergencyReceipt, timeout: Optional[float] = None
) -> EmergencyStatus:
    token = os.getenv("PUSHOVER_TOKEN")
    if token is None:
        raise ValueError("Pushover token not set.")

    start_time = time.time()
    while True:
        status = poll_emergency_status(receipt)
        if status.acknowledged:
            LOGGER.info("Emergency notification `%s` acknowledged.", receipt)
            return status
        if timeout is not None and (time.time() - start_time) > timeout:
            raise TimeoutError("Timed out waiting for emergency acknowledgment.")


def emergency_with_ack(mesage: str, retry: int, expire: float) -> EmergencyStatus:
    receipt = emergency(mesage, retry, expire)
    return wait_for_emergency_ack(receipt)
