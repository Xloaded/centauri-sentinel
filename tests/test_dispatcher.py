"""Tests for sentinel/notify/dispatcher.py"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from sentinel.notify.dispatcher import NotificationDispatcher


async def test_dispatch_all_methods_fire_and_forget():
    notifier1 = MagicMock()
    notifier1.send_detection_alert = AsyncMock()
    notifier1.send_stall_alert = AsyncMock()
    notifier1.send_camera_offline_alert = AsyncMock()
    notifier1.send_text = AsyncMock()
    notifier1.send_print_started_alert = AsyncMock()
    notifier1.send_print_completed_alert = AsyncMock()
    notifier1.send_external_pause_alert = AsyncMock()

    dispatcher = NotificationDispatcher([notifier1])

    # Fire them all
    dispatcher.dispatch_detection(0.9, "snap1", b"jpeg")
    dispatcher.dispatch_stall()
    dispatcher.dispatch_camera_offline()
    dispatcher.dispatch_text("hello")
    dispatcher.dispatch_print_started("file.gcode", b"jpeg")
    dispatcher.dispatch_print_completed("file.gcode", 100.0, b"jpeg")
    dispatcher.dispatch_external_pause(b"jpeg")

    # Tasks are fired and forgotten, so we yield to let them execute
    await asyncio.sleep(0.01)

    notifier1.send_detection_alert.assert_called_once_with(0.9, "snap1", b"jpeg")
    notifier1.send_stall_alert.assert_called_once()
    notifier1.send_camera_offline_alert.assert_called_once()
    notifier1.send_text.assert_called_once_with("hello")
    notifier1.send_print_started_alert.assert_called_once_with("file.gcode", b"jpeg")
    notifier1.send_print_completed_alert.assert_called_once_with("file.gcode", 100.0, b"jpeg")
    notifier1.send_external_pause_alert.assert_called_once_with(b"jpeg")


async def test_dispatch_retry_swallows_exceptions():
    notifier1 = MagicMock()
    # Always fails
    notifier1.send_stall_alert = AsyncMock(side_effect=Exception("network error"))

    dispatcher = NotificationDispatcher([notifier1])

    # We want to patch tenacity wait so it doesn't take 60s
    import tenacity

    async def fast_retry(fn, channel_name, snapshot_id=None):
        retryer = tenacity.AsyncRetrying(
            stop=tenacity.stop_after_attempt(2),
            wait=tenacity.wait_fixed(0.01),
        )
        try:
            async for attempt in retryer:
                with attempt:
                    await fn()
        except Exception:
            pass

    dispatcher._with_retry = fast_retry

    dispatcher.dispatch_stall()
    await asyncio.sleep(0.05)

    # It should have tried twice and then swallowed the exception
    assert notifier1.send_stall_alert.call_count == 2


async def test_concurrent_tasks_limit():
    notifier = MagicMock()

    # Slow call that sleeps
    async def slow_call(*args, **kwargs):
        await asyncio.sleep(10.0)

    notifier.send_text = AsyncMock(side_effect=slow_call)
    dispatcher = NotificationDispatcher([notifier])

    # Fire 25 notifications
    for i in range(25):
        dispatcher.dispatch_text(f"text {i}")

    # The tasks queue size should be capped at 20
    assert len(dispatcher._tasks) == 20

    # Clean up by cancelling remaining tasks
    for task in list(dispatcher._tasks):
        task.cancel()
    await asyncio.sleep(0.01)


async def test_with_retry_predicate_matches_httpx_transport_error() -> None:
    """Regression test: the outer safety-net retry must actually retry when a
    notifier raises httpx.* exceptions (as ntfy.py does), not just bare
    OSError/TimeoutError/ConnectionError. Before the fix this predicate never
    matched httpx exceptions, so the "retry" loop gave up after one attempt.
    """
    import httpx
    import tenacity

    notifier = MagicMock()
    notifier.send_stall_alert = AsyncMock(side_effect=httpx.ConnectError("boom"))
    dispatcher = NotificationDispatcher([notifier])

    orig_retry = tenacity.AsyncRetrying

    def mock_retry(*args: object, **kwargs: object) -> object:
        # Keep the real predicate under test, just make retries instant/short.
        kwargs["wait"] = tenacity.wait_fixed(0)
        kwargs["stop"] = tenacity.stop_after_attempt(3)
        return orig_retry(*args, **kwargs)

    from unittest.mock import patch

    with patch("tenacity.AsyncRetrying", mock_retry):
        dispatcher.dispatch_stall()
        await asyncio.sleep(0.05)

    assert notifier.send_stall_alert.call_count == 3
    assert "MagicMock" in dispatcher.failed_channels


async def test_with_retry_predicate_matches_telegram_network_error() -> None:
    """Regression test: telegram.error.NetworkError (and its subclass
    TimedOut, raised by telegram.py once its own retries are exhausted) must
    also be retried by the outer safety net.
    """
    import tenacity
    from telegram.error import TimedOut

    notifier = MagicMock()
    notifier.send_camera_offline_alert = AsyncMock(side_effect=TimedOut())
    dispatcher = NotificationDispatcher([notifier])

    orig_retry = tenacity.AsyncRetrying

    def mock_retry(*args: object, **kwargs: object) -> object:
        kwargs["wait"] = tenacity.wait_fixed(0)
        kwargs["stop"] = tenacity.stop_after_attempt(3)
        return orig_retry(*args, **kwargs)

    from unittest.mock import patch

    with patch("tenacity.AsyncRetrying", mock_retry):
        dispatcher.dispatch_camera_offline()
        await asyncio.sleep(0.05)

    assert notifier.send_camera_offline_alert.call_count == 3
    assert "MagicMock" in dispatcher.failed_channels


async def test_with_retry_predicate_excludes_out_of_scope_exceptions() -> None:
    """httpx.HTTPStatusError and telegram.error.RetryAfter are handled (or
    intentionally left unretried) at the inner notifier layer. The outer
    safety net must NOT additionally retry them — only a single attempt.
    """
    import httpx
    from telegram.error import RetryAfter

    request = httpx.Request("POST", "https://example.com")
    response = httpx.Response(500, request=request)

    notifier = MagicMock()
    notifier.send_text = AsyncMock(
        side_effect=httpx.HTTPStatusError("server error", request=request, response=response)
    )
    dispatcher = NotificationDispatcher([notifier])
    dispatcher.dispatch_text("hi")
    await asyncio.sleep(0.05)
    assert notifier.send_text.call_count == 1

    notifier2 = MagicMock()
    notifier2.send_text = AsyncMock(side_effect=RetryAfter(1))
    dispatcher2 = NotificationDispatcher([notifier2])
    dispatcher2.dispatch_text("hi")
    await asyncio.sleep(0.05)
    assert notifier2.send_text.call_count == 1


async def test_failed_channels_recorded_for_alerts_without_snapshot_id() -> None:
    """Regression test: only dispatch_detection passes a snapshot_id. Before
    the fix, the other six dispatch_* methods (stall, camera_offline, text,
    print_started, print_completed, external_pause) never recorded a failure
    in failed_channels because of an `if snapshot_id:` gate, so a total
    outage of those alert types never surfaced on the dashboard. Now failures
    must be recorded uniformly, with None standing in for "no snapshot".
    """
    from unittest.mock import patch

    import tenacity

    notifier = MagicMock()
    notifier.send_stall_alert = AsyncMock(side_effect=OSError("boom"))
    dispatcher = NotificationDispatcher([notifier])

    orig_retry = tenacity.AsyncRetrying

    def mock_retry(*args: object, **kwargs: object) -> object:
        kwargs["stop"] = tenacity.stop_after_attempt(1)
        kwargs["wait"] = tenacity.wait_fixed(0)
        return orig_retry(*args, **kwargs)

    with patch("tenacity.AsyncRetrying", mock_retry):
        dispatcher.dispatch_stall()
        await asyncio.sleep(0.05)

    assert "MagicMock" in dispatcher.failed_channels
    assert dispatcher.failed_channels["MagicMock"] is None

    # A subsequent successful send of any type still clears the entry.
    notifier.send_stall_alert = AsyncMock()
    dispatcher.dispatch_stall()
    await asyncio.sleep(0.05)
    assert "MagicMock" not in dispatcher.failed_channels


async def test_dispatcher_errors_and_cleanup() -> None:
    from unittest.mock import patch

    import tenacity

    notifier = MagicMock()
    # Always raise OSError
    notifier.send_detection_alert = AsyncMock(side_effect=OSError("network error"))

    dispatcher = NotificationDispatcher([notifier])

    # 1. Test persistent failure logging & storing failed snapshot ID
    orig_retry = tenacity.AsyncRetrying

    def mock_retry(*args: object, **kwargs: object) -> object:
        # Override stop to 1 attempt and wait to 0
        kwargs["stop"] = tenacity.stop_after_attempt(1)
        kwargs["wait"] = tenacity.wait_fixed(0)
        return orig_retry(*args, **kwargs)

    with patch("tenacity.AsyncRetrying", mock_retry):
        dispatcher.dispatch_detection(0.9, "snap-failed", b"jpeg")
        # Yield to let the tasks execute
        await asyncio.sleep(0.05)

    assert dispatcher.failed_channels.get("MagicMock") == "snap-failed"

    # 2. Test timeout error handling
    async def slow_call(*args: object, **kwargs: object) -> object:
        await asyncio.sleep(10.0)

    notifier.send_detection_alert = AsyncMock(side_effect=slow_call)

    dispatcher = NotificationDispatcher([notifier])
    orig_timeout = asyncio.timeout

    def mock_timeout(delay: float) -> object:
        return orig_timeout(0.01)

    with patch("asyncio.timeout", mock_timeout):
        dispatcher.dispatch_detection(0.9, "snap-timeout", b"jpeg")
        await asyncio.sleep(0.05)

    assert dispatcher.failed_channels.get("MagicMock") == "snap-timeout"

    # 3. Test the clean up done tasks path in _fire_and_forget
    dispatcher = NotificationDispatcher([notifier])
    task = asyncio.create_task(asyncio.sleep(0.0))
    await task
    dispatcher._tasks[task] = None

    # Fire any notification, which calls _fire_and_forget
    dispatcher.dispatch_text("hello")
    # This should have cleaned up the done task from _tasks
    assert task not in dispatcher._tasks


async def test_resume_broadcast_routes_telegram_exclusions_and_other_channels():
    telegram = MagicMock(spec=["send_resume_confirmed"])
    telegram.send_resume_confirmed = AsyncMock()
    other = MagicMock(spec=["send_text"])
    other.send_text = AsyncMock()
    dispatcher = NotificationDispatcher([telegram, other])
    dispatcher.dispatch_resume_confirmed("Print resumed.", frozenset({"99"}))
    await asyncio.gather(*list(dispatcher._tasks))
    telegram.send_resume_confirmed.assert_awaited_once_with("Print resumed.", frozenset({"99"}))
    other.send_text.assert_awaited_once_with("Print resumed.")


async def test_resume_live_card_waits_for_confirmation_delivery():
    events = []
    entered = asyncio.Event()
    release = asyncio.Event()
    notifier = MagicMock()

    async def confirmation(*args):
        entered.set()
        await release.wait()
        events.append('resume')

    async def progress(*args, **kwargs):
        events.append('card')

    notifier.send_resume_confirmed = AsyncMock(side_effect=confirmation)
    notifier.send_print_progress = AsyncMock(side_effect=progress)
    dispatcher = NotificationDispatcher([notifier])
    dispatcher.dispatch_resume_confirmed('resumed', frozenset())
    dispatcher.dispatch_print_progress(MagicMock(), force=True, new_card=True)
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.sleep(0)
    assert events == []
    release.set()
    await asyncio.gather(*list(dispatcher._tasks))
    assert events == ['resume', 'card']


async def test_failed_resume_notice_does_not_block_live_card():
    notifier = MagicMock()
    notifier.send_resume_confirmed = AsyncMock(side_effect=ValueError('permanent failure'))
    notifier.send_print_progress = AsyncMock()
    dispatcher = NotificationDispatcher([notifier])
    dispatcher.dispatch_resume_confirmed('resumed', frozenset())
    dispatcher.dispatch_print_progress(MagicMock(), force=True, new_card=True)
    await asyncio.gather(*list(dispatcher._tasks))
    notifier.send_print_progress.assert_awaited_once()


async def test_error_clear_is_delivered_before_new_status_to_each_channel():
    events = []
    notifiers = []
    for channel in ['direct', 'group']:
        notifier = MagicMock(spec=['send_text', 'send_print_progress'])

        async def notice(*args, ch=channel):
            await asyncio.sleep(0.01)
            events.append((ch, 'cleared'))

        async def progress(*args, ch=channel, **kwargs):
            assert kwargs['force'] is True
            assert kwargs['new_card'] is True
            events.append((ch, 'card'))

        notifier.send_text = AsyncMock(side_effect=notice)
        notifier.send_print_progress = AsyncMock(side_effect=progress)
        notifiers.append(notifier)
    dispatcher = NotificationDispatcher(notifiers)
    dispatcher.dispatch_error_cleared('cleared', MagicMock(), caption='status')
    await asyncio.gather(*list(dispatcher._tasks))
    for channel in ['direct', 'group']:
        assert [kind for ch, kind in events if ch == channel] == ['cleared', 'card']
