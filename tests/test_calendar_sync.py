import asyncio
import json
import os
import unittest
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy import insert, select

from app.db import create_database_engine
from app.main import app
from app.models import CalendarConnection, CalendarSyncJob, Event, User
from app.repositories.calendar_connections import upsert_calendar_connections
from app.repositories.events import apply_google_events_sync
from app.repositories.sync_jobs import claim_next_job, complete_job, ensure_initial_calendar_sync_jobs
from app.repositories.watch_channels import activate_watch_channel, create_pending_watch_channel
from app.schemas.events import EventCreateRequest, EventUpdateRequest, RecurrenceInput
from app.schemas.google_calendar import GoogleOwnedCalendar
from app.schemas.google_events import GoogleCalendarEvent
from app.schemas.google_oauth import GoogleAccessToken
from app.services.events_crud import create_event, recover_incomplete_outbound_operations
from app.services.google_calendar import GoogleCalendarError
from app.services.google_events import fetch_calendar_events


class CalendarRequestTests(unittest.IsolatedAsyncioTestCase):
    def test_patch_rejects_null_bounds_and_unknown_time_zones(self):
        for payload in ({"starts_at": None}, {"ends_on": None}, {"time_zone": "Not/A_Zone"}):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                EventUpdateRequest.model_validate(payload)

    def test_timed_recurrence_end_date_uses_calendar_time_zone(self):
        recurrence = RecurrenceInput(frequency="MONTHLY", interval=2, until=date(2027, 2, 2))
        self.assertEqual(
            recurrence.to_rrule(all_day=False, time_zone="Asia/Kolkata"),
            "RRULE:FREQ=MONTHLY;INTERVAL=2;UNTIL=20270202T182959Z",
        )

    async def test_expired_cursor_restarts_with_a_paginated_full_sync(self):
        def google(request):
            params = request.url.params
            if "syncToken" in params:
                self.assertEqual(params["syncToken"], "expired")
                return httpx.Response(410)
            if "pageToken" in params:
                self.assertEqual(params["pageToken"], "page-2")
                return httpx.Response(200, json={"items": [{"id": "second"}], "nextSyncToken": "new"})
            return httpx.Response(200, json={"items": [{"id": "first"}], "nextPageToken": "page-2"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(google)) as client:
            events, token, full_sync = await fetch_calendar_events(
                SecretStr("example-token"), "calendar@example.test", "expired", client=client
            )
        self.assertEqual([event.id for event in events], ["first", "second"])
        self.assertEqual(token, "new")
        self.assertTrue(full_sync)

    async def test_google_rate_limit_remains_retryable(self):
        error = {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}
        transport = httpx.MockTransport(lambda request: httpx.Response(403, json=error))
        async with httpx.AsyncClient(transport=transport) as client:
            with self.assertRaises(GoogleCalendarError) as raised:
                await fetch_calendar_events(SecretStr("example-token"), "calendar@example.test", client=client)
        self.assertEqual(raised.exception.status_code, 429)


@unittest.skipUnless(os.getenv("AESORA_TEST_DATABASE_URL"), "Requires a disposable PostgreSQL DB")
class PostgreSQLSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, {"DATABASE_URL": os.environ["AESORA_TEST_DATABASE_URL"]})
        env.start()
        self.addCleanup(env.stop)
        self.engine = create_database_engine()
        self.addAsyncCleanup(self.engine.dispose)
        self.user_id = uuid4()
        self.other_user_id = uuid4()
        self.google_id = f"{uuid4()}@example.test"
        async with self.engine.begin() as connection:
            await connection.execute(insert(User), [
                {"id": uid, "email": f"{uid}@example.test", "display_name": "Test",
                 "google_refresh_token_encrypted": "test-fixture"}
                for uid in (self.user_id, self.other_user_id)
            ])
            self.calendar_id = (await upsert_calendar_connections(
                connection, self.user_id, [self.google_calendar]
            ))[0]

    @property
    def google_calendar(self):
        return GoogleOwnedCalendar.model_validate({"id": self.google_id, "accessRole": "owner"})

    async def test_discovery_keeps_calendar_connections_scoped_to_the_owner(self):
        async with self.engine.begin() as connection:
            other_ids = await upsert_calendar_connections(
                connection, self.other_user_id, [self.google_calendar]
            )
            repeat_ids = await upsert_calendar_connections(
                connection, self.user_id, [self.google_calendar]
            )
        self.assertEqual(repeat_ids, [self.calendar_id])
        self.assertNotEqual(self.calendar_id, other_ids[0])

    async def test_replaying_an_event_and_an_update_keeps_the_local_id(self):
        async with self.engine.begin() as connection:
            for title in ("Original", "Original", "Edited"):
                event = GoogleCalendarEvent.model_validate({
                    "id": "example", "summary": title,
                    "start": {"date": "2027-02-02"}, "end": {"date": "2027-02-03"},
                })
                await apply_google_events_sync(
                    connection, calendar_connection_id=self.calendar_id, events=[event],
                    next_sync_token=title, full_sync=False,
                )
                row = (await connection.execute(select(Event.id, Event.title).where(
                    Event.calendar_connection_id == self.calendar_id,
                ))).one()
                if title == "Original":
                    original_id = row.id
            self.assertEqual((row.id, row.title), (original_id, "Edited"))
            await apply_google_events_sync(
                connection, calendar_connection_id=self.calendar_id,
                events=[GoogleCalendarEvent(id="example", status="cancelled")],
                next_sync_token="final", full_sync=False,
            )
            self.assertIsNotNone(await connection.scalar(select(Event.deleted_at).where(Event.id == original_id)))
            self.assertEqual(await connection.scalar(select(CalendarConnection.sync_token).where(
                CalendarConnection.id == self.calendar_id,
            )), "final")

    async def test_webhook_during_sync_leaves_another_job_pending(self):
        channel_id = str(uuid4())
        until = datetime.now(UTC) + timedelta(hours=1)
        async with self.engine.begin() as connection:
            await ensure_initial_calendar_sync_jobs(connection, [self.calendar_id])
            first = await claim_next_job(connection, CalendarSyncJob, CalendarSyncJob.calendar_connection_id)
            self.assertEqual(first.target_id, self.calendar_id)
            await create_pending_watch_channel(
                connection, calendar_connection_id=self.calendar_id, channel_id=channel_id,
                verification_token="example-verification-token",
            )
            await activate_watch_channel(
                connection, calendar_connection_id=self.calendar_id, channel_id=channel_id,
                resource_id="google-resource", expires_at=until,
            )
        headers = {
            "X-Goog-Channel-ID": channel_id, "X-Goog-Channel-Token": "wrong",
            "X-Goog-Resource-ID": "google-resource", "X-Goog-Resource-State": "exists",
        }
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            self.assertEqual((await client.post("/webhooks/google/calendar", headers=headers)).status_code, 403)
            headers["X-Goog-Channel-Token"] = "example-verification-token"
            self.assertEqual((await client.post("/webhooks/google/calendar", headers=headers)).status_code, 204)
        async with self.engine.begin() as connection:
            self.assertTrue(await complete_job(connection, CalendarSyncJob, first, next_reconcile_at=until))
            second = await claim_next_job(connection, CalendarSyncJob, CalendarSyncJob.calendar_connection_id)
            self.assertEqual(second.target_id, self.calendar_id)
            self.assertEqual(second.claimed_version, first.claimed_version + 1)
            await complete_job(connection, CalendarSyncJob, second, next_reconcile_at=until)

    async def test_lost_create_response_recovers_with_one_google_event(self):
        body = EventCreateRequest(
            calendar_connection_id=self.calendar_id, title="Recover me",
            starts_on=date(2027, 2, 2), ends_on=date(2027, 2, 3),
        )
        token = GoogleAccessToken(access_token="fake-token", expires_in=3600)
        google_events = {}

        async def google(request):
            if request.method == "POST":
                event = json.loads(request.content)
                google_events[event["id"]] = event
                await asyncio.sleep(0.05)
                raise httpx.ReadTimeout("Google processed the write; the response was lost", request=request)
            return httpx.Response(200, json=google_events[request.url.path.split("/")[-1]])

        async with httpx.AsyncClient(transport=httpx.MockTransport(google)) as client:
            with patch("app.services.events_crud.refresh_google_access_token", return_value=token):
                async def submit():
                    return await create_event(
                        self.user_id, body, idempotency_key="example-key", engine=self.engine, client=client
                    )

                failures = await asyncio.gather(submit(), submit(), return_exceptions=True)
                self.assertTrue(all(isinstance(error, HTTPException) for error in failures))
                self.assertCountEqual([error.status_code for error in failures], [409, 502])
                self.assertEqual(len(google_events), 1)
                self.assertEqual(await recover_incomplete_outbound_operations(
                    engine=self.engine, older_than_seconds=0, client=client,
                ), 1)
                saved = await submit()
        self.assertEqual(saved.google_event_id, next(iter(google_events)))
