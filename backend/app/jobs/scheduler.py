from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.jobs.account_deletion import account_deletion_job
from app.jobs.auth_sessions import cleanup_expired_sessions
from app.jobs.lesson_outcomes.resolve import resolve_expired_lesson_outcomes_job
from app.jobs.pending_registrations.cleanup import run_cleanup_pending_registrations
from app.jobs.slots.cleanup import cleanup_expired_unbooked_slots_job


scheduler = AsyncIOScheduler()


def start_scheduler():
    from app.billing.jobs import billing_job
    scheduler.add_job(billing_job, "interval", seconds=30, id="billing", replace_existing=True, max_instances=1)
    
    scheduler.add_job(
        resolve_expired_lesson_outcomes_job,
        "interval",
        minutes=5,
        id="resolve_expired_lesson_outcomes",
        replace_existing=True,
    )

    scheduler.add_job(
        run_cleanup_pending_registrations,
        "interval",
        minutes=5,
        id="pending_registrations_cleanup",
        replace_existing=True,
    )

    scheduler.add_job(
        cleanup_expired_unbooked_slots_job,
        "interval",
        hours=6,
        id="expired_unbooked_slots_cleanup",
        replace_existing=True,
    )

    scheduler.add_job(
        account_deletion_job, "interval", seconds=30, id="account_deletion",
        replace_existing=True, max_instances=1,
    )

    scheduler.add_job(
        cleanup_expired_sessions,
        "interval",
        hours=6,
        id="expired_auth_sessions_cleanup",
        replace_existing=True,
        max_instances=1,
    )

    scheduler.start()


def stop_scheduler():
    scheduler.shutdown()
